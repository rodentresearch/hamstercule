"""Checks side by side on one repository, and results found again by commit."""
import copy
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board  # noqa: E402
from hamstercule.gitio import IDENT  # noqa: E402
from hamstercule.ws import DEFAULTS  # noqa: E402
import test_board  # noqa: E402
from test_team import sh  # noqa: E402

LATER = {"GIT_AUTHOR_DATE": "2040-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2040-01-01T00:00:00Z"}


class SideBySide(unittest.TestCase):
    def test_many_checks_at_once_are_right_and_their_worktree_commands_take_turns(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, commits = Path(tmp.name), []
        sh(root, "init", "-q")
        for i in range(4):
            (root / "n").write_text(f"{i}\n")
            sh(root, "add", "n")
            subprocess.run(["git", "commit", "-qm", str(i)], cwd=root, check=True, env={**board.os.environ, **IDENT})
            commits.append(sh(root, "rev-parse", "HEAD"))
        cfg = copy.deepcopy(DEFAULTS)
        cfg["board"]["checks"] = {"c": "cat n; git rev-parse HEAD"}
        hub = types.SimpleNamespace(root=root, ws=types.SimpleNamespace(cfg=cfg))
        real, guard, inside, most, seen = board.git, threading.Lock(), [0], [0], []

        def git(cwd, *args, **kw):
            if args[0] != "worktree":
                return real(cwd, *args, **kw)
            with guard:
                seen.append(args[1])
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            try:
                return real(cwd, *args, **kw)
            finally:
                with guard:
                    inside[0] -= 1

        with unittest.mock.patch.object(board, "git", git), ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda j: board.run_check(hub, "c", commits[j % 4]), range(40)))
        for j, res in enumerate(got):
            self.assertEqual((res["ok"], res["tail"].split()), (True, [str(j % 4), commits[j % 4]]))
        self.assertEqual((most[0], sorted(set(seen)), len(seen)), (1, ["add", "prune", "remove"], 120))
        self.assertEqual(len(sh(root, "worktree", "list").splitlines()), 1)


class Reuse(unittest.TestCase):
    setUp = test_board.Repairs.setUp
    changes = test_board.Repairs.changes
    scripted = test_board.Repairs.scripted

    def events(self):
        return [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "check_ran"]

    def commit(self, parent, message):
        return board.git(self.ws.root, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message, env=IDENT)

    def test_the_same_merge_gives_the_same_commit_and_its_pass_is_not_run_again(self):
        ws = self.ws
        a, hub = self.scripted(("NOTES.md", "notes\n"))
        item, d = board.load(ws)["items"][a], board.descriptor(ws, a)
        base, index = sh(ws.root, "rev-parse", board.MAIN), ws.p("local", "index.board")
        index.parent.mkdir(parents=True, exist_ok=True)
        scans = []
        hub.scan = lambda *x, **k: scans.append(x) or ([], [])

        def merge(parent=base, **more):
            return board.merge(hub, a, {**item, **more}, d, parent, index)[0]

        first = merge()
        self.assertTrue(board.checked(hub, "tests", first)["ok"])
        with unittest.mock.patch.dict("os.environ", LATER):         # git's clock, years on
            self.assertEqual(merge(), first)
            self.assertNotEqual(merge(attempt=2), first)
            self.assertNotEqual(merge(parent=self.commit(base, "moved")), first)
        self.assertEqual(len(scans), 4)
        board.work(hub, 100)                    # the landing makes the same commit, which has passed
        self.assertEqual((board.load(ws)["items"][a]["state"], hub.runs), ("completed", [first]))
        self.assertEqual([(e["name"], e["commit"], e["ok"], e["reused"], "seconds" in e) for e in self.events()],
                         [("tests", first, True, False, True), ("tests", first, True, True, True)])

    def test_a_pass_holds_for_its_commit_and_command_only(self):
        _, hub = self.scripted(("NOTES.md", "notes\n"))
        hub.said = [{"log": "long", "seconds": 3, "tail": "fine"}]
        one = sh(self.ws.root, "rev-parse", board.MAIN)
        twin = self.commit(one, "same tree")
        self.assertNotIn("reused", board.checked(hub, "tests", one))
        again = board.checked(hub, "tests", one)
        self.assertEqual((again["reused"], again["seconds"], again["tail"], "log" in again), (True, 3, "fine", False))
        self.assertNotIn("reused", board.checked(hub, "tests", twin))
        self.ws.cfg["board"]["checks"]["tests"] = "another command"
        self.assertNotIn("reused", board.checked(hub, "tests", one))
        self.assertEqual(hub.runs, [one, twin, one])

    def test_a_failure_holds_for_one_landing_pass(self):
        ws = self.ws
        a, hub = self.scripted(("BROKEN", "x\n"))
        waiting = board.load(ws)["items"][a]
        board.work(hub, 100)
        cand = hub.runs[0]
        self.assertTrue(board.checked(hub, "tests", cand)["reused"])        # still the same pass
        self.assertEqual(hub.runs.count(cand), 1)
        with ws.lock():                         # the same attempt waits again
            st = board.load(ws)
            st["items"][a] = waiting
            board.save(ws, st)
        board.work(hub, 200)
        self.assertEqual(hub.runs.count(cand), 2)
        self.assertEqual([e["reused"] for e in self.events() if e["commit"] == cand], [False, True, False])

    def test_what_is_no_verdict_is_never_reused(self):
        _, hub = self.scripted(("NOTES.md", "notes\n"))
        commit, lost = sh(self.ws.root, "rev-parse", board.MAIN), test_board.Repairs.LOST
        hub.said = [{"ok": None}, {"ok": None, "interrupted": True}, lost, lost, lost]      # the last: then a pass
        got = [board.checked(hub, "tests", commit) for _ in range(5)]
        self.assertEqual([r["ok"] for r in got], [None, None, None, True, True])
        self.assertEqual([bool(r.get("reused")) for r in got], [False] * 4 + [True])
        self.assertEqual((len(hub.runs), len(self.events())), (6, 7))       # each infra rerun really ran


if __name__ == "__main__":
    unittest.main()
