"""With `board.airlock` off, does the board do what it did before T047? The same scripted steps on both source trees.

    python3 parity.py BASE_TREE CHANGED_TREE ['airlock = false']

Each tree plays one story in a process of its own, with the clock and git's dates stopped, so that every commit has the
same id: a task lands, is reverted, and is reverted back; tasks that wait for it, share its file, are open, at work,
handed in, in review or asked about are stepped, judged and landed; people answer, reopen and cancel. After every step the
board's state, table, events, messages and files are compared. The config templates differ in comments, which are taken
out first."""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def play(tree, setting):
    tree = str(Path(tree).resolve())
    sys.path[:0] = [tree, f"{tree}/tests"]
    os.environ.update(GIT_AUTHOR_DATE="1700000000 +0000", GIT_COMMITTER_DATE="1700000000 +0000")
    import time
    time.time = lambda: 1_700_000_000.0
    import secrets
    secrets.token_hex = lambda n=4: "ab" * n
    from hamstercule import board, messages
    from hamstercule.gitio import IDENT, git
    from hamstercule.ws import HamError, Workspace
    from test_board import CALC, MUL, board_project
    from test_fix_e import Checks
    from test_team import sh
    assert board.__file__.startswith(tree + "/"), board.__file__
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        ws, _ = board_project(tmp, board={"triage": False})
        path = ws.p("config.toml")
        text = "\n".join(ln for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("#")) + "\n"
        path.write_text(text.replace("[board]\n", f"[board]\n{setting}\n", 1) if setting else text)
        ws = Workspace(ws.root)
        ws.freeze()
        root, hub = ws.root, Checks(ws, lambda name, files: "BROKEN" not in files)
        sh(root, "update-ref", board.MAIN, "HEAD")
        st = board.load(ws)

        def view(what):
            files = {p.relative_to(ws.dir).as_posix(): p.read_text(errors="replace") for p in sorted(ws.dir.rglob("*"))
                     if p.is_file() and p.suffix not in (".lock",) and "index" not in p.name}
            main = sh(root, "log", "--format=%H %s", board.MAIN)
            out.append([what, {"state": json.dumps(st, sort_keys=True), "rows": json.dumps(board.rows(ws, st)),
                               "text": board.text(ws, st), "main": main, **files}])

        def step(what, now):
            board.step(ws, st, now)
            board.save(ws, st)
            view(what)

        def commit(name, body, base):
            env = {"GIT_INDEX_FILE": str(tmp / "idx"), **IDENT}
            git(root, "read-tree", base, env=env)
            (tmp / "blob").write_text(body)
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{git(root, 'hash-object', '-w', str(tmp / 'blob'))},{name}",
                env=env)
            return git(root, "commit-tree", git(root, "write-tree", env=env), "-p", base, "-m", name, env=IDENT)

        def hand_in(i, name, body, base=None):
            base = base or sh(root, "rev-parse", board.MAIN)
            st["tasks"].pop(f"{i}.do", None)
            st["items"][i].update(state="checking", attempt=1, sub=commit(name, body, base), base=base, by="alice")

        def work(what, now):
            nonlocal st
            board.save(ws, st)
            board.work(hub, now)
            st = board.load(ws)
            view(what)

        def undo(c, m="revert"):
            tip = sh(root, "rev-parse", board.MAIN)
            tree_ = sh(root, "rev-parse", f"{c}^^{{tree}}")
            new = git(root, "commit-tree", tree_, "-p", tip, "-m", f'{m.capitalize()} "x"\n\nThis reverts commit {c}.', env=IDENT)
            sh(root, "update-ref", board.MAIN, new)
            return new

        def refused(fn, *a):
            try:
                fn(ws, st, *a)
                out.append([f"{fn.__name__} {a}", {"said": "done"}])
            except HamError as e:
                out.append([f"{fn.__name__} {a}", {"said": str(e)}])

        post = lambda title, **kw: board.post(ws, st, title, "do it", **kw)
        mul = post("add mul", check="tests", scope=["calc.py"])
        use = post("use mul", deps=[mul], scope=["use.py"])
        same = post("add div", scope=["calc.py"])
        note = post("write notes", scope=["NOTES.md"])
        ask = post("why is add slow", kind="research", deps=[mul])
        step("posted", 10)
        hand_in(mul, "calc.py", CALC + MUL)
        work("mul landed", 11)
        step("after mul", 12)
        base = sh(root, "rev-parse", board.MAIN)
        hand_in(same, "calc.py", CALC + MUL + "\n\ndef div(a, b):\n    return a / b\n")
        gone = undo(st["items"][mul]["landed"])
        step("reverted", 13)
        board.reviews(hub, st, 13)
        work("what was handed in before the revert", 14)
        refused(board.reopen, mul)
        refused(board.cancel, mul)
        refused(board.answer, use, "a word from a person", "human", 15)
        refused(board.answer, use, "a word from an agent", "alice", 15)
        step("people spoke", 16)
        hand_in(use, "use.py", "import calc\n")
        work("use landed", 17)
        undo(gone, "reapply")
        step("the revert is reverted", 18)
        st["items"][note].update(state="input-required", asked_by="alice")
        refused(board.answer, note, "yes", "human", 19)
        board.cancel(ws, st, ask)
        refused(board.reopen, ask)
        late = post("use it more", deps=[use, ask], check="tests")
        step("late", 20)
        hand_in(late, "BROKEN", "x\n", base)
        work("late", 21)
        logs = post("read the logs", kind="research")
        act = post("act on the logs", deps=[logs], scope=["log.py"])
        board.cancel(ws, st, logs)
        step("a task waits for one that is given up", 22)
        refused(board.reopen, logs)
        step("that one is opened again", 23)
        board.cancel(ws, st, logs)
        step("and given up again", 24)
        refused(board.answer, act, "go ahead without it", "human", 25)
        step("answered", 26)
        st["items"][act].update(state="input-required", asked_by="alice")
        board.split(ws, st, act, [{"title": "part one"}, {"title": "part two", "scope": ["b.py"]}], "alice", "smaller", 27)
        step("split", 28)
        for i in st["items"]:
            out.append([f"notes of {i}", {"notes": json.dumps(messages.read(ws, i))}])
    clean = lambda v: re.sub(r'("mtime": )\d+', r"\1 0", v.replace(str(tmp), "TMP").replace(tree, "TREE"))
    return [[what, {k: clean(v) for k, v in x.items()}] for what, x in out]


