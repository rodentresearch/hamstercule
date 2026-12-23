"""`install.sh … join`: a Hamstercule already linked as `ham` is used, not cloned a second time."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALL = Path(__file__).resolve().parent.parent / "install.sh"
HUB = "http://hub.invalid:1"        # not Tailscale's, so nothing is contacted: the fake `ham` only prints
FAKE = """#!/bin/sh
case "$1" in
  --help) echo "Hamstercule: a stand-in" ;;
  *) echo "RAN %s: $*" ;;
esac
"""


class InstallReuse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        self.link = self.home / ".local" / "bin" / "ham"
        self.link.parent.mkdir(parents=True)
        self.default = self.home / "hamstercule"
        stubs = self.tmp / "stubs"          # `join` needs a curl to exist, and for this hub never runs it
        stubs.mkdir()
        (stubs / "curl").write_text("#!/bin/sh\nexit 1\n")
        (stubs / "curl").chmod(0o755)
        self.env = {"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1", "HAM_REPO": str(self.clone("upstream"))}

    def git(self, where, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=where, check=True,
                       capture_output=True)

    def clone(self, name, text=None):
        root = self.tmp / name
        (root / "bin").mkdir(parents=True)
        (root / "hamstercule").mkdir()
        (root / "hamstercule" / "__init__.py").write_text("")
        (root / "bin" / "ham").write_text(text or FAKE % name)
        (root / "bin" / "ham").chmod(0o755)
        self.git(root, "init", "-q")
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", name)
        return root

    def install(self, *args, **env):
        with INSTALL.open() as script:      # piped, as `curl … | sh -s --` does
            p = subprocess.run(["sh", "-s", "--", *(args or ("join", HUB, "--invite", "c"))], stdin=script,
                               cwd=self.tmp, env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def assert_fresh(self, said, where=None):
        self.assertIn(f"RAN upstream: join {HUB} --invite c", said)
        self.assertEqual(os.readlink(self.link), str((where or self.default) / "bin" / "ham"))

    def test_a_working_linked_clone_is_reused(self):
        mine = self.clone("mine")
        self.link.symlink_to(mine / "bin" / "ham")
        said = self.install()
        self.assertIn(f"RAN mine: join {HUB} --invite c", said)
        self.assertEqual(os.readlink(self.link), str(mine / "bin" / "ham"))
        self.assertFalse(self.default.exists())

    def test_a_working_wrapper_file_is_reused(self):
        mine = self.clone("mine")
        wrapper = f'#!/bin/sh\nexec "{mine}/bin/ham" "$@"\n'
        self.link.write_text(wrapper)
        self.link.chmod(0o755)
        self.assertIn("RAN mine: join", self.install())
        self.assertEqual(self.link.read_text(), wrapper)
        self.assertFalse(self.default.exists())

    def test_nothing_installed_clones(self):
        self.assert_fresh(self.install())

    def test_a_ham_that_does_not_work_is_replaced(self):
        broken = self.clone("broken", "#!/bin/sh\necho Hamstercule\nexit 1\n") / "bin" / "ham"
        other = self.clone("other", "#!/bin/sh\necho amateur radio\n") / "bin" / "ham"
        for target in (broken, other, self.tmp / "gone"):
            with self.subTest(target=target):
                self.link.unlink(missing_ok=True)
                self.link.symlink_to(target)
                self.assert_fresh(self.install())

    def test_ham_home_set_clones_there(self):
        self.link.symlink_to(self.clone("mine") / "bin" / "ham")
        self.assert_fresh(self.install(HAM_HOME=str(self.tmp / "own")), self.tmp / "own")

    def test_the_default_clone_is_still_updated(self):
        self.install()
        upstream = self.tmp / "upstream"
        (upstream / "bin" / "ham").write_text(FAKE % "newer")
        self.git(upstream, "commit", "-qam", "newer")
        said = self.install()
        self.assertIn(f"updating {self.default}", said)
        self.assertIn("RAN newer: join", said)

    def test_without_join_it_installs_as_before(self):
        self.link.symlink_to(self.clone("mine") / "bin" / "ham")
        self.install("--quiet")
        self.assertEqual(os.readlink(self.link), str(self.default / "bin" / "ham"))


if __name__ == "__main__":
    unittest.main()
