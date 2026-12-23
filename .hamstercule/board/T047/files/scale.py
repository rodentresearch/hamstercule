"""How long does `board.contain` take on a large board, and what does it leave in the state? From the repository root:

    python3 scale.py [landed tasks] [unfinished tasks]

Makes a repository with that many landed tasks (git fast-import), each waiting for one or two earlier ones and changing
one of 150 files, reverts the commit of an early one, and measures: the first look (it plans), the later ones (they do
not), the look after the revert is reverted, and the same call with the setting off."""
import json
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path[:0] = [".", "tests"]
from hamstercule import airlock, board, messages  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from test_board import board_project  # noqa: E402

done, live = (int(x) for x in (sys.argv[1:] + ["1000", "200"][len(sys.argv) - 1:]))
random.seed(7)
with tempfile.TemporaryDirectory() as tmp:
    ws, _ = board_project(Path(tmp), board={"triage": False, "airlock": True})
    root, st = ws.root, board.load(ws)
    head = git(root, "rev-parse", "HEAD")
    say = lambda s: f"data {len(s.encode())}\n{s}\n"
    stream, who = [], "committer hub <hub@localhost> 1700000000 +0000\n"
    for n in range(1, done + 1):
        f = random.randrange(150)
        stream.append(f"commit refs/heads/ham/main\nmark :{n}\n{who}{say(f'T{n:04d}: task {n}' + chr(10) * 2 + 'by alice, attempt 1')}"
                      f"from {head if n == 1 else f':{n - 1}'}\nM 100644 inline src/f{f}.py\n{say(f'# {n}')}")
    marks = Path(tmp) / "marks"
    subprocess.run(["git", "fast-import", "--quiet", f"--export-marks={marks}"], cwd=root, input="\n".join(stream).encode(),
                   check=True)
    sha = {int(ln.split()[0][1:]): ln.split()[1] for ln in marks.read_text().splitlines()}
    for n in range(1, done + live + 1):
        i, before = f"T{n:04d}", range(max(1, n - 60), min(n, done + 1))
        deps = [f"T{x:04d}" for x in sorted(random.sample(list(before), min(len(before), random.choice([0, 0, 1, 1, 2]))))]
        d = {"id": i, "title": f"task {n}", "body": "", "kind": "do", "check": None, "deps": deps, "posted_by": "human",
             "posted": n, "scope": [f"src/f{random.randrange(150)}.py"]}
        ws.write_json(ws.p("board", f"{i}.json"), d)
        st["items"][i] = {"state": "open", "attempt": 0, "why": [], "reviews": [], "approved": board.digest(d)}
        if n <= done:
            st["items"][i].update(state="completed", landed=sha[n], cand=sha[n], main_at=sha.get(n - 1, head),
                                  base=sha.get(max(0, n - 5), head), sub=sha[n], by="alice", attempt=1)
    board.save(ws, st)
    size = lambda: ws.p("board", "state.json").stat().st_size
    before = size()

    def look(what):
        t = time.perf_counter()
        moved = board.contain(ws, st, 100)
        took = time.perf_counter() - t
        board.save(ws, st)
        held = sum(bool(board.airlocked(ws, st, i)) for i in st["items"])
        print(f"{what}: {took * 1000:.1f} ms, the board {'changed' if moved else 'did not change'}, {held} held, "
              f"state.json {size() - before:+d} bytes")

    def undo(c, body):
        tip = git(root, "rev-parse", board.MAIN)
        new = git(root, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", f"Undo\n\nThis reverts commit {c}.{body}", env=IDENT)
        git(root, "update-ref", board.MAIN, new)
        return new

    whole = []
    real = airlock.plan_quarantine

    def kept(*a, **k):
        t = time.perf_counter()
        whole.append(real(*a, **k))
        print(f"  plan_quarantine alone: {(time.perf_counter() - t) * 1000:.0f} ms, {len(json.dumps(whole[-1])) / 1e6:.2f} MB as JSON, "
              + ", ".join(f"{len(whole[-1][x])} {x}" for x in ("quarantine", "recheck", "warn", "unaffected")))
        return whole[-1]
    board.airlock.plan_quarantine = kept
    print(f"{done} landed and {live} unfinished tasks; state.json {before} bytes")
    look("nothing reverted, the first look (reads the history)")
    look("nothing reverted, again")
    first = undo(sha[max(1, done // 20)], "")
    look("one early task reverted")
    look("the same revert, again")
    print("  notes written:", sum(len(messages.read(ws, i)) for i in st["items"]))
    undo(first, "")
    look("the revert is reverted")
    ws.cfg["board"]["airlock"] = False
    look("the setting off")
    print("plans made:", len(whole))
