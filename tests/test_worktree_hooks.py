"""Hooks planted in an agent's worktree must never run when the node runs git there, while the member's own
hooks in their clone (including .git/hooks/pre-push for Git LFS and an absolute core.hooksPath) still run on push."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import instructions  # noqa: E402
import fake_agent  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_team import GIT  # noqa: E402


def tmpdir(test) -> Path:
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def plant(directory: Path, name: str, log: Path, tag: str, stdin: bool = False):
    directory.mkdir(parents=True, exist_ok=True)
    hook = directory / name
    body = f'#!/bin/sh\necho "{tag}:{name} $*" >> "{log}"\n'
    if stdin:
        body += f'cat >> "{log}"\n'
    hook.write_text(body)
    os.chmod(hook, 0o755)


class WorktreeHooks(unittest.TestCase):
    def _git(self, cwd, *args):
        return subprocess.run([*GIT, *args], cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()

    def test_relative_hooks_path_never_runs_worktree_hooks_and_runs_clone_hook_at_push(self):
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        node = t.nodes["alice"]
        self._git(node.proj, "config", "core.hooksPath", ".husky")
        item = t.post("change calc")
        t.hub.cycle(now=t.clock)
        (task,) = node.next(1)["tasks"]
        tid, wt = task["id"], Path(task["worktree"])
        lease = node.cfg["leases"][tid]

        out = tmpdir(self)
        wt_log, proj_log = out / "wt.log", out / "proj.log"
        for name in ("post-index-change", "pre-push"):
            plant(wt / ".husky", name, wt_log, "wt")
            plant(node.proj / ".husky", name, proj_log, "proj", stdin=(name == "pre-push"))

        # Confirm the trap actually fires on plain git in the linked worktree.
        probe_idx = out / "probe.idx"
        subprocess.run([*GIT, "read-tree", lease["base"]], cwd=wt, check=True,
                       env={**os.environ, "GIT_INDEX_FILE": str(probe_idx)})
        self.assertTrue(wt_log.exists())
        wt_log.unlink()

        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {item: {"append": {"calc.py": "\nX = 1\n"}}}})
        # Ensure instructions.keep_out runs git rm --cached during stage.
        (wt / instructions.MAIN).write_text(f"{instructions.BEGIN}\nharness\n{instructions.END}\n")

        self.assertIn("calc.py", node.scan(tid, lease)[0])
        self.assertFalse(wt_log.exists())

        kept = node.unsent(tid)
        self.assertTrue(kept.startswith("refs/"))
        self.assertFalse(wt_log.exists())

        node.rebase(wt, {"commit": lease["base"]})
        self.assertFalse(wt_log.exists())

        res = node.submit(tid)
        self.assertTrue(res.get("ok"), res)
        self.assertNotIn(instructions.MAIN,
                         self._git(node.proj, "show", "--name-only", "--pretty=format:", res["sha"]).splitlines())
        self.assertFalse(wt_log.exists(), wt_log.read_text() if wt_log.exists() else "")
        self.assertTrue(proj_log.exists())
        said = proj_log.read_text()
        self.assertIn("proj:pre-push", said)
        self.assertIn(res["sha"], said)
        self.assertNotIn("post-index-change", said)

    def test_clone_git_hooks_and_absolute_hooks_path_still_run_at_push(self):
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        node = t.nodes["alice"]
        out = tmpdir(self)

        # Case 1: default .git/hooks/pre-push (as Git LFS installs it).
        log1 = out / "default.log"
        plant(node.proj / ".git" / "hooks", "pre-push", log1, "default", stdin=True)
        item1 = t.post("change calc once")
        t.hub.cycle(now=t.clock)
        (task1,) = node.next(1)["tasks"]
        fake_agent.act(task1["prompt_file"][:-3] + ".json", {"worker": {item1: {"append": {"calc.py": "\nA = 1\n"}}}})
        res1 = node.submit(task1["id"])
        self.assertTrue(res1.get("ok"), res1)
        said1 = log1.read_text()
        self.assertIn("default:pre-push", said1)
        self.assertIn(res1["sha"], said1)
        self.assertIn(f"refs/heads/ham/sub/alice/{task1['id']}.", said1)

        # Case 2: absolute core.hooksPath.
        abs_hooks = out / "abs-hooks"
        log2 = out / "abs.log"
        plant(abs_hooks, "pre-push", log2, "abs", stdin=True)
        self._git(node.proj, "config", "core.hooksPath", str(abs_hooks))
        item2 = t.post("change calc twice")
        t.hub.cycle(now=t.clock)
        (task2,) = node.next(1)["tasks"]
        fake_agent.act(task2["prompt_file"][:-3] + ".json", {"worker": {item2: {"append": {"calc.py": "\nB = 2\n"}}}})
        res2 = node.submit(task2["id"])
        self.assertTrue(res2.get("ok"), res2)
        said2 = log2.read_text()
        self.assertIn("abs:pre-push", said2)
        self.assertIn(res2["sha"], said2)
