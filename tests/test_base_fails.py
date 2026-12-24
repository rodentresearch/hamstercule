"""Changes wait instead of being sent back when their check fails the same way on ham/main."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, library, messages  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from test_board import board_project  # noqa: E402
from test_team import sh  # noqa: E402


class BaseFails(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.ws, _ = board_project(self.tmp, board={"triage": False, "max_rework": 1})
        board._BASE.clear()
        board._BASE_RUN.clear()
        board._PASSED.clear()
        board._FAILED.clear()

    def _commit(self, base, *edits):
        root = self.ws.root
        env = {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
        git(root, "read-tree", base, env=env)
        for name, text in edits:
            if text is None:
                git(root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", name, env=env)
            else:
                blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=text.encode(),
                                      capture_output=True).stdout.decode().strip()
                git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
        return git(root, "commit-tree", git(root, "write-tree", env=env), "-p", base, "-m", "edit", env=env)

    def _item(self, base, edits, title="change", scope=(), check="tests", briefed=()):
        sub = self._commit(base, *edits)
        with self.ws.lock():
            st = board.load(self.ws)
            item_id = board.post(self.ws, st, title, "x", "do", check, (), "human", True, 0, scope=scope)
            st["items"][item_id].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
            if briefed:
                st["items"][item_id]["briefed"] = list(briefed)
            board.save(self.ws, st)
        return item_id

    def _hub(self, rule):
        """Hub whose check_runner invokes rule(files) -> (ok, exit, tail)."""
        class H:
            pass
        h = H()
        h.ws, h.root, h.runs = self.ws, self.ws.root, []
        h.scan = lambda *a, **k: ([], [])

        def runner(hub, name, commit):
            h.runs.append(commit)
            files = sh(self.ws.root, "ls-tree", "--name-only", commit).split()
            ok, code, tail = rule(files)
            return {"name": name, "cmd": board.check_cmd(self.ws, name), "commit": commit, "ok": ok, "exit": code,
                    "tail": tail}
        h.check_runner = runner
        return h

    def _broken_rule(self, files):
        if "BROKEN" in files:
            return False, 1, "==== FAILED test_base.Case.test_one"
        if "OWN_BUG" in files:
            return False, 1, "==== FAILED test_own.Case.test_two"
        return True, 0, ""

    def _break_main(self):
        sh(self.ws.root, "update-ref", board.MAIN, "HEAD")
        broken = self._commit(sh(self.ws.root, "rev-parse", "HEAD"), ("BROKEN", "x\n"))
        sh(self.ws.root, "update-ref", board.MAIN, broken)
        return broken

    def test_single_check_waits_unblocks_scopes_and_rechecks_after_repair(self):
        broken = self._break_main()
        lid = library.share(self.ws, "lesson", "keep it clean", summary="do X", by="alice", now=1, lesson=True)["id"]
        a = self._item(broken, (("A.md", "a\n"),), "change a", scope=("BROKEN", "A.md"), briefed=(lid,))
        b = self._item(broken, (("B.md", "b\n"),), "change b", scope=("B.md",))
        hub = self._hub(self._broken_rule)

        board.work(hub, 100)
        st = board.load(self.ws)
        for item_id in (a, b):
            item = st["items"][item_id]
            self.assertEqual(item["state"], "checking")
            self.assertEqual(item["attempt"], 1)
            self.assertFalse(item.get("bounces"))
            self.assertEqual(item.get("why"), [])
            self.assertEqual(item["base_wait"]["base"], broken)
            self.assertEqual(item["base_wait"]["name"], "tests")
            self.assertNotIn(f"{item_id}.do", st["tasks"])
        # No rework issued by board.step; no lesson blamed or pitfall written
        with self.ws.lock():
            st = board.load(self.ws)
            board.step(self.ws, st, 101)
            board.save(self.ws, st)
        self.assertEqual(board.load(self.ws)["items"][a]["attempt"], 1)
        self.assertEqual(library.get(self.ws, lid)["helped"], 0)
        self.assertEqual(library.get(self.ws, lid)["hurt"], 0)
        self.assertEqual([e["id"] for e in library.entries(self.ws)], [lid])
        # One maintainer note for (broken, tests) across both waiting changes
        notes = [m for m in messages.read(self.ws, "to-maintainers") if m["kind"] == "check-base"]
        self.assertEqual(len(notes), 1)
        self.assertIn(broken[:12], notes[0]["text"])
        # Board text and scopes: held items say what they wait for and do not block repair
        st = board.load(self.ws)
        self.assertEqual(board.busy_scopes(self.ws, st), [])
        self.assertIn(f"waits for ham/main past {broken[:12]}", board.text(self.ws, st))
        self.assertEqual(board.line_up(self.ws, st), [])

        # Simulate hub restart: nothing re-runs while ham/main is still broken, still one note
        board._BASE.clear()
        board._BASE_RUN.clear()
        board._PASSED.clear()
        board._FAILED.clear()
        runs_before = len(hub.runs)
        board.work(hub, 150)
        self.assertEqual(len(hub.runs), runs_before)

        # Repair touches the same scoped file BROKEN as A; it does not wait behind A or B
        fix = self._item(broken, (("BROKEN", None),), "repair", scope=("BROKEN",))
        self.assertEqual(board.line_up(self.ws, board.load(self.ws)), [[fix]])
        board.work(hub, 200)
        st = board.load(self.ws)
        self.assertEqual([st["items"][i]["state"] for i in (fix, a, b)], ["completed", "completed", "completed"])
        self.assertEqual([st["items"][i]["attempt"] for i in (a, b)], [1, 1])
        self.assertNotIn("base_wait", st["items"][a])
        self.assertEqual(library.get(self.ws, lid)["helped"], 1)
        self.assertEqual(len([m for m in messages.read(self.ws, "to-maintainers") if m["kind"] == "check-base"]), 1)

    def test_batch_queue_extra_failures_and_repair_inside_queue(self):
        self.ws.cfg["board"]["max_rework"] = 2
        broken = self._break_main()
        # A adds its own failure alongside the broken base; R repairs the base
        a = self._item(broken, (("OWN_BUG", "x\n"),), "buggy")
        r = self._item(broken, (("BROKEN", None),), "repair")

        def rule(files):
            if "BROKEN" in files and "OWN_BUG" in files:
                return False, 1, "==== FAILED test_base.Case.test_one\n==== FAILED test_own.Case.test_two"
            return self._broken_rule(files)

        hub = self._hub(rule)
        board.work(hub, 100)
        st = board.load(self.ws)
        # R repaired ham/main moving it off `broken`, so A was re-checked and sent back for OWN_BUG
        self.assertEqual(st["items"][r]["state"], "completed")
        self.assertEqual(st["items"][a]["state"], "open")
        self.assertEqual(st["items"][a]["bounces"], 1)
        self.assertIn("test_own.Case.test_two", st["items"][a]["why"][0])
        self.assertEqual(len([m for m in messages.read(self.ws, "to-maintainers") if m["kind"] == "check-base"]), 1)
        ev = [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "check_base_fails"]
        self.assertEqual(ev[0]["extra"], ["test_own.Case.test_two"])

        # Pure base failure in batch queue: both wait, one base run, one maintainer note
        broken2 = self._commit(sh(self.ws.root, "rev-parse", board.MAIN), ("BROKEN", "again\n"))
        sh(self.ws.root, "update-ref", board.MAIN, broken2)
        c = self._item(broken2, (("C.md", "c\n"),), "c")
        d = self._item(broken2, (("D.md", "d\n"),), "d")
        hub2 = self._hub(self._broken_rule)
        board.work(hub2, 200)
        st = board.load(self.ws)
        self.assertEqual([st["items"][i]["state"] for i in (c, d)], ["checking", "checking"])
        self.assertEqual([st["items"][i]["base_wait"]["base"] for i in (c, d)], [broken2, broken2])
        self.assertEqual(hub2.runs.count(broken2), 1)
        notes = [m for m in messages.read(self.ws, "to-maintainers") if m["kind"] == "check-base"]
        self.assertEqual(len(notes), 2)                 # one for `broken`, one for `broken2`

    def test_base_passes_or_unknown_sends_back_as_before(self):
        self.ws.cfg["board"]["max_rework"] = 2
        sh(self.ws.root, "update-ref", board.MAIN, "HEAD")
        main = sh(self.ws.root, "rev-parse", board.MAIN)
        a = self._item(main, (("OWN_BUG", "x\n"),), "own bug")
        board.work(self._hub(self._broken_rule), 100)
        item = board.load(self.ws)["items"][a]
        self.assertEqual(item["state"], "open")
        self.assertNotIn("base_wait", item)
        self.assertEqual(item["bounces"], 1)

        # Base result unknown (already ran on a base in this pass) -> sends back as before
        board._BASE.clear()
        board._BASE_RUN.add("tests")
        b = self._item(main, (("OWN_BUG", "y\n"),), "own bug 2")
        res = board.blamed(self._hub(self._broken_rule), board.descriptor(self.ws, b),
                           {"name": "tests", "exit": 1, "tail": "==== FAILED test_own.Case.test_two"}, main, b)
        self.assertEqual(res["state"], "open")
        self.assertNotIn("base_wait", res)

    def test_cancel_reopen_and_restart_note_dedup(self):
        broken = self._break_main()
        a = self._item(broken, (("A.md", "a\n"),), "a")
        b = self._item(broken, (("B.md", "b\n"),), "b")
        board.work(self._hub(self._broken_rule), 100)
        # Restart, then a third change hits the same broken base -> still only one maintainer note
        board._BASE.clear()
        board._BASE_RUN.clear()
        c = self._item(broken, (("C.md", "c\n"),), "c")
        board.work(self._hub(self._broken_rule), 120)
        self.assertEqual(len([m for m in messages.read(self.ws, "to-maintainers") if m["kind"] == "check-base"]), 1)
        # Reopen A and cancel B while held
        with self.ws.lock():
            st = board.load(self.ws)
            board.reopen(self.ws, st, a)
            board.cancel(self.ws, st, b)
            board.save(self.ws, st)
        st = board.load(self.ws)
        self.assertEqual(st["items"][a]["state"], "open")
        self.assertNotIn("base_wait", st["items"][a])
        self.assertNotIn("sub", st["items"][a])
        self.assertEqual(st["items"][b]["state"], "canceled")
        self.assertNotIn("base_wait", st["items"][b])
        self.assertEqual(st["items"][c]["state"], "checking")

    def test_integrating_item_stays_integrating_and_unstructured_tail_has_no_extra(self):
        broken = self._break_main()
        a = self._item(broken, (("A.md", "a\n"),), "a")
        with self.ws.lock():
            st = board.load(self.ws)
            st["items"][a].update(state="integrating", cand=st["items"][a]["sub"], main_at="0" * 40)
            board.save(self.ws, st)
        hub = self._hub(lambda files: (False, 2, "segfault") if "BROKEN" in files else (True, 0, ""))
        board.work(hub, 100)
        item = board.load(self.ws)["items"][a]
        self.assertEqual(item["state"], "integrating")
        self.assertEqual(item["base_wait"]["exit"], 2)
        self.assertNotIn("extra", item["base_wait"])
        self.assertEqual(board.busy_scopes(self.ws, board.load(self.ws)), [])

    def test_failure_names_formats(self):
        tail = "\n".join([
            "==== FAILED test_board.Repairs.test_a",
            "FAILED tests/test_x.py::test_b - AssertionError",
            "FAILED (failures=2)",
            "FAILED 2 tests",
            "ERROR tests/test_y.py::test_c",
            "ERROR: cannot connect",
            "FAIL: test_d (tests.test_z.Case)",
            "ERROR: test_e (tests.test_z.Case)",
            "--- FAIL: TestGo (0.01s)",
            "test rs::test_f ... FAILED",
        ])
        self.assertEqual(board.failure_names(tail), [
            "test_board.Repairs.test_a",
            "tests/test_x.py::test_b",
            "tests/test_y.py::test_c",
            "test_d (tests.test_z.Case)",
            "test_e (tests.test_z.Case)",
            "TestGo",
            "rs::test_f",
        ])
