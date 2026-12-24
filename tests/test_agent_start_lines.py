"""What `ham agent` says about its sandbox and following the hub's code."""
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import cli, node as nodemod  # noqa: E402


class SandboxWords(unittest.TestCase):
    def test_in_sandbox_names_the_platforms_sandbox(self):
        box = {"egress": None}
        for system, has, lacks in (
            ("darwin", "Seatbelt (sandbox-exec) sandbox", "bubblewrap"),
            ("linux", "bubblewrap sandbox", "Seatbelt"),
            ("freebsd14", "each in a sandbox with no permission prompts", "bubblewrap"),
        ):
            with self.subTest(system=system), mock.patch.object(cli.sys, "platform", system):
                line = cli._in_sandbox(box)
                self.assertIn(has, line)
                self.assertNotIn(lacks, line)

    def test_no_sandbox_help_names_the_platforms_sandbox(self):
        for system, has, lacks in (
            ("darwin", "Seatbelt (sandbox-exec) sandbox", "bubblewrap"),
            ("linux", "bubblewrap sandbox", "Seatbelt"),
            ("freebsd14", "the default is a sandbox that", "bubblewrap"),
        ):
            with self.subTest(system=system), mock.patch.object(cli.sys, "platform", system):
                buf = io.StringIO()
                with mock.patch.object(sys, "stdout", buf):
                    with self.assertRaises(SystemExit) as cm:
                        cli.main(["agent", "--help"])
                self.assertEqual(cm.exception.code, 0)
                text = " ".join(buf.getvalue().split())
                self.assertIn(has, text)
                self.assertNotIn(lacks, text)


class FollowWords(unittest.TestCase):
    def _args(self, **over):
        d = dict(
            harness=None, agent_cmd=None, harnesses=None, autoscale=False,
            no_sandbox=False, bind=None, egress=None, allow=None, copies=None,
            parallel=1, follow_clone=True,
        )
        d.update(over)
        return SimpleNamespace(**d)

    def test_agent_nodes_does_not_promise_updates_when_movable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            (proj / ".ham-node").mkdir()
            lines = []
            fake_node = mock.MagicMock()
            fake_node.proj = proj
            fake_node.cfg = {"name": "n1", "hub": "http://hub", "follow_clone": True}
            fake_node.fleet = None
            fake_node.copies = None
            fake_node.use.return_value = SimpleNamespace(name="claude")
            fake_node.ready.return_value = {"egress": None}
            fake_node.most.return_value = 1

            fake_keep = mock.MagicMock()
            fake_keep.commit = "a" * 40
            fake_keep.why_unmovable.return_value = ""

            fake_handoff_cls = mock.MagicMock()
            fake_handoff_cls.TOP = nodemod.Handoff.TOP
            with mock.patch.object(nodemod, "Node", return_value=fake_node), \
                    mock.patch("hamstercule.selfupdate.Keep", return_value=fake_keep), \
                    mock.patch("hamstercule.selfupdate.Active"), \
                    mock.patch.object(nodemod, "Handoff", fake_handoff_cls):
                cli._agent_nodes(self._args(), [proj], proj / ".ham-node" / "mark", "", lines.append)

            summary = lines[-1]
            self.assertIn("will follow the hub's code when it offers any", summary)
            self.assertNotIn("follows the hub)", summary)

    def _run_serve(self, replies, with_keep=True):
        """Run Node.serve through `replies` (dicts returned by ask) and collect emitted lines."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ham-node").mkdir()
            (root / ".ham-node" / "node.json").write_text(json.dumps(
                {"name": "n1", "hub": "http://hub", "token": "t", "leases": {}}))
            n = nodemod.Node(root)
            n.cfg = {"name": "n1", "hub": "http://hub", "token": "t", "leases": {}}
            n.harness = SimpleNamespace(name="claude", kind="claude")
            n.keep = SimpleNamespace(commit="a" * 40, d=root, path=root / "mark",
                                     wants=lambda want: False, why_unmovable=lambda: "") if with_keep else None
            n.clone_moved = lambda: None
            n.renew = lambda: None
            n.idle = lambda *a, **kw: False
            n.drain = lambda pool, busy, out: 0
            n.well = True
            n.beat_every = 999
            n.RENEW_EVERY = 999

            stop = threading.Event()
            it = iter(replies)

            def fake_ask(want_n=1, skip=()):
                try:
                    return next(it)
                except StopIteration:
                    stop.set()
                    return {"tasks": [], "reason": "", "status": "running", "unqualified": False}

            n.ask = fake_ask
            pool = nodemod.Pool(1)
            lines = []
            with mock.patch.object(stop, "wait", side_effect=lambda *a, **kw: stop.is_set()):
                n.serve(parallel=1, stop=stop, out=lines.append, pool=pool)
            return lines, pool

    def test_no_offer_is_said_once_and_mentions_ff_only(self):
        replies = [
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": None},
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": None},
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": None},
        ]
        lines, _ = self._run_serve(replies, with_keep=True)
        said = [l for l in lines if "this hub offers no code" in l]
        self.assertEqual(len(said), 1, lines)
        self.assertIn("git merge --ff-only", said[0])

    def test_duplicate_reply_does_not_trigger_no_offer(self):
        replies = [
            {"tasks": [], "reason": "", "status": "running", "unqualified": False},
        ]
        lines, _ = self._run_serve(replies, with_keep=True)
        self.assertFalse(any("this hub offers no code" in l for l in lines), lines)

    def test_offer_says_nothing_extra(self):
        commit = "b" * 40
        replies = [
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": commit},
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": None},
        ]
        lines, pool = self._run_serve(replies, with_keep=True)
        self.assertEqual(pool.want_code, commit)
        self.assertFalse(any("this hub offers no code" in l for l in lines), lines)

    def test_without_keep_says_nothing_extra(self):
        replies = [
            {"tasks": [], "reason": "", "status": "running", "unqualified": False, "code": None},
        ]
        lines, _ = self._run_serve(replies, with_keep=False)
        self.assertFalse(any("this hub offers no code" in l for l in lines), lines)


if __name__ == "__main__":
    unittest.main()
