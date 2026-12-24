"""A no-file-change upstream commit does not cost a running check its pass."""
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, hub as hubmod  # noqa: E402
from hamstercule.gitio import IDENT, git, git_rc  # noqa: E402
from hamstercule.ws import WS  # noqa: E402
from test_board import board_project  # noqa: E402
from test_team import sh  # noqa: E402


class UpstreamRecheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        board._BASE.clear()
        board._BASE_RUN.clear()
        board._PASSED.clear()
        board._FAILED.clear()
        self.ws, self.remote = board_project(self.tmp, board={"triage": False, "batch": 1})
        self.hub = hubmod.init(self.ws.root, mirror="origin")
        self.base = sh(self.ws.root, "rev-parse", board.MAIN)
        with self.ws.lock():
            team = self.hub.team()
            team["pull_request"] = False
            team["members"]["alice"] = {}
            self.hub.save_team(team)

    def _commit(self, parents, *edits, message="edit", tree_of=None):
        root = self.ws.root
        env = {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
        if tree_of is not None:
            tree = git(root, "rev-parse", f"{tree_of}^{{tree}}")
        else:
            git(root, "read-tree", parents[0], env=env)
            for name, text in edits:
                if text is None:
                    git(root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", name, env=env)
                else:
                    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=text.encode(),
                                          capture_output=True, check=True).stdout.decode().strip()
                    git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
            tree = git(root, "write-tree", env=env)
        args = ["commit-tree", tree]
        for p in parents:
            args += ["-p", p]
        return git(root, *args, "-m", message, env=env)

    def _item(self, base, edits, title="change"):
        sub = self._commit([base], *edits, message=title)
        with self.ws.lock():
            st = board.load(self.ws)
            item_id = board.post(self.ws, st, title, "x", "do", "tests", (), "human", True, 0)
            st["items"][item_id].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
            board.save(self.ws, st)
        return item_id

    def _push_upstream(self, sha):
        sh(self.ws.root, "push", "-q", "origin", f"{sha}:refs/heads/main")

    def _is_ancestor(self, a, b):
        return git_rc(self.ws.root, "merge-base", "--is-ancestor", a, b)[0] == 0

    def _events(self, kind):
        return [e for e in self.hub.events.read() if e.get("event") == kind]

    def _run_check_gate(self, block_on=1, on_check=None):
        runs, started, release = [], threading.Event(), threading.Event()

        def runner(hub, name, commit):
            runs.append(commit)
            n = len(runs)
            if on_check:
                on_check(n, commit)
            if n == block_on:
                started.set()
                release.wait(timeout=10)
            return {"name": name, "cmd": board.check_cmd(self.ws, name), "commit": commit, "ok": True, "exit": 0,
                    "tail": ""}

        self.hub.check_runner = runner
        return runs, started, release

    def test_fast_forward_noop_merge_during_check_is_deferred_without_recheck(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u1 = self._commit([self.base, m0], tree_of=m0, message="Merge ham/main: work the agents landed (#1) [skip ci]")
        self._push_upstream(u1)

        a = self._item(m0, (("a.txt", "alpha\n"),), "add a")
        runs, started, release = self._run_check_gate()
        self.hub.pushed = "sentinel"
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", "refs/ham/upstream"), u1)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
            self.assertIsNone(self.hub.pushed)
            self.assertEqual(self._events("upstream_landed"), [])
            # result_key remains commit-scoped, never tree-scoped
            self.assertNotEqual(board.result_key(self.hub, "tests", m0), board.result_key(self.hub, "tests", u1))
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        landed = st["items"][a]["landed"]
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(len(runs), 1)
        self.assertTrue(self._is_ancestor(u1, main))
        self.assertTrue(self._is_ancestor(landed, main))
        self.assertEqual(sh(self.ws.root, "rev-parse", f"{main}^{{tree}}"),
                         sh(self.ws.root, "rev-parse", f"{landed}^{{tree}}"))
        self.assertEqual(len(self._events("upstream_landed")), 1)
        self.hub.push()
        self.assertEqual(self.hub.mirror_error, "")
        self.assertEqual(sh(self.remote, "rev-parse", board.MAIN), main)

    def test_non_fast_forward_noop_merge_with_workspace_is_deferred_without_recheck(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        m1 = self._commit([m0], ("extra.txt", "e1\n"), message="T001: extra")
        sh(self.ws.root, "update-ref", board.MAIN, m1)
        with_ws = self._commit([m0], (f"{WS}/marker", "ignore\n"), message="ws")
        u1 = self._commit([self.base, m0], tree_of=with_ws, message="Merge ham/main (#1) [skip ci]")
        self._push_upstream(u1)

        a = self._item(m1, (("a.txt", "alpha\n"),), "add a")
        runs, started, release = self._run_check_gate()
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m1)
            self.assertEqual(self._events("upstream_landed"), [])
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        landed = st["items"][a]["landed"]
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(len(runs), 1)
        self.assertTrue(self._is_ancestor(u1, main))
        self.assertTrue(self._is_ancestor(landed, main))
        self.assertEqual(sh(self.ws.root, "ls-tree", "--name-only", main, WS), "")
        self.assertEqual(sh(self.ws.root, "rev-parse", f"{main}^{{tree}}"),
                         sh(self.ws.root, "rev-parse", f"{landed}^{{tree}}"))
        self.assertEqual(len(self._events("upstream_landed")), 1)

    def test_steady_queue_takes_deferred_noop_merge_between_checks(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u1 = self._commit([self.base, m0], tree_of=m0, message="Merge ham/main (#1) [skip ci]")
        self._push_upstream(u1)

        a = self._item(m0, (("a.txt", "alpha\n"),), "add a")
        b = self._item(m0, (("b.txt", "beta\n"),), "add b")
        seen = {}
        runs, started, release = self._run_check_gate(
            on_check=lambda n, commit: seen.__setitem__(n, self._is_ancestor(u1, commit)))
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(st["items"][b]["state"], "completed")
        self.assertEqual(len(runs), 2)
        self.assertFalse(seen[1])
        self.assertTrue(seen[2])
        self.assertTrue(self._is_ancestor(u1, main))

    def test_upstream_commit_with_file_change_lands_immediately_and_rechecks(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u1 = self._commit([self.base, m0], tree_of=m0, message="Merge ham/main (#1) [skip ci]")
        u2 = self._commit([u1], ("upstream.txt", "real change\n"), message="human change")
        self._push_upstream(u1)

        a = self._item(m0, (("a.txt", "alpha\n"),), "add a")
        runs, started, release = self._run_check_gate()
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
            self._push_upstream(u2)
            self.hub.track_upstream(now=1061)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), u2)
            self.assertEqual(len(self._events("upstream_landed")), 1)
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(len(runs), 2)
        self.assertTrue(self._is_ancestor(u2, main))
        self.assertEqual(sh(self.ws.root, "show", f"{main}:upstream.txt"), "real change")
        self.assertEqual(sh(self.ws.root, "show", f"{main}:a.txt"), "alpha")

    def test_resolved_conflict_merge_is_deferred_while_check_runs(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u_conf = self._commit([self.base], ("calc.py", "conflict\n"), message="divergent")
        self._push_upstream(u_conf)
        with self.ws.lock():
            st = board.load(self.ws)
            resolved = board.post(self.ws, st, "Resolve main", "x", "do", "tests", (), "human", True, 0)
            st["items"][resolved]["state"] = "completed"
            st["upstream_unmerged"] = {"commit": u_conf, "item": resolved, "files": ["calc.py"]}
            board.save(self.ws, st)

        a = self._item(m0, (("a.txt", "alpha\n"),), "add a")
        runs, started, release = self._run_check_gate()
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
            self.assertIn("upstream_unmerged", board.load(self.ws))
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(len(runs), 1)
        self.assertTrue(self._is_ancestor(u_conf, main))
        self.assertNotIn("upstream_unmerged", st)
        self.assertEqual(len(self._events("upstream_landed")), 1)

    def test_other_hub_defers_via_checks_state_and_idle_hub_lands_immediately(self):
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u1 = self._commit([self.base, m0], tree_of=m0, message="Merge ham/main (#1) [skip ci]")
        self._push_upstream(u1)

        other = hubmod.Hub(self.ws.root)
        with board.under_way(self.hub, "tests", ("T001",)):
            other.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
        other.track_upstream(now=1061)
        self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), u1)
        self.assertEqual(len([e for e in other.events.read() if e.get("event") == "upstream_landed"]), 1)

    def test_batch_defers_noop_merge_and_takes_it_after_landing(self):
        self.hub.ws.cfg["board"]["batch"] = 8
        m0 = self._commit([self.base], ("calc.py", "v2\n"), message="T000: prev")
        sh(self.ws.root, "update-ref", board.MAIN, m0)
        u1 = self._commit([self.base, m0], tree_of=m0, message="Merge ham/main (#1) [skip ci]")
        self._push_upstream(u1)

        a = self._item(m0, (("a.txt", "alpha\n"),), "add a")
        b = self._item(m0, (("b.txt", "beta\n"),), "add b")
        runs, started, release = self._run_check_gate()
        worker = threading.Thread(target=board.work, args=(self.hub, 100))
        worker.start()
        try:
            self.assertTrue(started.wait(timeout=10))
            self.hub.track_upstream(now=1000)
            self.assertEqual(sh(self.ws.root, "rev-parse", board.MAIN), m0)
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())

        st = board.load(self.ws)
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        self.assertEqual(st["items"][a]["state"], "completed")
        self.assertEqual(st["items"][b]["state"], "completed")
        self.assertEqual(len(runs), 1)
        self.assertTrue(self._is_ancestor(u1, main))
        self.assertEqual(sh(self.ws.root, "show", f"{main}:a.txt"), "alpha")
        self.assertEqual(sh(self.ws.root, "show", f"{main}:b.txt"), "beta")


if __name__ == "__main__":
    unittest.main()