def main():
    if sys.argv[1] == "--one":
        with contextlib.redirect_stdout(sys.stderr):
            got = play(sys.argv[2], sys.argv[3])
        json.dump(got, sys.stdout)
        return 0
    trees, setting, got = sys.argv[1:3], (sys.argv[3:] or [""])[0], []
    for t in trees:
        p = subprocess.run([sys.executable, __file__, "--one", t, setting], stdout=subprocess.PIPE)
        if p.returncode:
            print(f"{t}: the story broke off, exit {p.returncode}")
            return 1
        got.append(json.loads(p.stdout))
    a, b = got
    bad = len(a) != len(b)
    n = 0
    for (what, x), (_, y) in zip(a, b):
        for k in sorted({*x, *y}):
            n += 1
            if x.get(k) != y.get(k):
                bad += 1
                print(f"DIFFER at `{what}`: {k}\n   {str(x.get(k))[:600]!r}\n   {str(y.get(k))[:600]!r}")
    kinds = next((x["events.jsonl"].splitlines() for _, x in reversed(a) if "events.jsonl" in x), [])
    print(f"[board] {setting or '(nothing set)'}: {len(a)} views, {n} texts compared"
          + (f", {len(kinds)} events" if kinds else "") + f": {'DIFFERENT' if bad else 'the same'}")
    return int(bool(bad))


if __name__ == "__main__":
    sys.exit(main())
