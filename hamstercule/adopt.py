"""Adding a run to a project that already exists, so that it starts working at once.

`ham adopt` reads what a program can read without judgement (the project's name and README, its manifests, its
test, lint and typecheck commands, the dependency directories tasks need), tries each command the way the hub
will run it, and keeps only those that pass on the project as it is: a check that already fails would send every
task back. It writes the run's setup from that, freezes it, and turns on the intake: the hub's first task is an
agent reading the project as a new maintainer would and putting its overview and its known problems in the
library. R&D loop 1's brainstorm then starts from that overview. What needs judgement is that agent's; what
decides what lands (the checks) is fixed here, where the person adopting the project can see it."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from .ws import WS, HamError

DEPS = (".venv", "venv", "node_modules")     # untracked directories a task's checkout needs, linked into it
CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")


def _git(root, *a) -> str:
    p = subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def _toml(path) -> dict:
    try:
        return tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _json(path) -> dict:
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def readme_summary(root) -> tuple[str, str]:
    """(the README's path, its first paragraph of prose)."""
    for name in ("README.md", "README.rst", "README.txt", "README", "readme.md"):
        f = Path(root) / name
        if f.is_file():
            text = f.read_text(errors="replace")
            for block in re.split(r"\n\s*\n", text):
                b = block.strip()
                if not b or b.startswith(("#", "!", "[!", "<", "```", "|", "=", "-", ">")) or len(b) < 40:
                    continue
                return name, " ".join(b.split())[:700]
            return name, ""
    return "", ""


def detect(root) -> dict:
    """What the project is and how it is checked, from its files alone."""
    root = Path(root).resolve()             # `.` has no name of its own
    py, pkg, cargo = _toml(root / "pyproject.toml"), _json(root / "package.json"), _toml(root / "Cargo.toml")
    name = ((py.get("project") or {}).get("name") or pkg.get("name") or (cargo.get("package") or {}).get("name")
            or root.name)
    readme, summary = readme_summary(root)
    summary = summary or (py.get("project") or {}).get("description") or pkg.get("description") or ""
    stack, checks, why = [], {}, {}
    venv = next((d for d in (".venv", "venv") if (root / d / "bin" / "python").exists()), None)
    python = f"{venv}/bin/python" if venv else "python3"
    tracked = _git(root, "ls-files").splitlines()
    pyfiles = [f for f in tracked if f.endswith(".py")]
    if py or (root / "setup.py").exists() or pyfiles:
        stack.append("Python")
        tests = [f for f in pyfiles if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", f)]
        uses_pytest = ("pytest" in json.dumps(py) or (root / "pytest.ini").exists() or (root / "conftest.py").exists()
                       or any(f.endswith("conftest.py") for f in tracked))
        if tests:
            if uses_pytest:
                checks["tests"], why["tests"] = f"{python} -m pytest -q", "pytest, from the project's configuration"
            else:
                top = "tests" if (root / "tests").is_dir() else ("test" if (root / "test").is_dir() else "")
                pkg_tests = top and (root / top / "__init__.py").exists()   # a package needs its parent on the path
                checks["tests"] = f"{python} -m unittest discover -q" + (f" -s {top}" if top else "") + (" -t ." if pkg_tests else "")
                why["tests"] = f"{len(tests)} unittest file(s)"
        tool = py.get("tool") or {}
        if "ruff" in tool or (root / "ruff.toml").exists() or (root / ".ruff.toml").exists():
            ruff = f"{venv}/bin/ruff" if venv and (root / venv / "bin" / "ruff").exists() else "ruff"
            if venv and ruff != "ruff" or shutil.which("ruff"):
                checks["lint"], why["lint"] = f"{ruff} check .", "ruff, configured in the project"
        if "mypy" in tool or (root / "mypy.ini").exists():
            checks["typecheck"], why["typecheck"] = f"{python} -m mypy .", "mypy, configured in the project"
    if pkg:
        stack.append("JavaScript/TypeScript")
        run = ("pnpm run" if (root / "pnpm-lock.yaml").exists() else "yarn" if (root / "yarn.lock").exists()
               else "bun run" if (root / "bun.lockb").exists() or (root / "bun.lock").exists() else "npm run --silent")
        scripts = pkg.get("scripts") or {}
        for want, names in (("tests", ("test",)), ("lint", ("lint",)), ("typecheck", ("typecheck", "type-check", "tsc", "check"))):
            got = next((n for n in names if n in scripts), None)
            if got and "no test specified" not in str(scripts[got]) and want not in checks:
                checks[want], why[want] = f"{run} {got}", f"the `{got}` script of package.json"
    if cargo:
        stack.append("Rust")
        checks.setdefault("tests", "cargo test --quiet")
        why.setdefault("tests", "cargo test")
    if (root / "go.mod").exists():
        stack.append("Go")
        checks.setdefault("tests", "go test ./...")
        why.setdefault("tests", "go test")
    if (root / "deno.json").exists() and "tests" not in checks:
        stack.append("Deno")
        if "test" in (_json(root / "deno.json").get("tasks") or {}):
            checks["tests"], why["tests"] = "deno task test", "the deno.json test task"
    mk = root / "Makefile"
    if mk.exists() and "tests" not in checks and re.search(r"^test:", mk.read_text(errors="replace"), re.M):
        checks["tests"], why["tests"] = "make test", "the Makefile's test target"
    links = [d for d in DEPS if (root / d).is_dir() and d not in tracked and not any(f.startswith(d + "/") for f in tracked)]
    return {"name": str(name), "summary": summary, "readme": readme, "stack": stack, "checks": checks, "why": why,
            "links": links, "files": len(tracked)}


def trial(root, name, cmd, links, timeout=600) -> dict:
    """Run one check the way the hub will: on a clean checkout of HEAD."""
    from types import SimpleNamespace
    from .board import run_check
    from .ws import DEFAULTS
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    cfg["board"].update(checks={name: cmd}, check_timeout=timeout)
    cfg["round"]["link"] = list(links)
    hub = SimpleNamespace(root=Path(root), ws=SimpleNamespace(cfg=cfg))
    return run_check(hub, name, _git(root, "rev-parse", "HEAD"))


PROBLEM = """# {name}

{summary}

## What this run is for

Work on this project through the task board: changes and questions posted by the people on the run and by their
agents, each checked before it lands on the integration branch `ham/main`. The library entry "Project overview",
written by the first agent on the run, describes the project in detail: read it before anything else.

## How it is built and checked

- Stack: {stack}.
- README: {readme}.
{checks}

## Rules

- Never push, merge, publish or release anything, and never submit to any outside service. Work lands only
  through the hub.
- Follow the project's own conventions: its README, contributing notes and agent instructions (AGENTS.md,
  CLAUDE.md and the like) wherever they exist.
- Do not change what the checks run, or weaken a test to make it pass.
"""


def first_commit(root, prompt, name=None, out=print):
    """A folder `ham launch` starts in, made ready to adopt: a git repository, with a first commit. An empty one
    gets a README with the goal in it; a repository that has commits is left as it is."""
    root = Path(root)
    if not _git(root, "rev-parse", "--git-dir"):
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        out(f"made {root} a git repository")
    if _git(root, "rev-parse", "HEAD"):
        return
    if not any(p for p in root.iterdir() if p.name != ".git"):
        title = name or root.name
        (root / "README.md").write_text(f"# {title}\n\n{' '.join(str(prompt).split())}\n")
    from .gitio import IDENT
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    env = os.environ if _git(root, "config", "user.email") else {**os.environ, **IDENT}    # theirs, if they have one
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "Start"], cwd=root, check=True, env=env)
    out("made the first commit")


