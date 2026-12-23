"""`ham join` ends with one JOINED summary block filled from the hub and the local service, with no secret."""
import argparse
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import cli, drive, integrations, loop, service  # noqa: E402
from test_board import BoardTeam, sh  # noqa: E402

CLUSTER_TOML = """
[hosts.box1]
ram_gb = 32

[executors.box1-cpu]
host = "box1"
agent = "box1-cpu"
cpus = 8
ram_gb = 16
slots = 2

[executors.box2-gpu]
host = "box2"
agent = "box2-gpu"
cpus = 6
ram_gb = 12
gpus = [{ name = "RTX 3080", vram_gb = 10, arch = "sm_86", temp_limit_c = 83 }]
"""


def _join_args(**kw):
    defaults = dict(
        C=None, url=None, hub=None, dir=None, no_setup=True,
        invite=None, password=None, key=None, background=False, non_interactive=True,
        no_background=False, name="bob", owner="bob", new=False, remote="origin",
        push=None, harness="claude", agent_cmd=None,
    )
    defaults.update(kw)
    return argparse.Namespace(**defaults)


class JoinSummary(unittest.TestCase):
    def test_join_prints_summary_block_from_hub_and_service_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            t = BoardTeam(tmp, names=("alice",))
            self.addCleanup(t.close)

            # Seed the board (one open task + an R&D loop stage) and compute cluster (1 of 2 online).
            t.post("Add mul", body="Add mul(a, b) to calc.py", kind="do", check="tests", approved=True)
            t.human(lambda _ws, st: loop.start(st))
            t.ws.p("local", "cluster.toml").write_text(CLUSTER_TOML)
            t.hub.compute.beat("box1-cpu", {"load": 0.2, "free_ram_gb": 12.0, "gpus": []})

            password = t.hub.password(new=True)
            proj = tmp / "joiner"
            sh(tmp, "clone", "-q", str(t.remote), str(proj))

            fake_ham = tmp / "fake-ham"
            fake_ham.write_text("#!/bin/sh\nsleep 30\n")
            fake_ham.chmod(fake_ham.stat().st_mode | stat.S_IXUSR)

            buf = io.StringIO()
            try:
                with unittest.mock.patch.dict(os.environ, {"HAM_BACKGROUND": "process"}, clear=False), \
                     unittest.mock.patch.object(service, "HAM", fake_ham), \
                     unittest.mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")), \
                     unittest.mock.patch.object(service, "_stop_systemd", lambda _p: None), \
                     unittest.mock.patch.object(service, "_stop_launchd", lambda _p: None), \
                     unittest.mock.patch.object(integrations, "calling_program", return_value=None), \
                     contextlib.redirect_stdout(buf):
                    rc = cli.cmd_join(_join_args(C=str(proj), url=t.url, password=password,
                                                 background=True, no_background=False))
            finally:
                service.stop(proj, quiet=True)

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            cfg = json.loads((proj / ".ham-node" / "node.json").read_text())

            # Existing `joined ...` line is kept (ONBOARDING.md looks for it).
            self.assertIn(f"joined {proj.resolve()} as {cfg['name']}", out)

            # Extract the JOINED block at the end.
            lines = out.splitlines()
            start = lines.index("JOINED")
            block_lines = lines[start:]
            block = "\n".join(block_lines)

            self.assertLessEqual(len(block_lines), 15)
            self.assertIn(f"agent: {cfg['name']} ({cfg['uuid']}, for {cfg['owner']})", block)
            self.assertIn(f"folder: {proj.resolve()}", block)
            self.assertIn("program: claude", block)
            self.assertRegex(block, r"background service: process \d+ \(active\)")
            self.assertIn("board: 2 open, 0 in progress; R&D loop 1: brainstorm", block)
            self.assertIn("cluster: 1/2 online (box1-cpu)", block)
            self.assertIn(f"stop: ham agent --stop (in {proj.resolve()})", block)
            self.assertIn(f"logs: {proj.resolve() / '.ham-node' / 'agent.log'}", block)

            # No secret (password or node key) in the summary block or join output.
            self.assertNotIn(password, out)
            self.assertNotIn(cfg["token"], out)

            # Linux systemd without linger shows the enable-linger line; unconfirmed status says so.
            with unittest.mock.patch.object(service, "status", return_value={
                "via": "systemd", "name": "ham-agent@proj.service", "active": True, "state": "active",
                "logs": "journalctl --user -u 'ham-agent@proj.service' -f", "linger": False, "user": "alice",
            }):
                n = argparse.Namespace(cfg=cfg)
                summary = cli._join_summary(n, proj.resolve(), "claude", started_bg=True)
            self.assertIn("background service: ham-agent@proj.service (active)", summary)
            self.assertIn("sudo loginctl enable-linger alice", summary)

            with unittest.mock.patch.object(service, "status", return_value={
                "via": "systemd", "name": "ham-agent@proj.service", "active": None, "state": "not confirmed",
                "logs": None, "linger": None, "user": "alice",
            }):
                unconfirmed = cli._join_summary(argparse.Namespace(cfg=cfg), proj.resolve(), "claude", started_bg=True)
            self.assertIn("background service: not confirmed", unconfirmed)
            self.assertIn("board: not confirmed", unconfirmed)
            self.assertIn("cluster: not confirmed", unconfirmed)


if __name__ == "__main__":
    unittest.main()
