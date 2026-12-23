"""What a change in flight keeps other tasks off: a folder in its scope only through the files it has changed."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board  # noqa: E402
from hamstercule.hub import Hub  # noqa: E402
from test_meet import Steps  # noqa: E402
from test_team import sh  # noqa: E402


class ScopeBusy(Steps):

    def setUp(self):
        super().setUp()
        root = self.ws.root
        (root / "tests").mkdir()
        for name in ("test_a.py", "test_b.py"):
            (root / "tests" / name).write_text("x = 1\n")
        sh(root, "add", "tests")
        sh(root, "commit", "-qm", "tests")
        sh(root, "update-ref", board.MAIN, "HEAD")

    def post(self, st, title, scope):
        return board.post(self.ws, st, title, "x", "do", None, (), "human", True, 0, scope)

    def held_back(self, st, item_id) -> bool:
        """The hub's own rule, as it decides whether to hand this task out."""
        return Hub.clashes(SimpleNamespace(ws=self.ws), SimpleNamespace(board=st), st["tasks"][f"{item_id}.do"])

    def test_a_held_folder_scope_blocks_as_declared_until_its_node_reports_then_only_what_it_changed(self):
        ws = self.ws
        with ws.lock():
            st = board.load(ws)
            wide = self.post(st, "cluster tests", ["tests"])
            other = self.post(st, "fix test b", ["tests/test_b.py"])
            same = self.post(st, "fix test a", ["tests/test_a.py"])
            board.step(ws, st, 1)
            self.leased(st, wide, "bob", "L1")
            board.save(ws, st)
        self.assertTrue(self.held_back(st, other))              # no report yet: the whole folder
        ws.write_json(ws.p("local", "live.json"),
                      {f"{wide}.do": {"lease": "L1", "until": 10 ** 9, "files": ["tests/test_a.py"], "reported": True}})
        self.assertFalse(self.held_back(st, other))
        self.assertTrue(self.held_back(st, same))
        self.assertIn("narrowed to 1 changed file", next(r for r in board.rows(ws, st) if r["id"] == wide)["flags"])

    def test_a_submitted_task_blocks_the_files_its_commit_changes(self):
        ws = self.ws
        base, (sub,) = self.changes(("tests/test_a.py", "x = 2\n"))
        with ws.lock():
            st = board.load(ws)
            wide = self.post(st, "cluster tests", ["tests"])
            other = self.post(st, "fix test b", ["tests/test_b.py"])
            same = self.post(st, "fix test a", ["tests/test_a.py"])
            board.step(ws, st, 1)
            st["items"][wide].update(state="checking", attempt=1, sub=sub, base=base, by="bob")
            board.save(ws, st)
        self.assertTrue(self.held_back(st, same))
        self.assertFalse(self.held_back(st, other))


if __name__ == "__main__":
    unittest.main()
