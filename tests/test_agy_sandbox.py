"""What the sandbox shows Antigravity CLI (agy) of its member's home directory: its login on Linux, read-only."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive  # noqa: E402


class AgySandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.wt = Path(tmp.name) / "home", Path(tmp.name) / "wt"
        self.login = self.home / ".config" / "antigravity"
        self.gemini = self.home / ".gemini"
        self.gemini.mkdir(parents=True)
        self.wt.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def words(self):
        with mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")), \
                mock.patch.object(drive.sys, "platform", "linux"):
            return drive.sandbox(self.wt, h=drive.harness("agy"))

    def mounts(self, path):
        """How `path` is mounted: the option before each `SRC DEST` that ends at it."""
        cmd = self.words()
        return [cmd[i - 2] for i in range(2, len(cmd)) if cmd[i] == str(path) and cmd[i - 1] == str(path)]

    def test_its_login_is_mounted_read_only_when_present(self):
        self.login.mkdir(parents=True)
        self.assertEqual(self.mounts(self.login), ["--ro-bind"])
        self.assertEqual(self.mounts(self.gemini), ["--bind"])      # its state, writable as before

    def test_its_login_is_left_out_when_absent(self):
        self.assertFalse([w for w in self.words() if str(self.login) in w])
        self.assertFalse(self.login.exists())                       # and not made on the host

    @unittest.skipUnless(sys.platform.startswith("linux") and drive.probe_sandbox(fresh=True).level,
                         "no bubblewrap sandbox on this machine")
    def test_a_sandboxed_agent_reads_its_login_and_cannot_write_it(self):
        self.login.mkdir(parents=True)
        secret = self.login / "credential-user-scope"
        secret.write_text("login")
        p = subprocess.run([*drive.sandbox(self.wt, h=drive.harness("agy")), "sh", "-c",
                            'cat "$1"; echo x > "$1" || echo; echo x > "$1.new" || echo refused', "sh", str(secret)],
                           capture_output=True, text=True)
        self.assertEqual(p.stdout.split(), ["login", "refused"], p.stderr)
        self.assertEqual(secret.read_text(), "login")
        self.assertFalse(Path(f"{secret}.new").exists())


if __name__ == "__main__":
    unittest.main()
