"""Unfinished work of an agent stopped as stuck, out of usage, or when the node stops is kept locally and on the hub,
and named in the takeover note for the next holder (node.keep_unsent, hub.keep_wip, render.takeover)."""
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_board import MUL, BoardTeam  # first: puts the repo on sys.path
import fake_agent
from hamstercule import board, drive, invites, messages, standing
from hamstercule import hub as hubmod
from hamstercule import node as nodemod
from hamstercule.ws import HamError
from test_team import sh


class KeptWork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.t = BoardTeam(self.tmp, names=("alice", "bob"))
        self.addCleanup(self.t.close)
        self.a = self.t.post("add mul", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        self.alice, self.bob = self.t.nodes["alice"], self.t.nodes["bob"]
        self.tid = f"{self.a}.do"
        self.local_ref = f"refs/ham/unsent/{self.tid}.1"
        self.hub_ref = f"{hubmod.WIP_PREFIX}{self.tid}.1"

    def edit(self, task, extra=MUL):
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {self.a: {"append": {"calc.py": extra}}}})

    def serve_once(self, node, agent):
        lines, stop, release = [], threading.Event(), node.release
        node.release = lambda *a, **k: (release(*a, **k), stop.set())[0]
        node.serve(parallel=1, agent=agent, out=lines.append, idle=0, stop=stop)
        self.t.hub.cycle(now=self.t.clock)
        return "\n".join(lines)

    def takeover_notes(self, item=None):
        return [m["text"] for m in messages.read(self.t.ws, item or self.a) if m["kind"] == "takeover"]

    def test_stuck_agent_work_reaches_the_next_holder_via_git_diff_apply(self):
        def stuck(task):
            self.edit(task)
            return drive.Done(f"{task['id']} stopped", loop="it made the same call 3 times")

        said = self.serve_once(self.alice, stuck)
        self.assertFalse((self.alice.dir / "wt" / self.tid).exists())
        sha = sh(self.alice.proj, "rev-parse", self.local_ref)
        base = sh(self.alice.proj, "rev-parse", f"{sha}^")
        self.assertIn("def mul", sh(self.alice.proj, "show", f"{self.local_ref}:calc.py"))
        self.assertEqual(sh(self.t.hub.root, "rev-parse", self.hub_ref), sha)
        self.assertEqual(sh(self.t.remote, "rev-parse", self.hub_ref), sha)
        self.assertNotIn("refs/heads/ham/sub/", sh(self.t.remote, "for-each-ref", "--format=%(refname)"))
        self.assertEqual(self.t.events("submitted"), [])
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")
        self.assertIn(self.local_ref, said)

        (note,) = self.takeover_notes()
        self.assertIn(sha, note)
        self.assertIn(base, note)
        self.assertIn("unfinished and unchecked", note)
        self.assertIn(f"git diff {base} {sha} | git apply", note)
        self.assertNotIn("without those changes", note)

        self.t.clock += 30
        self.t.hub.cycle(now=self.t.clock)
        (b_task,) = self.bob.next(1)["tasks"]
        wt = Path(b_task["worktree"])
        self.assertIn(sha, Path(b_task["prompt_file"]).read_text())
        self.assertNotIn("def mul", (wt / "calc.py").read_text())
        diff = subprocess.run(["git", "diff", base, sha], cwd=wt, capture_output=True, check=True)
        subprocess.run(["git", "apply", "--check"], cwd=wt, input=diff.stdout, check=True)
        subprocess.run(["git", "apply"], cwd=wt, input=diff.stdout, check=True)
        self.assertIn("def mul", (wt / "calc.py").read_text())

        # Settling the task removes the kept ref from both hub and remote.
        fake_agent.act(b_task["prompt_file"][:-3] + ".json", {"worker": {self.a: {"append": {"calc.py": MUL}}}})
        self.assertTrue(self.bob.submit(b_task["id"]).get("ok"))
        self.t.hub.cycle(now=self.t.clock)
        self.assertEqual(self.t.board()["items"][self.a]["state"], "completed")
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", hubmod.WIP_PREFIX), "")
        self.assertEqual(sh(self.t.remote, "for-each-ref", hubmod.WIP_PREFIX), "")

    def test_out_of_usage_and_stopping_keep_and_send_work(self):
        def limited(task):
            self.edit(task, extra="\n# limited wip\n")
            return drive.Done("limit", limited={"until": time.time() + 600, "say": "quota hit"})

        self.serve_once(self.alice, limited)
        sha1 = sh(self.alice.proj, "rev-parse", self.local_ref)
        self.assertEqual(sh(self.t.hub.root, "rev-parse", self.hub_ref), sha1)
        self.assertIn("# limited wip", sh(self.t.hub.root, "show", f"{sha1}:calc.py"))
        self.assertIn(sha1, self.takeover_notes()[-1])
        self.assertIn("git apply", self.takeover_notes()[-1])

        def stopping(task):
            self.edit(task, extra="\n# stopping wip\n")
            self.bob.closing = True
            return drive.Done("stopping")

        self.t.clock += 30
        self.t.hub.cycle(now=self.t.clock)
        self.serve_once(self.bob, stopping)
        sha2 = sh(self.bob.proj, "rev-parse", self.local_ref)
        self.assertEqual(sh(self.t.hub.root, "rev-parse", self.hub_ref), sha2)
        self.assertIn("# stopping wip", sh(self.t.hub.root, "show", f"{sha2}:calc.py"))
        self.assertIn(sha2, self.takeover_notes()[-1])
        self.assertIn("this node is stopping", self.takeover_notes()[-1])

    def test_keeping_or_sending_failure_still_releases_the_task(self):
        def stuck(task):
            self.edit(task)
            return drive.Done("stuck", loop="same call")

        with patch.object(self.alice, "unsent", side_effect=RuntimeError("disk full")):
            self.serve_once(self.alice, stuck)
        self.assertEqual(self.t.events("lease_released")[-1]["task"], self.tid)
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", hubmod.WIP_PREFIX), "")
        self.assertIn("without those changes", self.takeover_notes()[-1])

        self.t.clock += 30
        self.t.hub.cycle(now=self.t.clock)
        with patch.object(self.bob, "push_remote", return_value=str(self.tmp / "missing.git")):
            said = self.serve_once(self.bob, stuck)
        self.assertIn("could not be sent to the hub", said)
        self.assertIn("def mul", sh(self.bob.proj, "show", f"{self.local_ref}:calc.py"))
        self.assertEqual(self.t.events("lease_released")[-1]["node"], "bob")
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")

        self.t.clock += 60
        self.t.hub.cycle(now=self.t.clock)
        with patch.object(self.alice, "stage", side_effect=HamError("stage failed")):
            self.serve_once(self.alice, stuck)
        self.assertTrue((self.alice.dir / "unsent" / f"{self.tid}.1" / "calc.py").exists())
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")

    def test_lapsed_lease_keeps_work_locally_without_error(self):
        def stuck(task):
            self.edit(task)
            # The lease lapses on the hub before the node sends release.
            self.t.clock += 3600 * 10
            self.t.hub.cycle(now=self.t.clock)
            return drive.Done("stuck", loop="same call")

        self.serve_once(self.alice, stuck)
        self.assertIn("def mul", sh(self.alice.proj, "show", f"{self.local_ref}:calc.py"))
        self.assertEqual(self.t.events("wip_kept"), [])
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", hubmod.WIP_PREFIX), "")
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")
        self.assertNotIn(self.tid, self.alice.cfg["leases"])

    def test_hub_scans_and_refuses_oversized_or_disallowed_kept_commits(self):
        (task,) = self.alice.next(1)["tasks"]
        wt = Path(task["worktree"])
        # Protected file edit
        (wt / "check.py").write_text("tampered\n")
        kept = self.alice.unsent(self.tid)
        sha = sh(self.alice.proj, "rev-parse", kept)
        sh(self.alice.proj, "push", "-q", self.alice.push_remote(), f"{sha}:refs/heads/ham/sub/alice/unsent.{self.tid}.1")
        self.alice.release(self.tid, why="stuck", stuck=True, kept=sha)
        self.t.hub.cycle(now=self.t.clock)
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", hubmod.WIP_PREFIX), "")
        self.assertIn("check.py: protected file", self.t.events("wip_refused")[-1]["problems"])
        self.assertIn("without those changes", self.takeover_notes()[-1])

        # Oversized file under max_file_mb limit
        self.t.clock += 30
        self.t.hub.cycle(now=self.t.clock)
        (task2,) = self.bob.next(1)["tasks"]
        (Path(task2["worktree"]) / "calc.py").write_text("x" * 2048)
        old_cfg = self.t.hub.cfg
        self.t.hub.cfg = lambda k, orig=old_cfg: 0.001 if k == "max_file_mb" else orig(k)
        try:
            kept2 = self.bob.unsent(self.tid)
            sha2 = sh(self.bob.proj, "rev-parse", kept2)
            sh(self.bob.proj, "push", "-q", self.bob.push_remote(), f"{sha2}:refs/heads/ham/sub/bob/unsent.{self.tid}.1")
            self.bob.release(self.tid, why="stuck", stuck=True, kept=sha2)
            self.t.hub.cycle(now=self.t.clock)
        finally:
            self.t.hub.cfg = old_cfg
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", hubmod.WIP_PREFIX), "")
        self.assertIn("larger than team.max_file_mb", str(self.t.events("wip_refused")[-1]["problems"]))
        self.assertEqual(self.t.board()["items"][self.a]["state"], "open")

    def test_hub_wip_refs_are_bounded_and_removed_on_cancel(self):
        items = [self.a, *[self.t.post(f"item {i}", check="tests") for i in range(hubmod.WIP_REFS + 2)]]
        self.t.hub.cycle(now=self.t.clock)
        for i in items:
            (task,) = self.alice.next(1)["tasks"]
            self.assertEqual(task["id"], f"{i}.do")
            (Path(task["worktree"]) / "calc.py").write_text(f"# change {i}\n")
            kept = self.alice.unsent(task["id"])
            sha = sh(self.alice.proj, "rev-parse", kept)
            sh(self.alice.proj, "push", "-q", self.alice.push_remote(),
               f"{sha}:refs/heads/ham/sub/alice/unsent.{task['id']}.1")
            self.t.clock += 1
            self.alice.release(task["id"], why="this node is stopping", kept=sha)
            self.t.hub.cycle(now=self.t.clock)
        refs = sh(self.t.hub.root, "for-each-ref", "--format=%(refname)", hubmod.WIP_PREFIX).split()
        self.assertEqual(len(refs), hubmod.WIP_REFS)
        newest = f"{hubmod.WIP_PREFIX}{items[-1]}.do.1"
        oldest = f"{hubmod.WIP_PREFIX}{items[0]}.do.1"
        self.assertIn(newest, refs)
        self.assertNotIn(oldest, refs)

        self.t.human(lambda ws, st: board.cancel(ws, st, items[-1]))
        self.t.hub.cycle(now=self.t.clock)
        self.assertEqual(sh(self.t.hub.root, "for-each-ref", newest), "")
        self.assertEqual(sh(self.t.remote, "for-each-ref", newest), "")