def loop_first(root, prompt, out=print):
    """Turn an adopted run into one that starts from a goal: no intake (there is nothing to read yet, or the goal
    says what comes first), the goal in problem.md, and the board at R&D loop 1's brainstorm."""
    from . import board
    from .ws import Workspace
    ws = Workspace(root)
    cfg = ws.p("config.toml").read_text().replace("[board]\nintake = true\n", "[board]\n", 1)
    ws.p("config.toml").write_text(cfg)
    goal = " ".join(prompt.split())
    if goal and goal not in " ".join(ws.p("problem.md").read_text().split()):
        text = ws.p("problem.md").read_text()
        head, _, rest = text.partition("\n")
        ws.p("problem.md").write_text(f"{head}\n\n## Goal\n\n{goal}\n{rest}")
    Workspace(root).freeze()
    with ws.lock():
        st = board.load(ws)
        st["loop"] = {"n": 1, "phase": "brainstorm"}
        board.save(ws, st)
    out("R&D loop 1 starts at its brainstorm: an agent splits the goal into tracks, each researched, planned, "
        "built and tested")


def adopt(root, name=None, extra_checks=None, links=None, out=print) -> dict:
    """Set the run up in `root` and turn on its intake. Returns what was found and decided."""
    from . import engine
    from .ws import Workspace
    root = Path(root).resolve()
    if not _git(root, "rev-parse", "--git-dir"):
        raise HamError(f"{root} is not a git repository. Work travels as commits: `git init && git add -A && "
                       "git commit -m start`, then `ham adopt` again")
    if not _git(root, "rev-parse", "HEAD"):
        raise HamError("the repository has no commit yet: commit the project first (`git add -A && git commit -m start`)")
    if (root / WS / "config.toml").exists():
        raise HamError(f"{root} already has a run ({WS}/). `ham up` works it; `ham status` says where it stands")
    found = detect(root)
    if name:
        found["name"] = name
    checks = dict(found["checks"])
    for spec in extra_checks or []:
        k, _, v = spec.partition("=")
        k, v = k.strip(), v.strip()
        if not k or not v:
            raise HamError(f"--check NAME=COMMAND, not {spec!r}")
        if not CHECK_NAME.fullmatch(k):
            raise HamError(f"--check {k!r}: a check's name is letters, digits, - and _ (at most 40), e.g. "
                           "--check lint='ruff check .'")
        checks[k] = v
    found["links"] = list(dict.fromkeys([*found["links"], *(links or [])]))
    kept, dropped = {}, {}
    for k, cmd in checks.items():
        out(f"trying check `{k}`: {cmd}")
        res = trial(root, k, cmd, found["links"])
        if res.get("ok"):
            kept[k] = cmd
            out(f"  passes ({res.get('seconds', 0)}s)")
            continue
        reason = "fails on the project as it is"
        dropped[k] = {"cmd": cmd, "reason": reason, "tail": (res.get("tail") or "")[-600:]}
        last = [l for l in (res.get("tail") or "").splitlines() if l.strip()][-1:]
        out(f"  left out: {reason}" + (f" (last line: {last[0][:200]})" if last else ""))
    found.update(kept=kept, dropped=dropped)
    engine.init(root, found["name"], "none", "")
    ws = Workspace(root)
    cfg = ws.p("config.toml").read_text()
    lines = ["[board.checks]"] + [f"{json.dumps(k)} = {json.dumps(v)}" for k, v in kept.items()]   # TOML strings
    cfg = cfg.replace("# [board.checks]\n", "\n".join(lines) + "\n", 1)
    cfg = cfg.replace("[board]\n", "[board]\nintake = true\n", 1)
    if found["links"]:                  # the template's own `link = []`, given the paths (two would not parse)
        cfg = re.sub(r"^link = \[\]", lambda m: "link = " + json.dumps(found["links"]), cfg, count=1, flags=re.M)
    ws.p("config.toml").write_text(cfg)
    lines = [f"- Check `{k}` (`{v}`): passed when the run was set up; the hub runs it on every change." for k, v in kept.items()]
    lines += [f"- `{v['cmd']}` was not made a check: it {v['reason']}." for v in dropped.values()]
    if not kept:
        lines.append("- No automated check yet: a change lands once it merges cleanly.")
    ws.p("problem.md").write_text(PROBLEM.format(
        name=found["name"], summary=found["summary"] or "(The project's README says nothing a script could quote: "
                                                        "the intake agent's overview describes it.)",
        stack=", ".join(found["stack"]) or "not recognised", readme=f"`{found['readme']}`" if found["readme"] else "none",
        checks="\n".join(lines)))
    Workspace(root).freeze()
    from . import board
    with ws.lock():                     # intake reads the project first; then R&D loop 1's brainstorm, from it
        st = board.load(ws)
        st["loop"] = {"n": 1, "phase": "intake"}
        board.save(ws, st)
    from .node import exclude_locally
    exclude_locally(root, WS)
    found["dirty"] = bool(_git(root, "status", "--porcelain", "--untracked-files=no"))
    return found
