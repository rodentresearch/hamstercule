"""A background service is said to be working only when it was seen running: one that exits at once is an error with
its exit status and is taken away, and a loaded plist or unit whose agent keeps crashing is not active."""
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive, service  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

UNIT = "ham-agent@proj.service"


def printed(state, code, pid=None):
    """What `launchctl print` says of an agent, with a nested block that has a state of its own."""
    return ("gui/501/com.hamstercule.agent.x = {\n\tactive count = 1\n\ttype = LaunchAgent\n"
            f"\tstate = {state}\n\n\tdefault environment = {{\n\t\tPATH => /usr/bin:/bin\n\t}}\n\n\truns = 1\n"
            + (f"\tpid = {pid}\n" if pid else "") + f"\tlast exit code = {code}\n\n"
            "\tresource coalition = {\n\t\tID = 9\n\t\tstate = active\n\t}\n}")


def shown(active, sub, code=0, status=0):
    return f"ExecMainCode={code}\nExecMainStatus={status}\nActiveState={active}\nSubState={sub}"


LOOPING = printed("spawn scheduled", 2)
RUNNING = printed("running", "(never exited)", 4242)


class Health(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name).resolve()
        self.proj = self.home / "proj"
        self.node = self.proj / ".ham-node"
        self.node.mkdir(parents=True)
        (self.node / "node.json").write_text("{}")
        self.calls, self.answers = [], {}
        for patch in (unittest.mock.patch.dict(os.environ, {"HOME": str(self.home)}),
                      unittest.mock.patch.object(service, "_run", self.run_),
                      unittest.mock.patch.object(service, "_instance", lambda proj: "proj"),
                      unittest.mock.patch.object(service, "STARTUP_WAIT", 0.3),
                      unittest.mock.patch.object(service.shutil, "which", lambda name: f"/bin/{name}"),
                      unittest.mock.patch.object(drive, "_probed", [drive.Probe("full")])):
            patch.start()
            self.addCleanup(patch.stop)

    def run_(self, *cmd):
        """Stands in for the service manager: `answers` by subcommand (a list is used up to its last), else success."""
        self.calls.append(cmd)
        verb = next((w for w in cmd[1:] if not w.startswith("-")), "")
        got = self.answers.get(verb, (0, ""))
        if isinstance(got, list):
            got = got.pop(0) if len(got) > 1 else got[0]
        if verb == "bootstrap" and hasattr(self, "says"):
            with open(self.node / "agent.log", "a") as f:
                f.write(self.says)
        return got

    def via(self, name):
        return unittest.mock.patch.dict(os.environ, {"HAM_BACKGROUND": name})

    def ran(self, verb):
        return any(verb in c for c in self.calls)

    def plist(self):
        return service._plist(self.proj)

    # launchd

    def test_launchd_agent_that_exits_at_once_is_an_error_and_is_taken_away(self):
        (self.node / "agent.log").write_text("from an earlier run\n")
        self.says = "no sandbox here\n"
        self.answers["print"] = [(0, printed("running", "(never exited)", 7)), (0, LOOPING)]
        with self.via("launchd"), self.assertRaises(HamError) as e:
            service.start(self.proj)
        self.assertIn("exit code 2", str(e.exception))
        self.assertIn("no sandbox here", str(e.exception))
        self.assertNotIn("earlier run", str(e.exception))
        self.assertFalse(self.plist().exists())
        self.assertEqual(self.calls[-1][:2], ("launchctl", "bootout"))

    def test_launchd_agent_already_started_again_after_a_crash_is_an_error(self):
        self.answers["print"] = (0, printed("running", "2", 8))
        with self.via("launchd"), self.assertRaisesRegex(HamError, "exit code 2"):
            service.start(self.proj)

    def test_launchd_agent_that_stays_up_is_working(self):
        self.answers["print"] = (0, RUNNING)
        with self.via("launchd"):
            self.assertTrue(service.start(self.proj).startswith("working in the background (launchd agent"))
        self.assertTrue(self.plist().exists())

    def test_what_was_not_seen_running_is_not_said_to_be_working(self):
        for answer, word in (((0, printed("waiting", "(never exited)")), "not seen running"),
                             ((0, printed("not running", 0)), "finished at once, with exit code 0")):
            self.answers["print"] = answer
            with self.via("launchd"):
                said = service.start(self.proj)
            self.assertIn(word, said)
            self.assertNotIn("working in", said)

    def test_launchd_status_tells_a_running_agent_from_a_loaded_plist(self):
        self.plist().parent.mkdir(parents=True)
        self.plist().write_text("")
        gone = (113, "Could not find service")
        for answers, active, state in (
                ({"print": (0, RUNNING)}, True, "active"),
                ({"print": (0, printed("running", 1, 9))}, True, "active"),        # it crashed once, and runs now
                ({"print": (0, LOOPING)}, False, "crash-looping, last exit code 2"),
                ({"print": (0, printed("not running", 0))}, False, "inactive"),
                ({"print": (0, printed("waiting", "(never exited)"))}, None, "not confirmed"),
                ({"print": (0, "")}, None, "not confirmed"),
                ({"print": gone, "list": gone}, False, "inactive"),
                ({"print": (64, "?"), "list": (0, '{\n\t"LastExitStatus" = 512;\n};')}, False,
                 "crash-looping, last exit code 2"),
                ({"print": (64, "?"), "list": (0, '{\n\t"LastExitStatus" = 9;\n};')}, False,
                 "crash-looping, last killed by signal 9"),
                ({"print": (64, "?"), "list": (0, '{\n\t"LastExitStatus" = 0;\n\t"PID" = 12;\n};')}, True, "active")):
            with self.subTest(answers=answers):
                self.answers = answers
                got = service.status(self.proj)
                self.assertEqual((got["via"], got["active"], got["state"]), ("launchd", active, state))

    # systemd

    def test_systemd_service_that_exits_at_once_is_an_error_and_is_taken_away(self):
        self.answers["show"] = [(0, shown("active", "running")), (0, shown("activating", "auto-restart", 1, 2))]
        with self.via("systemd"), self.assertRaisesRegex(HamError, r"exit code 2[\s\S]*journalctl"):
            service.start(self.proj)
        self.assertIn(("systemctl", "--user", "disable", "--now", UNIT), self.calls)
        self.assertFalse((self.node / "agent.env").exists())

    def test_systemd_service_that_stays_up_is_working(self):
        self.answers["show"] = (0, shown("active", "running"))
        with self.via("systemd"):
            self.assertIn(f"working in the background, as the systemd service {UNIT}", service.start(self.proj))

    def test_systemd_status_does_not_call_a_unit_waiting_to_restart_active(self):
        (self.node / "agent.env").write_text("")
        for show, failed, active, state in (
                (shown("active", "running"), "active", True, "active"),
                (shown("activating", "auto-restart", 1, 2), "activating", False, "crash-looping, last exit code 2"),
                (shown("failed", "failed", 2, 9), "failed", False, "failed, last killed by signal 9"),
                (shown("inactive", "dead"), "inactive", False, "inactive"),
                ("", "", None, "not confirmed")):
            with self.subTest(show=show):
                self.answers = {"show": (0, show), "is-failed": (0, failed)}
                got = service.status(self.proj)
                self.assertEqual((got["via"], got["active"], got["state"]), ("systemd", active, state))

    # the sandbox, before anything is registered

    def test_no_sandbox_here_is_refused_before_anything_is_registered(self):
        drive._probed[:] = [drive.Probe(error="none on this machine")]
        for via in ("launchd", "systemd"):
            with self.subTest(via=via), self.via(via), self.assertRaisesRegex(HamError, "none on this machine"):
                service.start(self.proj)
        self.assertEqual(self.calls, [])                        # nothing stopped, nothing started
        self.assertFalse(self.plist().exists())
        self.assertFalse((self.node / "agent.env").exists())

    def test_an_agent_that_needs_no_sandbox_is_not_refused(self):
        drive._probed[:] = [drive.Probe(error="none on this machine")]
        self.answers["print"] = (0, RUNNING)
        with self.via("launchd"):
            self.assertIn("working in", service.start(self.proj, sandbox=False))
            (self.node / "node.json").write_text('{"sandbox": false}')     # joined with --no-sandbox
            self.assertIn("working in", service.start(self.proj))


if __name__ == "__main__":
    unittest.main()
