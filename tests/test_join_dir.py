"""`ham join` puts a new clone where it lasts, and starts nothing in the background that cannot run."""
import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import cli, drive, integrations, node as nodemod, selfupdate, service  # noqa: E402


class JoinDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.scratch = Path(tmp.name).resolve() / "scratch"      # stands in for the machine's temporary folder
        self.runs = self.home / "hamstercule-runs"
        for d in (self.home / "code", self.scratch):
            d.mkdir(parents=True)
        real = cli._short_lived
        # These folders are all in the real temporary folder: only what is in the stand-in or ~/.gemini counts here.
        short = lambda d: d.is_relative_to(self.scratch) or (self.home / ".gemini" in (d, *d.parents) and real(d))
        self.root, self.cloned, self.joined = "0" * 40, [], []
        for p in (patch.dict(os.environ, {"HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull}),
                  patch.object(cli, "_short_lived", short),
                  patch.object(selfupdate, "HERE", self.home / "hamstercule"),
                  patch.object(integrations, "calling_program", return_value=None),
                  patch.object(nodemod, "login", side_effect=lambda *a, **k: {
                      "agent": "al-1", "key": "k", "uuid": "u", "owner": "al", "code": True, "project": "proj",
                      "verified": True, "roots": [self.root]}),
                  patch.object(nodemod, "clone", side_effect=self.clone),
                  patch.object(nodemod, "join", side_effect=self.node_join)):
            p.start()
            self.addCleanup(p.stop)

    def clone(self, _hub, _key, dest):
        self.cloned.append(Path(dest))
        Path(dest).mkdir(parents=True)
        return Path(dest)

    def node_join(self, proj, *_a):
        self.joined.append(Path(proj))
        return argparse.Namespace(dir=Path(proj) / ".ham-node", cfg={"name": "al-1"},
                                  harness=drive.harness("claude")), {"ok": True, "qualified": True}

    def repo(self, d):
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True,
                                        capture_output=True, text=True).stdout.strip()
        d.mkdir(parents=True, exist_ok=True)
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", str(d))
        return git("rev-parse", "HEAD")

    def join(self, here, **kw):
        args = dict(C=str(here), url="http://hub.example", hub=None, dir=None, no_setup=True, invite=None,
                    password=None, key=None, background=False, non_interactive=True, no_background=True, name="al",
                    owner="al", new=False, remote="origin", push=None, harness="claude", agent_cmd=None)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = cli.cmd_join(argparse.Namespace(**{**args, **kw}))
        return rc, out.getvalue()

    def test_where_the_clone_goes(self):
        code = self.home / "code"
        self.repo(code / "other")
        (code / "other" / "src").mkdir()
        self.repo(code / "other" / "nested")
        self.repo(self.scratch / "repo")
        brain = self.home / ".gemini" / "antigravity" / "brain" / "1" / "scratch"
        brain.mkdir(parents=True)
        for here, want in ((code, code / "proj"),                                   # a plain folder: in it, as before
                           (code / "other" / "src", code / "proj-claude"),          # beside an unrelated repository
                           (code / "other" / "nested", self.runs / "proj"),         # beside it is in another one
                           (self.scratch, self.runs / "proj-claude"),
                           (self.scratch / "repo", self.runs / "proj-claude-2"),
                           (brain, self.runs / "proj-claude-3")):
            with self.subTest(here=here):
                self.join(here)
                self.assertEqual(self.cloned[-1], want)
        self.join(code / "other", dir=str(self.scratch / "mine"))                   # --dir wins, wherever it is
        self.assertEqual(self.cloned[-1], self.scratch / "mine")
        n = len(self.cloned)
        self.root = self.repo(self.scratch / "copy")                                # a copy of the project is used
        self.join(self.scratch / "copy")
        self.assertEqual((len(self.cloned), self.joined[-1]), (n, self.scratch / "copy"))
        self.root = "0" * 40
        self.repo(self.home)                                                        # a home folder kept in git
        self.join(self.home)
        self.assertEqual(self.cloned[-1], self.runs / "proj-claude-4")

    def test_no_sandbox_no_background_service(self):
        code = self.home / "code"
        with patch.object(drive, "probe_sandbox", return_value=drive.Probe(error="no bwrap")), \
                patch.object(nodemod, "Node"), patch.object(service, "start", return_value="started") as start:
            rc, out = self.join(code, background=True, no_background=False)
            self.assertEqual((rc, start.call_count), (1, 0))
            block = out[out.index("\nJOINED\n"):]
            self.assertIn("background service: not started (no sandbox: no bwrap)", block)
            rc, out = self.join(code, background=True, no_background=False, no_sandbox=True)
            self.assertEqual((rc, start.call_count), (0, 1))
            self.assertNotIn("not started", out)


class ShortLived(unittest.TestCase):
    def test_temporary_and_agent_folders(self):
        for d in ("/tmp/x", "/var/tmp/x", "/private/tmp", tempfile.gettempdir(), "~/.gemini/antigravity/brain/1/scratch"):
            self.assertTrue(cli._short_lived(Path(d).expanduser()), d)
        for d in ("/opt/x", "/tmpfoo", "/srv/.gemini"):
            self.assertFalse(cli._short_lived(Path(d)), d)


if __name__ == "__main__":
    unittest.main()
