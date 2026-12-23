"""ham task add refuses a folder scope covering more than board.WIDE_FILES tracked files unless --wide-scope."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, cli  # noqa: E402
from test_board import BoardTeam, sh  # noqa: E402


class WideScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_a_folder_of_many_files_is_refused_with_its_count_unless_wide_scope(self):
        t = BoardTeam(self.tmp.name, names=("alice",))
        self.addCleanup(t.close)
        root = t.ws.root
        (root / "tests").mkdir()
        for i in range(20):
            (root / "tests" / f"test_{i}.py").write_text(f"# {i}\n")
        sh(root, "add", "tests")
        sh(root, "commit", "-q", "-m", "tests")

        for where in (root, t.nodes["alice"].proj):         # on the hub machine, and through the hub's API
            rc, out, err = self.run_cli("-C", str(where), "task", "add", "--title", f"one test {where.name}",
                                        "--scope", "tests")
            self.assertNotEqual(rc, 0, out)
            self.assertIn("covers 20 tracked files", err)
            self.assertIn("name the files", err)
        self.assertEqual(board.load(t.ws)["items"], {})

        rc, out, err = self.run_cli("-C", str(root), "task", "add", "--title", "every test", "--scope", "tests",
                                    "--wide-scope")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cli("-C", str(t.nodes["alice"].proj), "task", "add", "--title", "every test again",
                                    "--scope", "tests/", "--wide-scope")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cli("-C", str(root), "task", "add", "--title", "one test", "--scope", "tests/test_x.py")
        self.assertEqual(rc, 0, err)
        scopes = [board.descriptor(t.ws, i).get("scope") for i in sorted(board.load(t.ws)["items"])]
        self.assertEqual(scopes, [["tests"], ["tests"], ["tests/test_x.py"]])

        # A task the hub posts itself is kept, and its wide entry is logged once.
        with t.ws.lock():
            st = board.load(t.ws)
            tid = board.post(t.ws, st, "a loop build", by="hub", scope=["tests"], now=t.clock)
            board.save(t.ws, st)
        logged = [e for e in t.events("wide_scope") if e["task"] == tid]
        self.assertEqual([e["entries"] for e in logged], [[{"path": "tests", "files": 20}]])


if __name__ == "__main__":
    unittest.main()
