"""ham task scope: replacing a task's scope via CLI and hub API, with holder narrowing and widen refusal."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, cli, messages  # noqa: E402
from test_board import BoardTeam  # noqa: E402


class TaskScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_holder_narrows_scope_to_unblock_other_task_and_cannot_widen(self):
        t = BoardTeam(self.tmp.name, names=("alice", "bob"))
        self.addCleanup(t.close)
        (t.ws.root / "tests").mkdir()

        wide = t.post("folder work", scope=["tests"])
        t.hub.cycle(now=t.clock)
        taken = t.nodes["alice"].next(1)["tasks"]
        self.assertEqual([x["id"] for x in taken], [f"{wide}.do"])

        other = t.post("other file", scope=["tests/test_b.py"])
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.nodes["bob"].next(1)["tasks"], [])       # held back by alice's folder scope

        # Holder cannot widen outside its old scope, and an unrelated member cannot change scope at all.
        rc, _, err = self.run_cli("-C", str(t.nodes["alice"].proj), "task", "scope", wide, "--scope", "calc.py")
        self.assertNotEqual(rc, 0)
        self.assertIn("narrow", err)
        rc, _, _ = self.run_cli("-C", str(t.nodes["bob"].proj), "task", "scope", wide, "--scope", "tests/test_a.py")
        self.assertNotEqual(rc, 0)

        # Holder narrows its folder scope to one file; event and note are recorded, and bob can take the other task.
        rc, out, err = self.run_cli("-C", str(t.nodes["alice"].proj), "task", "scope", wide,
                                    "--scope", "./tests/test_a.py")
        self.assertEqual(rc, 0, err)
        self.assertIn("tests/test_a.py", out)
        self.assertEqual(board.descriptor(t.ws, wide)["scope"], ["tests/test_a.py"])
        ev = t.events("task_scope")
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["task"], ev[0]["by"], ev[0]["old"], ev[0]["new"]),
                         (wide, "alice", ["tests"], ["tests/test_a.py"]))
        self.assertTrue(any(m["kind"] == "scope" and m["from"] == "alice" for m in messages.read(t.ws, wide)))

        # Widening back to the folder is refused for the holder.
        rc, _, err = self.run_cli("-C", str(t.nodes["alice"].proj), "task", "scope", wide, "--scope", "tests")
        self.assertNotEqual(rc, 0)
        self.assertIn("narrow", err)

        # The open task naming another file in that folder is now immediately available.
        got = t.nodes["bob"].next(1)["tasks"]
        self.assertEqual([x["id"] for x in got], [f"{other}.do"])

        # On the hub machine, a person can replace the scope freely.
        rc, _, err = self.run_cli("-C", str(t.ws.root), "task", "scope", wide, "--scope", "tests")
        self.assertEqual(rc, 0, err)
        self.assertEqual(board.descriptor(t.ws, wide)["scope"], ["tests"])


if __name__ == "__main__":
    unittest.main()