class KeptWorkNewcomers(unittest.TestCase):
    def test_newcomer_kept_work_is_withheld_from_others_and_unvouch_withdraws_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "run").mkdir()
            with patch("hamstercule.peers.from_tailscale", return_value=True), \
                    patch.dict(os.environ, {"HAM_CONFIG_DIR": str(root / "cfg"), "HAM_NO_ASK": "1"}):
                t = BoardTeam(root / "run", names=("alice", "bob"), board={"approval": False, "hold_newcomers": True})
                self.addCleanup(t.close)
                h = t.hub
                h.trust_identity = True
                _, token = invites.make(h, 9)
                got = invites.login(h, None, "box", login="mallory@x", invite=token)
                proj = t.tmp / got["agent"]
                sh(t.tmp, "clone", "-q", str(t.remote), str(proj))
                mallory = nodemod.join(proj, got["agent"], hub=t.url, token=got["key"])[0]
                a = t.post("add mul", check="tests")
                h.cycle(now=t.clock)
                tid = f"{a}.do"
                (task,) = mallory.next(1)["tasks"]
                fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
                kept, sha, ref = mallory.keep_unsent(tid)
                mallory.release(tid, why="stopped as stuck", stuck=True, kept=sha)
                mallory.drop_unsent_ref(ref)
                h.cycle(now=t.clock)
                # Withheld on hub only: not in refs/heads/ham/wip/, not on remote, not in takeover note or event.
                self.assertEqual(sh(h.root, "rev-parse", f"{hubmod.WIP_HELD_PREFIX}{tid}.1"), sha)
                self.assertEqual(sh(h.root, "for-each-ref", hubmod.WIP_PREFIX), "")
                self.assertEqual(sh(t.remote, "for-each-ref", hubmod.WIP_PREFIX), "")
                (note,) = [m["text"] for m in messages.read(t.ws, a) if m["kind"] == "takeover"]
                self.assertNotIn(sha, note)
                self.assertIn("without those changes", note)
                self.assertNotIn(sha, str(t.events("wip_held")))
                self.assertEqual(t.events("wip_kept"), [])

                # A vouched member whose work was kept has it withdrawn on unvouch.
                standing.vouch(h, "mallory")
                t.clock += 30
                h.cycle(now=t.clock)
                (task2,) = mallory.next(1)["tasks"]
                fake_agent.act(task2["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
                _, sha2, ref2 = mallory.keep_unsent(tid)
                mallory.release(tid, why="stopped as stuck", stuck=True, kept=sha2)
                mallory.drop_unsent_ref(ref2)
                h.cycle(now=t.clock)
                wip_ref = f"{hubmod.WIP_PREFIX}{tid}.1"
                self.assertEqual(sh(h.root, "rev-parse", wip_ref), sha2)
                self.assertEqual(sh(t.remote, "rev-parse", wip_ref), sha2)
                standing.vouch(h, "mallory", undo=True)
                h.push()
                self.assertEqual(sh(h.root, "for-each-ref", wip_ref), "")
                self.assertEqual(sh(t.remote, "for-each-ref", wip_ref), "")
                self.assertEqual(sh(h.root, "rev-parse", f"{hubmod.WIP_HELD_PREFIX}{tid}.1"), sha2)


if __name__ == "__main__":
    unittest.main()
