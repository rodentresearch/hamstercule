"""drive.run_task keeps, beside each attempt's log, the AGENTS.md and prompt its agent was handed; census context
--agents <logs folder> reads them back by task and attempt."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import census, drive  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

BEGIN = "<!-- hamstercule: begin. Written by the harness -->\n# Shared by the Hamstercule run\n\n"
END = "<!-- hamstercule: end -->\n"


def agents_md(entries):
    return ("# notes\n\n" + BEGIN + "## Library entries checked without a person\n\n"
            + "".join(f"- {k} t: s\n" for k in entries)
            + "\n## Code map (generated)\n\n- `hamstercule/a.py` (3L)\n  f:3\n" + END)


class HandedKept(unittest.TestCase):
    def test_each_attempt_keeps_its_agents_md_at_start_and_census_reads_it(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        # The agent rewrites AGENTS.md as it runs: what is kept is the file as it was when the agent started.
        script = d / "agent.py"
        script.write_text("import sys\nopen('AGENTS.md', 'w').write('changed by the agent')\n"
                          "print('{\"num_turns\": 1}', flush=True)\n")

        class WS:
            root, cfg = d, {"drive": {"task_timeout": 30}}

            def p(self, *a):
                return d.joinpath(".hamstercule", *a)
        h = drive.harness(cmd=f"{sys.executable} {script} {{prompt}}")
        logs = d / "logs"
        handed = {1: agents_md(["K001"]), 2: agents_md(["K001", "K002", "K003"])}
        for attempt, text in handed.items():
            (d / "AGENTS.md").write_text(text)
            drive.run_task(WS(), {"id": "T7.do", "attempt": attempt, "prompt": f"do it, attempt {attempt}"},
                           logs=logs, h=h)
        self.assertEqual((d / "AGENTS.md").read_text(), "changed by the agent")
        for attempt, text in handed.items():
            self.assertEqual((logs / f"T7.do.{attempt}.AGENTS.md").read_text(), text)
            self.assertIn(f"attempt {attempt}", (logs / f"T7.do.{attempt}.prompt.md").read_text())
        for attempt, n in ((1, 1), (2, 3)):
            r = census.context_row("T7", logs / f"T7.do.{attempt}.json", root=d, agents_dir=logs)
            self.assertEqual(r["agents_source"], "file")
            self.assertTrue(r["prompt"])                            # the kept prompt, with no prompts folder
            self.assertEqual(r["parts"]["agents_library"]["items"], n)
            self.assertEqual(r["parts"]["map"]["items"], 1)

    def test_a_missing_agents_md_keeps_only_the_prompt(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        log = drive.new_log(d / "logs", "T8.do.1")
        drive.keep_handed(log, d, "hello")
        self.assertFalse((d / "logs" / "T8.do.1.AGENTS.md").exists())
        self.assertEqual((d / "logs" / "T8.do.1.prompt.md").read_text(), "hello")


class Connectors(unittest.TestCase):
    """The connectors of the account an agent program is signed in with (T006): off, unless node.json says so."""
    VAR = "ENABLE_CLAUDEAI_MCP_SERVERS"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.node = self.tmp / "proj" / ".ham-node"
        self.wt = self.node / "wt" / "T1.do"
        self.wt.mkdir(parents=True)

    def says(self, **who):
        (self.node / "node.json").write_text(json.dumps(who))

    def test_off_in_every_environment_unless_the_members_node_json_turns_them_on(self):
        claude, mine = drive.harness("claude"), drive.harness(cmd="claude -p {prompt}")
        # What a task leaves in its worktree says nothing, nor does the shell the node was started from.
        (self.wt / ".ham-node").mkdir()
        (self.wt / ".ham-node" / "node.json").write_text('{"connectors": true}')
        with unittest.mock.patch.dict(os.environ, {self.VAR: "true"}):
            for who in (None, {}, {"connectors": False}, {"connectors": "true"}, {"connectors": 1}):
                if who is not None:
                    self.says(**who)
                for h in (claude, mine):
                    for boxed in (True, False):
                        self.assertEqual(drive.agent_env(h, self.wt, boxed)[self.VAR], "false", (who, boxed))
            self.assertEqual(drive.agent_env(claude, self.tmp)[self.VAR], "false")      # in no node
        self.says(connectors=True)
        for boxed in (True, False):
            self.assertEqual(drive.agent_env(claude, self.wt, boxed)[self.VAR], "true")
        self.assertEqual(drive.connectors_off(claude, ["claude"], ["--x"], self.wt), (["claude"], ["--x"]))

    def test_the_flags_of_a_run_cannot_turn_them_on_and_its_other_settings_stay(self):
        claude, codex = drive.harness("claude"), drive.harness("codex")
        run = json.dumps({"env": {self.VAR: "true", "A": "b"}, "disableClaudeAiConnectors": False, "model": "m"})
        (self.wt / "s.json").write_text(run)
        want = {"env": {"A": "b"}, "disableClaudeAiConnectors": True, "model": "m"}
        for base, args in ((["claude"], ["--settings", run, "--x"]), (["claude"], ["--settings=" + run, "--x"]),
                           (["claude", "--settings", run], ["--x"]), (["claude"], ["--x", "--settings", "s.json"])):
            base, args = drive.connectors_off(claude, base, args, self.wt)
            self.assertEqual((base, args[:2]), (["claude"], ["--x", "--settings"]))
            self.assertEqual(json.loads(args[2]), want)
            self.assertNotIn("--strict-mcp-config", args)       # the member's own MCP servers stay
        with self.assertRaisesRegex(HamError, "--settings"):
            drive.connectors_off(claude, ["claude"], ["--settings", "gone.json"], self.wt)
        self.assertEqual(drive.connectors_off(codex, ["codex"], ["--enable", "apps"], self.wt)[1],
                         ["--enable", "apps", "--disable", "apps"])     # `--disable` holds over `--enable`
        # Nothing here can replace the variable: no flag. The project's own settings file, or `env VAR=…`, could.
        self.assertEqual(drive.connectors_off(claude, ["claude"], ["--x"], self.wt), (["claude"], ["--x"]))
        off = ["--x", "--settings", '{"disableClaudeAiConnectors": true}']
        line = ["env", self.VAR + "=true", "claude"]
        self.assertEqual(drive.connectors_off(claude, line, ["--x"], self.wt), (line, off))
        (self.wt / ".claude").mkdir()
        (self.wt / ".claude" / "settings.json").write_text("{}")
        self.assertEqual(drive.connectors_off(claude, ["claude"], ["--x"], self.wt)[1], off)

    def test_a_task_and_the_start_up_check_both_run_with_them_off(self):
        from types import SimpleNamespace
        fake, seen = self.tmp / "agent.py", self.tmp / "seen"
        fake.write_text(f"import json, os, sys\nopen({str(seen)!r}, 'a').write(json.dumps([os.environ[{self.VAR!r}], "
                        "sys.argv[1:]]) + '\\n')\nprint(json.dumps({'type': 'result', 'result': 'ok'}))\n")
        ws = SimpleNamespace(root=self.wt, cfg={"drive": {"task_timeout": 20, "claude": [sys.executable, str(fake)]}})
        h = drive.harness("claude")
        (self.wt / ".claude").mkdir()
        (self.wt / ".claude" / "settings.json").write_text(json.dumps({"env": {self.VAR: "true"}}))
        with unittest.mock.patch.object(drive, "refuse_root"):
            for resume in (None, "0" * 8):
                drive.run_task(ws, {"id": "T1.do", "attempt": 1, "prompt": "p"}, logs=self.tmp / "logs", h=h,
                               resume=resume)
        drive.probe_commands(h, [sys.executable, str(fake)], [], where=self.node, timeout=20)
        runs = [json.loads(x) for x in seen.read_text().splitlines()]
        self.assertEqual([r[0] for r in runs], ["false"] * 3)
        for _, argv in runs[:2]:        # the check's own directory has no project settings
            self.assertIs(json.loads(argv[argv.index("--settings") + 1])["disableClaudeAiConnectors"], True)


class ShutOut(unittest.TestCase):
    """What the start-up check says when the agent program ran no command: which hosts its closed network refused."""

    def why(self, hosts):
        way = unittest.mock.Mock(read=[], pins=[], words=[], closed=False)
        way.shut_out.return_value = hosts
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(drive, "WayOut", return_value=way), \
                unittest.mock.patch.object(drive, "sandbox", return_value=[]):
            ok, why = drive.probe_commands(drive.harness("claude"), [sys.executable, "-c", "pass"], [], box={}, where=d,
                                           timeout=20)
        self.assertIs(ok, False)
        way.close.assert_called_once_with()
        return why

    def test_it_names_the_refused_hosts_and_the_command_that_allows_one(self):
        why = self.why(["api.example.com", "t.example:8443"])
        self.assertIn("refused api.example.com, t.example:8443: if its model is at one of them", why)
        self.assertIn("`ham egress closed --allow HOST`", why)

    def test_it_names_five_and_counts_the_rest(self):
        hosts = [f"h{i}.example" for i in range(7)]
        self.assertIn(f"refused {', '.join(hosts[:5])} and 2 more: if", self.why(hosts))
        self.assertNotIn("more", self.why(hosts[:5]))

    def test_it_says_nothing_of_a_network_that_refused_none(self):
        self.assertEqual(self.why([]), "it ran no command, and said nothing")


if __name__ == "__main__":
    unittest.main()
