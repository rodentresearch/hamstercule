"""Putting Hamstercule's skills and its notes hook where each agent program looks for them.

The skills in `skills/` are plain SKILL.md files in the shared Agent Skills format, written for any agent program.
Claude Code loads them through the plugin; every other program reads them from a directory of its own, or from
the shared `~/.agents/skills` that many of them read. `ham skills install` writes a copy for each program found
here, with the path of this `ham` filled in and the names made unique (`hamstercule-work`). Run in a joined clone
or on a hub, it also writes the skills a person approved on that run (`hamstercule-team-<name>`); a skill an
agent proposed is never written here (see skills.py).

The hook hands a working agent the notes others left on its task, within a tool call or two. Claude Code, Codex
and Gemini CLI run a command after each tool call and pass what it prints back to the agent in the same shape
(`hookSpecificOutput.additionalContext`), so one script serves all three. The other programs read notes when
their task's instructions tell them to (`ham notes`, `ham check`). An urgent note can reach a Claude Code agent
sooner, written into its running session by its node (node.Steer); the hook leaves out the ones it has had."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .ws import HamError, Workspace

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"
MARK = ".hamstercule"

# Where each program reads skills from. Many read the shared ~/.agents/skills; one copy there serves them all, and a
# second copy in their own directory would only make two skills of one name.
SHARED = "~/.agents/skills"
SKILL_DIRS = {
    "codex": SHARED, "cursor": SHARED, "copilot": SHARED, "goose": SHARED, "amp": SHARED, "kimi": SHARED,
    "crush": SHARED, "opencode": SHARED,
    "claude": "$CLAUDE_CONFIG_DIR/skills|~/.claude/skills",       # only without the plugin, which has them already
    "agy": "~/.gemini/config/skills", "gemini": "~/.gemini/skills", "pi": "$PI_CODING_AGENT_DIR/skills|~/.pi/agent/skills",
    "omp": "~/.omp/agent/skills", "hermes": "$HERMES_HOME/skills|~/.hermes/skills", "qwen": "$QWEN_HOME/skills|~/.qwen/skills",
    "droid": "~/.factory/skills",
}


def where(spec) -> Path:
    for alt in spec.split("|"):
        m = re.match(r"\$(\w+)(.*)", alt)
        if m:
            if os.environ.get(m.group(1)):
                return Path(os.environ[m.group(1)] + m.group(2))
            continue
        return Path(os.path.expanduser(alt))
    raise HamError(f"no place for {spec}")


def programs_here() -> list:
    from . import drive
    return [n for n, h in drive.HARNESSES.items() if shutil.which(h.exe)]


# Environment variables each agent program sets on shell commands it runs (runtime session markers only — never
# persistent user settings like CODEX_HOME or CLAUDE_CONFIG_DIR, which may be exported in any shell):
# - claude: CLAUDECODE=1 and CLAUDE_CODE_ENTRYPOINT (set by Claude Code on every child shell command; documented in
#   Claude Code's environment reference).
# - codex: CODEX_THREAD_ID, CODEX_SESSION_ID, CODEX_SANDBOX, CODEX_CI (set by OpenAI Codex CLI — openai/codex,
#   codex-rs/core — on child shell commands: thread/session id, active sandbox, or non-interactive `codex exec`).
# - agy: ANTIGRAVITY_AGENT=1 and ANTIGRAVITY_CONVERSATION_ID (set by Antigravity CLI/IDE on shell commands it runs;
#   observed in agy 1.5.20 and documented by Antigravity for shell detection).
# - gemini: GEMINI_CLI=1 (set by google-gemini/gemini-cli in its run_shell_command tool and shell mode; geminicli.com).
# - cursor: CURSOR_AGENT (set by Cursor when its agent executes terminal commands).
AGENT_ENV = (
    ("claude", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")),
    ("codex", ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX", "CODEX_CI")),
    ("agy", ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID")),
    ("gemini", ("GEMINI_CLI",)),
    ("cursor", ("CURSOR_AGENT",)),
)

_RUNTIMES = frozenset({"node", "nodejs", "bun", "deno", "python", "python3", "ruby"})


def _exe_names(comm: str, argv: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Basenames that identify a process: its comm, argv[0], and for a script runtime (node, python, ...) the script
    path in argv[1] when it is not a flag."""
    names = []
    for raw in (comm, argv[0] if argv else ""):
        s = str(raw).strip().lstrip("-")
        if s:
            n = Path(s).name.lower()
            if n.endswith(".exe"):
                n = n[:-4]
            if n and n not in names:
                names.append(n)
    if len(argv) >= 2 and not str(argv[1]).startswith("-"):
        head = re.sub(r"[0-9.]+$", "", names[-1]) if names else ""
        if any(x in _RUNTIMES for x in (*names, head)):
            script = Path(str(argv[1])).name.lower()
            if script and script not in names:
                names.append(script)
    return names


