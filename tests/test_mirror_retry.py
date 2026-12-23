"""`ham hub mirror owner/name` run again, as after clearing a branch that was in the way. A stand-in `gh` and an address
rewrite to a local bare repository take GitHub's place; no network."""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.gitio import git  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_team import project, sh  # noqa: E402

HELPER = "credential.https://github.com.helper"


class MirrorRetry(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        tmp = Path(d.name)
        (tmp / "bin").mkdir()
        (tmp / "bin" / "gh").write_text("#!/bin/sh\nexit 0\n")
        (tmp / "bin" / "gh").chmod(0o755)
        p = unittest.mock.patch.dict(os.environ, {"PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
                                                  "HAM_CONFIG_DIR": str(tmp / "config")})
        p.start()
        self.addCleanup(p.stop)
        ws, _ = project(tmp, rounds=1)
        self.root = hubmod.init(ws.root).root
        self.bare = tmp / "github.git"
        sh(tmp, "init", "-q", "--bare", str(self.bare))
        sh(self.root, "config", f"url.{self.bare}.insteadOf", "https://github.com/acme/widget.git")

    def mirror(self):
        hubmod.set_mirror(self.root, "acme/widget", out=lambda *a: None)

    def helpers(self) -> list:
        return git(self.root, "config", "--local", "--get-all", HELPER, raw=True).split("\n")[:-1]

    def test_retry_after_a_conflicting_branch_is_cleared(self):
        sh(self.root, "push", "-q", str(self.bare), "main:ham/state")
        with self.assertRaisesRegex(HamError, "already has a Hamstercule run"):
            self.mirror()
        sh(self.bare, "update-ref", "-d", "refs/heads/ham/state")
        for _ in range(2):                  # the retry, and once more on a mirror that is set
            self.mirror()
            self.assertEqual(self.helpers(), ["", "!gh auth git-credential"])
        self.assertEqual(sh(self.bare, "rev-parse", "ham/main"), sh(self.root, "rev-parse", "ham/main"))


if __name__ == "__main__":
    unittest.main()
