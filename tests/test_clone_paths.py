"""`ham up` and `hubs.clone` take a local repository as a pack (`--no-local`), not by linking or copying its object
files one by one, which fails when somebody pushes or git repacks there meanwhile."""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from hamstercule import cli, hubs, node  # noqa: E402
import test_board  # noqa: E402  (as a module: a test class imported by name would run here again)


class Joined(Exception):
    """Raised in place of `node.join`, the first thing `ham up` does with its clone."""


class LocalClone(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()     # source and clone in one directory: links need one filesystem
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.t = test_board.BoardTeam(self.tmp)
        self.addCleanup(self.t.close)

    def check(self, make, dest):
        with unittest.mock.patch.object(subprocess, "run", wraps=subprocess.run) as run:
            make()
        clones = [c.args[0] for c in run.call_args_list if "clone" in c.args[0]]
        self.assertEqual(len(clones), 1, clones)
        self.assertIn("--no-local", clones[0])  # says something also where the filesystem makes no links
        files = [p for p in (Path(dest) / ".git" / "objects").rglob("*") if p.is_file()]
        self.assertTrue(files)
        self.assertEqual([str(p) for p in files if p.stat().st_nlink > 1], [])

    def test_hubs_clone_shares_no_object_file_with_a_local_source(self):
        dest = Path(self.tmp, "c")
        self.check(lambda: hubs.clone(str(self.t.ws.root), dest), dest)

    def test_ham_up_shares_no_object_file_with_a_local_remote(self):
        args = argparse.Namespace(port=0, harness=None, agent_cmd=None)

        def up():
            with unittest.mock.patch.object(cli, "_ws", return_value=self.t.ws), \
                    unittest.mock.patch.object(cli, "_serve_here", return_value=1), \
                    unittest.mock.patch.object(node, "join", side_effect=Joined), self.assertRaises(Joined):
                cli.cmd_up(args)
        self.check(up, self.t.ws.p("local", "node"))


if __name__ == "__main__":
    unittest.main()