def _proc_info(pid: int) -> tuple[int, list[str]] | None:
    """(ppid, executable names) for one process, from /proc on Linux and `ps` elsewhere; None if unreadable."""
    status = Path(f"/proc/{pid}/status")
    if status.is_file():
        try:
            m = re.search(r"^PPid:\s*(\d+)", status.read_text(errors="replace"), re.M)
            if not m:
                return None
            ppid = int(m.group(1))
            comm = Path(f"/proc/{pid}/comm").read_text(errors="replace").strip() if Path(f"/proc/{pid}/comm").is_file() else ""
            raw = Path(f"/proc/{pid}/cmdline").read_bytes() if Path(f"/proc/{pid}/cmdline").is_file() else b""
            argv = [a.decode(errors="replace") for a in raw.split(b"\x00") if a]
            return ppid, _exe_names(comm, argv)
        except OSError:
            return None
    try:
        p = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = p.stdout.strip()
    if p.returncode or not line:
        return None
    parts = line.split(None, 1)
    if len(parts) < 2 or not parts[0].isdigit():
        return None
    ppid, comm = int(parts[0]), parts[1].strip()
    argv = []
    base = re.sub(r"[0-9.]+$", "", Path(comm).name.lower())
    if Path(comm).name.lower() in _RUNTIMES or base in _RUNTIMES:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            a = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
            if a.returncode == 0 and a.stdout.strip():
                argv = a.stdout.strip().split()
    return ppid, _exe_names(comm, argv)


def calling_program(env=None, parent=None, start_pid=None) -> tuple[str, str] | None:
    """The agent program running this command, and how it was found: `(name, how)`, or None.

    Checks runtime environment variables first, then walks parent processes looking for a known program binary from
    `drive.HARNESSES`. `parent(pid)` returns `(ppid, name_or_names)` for tests."""
    from . import drive
    env = os.environ if env is None else env
    for prog, names in AGENT_ENV:
        for var in names:
            val = str(env.get(var, "")).strip()
            if val and val.lower() not in ("0", "false", "no"):
                return prog, f"environment variable {var}"
    by_exe = {h.exe.lower(): h.name for h in drive.HARNESSES.values()}
    lookup = _proc_info if parent is None else parent
    pid = os.getppid() if start_pid is None else start_pid
    seen = set()
    for _ in range(64):
        if not pid or pid < 1 or pid in seen:
            break
        seen.add(pid)
        info = lookup(pid)
        if not info:
            break
        ppid, raw = info
        cand = _exe_names(raw) if isinstance(raw, str) else [n for x in raw for n in _exe_names(str(x))]
        for exe in cand:
            if exe in by_exe:
                return by_exe[exe], "the parent process"
        pid = ppid
    return None


def render(text, ham, folder="") -> str:
    """A skill as another program reads it: `ham` named by its path, sibling skills by their installed names,
    and nothing that only Claude Code fills in. A skill with no `name:` is named after its folder."""
    m = re.search(r"^name:\s*(\S+)", text, re.M)
    if m:
        text = re.sub(r"^name:\s*\S+", f"name: hamstercule-{m.group(1)}", text, count=1, flags=re.M)
    elif text.startswith("---\n"):
        text = f"---\nname: hamstercule-{folder}\n" + text[4:]
    else:
        text = f"---\nname: hamstercule-{folder}\n---\n" + text
    text = re.sub(r"^argument-hint:.*\n", "", text, flags=re.M)
    text = text.replace("`ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder "
                        "(in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`)", f"`{ham}` (or `ham`, if that is on your PATH)")
    text = re.sub(r"\s*\(in Claude Code it is also here:\s*`\$ARGUMENTS`\)", "", text)
    text = text.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
    return re.sub(r"\bhamstercule:([a-z]+)\b", r"hamstercule-\1", text)


