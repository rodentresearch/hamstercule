"""The rework prompt tells an agent to reuse the last attempt with a command that works when .git is read-only."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board  # noqa: E402
from hamstercule.gitio import git  # noqa: E402
from test_board import board_project  # noqa: E402
from test_team import sh  # noqa: E402


def _set_tree_mode(root: Path, writable: bool):
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        for name in filenames:
            p = d / name
            if not p.is_symlink():
                mode = p.stat().st_mode
                p.chmod((mode | 0o200) if writable else (mode & ~0o222))
        mode = d.stat().st_mode
        d.chmod((mode | 0o200) if writable else (mode & ~0o222))


class ReworkTextTest(unittest.TestCase):
    def test_rework_command_applies_earlier_attempt_with_readonly_git(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            ws, _ = board_project(tmp, board={"approval": False})
            # Post a task and record a rework reason.
            st = board.load(ws)
            item_id = board.post(ws, st, title="Add helper", body="Add a helper function.", scope=["helper.py"])
            item = st["items"][item_id]
            base = git(ws.root, "rev-parse", "HEAD")

            # Earlier attempt commit stored at refs/ham/try/<item>.1.
            sh(ws.root, "checkout", "-qb", "try-branch", base)
            (ws.root / "helper.py").write_text("def helper():\n    return 42\n")
            sh(ws.root, "add", "helper.py")
            sh(ws.root, "commit", "-qm", "earlier attempt")
            prev = git(ws.root, "rev-parse", "HEAD")
            sh(ws.root, "update-ref", f"refs/ham/try/{item_id}.1", prev)

            # Advance main with an unrelated change.
            sh(ws.root, "checkout", "-q", "main")
            (ws.root / "other.py").write_text("VALUE = 1\n")
            sh(ws.root, "add", "other.py")
            sh(ws.root, "commit", "-qm", "main moved on")

            item["attempt"] = 2
            item["why"] = ["check failed"]
            tid = f"{item_id}.do"
            st["tasks"][tid] = {"item": item_id, "part": "do", "state": "leased",
                              "files": [f"board/{item_id}/report.md"]}
            task = board.task(ws, st, tid)

            text = board.prompt(ws, st, task, [])
            self.assertNotIn("git cherry-pick", text)
            self.assertIn("git diff --binary", text)
            self.assertIn("git apply --check", text)
            self.assertIn(f"git show {prev}", text)
            self.assertIn("conflict markers", text)

            check_m = re.search(r"`(git diff --binary \$\(git merge-base HEAD [0-9a-f]+\) [0-9a-f]+ \| git apply --check)`", text)
            apply_m = re.search(r"`(git diff --binary \$\(git merge-base HEAD [0-9a-f]+\) [0-9a-f]+ \| git apply)`", text)
            self.assertIsNotNone(check_m, text)
            self.assertIsNotNone(apply_m, text)

            wt = tmp / "wt"
            sh(ws.root, "worktree", "add", "-q", "--detach", str(wt), "main")
            git_dir = ws.root / ".git"
            try:
                _set_tree_mode(git_dir, writable=False)
                for cmd in (check_m.group(1), apply_m.group(1)):
                    r = subprocess.run(["sh", "-c", cmd], cwd=wt, capture_output=True, text=True)
                    self.assertEqual(r.returncode, 0, f"{cmd} failed: {r.stderr or r.stdout}")
            finally:
                _set_tree_mode(git_dir, writable=True)

            self.assertEqual((wt / "helper.py").read_text(), "def helper():\n    return 42\n")
            self.assertEqual((wt / "other.py").read_text(), "VALUE = 1\n")


if __name__ == "__main__":
    unittest.main()
