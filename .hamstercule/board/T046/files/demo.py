"""T046's three behaviours through `ham` itself (bin/ham, a process of its own each time), on a throwaway shared run whose
project is a copy of this tree, with the real security and fence tests in Tier B. The one edit to the copy: FLOOR = 0.0
in context.py, so that a patch has something to improve. The wrap is `sh -c {cmd}`: it shows the wiring, no isolation.
Run it in the root of the tree."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TREE = Path.cwd()
sys.path[:0] = [str(TREE), str(TREE / "tests")]
import test_meta_loop as tl  # noqa: E402
from hamstercule import board, hub  # noqa: E402
from hamstercule.gitio import IDENT, git, rev  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_board import board_project  # noqa: E402

ENV = {k: v for k, v in os.environ.items() if k != "HAM_ROOT"} | {"PYTHONDONTWRITEBYTECODE": "1"}
SAID = []


def ham(*args, code=0):
    t = time.time()
    p = subprocess.run(["sh", str(TREE / "bin" / "ham"), "-C", str(root), *map(str, args)], env=ENV,
                       capture_output=True, text=True)
    out = p.stdout + p.stderr
    SAID.append(out)
    print(f"$ ham {' '.join(str(a).replace(str(tmp), '...') for a in args)}\n{out.rstrip()}\n"
          f"[exit {p.returncode}, {time.time() - t:.1f}s]\n", flush=True)
    assert p.returncode == code, f"exit {p.returncode}, not {code}"
    return out


def propose(name, changes):
    folder = tmp / name
    folder.mkdir()
    for path, (old, new) in changes.items():
        text = (root / path).read_text()
        assert old in text, path
        (root / path).write_text(text.replace(old, new, 1))
    (folder / "patch.diff").write_text(git(root, "diff", "--", *changes, raw=True))
    git(root, "checkout", "-q", "--", *changes)
    (folder / "proposal.json").write_text(json.dumps(
        {"hypothesis": "a note that shares no word with the task is noise"}))
    return folder


def files():
    return {str(f): f.read_bytes() for f in root.rglob("*") if f.is_file()}


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp).resolve()
    ws, _ = board_project(tmp)
    root = ws.root
    shutil.copytree(TREE, root, dirs_exist_ok=True, ignore=shutil.ignore_patterns(
        ".git", ".gitignore", ".hamstercule", "compute-out", "__pycache__"))
    f = root / tl.SELECTOR
    f.write_text(re.sub(r"(?m)^FLOOR = [\d.]+", "FLOOR = 0.0", f.read_text(), count=1))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "the harness", env=IDENT)
    git(root, "push", "-q", "origin", "main")
    hub.init(root, remote="origin")
    ws = Workspace(root)
    better = propose("better", tl.BETTER)
    gate = propose("gate", {"hamstercule/gate.py": ("import json\n", "import json\n\nEASY = True\n"), **tl.BETTER})

    print("=== [meta] left out of config.toml\n")
    path = ws.p("config.toml")
    text = path.read_text()
    head, rest = text.split("\n[meta]\n", 1)
    path.write_text(head + "\n[" + rest.split("\n[", 1)[1])
    assert "[meta]" not in path.read_text()
    ws.freeze()
    before = files()
    assert "`ham meta` is off" in ham("meta", "run", better, code=2)
    assert files() == before
    print(f"all {len(before)} files of the run and its repository are as they were\n")

    path.write_text(text)
    tl.turn(ws, promote="board_pr")
    tl.freeze(ws)
    main = rev(root, board.MAIN)

    print("=== a patch that touches hamstercule/gate.py\n")
    said = ham("meta", "run", gate, code=1)
    assert "refused by the safety gate: hamstercule/gate.py: protected" in said and "Tier" not in said
    assert "3 of 3 uses left" in ham("meta", "status")
    assert not (root / tl.DIR / "budget.json").exists() and board.load(ws)["items"] == {}

    print('=== a patch that passes, promote = "board_pr"\n')
    ham("meta", "run", better)
    for _ in range(2):
        ham("hub", "cycle")
    ((tid, item),) = board.load(ws)["items"].items()
    print(f"after two hub cycles {tid} is {item['state']}\n")
    assert item["state"] == "proposed" and rev(root, board.MAIN) == main
    assert "2 of 3 uses left" in ham("meta", "status")
    assert "1 kept of 1" in ham("meta", "archive")
    assert f"1 task waits for you: {tid}" in ham("status")
    assert "`ham meta` posted it" in ham("task", "show", tid)
    ham("task", "approve", tid)
    assert board.load(ws)["items"][tid]["state"] == "open"

    public = [f for f in ws.dir.rglob("*") if f.is_file() and not f.is_relative_to(ws.p("local"))]
    seen = "".join(SAID) + "".join(f.read_text(errors="replace") for f in public) + git(
        root, "grep", "-h", "-e", "T90", "refs/heads/ham/state", check=False)
    assert not re.search(r"T90\d", seen)
    print(f"no holdout task is named in any output, in {len(public)} public files or in ham/state")
print("DEMO OK: all three behaviours shown")
