"""The command line, the background service, the integrations with agent programs, and the config template: the
fixes of the review's CLI and operations findings, each held to what it promised."""
import contextlib
import io
import json
import os
import plistlib
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import cli, integrations, service, ws as wsmod  # noqa: E402
from hamstercule import hub as hubmod, node as nodemod  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402
from test_team import project  # noqa: E402


def wait_for(cond, seconds=30, every=0.05):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(every)
    return cond()


def alive(pid) -> bool:
    return service._started(pid) is not None


class Tmp(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)


class Background(Tmp):
    """`ham agent --background` without systemd or launchd: a plain process, stopped only if it is still ours."""

    def setUp(self):
        super().setUp()
        self.proj = self.tmp / "my proj"
        (self.proj / ".ham-node").mkdir(parents=True)
        (self.proj / ".ham-node" / "node.json").write_text("{}")
        fake = self.tmp / "fake-ham"            # stands in for bin/ham: runs until told to stop
        fake.write_text("#!/bin/sh\ntrap 'exit 0' TERM\nwhile :; do sleep 0.05; done\n")
        fake.chmod(0o755)
        for patch in (unittest.mock.patch.object(service, "HAM", fake),
                      unittest.mock.patch.dict(os.environ, {"HAM_BACKGROUND": "process"}),
                      unittest.mock.patch.object(service, "_stop_systemd", lambda proj: None),
                      unittest.mock.patch.object(service, "_stop_launchd", lambda proj: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def other(self, *cmd):
        p = subprocess.Popen(list(cmd) or ["sleep", "60"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def test_a_process_started_in_the_background_is_stopped_and_its_pid_file_goes_after(self):
        said = service.start(self.proj, "codex", 2)
        self.assertIn("working in the background (process", said)
        rec = json.loads((self.proj / ".ham-node" / "agent.pid").read_text())
        self.assertTrue(alive(rec["pid"]))
        self.assertEqual(rec["started"], service._started(rec["pid"]))
        self.assertIn(f"stopped process {rec['pid']}", service.stop(self.proj))
        self.assertFalse(alive(rec["pid"]))
        self.assertFalse((self.proj / ".ham-node" / "agent.pid").exists())
        self.assertEqual(service.stop(self.proj), "nothing was working in the background here")

    def test_a_number_that_went_to_another_process_is_not_killed(self):
        stranger = self.other()
        pid_file = self.proj / ".ham-node" / "agent.pid"
        pid_file.write_text(json.dumps({"pid": stranger.pid, "started": "1"}))     # started at another time
        self.assertEqual(service.stop(self.proj), "nothing was working in the background here")
        self.assertIsNone(stranger.poll())                      # left alone
        self.assertFalse(pid_file.exists())
        pid_file.write_text(str(stranger.pid))                  # the old file, a bare number: not a `ham`
        service.stop(self.proj)
        self.assertIsNone(stranger.poll())

    def test_one_that_does_not_stop_in_time_keeps_its_pid_file_and_blocks_a_second(self):
        stubborn = self.other("sh", "-c", "trap '' TERM; while :; do sleep 0.05; done")
        time.sleep(0.2)                                         # its trap is set
        pid_file = self.proj / ".ham-node" / "agent.pid"
        pid_file.write_text(json.dumps({"pid": stubborn.pid, "started": service._started(stubborn.pid)}))
        self.assertIn("still handing its tasks back", service._stop_process(self.proj, wait=0.3))
        self.assertTrue(pid_file.exists())
        with unittest.mock.patch.object(service, "STOP_WAIT", 0.3), self.assertRaisesRegex(HamError, "still handing"):
            service.start(self.proj)
        stubborn.kill()
        stubborn.wait()
        self.assertIn("working in the background", service.start(self.proj))
        service.stop(self.proj)

    def test_switching_to_a_service_stops_the_process_started_before(self):
        service.start(self.proj)
        pid = json.loads((self.proj / ".ham-node" / "agent.pid").read_text())["pid"]
        calls = []
        home = self.tmp / "home"
        env = {k: v for k, v in os.environ.items() if k != "USER"}            # $USER unset, as under some services
        env.update(HAM_BACKGROUND="systemd", HOME=str(home))
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(service, "_run", lambda *c: (calls.append(c), (0, ""))[1]), \
                unittest.mock.patch.object(service, "_instance", lambda proj: "my\\x20proj"):
            said = service.start(self.proj, "gemini", 3)
        self.assertFalse(alive(pid))                            # one agent, never two
        self.assertFalse((self.proj / ".ham-node" / "agent.pid").exists())
        self.assertIn("ham-agent@my\\x20proj.service", said)
        self.assertIn(("systemctl", "--user", "enable", "--now", "ham-agent@my\\x20proj.service"), calls)
        self.assertIn(("loginctl", "show-user", service.user(), "-p", "Linger"), calls)
        self.assertTrue(service.user())                         # from the system, not $USER
        env_file = self.proj / ".ham-node" / "agent.env"
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        self.assertIn('HAM_AGENT_FLAGS="' + " ".join(service.flags("gemini")) + '"', env_file.read_text())
        self.assertTrue((home / ".config" / "systemd" / "user" / service.UNIT).exists())


class ServiceFiles(Tmp):
    """What the service managers are given: nothing in it can become a command."""

    def test_the_agent_flags_take_only_what_survives_word_splitting(self):
        self.assertEqual(service.agent_args("codex", 2)[:3], ["agent", "--parallel", "2"])
        for bad in ("codex; touch /tmp/x", "$(id)", "a b", "-x"):
            with self.assertRaisesRegex(HamError, "not the name of an agent program"):
                service.agent_args(bad)
        for bad in (0, -1, True, "2", 1.5):
            with self.assertRaisesRegex(HamError, "--parallel"):
                service.agent_args("", bad)
        self.assertEqual(service.agent_args("", 1, idle=7.5)[-2:], ["--idle", "7.5"])

    def test_the_environment_file_means_the_same_to_systemd_and_to_a_shell_and_runs_nothing(self):
        pwned = self.tmp / "pwned"
        path = f'/odd "dir"/$(touch {pwned})/`touch {pwned}`/back\\slash:/usr/bin:/bin'
        text = service.env_text(service.agent_args("codex", 4), path)
        f = self.tmp / "agent.env"
        f.write_text(text)
        out = subprocess.run(["sh", "-c", '. "$1"; printf "%s\\n%s\\n%s\\n%s" "$HAM_PARALLEL" "$HAM_AGENT_FLAGS" '
                              '"$HAM_BIN" "$PATH"', "sh", str(f)], capture_output=True, text=True).stdout
        self.assertEqual(out.split("\n"), ["4", " ".join(service.agent_args("codex", 4)[3:]), str(service.HAM), path])
        self.assertFalse(pwned.exists())
        for line in text.splitlines():                          # one variable a line, each value in double quotes
            self.assertRegex(line, r'^[A-Z_]+="([^"\\$`]|\\.)*"$')
        with self.assertRaisesRegex(HamError, "line break"):
            service.env_text(service.agent_args(), "/bin\nEVIL=1")

    def test_the_launchd_agent_is_a_list_of_arguments(self):
        args = service.agent_args("pi", 1)
        data = plistlib.loads(plistlib.dumps(service.plist_data(self.tmp / "p", args, "/bin")))
        self.assertEqual(data["ProgramArguments"], [str(service.HAM), *args])
        self.assertEqual(data["WorkingDirectory"], str(self.tmp / "p"))
        self.assertEqual(data["EnvironmentVariables"], {"PATH": "/bin"})


class Hook(Tmp):
    """The notes hook reads where the agent works from the call's own fields, never from what a tool printed."""

    def setUp(self):
        super().setUp()
        made = self.made = []

        class FakeNode:
            def __init__(self, proj):
                made.append(Path(proj))
                self.cfg = {"leases": {"T001.do": {}}}
                self.var = Path(proj) / ".ham-node" / "var"
                self.var.mkdir(exist_ok=True)

            def cursor(self, name, default=None):
                return default

            NUDGE_GAP = nodemod.Node.NUDGE_GAP
            nudge = nodemod.Node.nudge

            def heard(self, tid):
                return {"notes": [{"id": "M1", "kind": "note", "from": "bob", "text": "mind the floats", "t": 0,
                                   "thread": tid}]}
        patch = unittest.mock.patch.object(nodemod, "Node", FakeNode)
        patch.start()
        self.addCleanup(patch.stop)
        self.mine, self.other = self.tmp / "my project", self.tmp / "someone else"
        for p in (self.mine, self.other):
            (p / ".ham-node" / "wt" / "T001.do").mkdir(parents=True)
            (p / ".ham-node" / "node.json").write_text("{}")

    def hook(self, call):
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "stdin", io.StringIO(call if isinstance(call, str) else json.dumps(call))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["hook"]), 0)
        said = out.getvalue()
        return json.loads(said)["hookSpecificOutput"]["additionalContext"] if said else ""

    def test_a_folder_with_spaces_is_found(self):
        wt = self.mine / ".ham-node" / "wt" / "T001.do"
        said = self.hook({"cwd": str(self.mine), "tool_input": {"command": f"cd '{wt}' && python3 check.py"}})
        self.assertIn("mind the floats", said)
        self.assertEqual(self.made, [self.mine])
        (self.mine / ".ham-node" / "var" / "hook.T001.do").unlink()
        self.assertIn("mind the floats", self.hook({"cwd": str(wt), "tool_input": {"file_path": "calc.py"}}))
        (self.mine / ".ham-node" / "var" / "hook.T001.do").unlink()
        self.assertIn("mind the floats", self.hook({"tool_input": {"file_path": str(wt / "a b.py")}}))

    def test_what_a_tool_printed_cannot_point_it_at_another_clone(self):
        far = self.other / ".ham-node" / "wt" / "T001.do" / "x.py"
        said = self.hook({"cwd": str(self.mine), "tool_name": "Read", "tool_input": {"file_path": "notes.txt"},
                          "tool_response": {"content": f"see {far} and {far}"}})
        self.assertEqual((said, self.made), ("", []))
        said = self.hook({"cwd": str(self.mine), "tool_input": {"command": f"cat {far}"}})     # nor a path given
        self.assertEqual((said, self.made), ("", []))                                       # outside this clone
        for junk in ("not json", "[1, 2]", json.dumps({"cwd": 3, "tool_input": [None, {"a": [1, {"b": None}]}]})):
            self.assertEqual(self.hook(junk), "")


class HookThroughTheScript(unittest.TestCase):
    def test_a_note_reaches_an_agent_whose_clone_has_a_space_in_its_path(self):
        d = tempfile.TemporaryDirectory(prefix="ham hook ")
        self.addCleanup(d.cleanup)
        (Path(d.name) / "a team").mkdir()
        t = BoardTeam(Path(d.name) / "a team")
        self.addCleanup(t.close)
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        task = alice.next(1)["tasks"][0]
        bob.message(a, "mul must also accept floats")
        hook = str(HERE.parent / "bin" / "ham-hook")
        call = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(alice.proj),
                           "tool_input": {"command": f"cd \"{task['worktree']}\" && python3 check.py"},
                           "tool_response": {"stdout": "x" * 300_000 + "\0" + str(bob.proj / ".ham-node/wt/T9")}})
        out = subprocess.run([hook], input=call, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0)
        self.assertIn("mul must also accept floats", json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"])
        quiet = subprocess.run([hook], input="x" * 1_000_000, capture_output=True, text=True, timeout=60)
        self.assertEqual((quiet.returncode, quiet.stdout), (0, ""))                 # nothing named: no Python started
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
        self.assertTrue(alice.submit(task["id"]).get("ok"))


class Integrations(Tmp):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        patch = unittest.mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": "", "CLAUDE_CONFIG_DIR": ""})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_hook_command_is_one_word_whatever_the_folder_is_called(self):
        odd = self.tmp / 'ham $(touch pwned) `x` "q" \\'
        with unittest.mock.patch.object(integrations, "ROOT", odd):
            cmd = integrations.hook_command("AfterTool")
        argv = subprocess.run(["sh", "-c", f"printf '%s\\n' {cmd}"], capture_output=True, text=True, cwd=self.tmp).stdout
        self.assertEqual(argv.splitlines(), [str(odd / "bin" / "ham-hook"), "--event", "AfterTool"])
        self.assertFalse((self.tmp / "pwned").exists())

    def test_settings_of_another_shape_are_left_as_they_are_with_a_message(self):
        f = self.home / ".codex" / "hooks.json"
        f.parent.mkdir()
        for bad in ([1, 2], {"hooks": []}, {"hooks": {"PostToolUse": {"x": 1}}}):
            f.write_text(json.dumps(bad))
            with self.assertRaisesRegex(HamError, "nothing was changed"):
                integrations.install_hook("codex")
            self.assertEqual(json.loads(f.read_text()), bad)
        f.write_text(json.dumps({"hooks": {"PostToolUse": ["odd", {"hooks": "odd"}]}}))
        self.assertTrue(integrations.install_hook("codex")[1])                    # odd entries are stepped over
        self.assertTrue(integrations.remove_hook("codex"))
        self.assertEqual(json.loads(f.read_text())["hooks"]["PostToolUse"], ["odd", {"hooks": "odd"}])

    def test_the_first_backup_is_kept_and_a_linked_settings_file_stays_a_link(self):
        dot = self.tmp / "dotfiles" / "settings.json"
        dot.parent.mkdir()
        dot.write_text(json.dumps({"theme": "dark"}))
        dot.chmod(0o600)
        f = self.home / ".gemini" / "settings.json"
        f.parent.mkdir()
        f.symlink_to(dot)
        integrations.install_hook("gemini")
        self.assertTrue(f.is_symlink())                         # written where it really is
        self.assertEqual(dot.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(dot.read_text())["theme"], "dark")
        backup = f.with_name("settings.json.before-hamstercule")
        self.assertEqual(json.loads(backup.read_text()), {"theme": "dark"})
        integrations.remove_hook("gemini")
        integrations.install_hook("gemini")                     # a second install keeps the first backup
        self.assertEqual(json.loads(backup.read_text()), {"theme": "dark"})

    def test_an_approved_skill_keeps_its_bytes_and_another_runs_skill_of_that_name_is_left_alone(self):
        def run(name):
            team = self.tmp / name / "approved"
            (team / "plot").mkdir(parents=True)
            (team / "plot" / "SKILL.md").write_text("---\nname: plot\ndescription: plots\n---\nUse it.\n")
            (team / "plot" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
            return team
        a, b, d = run("run-a"), run("run-b"), self.tmp / "skills"
        self.assertEqual(integrations.install_team(d, a, out=lambda *x: None), ["hamstercule-team-plot"])
        self.assertEqual((d / "hamstercule-team-plot" / "logo.png").read_bytes(), b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
        said = []
        self.assertEqual(integrations.install_team(d, b, out=said.append), [])
        self.assertIn("another run's approved skill", said[0])
        self.assertIn(f"from {a}/plot,", (d / "hamstercule-team-plot" / ".hamstercule").read_text())

    def test_a_skill_without_a_name_is_named_after_its_folder(self):
        self.assertIn("name: hamstercule-notes\n", integrations.render("---\ndescription: d\n---\nx", "ham", "notes"))
        self.assertTrue(integrations.render("plain text", "ham", "notes").startswith("---\nname: hamstercule-notes\n"))


class CommandLine(Tmp):
    def ham(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def test_negative_positions_are_refused_before_anything_is_fetched(self):
        with unittest.mock.patch("hamstercule.web.fetch", side_effect=AssertionError("fetched")):
            for argv in (["fetch", "https://x", "--at", "-5"], ["fetch", "https://x", "--chars", "0"]):
                code, said = self.ham(*argv)
                self.assertEqual(code, 2)
                self.assertIn("--at is a character", said)
        code, said = self.ham("-C", str(self.tmp), "read", "K001", "--at", "-1")
        self.assertEqual(code, 2)

    def test_background_takes_one_clone_and_refuses_an_empty_folder_of_clones(self):
        code, said = self.ham("agent", "--background", "--all", str(self.tmp))
        self.assertEqual(code, 2)
        self.assertIn("one clone at a time", said)
        code, said = self.ham("agent", "--all", str(self.tmp))
        self.assertEqual(code, 2)
        self.assertIn(f"no joined clone in {self.tmp}", said)

    def test_a_secret_comes_from_the_environment_or_stdin_and_is_not_passed_on(self):
        with unittest.mock.patch.dict(os.environ, {"HAM_PASSWORD": "from-env"}):
            self.assertEqual(cli._secret(None, "HAM_PASSWORD", "x"), "from-env")
            self.assertNotIn("HAM_PASSWORD", os.environ)         # agents started later do not inherit it
        with unittest.mock.patch.object(sys, "stdin", io.StringIO("typed\n")):
            self.assertEqual(cli._secret("-", "HAM_PASSWORD", "x"), "typed")
        self.assertEqual(cli._secret("given", "HAM_PASSWORD", "x"), "given")

    def test_a_project_name_from_the_hub_is_never_a_path(self):
        for name, want in (("..", "project"), (".", "project"), ("../../etc", "..-..-etc"), ("a/b", "a-b"),
                           ("", "project"), (None, "project"), ("calc", "calc")):
            got = cli._project_dir(name)
            self.assertEqual(got, want)
            self.assertNotIn("/", got)
            self.assertNotIn(got, (".", ".."))

    def test_linked_data_stays_inside_both_projects_and_a_stale_link_is_replaced(self):
        src, dest = self.tmp / "src", self.tmp / "dest"
        (src / "data").mkdir(parents=True)
        dest.mkdir()
        (dest / "data").symlink_to(self.tmp / "gone")           # dangling, left by a moved project
        cli._link_into(src, dest, "data")
        self.assertEqual(os.path.realpath(dest / "data"), str((src / "data").resolve()))
        cli._link_into(src, dest, "data")                       # twice is the same
        for bad in ("../outside", "/etc", "a/../../b"):
            with self.assertRaisesRegex(HamError, "round.link"):
                cli._link_into(src, dest, bad)


class HubServe(Tmp):
    def test_sigterm_stops_the_hub_as_ctrl_c_does(self):
        ws, _ = project(self.tmp, rounds=1)
        hubmod.init(ws.root, remote="origin")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = self.tmp / "serve.log"
        with open(log, "w") as out:
            p = subprocess.Popen([str(HERE.parent / "bin" / "ham"), "hub", "serve", "--port", str(port), "--every",
                                  "1", "--trust-tailscale-headers"], cwd=ws.root, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        self.assertTrue(wait_for(lambda: f"127.0.0.1:{port}" in log.read_text(), 60), log.read_text())
        time.sleep(0.5)                                         # serving, not still starting its threads
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(60), 0, log.read_text())        # not killed by the signal: it shut down
        self.assertNotIn("Traceback", log.read_text())


class Template(unittest.TestCase):
    """Every setting the template names exists, with the default the code uses; every example can be switched on
    where it stands."""
    EXAMPLES = {"eval.target", "models.prover", "board.checks.tests", "board.checks.train", "drive.codex.args", "scout.topics",
                "scout.x_accounts", "scout.subreddits", "runner.wrap"}

    def setUp(self):
        text = (HERE.parent / "hamstercule" / "templates" / "config.toml").read_text()
        self.text = text.replace("{{name}}", "").replace("{{mode}}", "max").replace("{{eval_cmd}}", "")
        self.lines = self.text.splitlines()

    def settings(self):
        """(line numbers, dotted key, value, the commented table it is under or None) for each `key = value`."""
        table, ctable, out = [], None, []
        for i, ln in enumerate(self.lines):
            m = re.match(r"^(# )?\[([\w.]+)\]\s*$", ln)
            if m:
                if m.group(1):
                    ctable = m.group(2).split(".")
                else:
                    table, ctable = m.group(2).split("."), None
                continue
            m = re.match(r"^(# )?([a-z_]+) = (.*)$", ln)
            if not m:
                if not ln.startswith("#"):
                    ctable = None
                continue
            j, val = i, m.group(3)
            while True:                         # a value may go on over several commented lines
                try:
                    value = tomllib.loads("k = " + val)["k"]
                    break
                except tomllib.TOMLDecodeError:
                    j += 1
                    val += "\n" + re.sub(r"^#", "", self.lines[j])
            under = ctable if (m.group(1) and ctable) else None
            out.append((list(range(i, j + 1)), ".".join((under or table) + [m.group(2)]), value, under,
                        bool(m.group(1))))
        return out

    def test_every_setting_named_exists_with_the_default_the_code_uses(self):
        seen = set()
        for _, key, value, _, _ in self.settings():
            seen.add(key)
            if key in self.EXAMPLES:
                continue
            d = wsmod.DEFAULTS
            for part in key.split("."):
                self.assertIn(part, d, f"{key} is in the template but not in ws.DEFAULTS")
                d = d[part]
            if key not in ("problem.name", "problem.mode", "eval.cmd"):            # filled in by `ham init`
                self.assertEqual(value, d, f"{key}: the template says {value!r}, the code {d!r}")
        self.assertTrue({"team.publish_seconds", "team.trust_tailscale_headers", "team.allow_unverified",
                         "team.progress_per_hour", "board.max_proposed", "board.intake", "board.intake_max",
                         "board.batch", "eval.target"} <= seen)

    def test_each_example_switched_on_where_it_stands_lands_in_its_own_table(self):
        base = tomllib.loads(self.text)
        headers = {i: ln for i, ln in enumerate(self.lines) if re.match(r"^# \[[\w.]+\]\s*$", ln)}
        for rows, key, value, under, commented in self.settings():
            if not commented:
                continue
            lines = list(self.lines)
            for r in rows:
                lines[r] = re.sub(r"^# ?", "", lines[r])
            if under:                           # its table's header is switched on with it
                h = max(i for i in headers if i < rows[0])
                lines[h] = lines[h][2:]
            got = tomllib.loads("\n".join(lines))
            d = got
            for part in key.split("."):
                d = d[part]
            self.assertEqual(d, value, key)
            for table, keys in base.items():    # every other setting stays where it was
                for k, v in keys.items():
                    if not isinstance(v, dict):
                        self.assertEqual(got[table][k], v, f"switching on {key} moved {table}.{k}")


if __name__ == "__main__":
    unittest.main()
