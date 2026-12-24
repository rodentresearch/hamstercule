"""Tracked files named in [board.checks] commands are guarded, checked alone, and re-run with the base's version."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_board import Hub, board_project  # noqa: E402
from test_meet import kinds, said  # noqa: E402
from test_team import sh  # noqa: E402

RUNNER = """import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import calc
from helper import ok

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-j", type=int, default=1)
    ap.parse_args()
    failed = not ok(calc.value())
    if failed:
        print("==== FAILED test_calc.Case.test_value")
        print("FAILED (1)")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
"""

HELPER = "def ok(v):\n    return v == 1\n"
CALC = "def value():\n    return 1\n"
TEST_A = """import unittest

class Case(unittest.TestCase):
    def test_one(self):
        self.assertEqual(1, 1)
"""


def real_hub(ws):
    hub = Hub(ws)
    hub.check_runner = board.run_check
    return hub


class GuardedRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        board._BASE.clear()
        board._BASE_RUN.clear()
        board._PASSED.clear()
        board._FAILED.clear()
        self.ws, _ = board_project(self.tmp, board={"triage": False})
        self.root = self.ws.root
        cfg = self.ws.p("config.toml").read_text().replace(
            '[board.checks]\ntests = "python3 check.py"\n',
            '[board.checks]\n'
            'tests = { cmd = "python3 ./tests/run.py -j 2" }\n'
            'quick = "python3 -m unittest tests/test_a.py"\n'
            'broken = \'python3 "tests/unclosed.py\'\n',
            1,
        )
        self.ws.p("config.toml").write_text(cfg)
        self.ws = Workspace(self.root)
        self.ws.freeze()
        base = sh(self.root, "rev-parse", "HEAD")
        self.base = self._commit(
            base,
            ("tests/run.py", RUNNER),
            ("tests/helper.py", HELPER),
            ("calc.py", CALC),
            ("tests/test_a.py", TEST_A),
        )
        sh(self.root, "update-ref", board.MAIN, self.base)
        self.ws = Workspace(self.root)

    def _commit(self, base, *edits):
        env = {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
        git(self.root, "read-tree", base, env=env)
        for name, text in edits:
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, input=text.encode(),
                                  capture_output=True, check=True).stdout.decode().strip()
            git(self.root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
        return git(self.root, "commit-tree", git(self.root, "write-tree", env=env), "-p", base, "-m", "edit", env=env)

    def _submit(self, title, sub, base=None, check="tests"):
        base = base or self.base
        with self.ws.lock():
            st = board.load(self.ws)
            tid = board.post(self.ws, st, title, "x", "do", check, (), "human", True, 0)
            board.step(self.ws, st, 1)
            rec = st["tasks"][f"{tid}.do"]
            path = self.ws.abs(rec["files"][0])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# report\n\n## What changed\n\n" + "What I did and how I checked it. " * 30
                            + "\n\n## How it was checked\n\nRan it.\n")
            rec.update(state="submitted", node="alice", sub=sub, base=base)
            board.step(self.ws, st, 2)
            board.save(self.ws, st)
            self.assertEqual(st["items"][tid]["state"], "checking", st["items"][tid].get("why"))
        return tid

    def test_discovery_keeps_runner_and_skips_test_files_imports_and_bad_commands(self):
        self.assertEqual(board.check_runners(self.ws, self.base), ["tests/run.py"])
        self.assertEqual(board.check_runners(self.ws, self.base, only="quick"), [])
        self.assertEqual(board.check_runners(self.ws, self.base, only="broken"), [])
        self.assertEqual(board.check_runners(self.ws, self.base, ["tests/helper.py", "tests/test_a.py"]), [])
        # A file added after base, directories, globs, and non-files are ignored.
        sub = self._commit(self.base, ("tests/extra.py", "x = 1\n"))
        cfg = self.ws.p("config.toml").read_text().replace(
            'broken = \'python3 "tests/unclosed.py\'',
            'extra = "python3 tests tests/* tests/extra.py"',
        )
        self.ws.p("config.toml").write_text(cfg)
        ws2 = Workspace(self.root)
        ws2.freeze()
        self.assertEqual(board.check_runners(ws2, self.base, only="extra"), [])
        self.assertEqual(board.check_runners(ws2, sub, only="extra"), ["tests/extra.py"])

    def test_runner_change_is_guarded_and_checked_alone_while_test_file_is_not(self):
        r_sub = self._commit(self.base, ("tests/run.py", RUNNER + "# harmless\n"))
        t_sub = self._commit(self.base, ("tests/test_a.py", TEST_A + "\n    def test_two(self):\n        pass\n"))
        a_sub = self._commit(self.base, ("A.md", "a\n"))
        b_sub = self._commit(self.base, ("B.md", "b\n"))
        g = self._submit("touch runner", r_sub)
        t = self._submit("touch test", t_sub, check="quick")
        c1 = self._submit("a", a_sub)
        c2 = self._submit("b", b_sub)

        st = board.load(self.ws)
        self.assertEqual(st["items"][g]["guarded"], ["tests/run.py"])
        self.assertIn("tests/run.py", said(self.ws, g, "guarded"))
        self.assertNotIn("guarded", st["items"][t])
        self.assertNotIn("guarded", kinds(self.ws, t))

        board.work(real_hub(self.ws), 100)
        st = board.load(self.ws)
        self.assertEqual([st["items"][i]["state"] for i in (g, t, c1, c2)], ["completed"] * 4)
        saved = self.ws.read_json(self.ws.p("board", g, "check.1.json"))
        self.assertNotIn("batch", json.dumps(saved))
        self.assertNotIn("together_with", saved)
        self.assertEqual(saved["base_runner"], {"ok": True, "files": ["tests/run.py"], "exit": 0})

    def test_runner_that_hides_a_failure_is_sent_back_by_the_base_runner(self):
        bad = self._commit(
            self.base,
            ("tests/run.py", RUNNER.replace("return 1 if failed else 0", "return 0")),
            ("calc.py", "def value():\n    return 2\n"),
        )
        tid = self._submit("always pass", bad)
        board.work(real_hub(self.ws), 100)

        item = board.load(self.ws)["items"][tid]
        self.assertEqual(item["state"], "open")
        self.assertIn("base's version", item["why"][0])
        self.assertIn("tests/run.py", item["why"][0])
        saved = self.ws.read_json(self.ws.p("board", tid, "check.1.json"))
        self.assertIs(saved["ok"], False)
        self.assertIs(saved["base_runner"]["ok"], False)
        self.assertIs(saved["base_runner"]["own_ok"], True)

    def test_unrunnable_base_runner_notes_and_does_not_blame(self):
        # Update config to pass a flag only the new runner accepts.
        cfg = self.ws.p("config.toml").read_text().replace(
            "python3 ./tests/run.py -j 2",
            "python3 ./tests/run.py -j 2 --new-opt",
        )
        self.ws.p("config.toml").write_text(cfg)
        ws = Workspace(self.root)
        ws.freeze()
        self.ws = ws

        new_runner = RUNNER.replace(
            'ap.add_argument("-j", type=int, default=1)',
            'ap.add_argument("-j", type=int, default=1)\n    ap.add_argument("--new-opt", action="store_true")',
        )
        sub = self._commit(self.base, ("tests/run.py", new_runner))
        tid = self._submit("add flag", sub)
        board.work(real_hub(ws), 100)

        item = board.load(ws)["items"][tid]
        self.assertEqual(item["state"], "completed")
        self.assertIn("could not run", said(ws, tid, "base-runner"))
        self.assertIn("not blamed", said(ws, tid, "base-runner"))
        saved = ws.read_json(ws.p("board", tid, "check.1.json"))
        self.assertIs(saved["ok"], True)
        self.assertIs(saved["base_runner"]["skipped"], True)
        self.assertEqual(saved["base_runner"]["exit"], 2)

    def test_base_cannot_run_distinguishes_option_errors_from_failures(self):
        self.assertTrue(board.base_cannot_run({
            "ok": False, "exit": 2, "tail": "run.py: error: unrecognized arguments: --new-opt",
        }))
        self.assertTrue(board.base_cannot_run({"ok": False, "exit": 127, "tail": "not found"}))
        self.assertFalse(board.base_cannot_run({
            "ok": False, "exit": 1, "tail": "OSError: [Errno 22] Invalid argument",
        }))
        self.assertFalse(board.base_cannot_run({
            "ok": False, "exit": 2, "tail": "==== FAILED test_x.C.t\nunrecognized arguments: --x",
        }))
        self.assertFalse(board.base_cannot_run({
            "ok": False, "exit": None, "timed_out": 60, "tail": "unrecognized arguments: --x",
        }))


if __name__ == "__main__":
    unittest.main()
