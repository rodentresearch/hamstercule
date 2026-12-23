"""HAM_RELEASE_ALLOWLIST: a hub, an executor and a shared clone's siblings take only the commits it lists."""
import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import selfupdate  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402


def sh(d, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=d, check=True,
                          capture_output=True, text=True).stdout.strip()


# Of the list's grammar, which deploy/stage-release.sh reads too (test_next_stage.py). Every GOOD file lists a and b.
GOOD = ("{a}\n{b}\n", "{a}\n{b}", "{A}\n{B}\n", "\n  \n# x\n \t# {a} y\n{a} # why\n{b}\t#\n", "{a}  \r\n{b} # \u00e9\r\n")
BAD = ("a" * 39, "a" * 41, "a" * 63, "a" * 65, "g" * 40, "main", "\xff", "a" * 40 + " " + "b" * 40, "a" * 40 + " x",
       "a" * 40 + "# no space", " " + "a" * 40, "- " + "a" * 40, "a" * 40 + "\0", "a" * 40 + "\r" + "b" * 40)


class Allowlist(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.list = self.d / "approved"
        env = patch.dict(os.environ, {selfupdate.ALLOWLIST: str(self.list)})
        env.start()
        self.addCleanup(env.stop)
        self.proj, self.tool = self.d / "proj", self.d / "tool"
        (self.proj / "hamstercule").mkdir(parents=True)
        (self.proj / "bin").mkdir()
        (self.proj / "bin" / "ham").write_text("#!/bin/sh\n")
        (self.proj / "hamstercule" / "__init__.py").write_text("")
        (self.proj / "hamstercule" / "cli.py").write_text("def main(argv=None):\n    raise SystemExit(0)\n")
        sh(self.proj, "init", "-q")
        self.old = self.land("X = 1\n")
        sh(self.d, "clone", "-q", str(self.proj), str(self.tool))
        self.new = self.land("X = 2\n")
        self.said, self.events = [], []
        self.hub = SimpleNamespace(root=self.proj, cfg=lambda k: True, ws=SimpleNamespace(
            p=lambda *a: self.d.joinpath("ws", *a), event=lambda *a, **kw: self.events.append(a)))

    def land(self, text):
        (self.proj / "hamstercule" / "hub.py").write_text(text)
        sh(self.proj, "add", "-A")
        sh(self.proj, "commit", "-qm", text)
        sh(self.proj, "branch", "-f", "ham/main")
        return sh(self.proj, "rev-parse", "HEAD")

    def approve(self, *shas):
        self.list.write_text("# releases\n\n" + "".join(f"{s}  # reviewed\n" for s in shas))
        self.list.chmod(0o600)

    def head(self):
        return sh(self.tool, "rev-parse", "HEAD")

    def moved(self):
        """A sibling moved the clone to the new commit, and it runs well there."""
        sh(self.tool, "fetch", "-q", str(self.proj), "ham/main")
        sh(self.tool, "merge", "-q", "--ff-only", self.new)
        selfupdate._put_commit(self.tool, self.new, "ok")

    def test_the_file_fails_closed(self):
        a = "a" * 40
        self.assertIn("approval", selfupdate.approval(a))               # missing
        self.approve(a)
        self.assertEqual(selfupdate.approval(a), "")
        self.assertIn("not listed", selfupdate.approval("b" * 40))
        self.assertTrue(selfupdate.approval(None))
        for path in ("", "approved", str(self.d)):                      # empty, relative, a folder
            with patch.dict(os.environ, {selfupdate.ALLOWLIST: path}):
                self.assertTrue(selfupdate.approval(a), path)
        with patch.dict(os.environ):
            del os.environ[selfupdate.ALLOWLIST]
            self.assertEqual(selfupdate.approval("anything"), "")

    def test_the_hub_waits_for_approval_and_then_takes_the_commit(self):
        self.approve(self.old)
        follow = selfupdate.Follow(self.hub, self.tool, out=self.said.append)
        with patch.object(selfupdate, "trial", side_effect=AssertionError("ran unapproved code")):
            self.assertIsNone(follow.poll())
            self.assertIsNone(follow.poll())
        self.assertEqual(len(self.said), 1)
        self.assertEqual(follow.status()["pending"]["commit"], self.new)
        self.assertEqual((follow.status()["failed"], self.events), (None, []))
        self.approve(self.new)
        self.assertEqual(follow.poll(), self.new)
        self.assertNotIn("pending", follow.status())
        self.approve()                                                  # taken back before the safe moment
        self.assertIsNone(follow.poll())
        self.assertIn("approval", follow.move(self.new))
        self.assertEqual((self.head(), selfupdate.read(follow.path)), (self.old, {}))
        self.approve(self.new)
        self.assertEqual(follow.poll(), self.new)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit), self.assertRaises(SystemExit):
            follow.move(self.new)
        self.assertEqual(self.head(), self.new)

    def test_an_executor_works_on_while_approval_is_pending(self):
        self.approve()
        keep = selfupdate.Keep(self.d / "ex", self.tool, out=self.said.append)
        fetch = lambda: self.fail("fetched unapproved code")
        self.assertFalse(keep.wants(self.new))
        self.assertFalse(keep.wants(self.new))
        self.assertEqual(len(self.said), 1)
        self.assertIn("approval", keep.report()["unmovable"])           # so the hub goes on giving it work
        self.assertIn("approval", keep.take(self.new, fetch))
        self.assertEqual(selfupdate.read(keep.path), {})
        self.approve(self.new)
        self.assertTrue(keep.wants(self.new))
        self.assertIsNone(keep.report()["unmovable"])

        bundle = self.d / "code.bundle"
        sh(self.proj, "bundle", "create", str(bundle), "HEAD")

        def revoked():
            self.approve()
            return bundle.read_bytes()
        with patch.object(selfupdate, "trial", side_effect=AssertionError("ran unapproved code")):
            self.assertIn("approval", keep.take(self.new, revoked))
        self.assertEqual((self.head(), selfupdate.read(keep.path)), (self.old, {}))
        self.approve(self.new)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit), self.assertRaises(SystemExit):
            keep.take(self.new, bundle.read_bytes)
        self.assertEqual(self.head(), self.new)

    def test_a_sibling_joins_only_an_approved_commit(self):
        self.approve()
        self.moved()
        path = self.d / "other" / selfupdate.MARK
        got, note = selfupdate.moved_by_sibling(self.tool, self.old, path)
        self.assertIsNone(got)
        self.assertIn("approval", note)
        self.assertIn("approval", selfupdate.join(path, self.new, self.tool, running=self.old))
        self.assertEqual(selfupdate.read(path), {})
        with patch.object(selfupdate, "run_copy", return_value="no room") as copy, self.assertRaises(HamError):
            selfupdate.join_or_stay(path, self.new, self.tool, self.old, self.d / "code")
        copy.assert_called_once_with(self.tool, self.old, self.d / "code")
        self.approve(self.new)
        self.assertEqual(selfupdate.moved_by_sibling(self.tool, self.old, path)[0], self.new)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit), self.assertRaises(SystemExit):
            selfupdate.join(path, self.new, self.tool, running=self.old)

    def test_a_refused_hub_move_never_runs_what_a_sibling_put_in_the_clone(self):
        self.approve(self.new)
        follow = selfupdate.Follow(self.hub, self.tool, out=self.said.append)
        self.assertEqual(follow.poll(), self.new)
        self.moved()
        self.approve()
        with patch.object(selfupdate, "run_copy", side_effect=SystemExit) as copy, self.assertRaises(SystemExit):
            follow.move(self.new)
        copy.assert_called_once_with(self.tool, self.old, self.d / "ws" / "local" / "code")

    def test_the_grammar(self):
        a, b = "a" * 40, "b" * 64
        self.approve()
        for good in GOOD:
            self.list.write_bytes(good.format(a=a, b=b, A=a.upper(), B=b.upper()).encode())
            self.assertEqual((selfupdate.approval(a), selfupdate.approval(b)), ("", ""), good)
            self.assertIn("not listed", selfupdate.approval("c" * 40))
        for bad in BAD:                                                 # one bad line, wherever: none of it counts
            for text in (f"{a}\n{bad}\n", f"{bad}\n{a}\n", f"{a}\n{bad}"):
                self.list.write_bytes(text.encode("latin-1"))
                self.assertIn("is not a full commit id", selfupdate.approval(a), repr(text))

    def test_only_a_regular_file_nobody_else_can_write_approves(self):
        a = "a" * 40
        self.approve(a)
        for mode in (0o600, 0o644, 0o400):
            self.list.chmod(mode)
            self.assertEqual(selfupdate.approval(a), "", oct(mode))
        for mode in (0o620, 0o602, 0o664, 0o666):
            self.list.chmod(mode)
            self.assertIn("others can write", selfupdate.approval(a), oct(mode))
        self.list.unlink()
        os.mkfifo(self.list, 0o600)                                     # does not block the reader
        self.assertIn("not a regular file", selfupdate.approval(a))

    def locked(self):
        """Is the clone's lock held (by any open file, this process's own included)?"""
        fd = os.open(selfupdate.git_common(self.tool) / selfupdate.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def after_the_marker(self, do):
        """Patch: `do` happens right after the marker is written, before the last check."""
        real, done = selfupdate.write, []

        def write(path, m):
            real(path, m)
            if m.get("phase") == "switching" and not done:
                done.append(do())
        return patch.object(selfupdate, "write", write)

    def never(self):
        return self.fail("started code that was not to run")

    def test_switch_refuses_when_approval_is_taken_back_before_the_restart(self):
        sh(self.tool, "fetch", "-q", str(self.proj), "ham/main")
        path, before = self.d / "ws" / selfupdate.MARK, {"phase": "ok", "running": self.old}
        for restart in (None, self.never):
            self.approve(self.new)
            selfupdate.write(path, before)
            with self.after_the_marker(self.approve), patch.object(selfupdate.os, "execv", side_effect=self.never):
                why = selfupdate.switch(path, self.new, self.tool, running=self.old, restart=restart)
            self.assertIn("not listed", why)
            self.assertEqual((self.head(), selfupdate.read(path)), (self.old, before))      # as if never tried
            self.assertIsNone(selfupdate.commit_state(self.tool, self.new))
            self.assertFalse(self.locked())
        self.approve(self.new)                                          # and it is taken once listed again
        self.assertEqual(selfupdate.switch(path, self.new, self.tool, restart=lambda: ""), "")
        self.assertEqual(self.head(), self.new)

    def test_switch_refuses_when_the_clone_moved_before_the_restart(self):
        third = self.land("X = 3\n")
        sh(self.tool, "fetch", "-q", str(self.proj), "ham/main")
        self.approve(self.new, third)                                   # approved or not: it is not what was asked
        path = self.d / "ws" / selfupdate.MARK
        for restart in (None, self.never):
            sh(self.tool, "reset", "-q", "--hard", self.old)
            with self.after_the_marker(lambda: sh(self.tool, "reset", "-q", "--hard", third)), \
                    patch.object(selfupdate.os, "execv", side_effect=self.never):
                why = selfupdate.switch(path, self.new, self.tool, running=self.old, restart=restart)
            self.assertIn(f"is at {third[:10]} now, not {self.new[:10]}", why)
            self.assertEqual((self.head(), selfupdate.read(path)), (third, {}))     # not ours to move back

    def test_join_refuses_when_approval_or_the_clone_changed_before_the_restart(self):
        self.moved()
        path = self.d / "other" / selfupdate.MARK
        for restart in (None, self.never):
            for do, said in ((self.approve, "not listed"),
                             (lambda: sh(self.tool, "reset", "-q", "--hard", self.old), "now, not")):
                sh(self.tool, "reset", "-q", "--hard", self.new)
                self.approve(self.new)
                with self.after_the_marker(do), patch.object(selfupdate.os, "execv", side_effect=self.never):
                    self.assertIn(said, selfupdate.join(path, self.new, self.tool, self.old, restart=restart))
                self.assertEqual(selfupdate.read(path), {})
                self.assertEqual(selfupdate.commit_state(self.tool, self.new)["state"], "ok")

    def test_the_clone_is_locked_until_the_new_code_is_started(self):
        self.approve(self.new)
        sh(self.tool, "fetch", "-q", str(self.proj), "ham/main")
        path, held = self.d / "ws" / selfupdate.MARK, []

        def start(*a):
            held.append(self.locked())
            return ""

        def execv(*a):
            start()
            raise SystemExit
        self.assertEqual(selfupdate.switch(path, self.new, self.tool, restart=start), "")
        selfupdate._put_commit(self.tool, self.new, "ok")
        self.assertEqual(selfupdate.join(path, self.new, self.tool, restart=start), "")
        with patch.object(selfupdate.os, "execv", execv):
            for go in (lambda: selfupdate.switch(path, self.new, self.tool),
                       lambda: selfupdate.join(path, self.new, self.tool),
                       lambda: selfupdate.exec_again(self.tool, self.new)):
                self.assertRaises(SystemExit, go)
        self.assertEqual(held, [True] * 5)
        self.assertFalse(self.locked())
        # a restart that fails puts the clone back, which takes the lock again
        sh(self.tool, "reset", "-q", "--hard", self.old)
        self.assertEqual(selfupdate.switch(path, self.new, self.tool, restart=lambda: "no room"), "no room")
        self.assertEqual((self.head(), selfupdate.read(path)["failed"]["commit"]), (self.old, self.new))

    def test_a_real_exec_lets_the_lock_go(self):
        code = """if 1:
            import os, sys
            sys.path.insert(0, sys.argv[1])
            from hamstercule import selfupdate
            after = ("import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR); "
                     "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
                     "print('free', [f for f in os.listdir('/proc/self/fd') if os.path.realpath('/proc/self/fd/' + f)"
                     " == os.path.realpath(sys.argv[1])] == [str(fd)])")
            lock = str(selfupdate.git_common(sys.argv[2]) / selfupdate.LOCK)
            selfupdate.argv = lambda: [sys.executable, "-c", after, lock]
            selfupdate.exec_again(sys.argv[2], sys.argv[3])
        """
        self.approve(self.old)
        p = subprocess.run([sys.executable, "-c", code, str(HERE.parent), str(self.tool), self.old],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.split()[:1]), (0, ["free"]), p.stderr)
        if sys.platform.startswith("linux"):
            self.assertEqual(p.stdout.strip(), "free True")             # nor is its file still open
        self.approve(self.new)
        p = subprocess.run([sys.executable, "-c", code, str(HERE.parent), str(self.tool), self.old],
                           capture_output=True, text=True, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not restarting: waiting for release approval", p.stderr)

    def test_an_exec_with_no_target_runs_only_the_code_it_ran_or_an_approved_commit(self):
        self.approve()
        with patch.dict(selfupdate._RAN, clear=True), patch.object(selfupdate, "HERE", self.tool), \
                patch.object(selfupdate.os, "execv", side_effect=SystemExit) as ex:
            self.assertRaises(HamError, selfupdate.exec_again)          # nobody said what it runs: not known
            self.assertEqual(selfupdate.running(self.tool), self.old)
            self.assertRaises(SystemExit, selfupdate.exec_again)        # installed before: need not be listed
            self.moved()
            self.assertEqual(selfupdate.running(self.tool), self.new)   # asked later: not what this process runs
            with self.assertRaisesRegex(HamError, "not restarting"):
                selfupdate.exec_again()
            with self.assertRaises(HamError):                           # a rollback, and the clone moved since
                selfupdate.exec_again(old=self.old)
            self.assertEqual(ex.call_count, 1)
            self.approve(self.new)
            self.assertRaises(SystemExit, selfupdate.exec_again)
            self.list.unlink()
            with patch.dict(os.environ):
                del os.environ[selfupdate.ALLOWLIST]                    # no list: as before
                self.assertRaises(SystemExit, selfupdate.exec_again)


if __name__ == "__main__":
    unittest.main()