def install_skills(programs=None, out=print, team=None) -> dict:
    """Write the skills for each program named (default: those installed here). Returns {directory: [skills]}.

    `team` is a run's folder of skills a person approved (`.hamstercule/skills/approved`). They go to the same
    programs and, by default, to Claude Code as well, whose plugin carries only Hamstercule's own skills. A skill
    written from that folder before and no longer approved there is removed."""
    named = bool(programs)
    programs = programs or [p for p in programs_here() if p != "claude"]
    unknown = [p for p in programs if p not in SKILL_DIRS]
    if unknown:
        raise HamError(f"no skills directory known for {', '.join(unknown)}: one of {', '.join(SKILL_DIRS)}")
    ham = ROOT / "bin" / "ham"
    done = {}
    for target in dict.fromkeys(str(where(SKILL_DIRS[p])) for p in programs):
        d = Path(target)
        for src in sorted(SKILLS.glob("*/SKILL.md")):
            dest = d / f"hamstercule-{src.parent.name}"
            if dest.exists() and not (dest / MARK).exists():
                out(f"left alone: {dest} exists and is not Hamstercule's")
                continue
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "SKILL.md").write_text(render(src.read_text(), ham, src.parent.name))
            (dest / MARK).write_text(f"written by `ham skills install` from {src}\n")
            done.setdefault(str(d), []).append(dest.name)
    if team is not None:
        also = ["claude"] if not named and "claude" in programs_here() else []
        for target in dict.fromkeys(str(where(SKILL_DIRS[p])) for p in programs + also):
            for name in install_team(Path(target), Path(team), out):
                done.setdefault(target, []).append(name)
    return done


TEAM = "hamstercule-team-"


def install_team(d, team, out=print) -> list:
    """Copy each approved skill in `team` to `d` as `hamstercule-team-<name>`, its frontmatter name changed to
    match (the skill format wants the folder's name), and its files plain, never executable."""
    from . import skills
    wanted = {f.name for f in team.iterdir() if (f / "SKILL.md").is_file() and not f.is_symlink()
              and skills.NAME.fullmatch(f.name)} if team.is_dir() else set()
    for dest in d.glob(TEAM + "*"):     # this run's, no longer approved: the person took the approval back
        mark = dest / MARK
        if mark.is_file() and f" from {team}/" in mark.read_text() and dest.name[len(TEAM):] not in wanted:
            shutil.rmtree(dest)
            out(f"removed {dest}: no longer approved on the run")
    names = []
    for name in sorted(wanted):
        dest, src = d / (TEAM + name), team / name
        if dest.exists() and not (dest / MARK).exists():
            out(f"left alone: {dest} exists and is not Hamstercule's")
            continue
        if dest.exists() and f" from {team}/{name}," not in (dest / MARK).read_text(errors="replace"):
            out(f"left alone: {dest} is another run's approved skill of the same name")
            continue
        if dest.exists():
            shutil.rmtree(dest)         # files the approved version no longer has go too
        for f in sorted(src.rglob("*")):
            if f.is_file() and not f.is_symlink():
                to = dest / f.relative_to(src)
                to.parent.mkdir(parents=True, exist_ok=True)
                if f.relative_to(src).as_posix() == "SKILL.md":
                    text = f.read_text(errors="replace")
                    m = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)     # the name in the front matter only, as
                    if m:                                               # skills.frontmatter() reads it
                        head = re.sub(r"^name:.*$", f"name: {TEAM}{name}", m.group(1), count=1, flags=re.M)
                        text = text[:m.start(1)] + head + text[m.end(1):]
                    to.write_text(text)
                else:                   # any other file as it is, byte for byte (an image, a data file)
                    shutil.copyfile(f, to)
                os.chmod(to, 0o644)
        (dest / MARK).write_text(f"written by `ham skills install` from {team}/{name}, approved by a person on "
                                 "the run\n")
        names.append(dest.name)
    return names


