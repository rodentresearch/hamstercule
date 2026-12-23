"""deploy/stage-release.sh: approved commits installed side by side, and `stable` moved only by hand."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from test_next_release import BAD, GOOD  # noqa: E402

SCRIPT = HERE.parent / "deploy" / "stage-release.sh"
# Says it ran, then fails if it was given the caller's environment or home.
HAM = """#!/bin/sh
echo ran >> '{ran}'
[ "$1" = --help ] && [ -z "${{SECRET:-}}" ] && [ "$HOME" != '{home}' ] && [ -d "$HOME" ] || exit 3
exit {rc}
"""


class StageRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.tmp)])
        self.repo, self.root, self.allow = self.tmp / "repo", self.tmp / "releases", self.tmp / "approved"
        self.ran = self.tmp / "ran"
        self.repo.mkdir()
        self.git("init", "-q")
        self.one, self.two = self.commit("one"), self.commit("two")
        self.approve(self.one, self.two)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c",
                               "commit.gpgsign=false", *args], cwd=self.repo, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, text, rc=0):
        for p, body in (("bin/ham", HAM.format(ran=self.ran, home=self.tmp, rc=rc)),
                        ("hamstercule/__init__.py", f"NAME = {text!r}\n")):
            f = self.repo / p
            f.parent.mkdir(exist_ok=True)
            f.write_text(body)
            f.chmod(0o755 if p == "bin/ham" else 0o644)
        self.git("add", "-A")
        self.git("commit", "-qm", text)
        return self.git("rev-parse", "HEAD")

    def approve(self, *shas):
        self.allow.write_text("".join(f"{s}\n" for s in shas))
        self.allow.chmod(0o600)

    def run_it(self, cmd, sha, ok=True):
        args = ["--root", self.root, "--allow", self.allow, *(["--repo", self.repo] if cmd == "stage" else []), sha]
        p = subprocess.run(["sh", str(SCRIPT), cmd, *map(str, args)], capture_output=True, text=True,
                           env={**os.environ, "HOME": str(self.tmp), "SECRET": "hush", "HAM_PYTHON": sys.executable})
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        self.assertNotIn("hush", p.stdout + p.stderr)
        self.assertFalse((self.root / ".lock").exists())
        return p.stdout + p.stderr

    def versions(self):
        d = self.root / "versions"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def test_stage_promote_and_back(self):
        head = self.git("rev-parse", "HEAD")
        self.run_it("stage", self.one)
        self.run_it("stage", self.two)
        self.assertEqual(self.versions(), sorted([self.one, self.two]))
        self.assertFalse((self.root / "stable").is_symlink())       # staging moves nothing
        copy = self.root / "versions" / self.one
        self.assertIn("one", (copy / "hamstercule" / "__init__.py").read_text())
        self.assertFalse((copy / ".git").exists())
        self.assertFalse([p for p in (copy, *copy.rglob("*")) if p.stat().st_mode & 0o222])
        for sha in (self.one, self.two, self.one):
            self.run_it("promote", sha)
            self.assertEqual(os.readlink(self.root / "stable"), f"versions/{sha}")
        self.assertIn("already staged", self.run_it("stage", self.one))
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (head, ""))

    def test_nothing_runs_unapproved(self):
        self.approve(self.one)
        self.assertIn("not approved", self.run_it("stage", self.two, ok=False))
        self.approve(self.two[:12])
        for sha in (self.two, self.two[:12], "HEAD"):
            self.run_it("stage", sha, ok=False)
        self.approve(self.two)
        self.allow.chmod(0o666)
        self.assertIn("others can write", self.run_it("stage", self.two, ok=False))
        self.assertFalse(self.ran.exists())
        self.assertEqual(self.versions(), [])

    def test_the_grammar_is_the_one_of_selfupdate(self):
        """Approval is over when it says the folder is missing; `not approved` and the rest come before."""
        for good in GOOD:
            b = "b" * 64
            self.allow.write_bytes(good.format(a=self.one, b=b, A=self.one.upper(), B=b.upper()).encode())
            for sha in (self.one, b):
                self.assertIn("stage a commit first", self.run_it("promote", sha, ok=False), repr(good))
            self.assertIn("not approved", self.run_it("promote", self.two, ok=False))
        for bad in BAD:
            for text in (f"{self.one}\n{bad}\n", f"{bad}\n{self.one}"):
                self.allow.write_bytes(text.encode("latin-1"))
                self.assertIn("is not a full commit id", self.run_it("promote", self.one, ok=False), repr(text))

    def test_a_malformed_line_stops_stage_and_promote(self):
        self.allow.write_text(f"{self.one.upper()}  # reviewed\n")
        self.run_it("stage", self.one)
        self.approve(self.one, self.two, "main")
        for cmd, sha in (("stage", self.two), ("promote", self.one)):
            self.assertIn("line 3", self.run_it(cmd, sha, ok=False))
        self.assertEqual(self.versions(), [self.one])
        self.assertFalse((self.root / "stable").is_symlink())

    def test_only_a_regular_file_nobody_else_can_write_approves(self):
        for mode in (0o620, 0o602, 0o664):
            self.allow.chmod(mode)
            for cmd in ("stage", "promote"):
                self.assertIn("others can write", self.run_it(cmd, self.one, ok=False), oct(mode))
        self.allow.unlink()
        self.assertIn("cannot read the approvals", self.run_it("stage", self.one, ok=False))
        os.mkfifo(self.allow, 0o600)
        self.assertIn("not a regular file", self.run_it("stage", self.one, ok=False))
        self.assertEqual((self.versions(), self.ran.exists()), ([], False))

    def test_promote_needs_a_staged_and_still_approved_commit(self):
        self.run_it("stage", self.one)
        self.run_it("promote", self.one)
        self.assertIn("not staged", self.run_it("promote", self.two, ok=False))
        self.run_it("stage", self.two)
        self.approve(self.one)
        self.assertIn("not approved", self.run_it("promote", self.two, ok=False))
        self.assertEqual(os.readlink(self.root / "stable"), f"versions/{self.one}")

    def test_a_commit_that_does_not_answer_is_not_staged(self):
        bad = self.commit("bad", rc=1)
        self.approve(bad)
        self.assertIn("nothing was staged", self.run_it("stage", bad, ok=False))
        self.assertTrue(self.ran.exists())
        self.assertEqual(self.versions(), [])

    def test_releases_are_kept_out_of_a_clone(self):
        self.root = self.repo / "releases"
        self.assertIn("inside a git clone", self.run_it("stage", self.one, ok=False))
        self.assertFalse(self.ran.exists())


if __name__ == "__main__":
    unittest.main()