def remove_skills(programs=None) -> list:
    programs = programs or list(SKILL_DIRS)
    gone = []
    for target in dict.fromkeys(str(where(SKILL_DIRS[p])) for p in programs if p in SKILL_DIRS):
        for dest in Path(target).glob("hamstercule-*"):
            if (dest / MARK).exists():
                shutil.rmtree(dest)
                gone.append(str(dest))
    return gone


# --------------------------------------------------------------------------- the notes hook

HOOKS = {   # program -> (its settings file, the event after a tool call, its timeout unit)
    "codex": ("$CODEX_HOME/hooks.json|~/.codex/hooks.json", "PostToolUse", ".*", 10),
    "gemini": ("~/.gemini/settings.json", "AfterTool", "*", 10000),
    "claude": ("$CLAUDE_CONFIG_DIR/settings.json|~/.claude/settings.json", "PostToolUse", "*", 10),
}


def shell_quote(text) -> str:
    """`text` as one word for the shell an agent program runs its hooks with: in double quotes, with the four
    characters that still mean something there escaped, so a folder named with `$`, a backquote or a quote runs
    nothing."""
    return '"' + re.sub(r'([\\"$`])', r"\\\1", str(text)) + '"'


def hook_command(event) -> str:
    return shell_quote(ROOT / "bin" / "ham-hook") + ("" if event == "PostToolUse" else f" --event {event}")


def _hooked(groups) -> bool:
    """Is the notes hook among these hook groups? Entries of a shape this does not know are skipped, not fatal."""
    return any(isinstance(h, dict) and "ham-hook" in str(h.get("command", ""))
               for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list) for h in g["hooks"])


def _settings(f) -> dict:
    """A program's settings file, as an object; a message, and nothing changed, when it is not one."""
    try:
        cfg = json.loads(f.read_text()) if f.exists() else {}
    except (ValueError, OSError) as e:
        raise HamError(f"{f} is not valid JSON ({e}); fix it first, nothing was changed")
    if not isinstance(cfg, dict):
        raise HamError(f"{f} does not hold a JSON object; fix it first, nothing was changed")
    return cfg


def _save_settings(f, cfg):
    """Write a settings file in one step (never half-written), through a link to where it really is."""
    Workspace.write_text(f.resolve() if f.is_symlink() else f, json.dumps(cfg, indent=2) + "\n")


def install_hook(program) -> tuple[Path, bool]:
    """Add the notes hook to one program's settings, keeping everything else in them. (file, whether it changed)."""
    if program not in HOOKS:
        raise HamError(f"{program} has no hook that can hand an agent text; its agents read notes with `ham notes`. "
                       f"Hooks: {', '.join(HOOKS)}")
    spec, event, matcher, timeout = HOOKS[program]
    f = where(spec)
    cfg = _settings(f)
    hooks = cfg.setdefault("hooks", {})
    groups = hooks.setdefault(event, []) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        raise HamError(f"{f}: \"hooks\" is not laid out as {program} reads it (an object of lists); fix it first, "
                       "nothing was changed")
    if _hooked(groups):
        return f, False
    backup = f.with_name(f.name + ".before-hamstercule")
    if f.exists() and not backup.exists():     # the file as it was before Hamstercule first touched it, kept
        shutil.copyfile(f, backup)
    groups.append({"matcher": matcher, "hooks": [{"type": "command", "command": hook_command(event),
                                                  "timeout": timeout}]})
    _save_settings(f, cfg)
    return f, True


def remove_hook(program) -> bool:
    if program not in HOOKS:
        raise HamError(f"{program} has no notes hook; hooks: {', '.join(HOOKS)}")
    spec, event, _, _ = HOOKS[program]
    f = where(spec)
    if not f.exists():
        return False
    cfg = _settings(f)
    hooks = cfg.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return False
    kept, changed = [], False
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            hs = [h for h in g["hooks"] if not (isinstance(h, dict) and "ham-hook" in str(h.get("command", "")))]
            if len(hs) != len(g["hooks"]):
                changed = True
                if hs:
                    kept.append({**g, "hooks": hs})
                continue
        kept.append(g)
    if not changed:
        return False
    hooks[event] = kept
    _save_settings(f, cfg)
    return True
