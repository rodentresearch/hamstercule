"""The status page names the exact model that ran each role and agent, as the agent's own program reported it: the node
tells the hub on its heartbeats and hand-ins, and the hub keeps the latest per node and role in local/node_models.json."""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import drive, httpd  # noqa: E402
from hamstercule.gitio import STATE  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_stream import WS, program  # noqa: E402
from test_team import sh  # noqa: E402

OPUS, HAIKU = "claude-opus-5-6", "claude-haiku-5-5"
INIT = {"type": "system", "subtype": "init", "session_id": "S1", "model": OPUS}


def result(*models):
    return {"type": "result", "subtype": "success", "session_id": "S1", "modelUsage": {m: {} for m in models}}


class Run(unittest.TestCase):
    def test_a_run_names_its_model_as_it_starts_and_with_its_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, told = Path(tmp), []
            fake = program(d, "claude", f"""
sys.stdin.readline()
say({INIT!r})
while not os.path.exists({str(d / 'told')!r}): time.sleep(0.05)
say({result(OPUS, HAIKU)!r})
sys.stdin.read()
""")

            def started(model=None, effort=None, **kw):
                if model:               # the run goes on only once this was told: it was told while it ran
                    told.append((model, effort))
                    (d / "told").touch()
            ran = drive.run_task(WS(d, claude=fake, args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go",
                                 "model": "opus", "effort": "high"}, logs=d / "logs", started=started)
        self.assertIn("T1.do ok", ran)
        self.assertEqual(told, [(OPUS, "high")])
        self.assertEqual((ran.model, ran.ran_model, ran.effort), (None, OPUS, "high"))      # `model` keeps its rule

    def test_a_model_is_never_guessed(self):
        h = drive.harness("claude")
        self.assertEqual(drive.session_model(h, [INIT, result(HAIKU)]), HAIKU)      # what ran, over what was opened
        self.assertEqual(drive.session_model(h, [INIT]), OPUS)
        for evs in ([], [result(OPUS, HAIKU)], [INIT, result("m-1", "m-2")], [INIT, {**INIT, "model": "m-1"}],
                    [INIT, {**INIT, "model": "m-1"}, result(OPUS, "m-1")]):
            self.assertIsNone(drive.session_model(h, evs), evs)


class Page(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        t.hub.ws.cfg["models"].update(worker={"model": "opus", "codex_model": "gpt-6", "effort": "high"})
        self.alice, self.path = t.nodes["alice"], t.ws.p("local", "node_models.json")

    def take(self):
        self.t.post("add mul", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        return self.alice.next(1)["tasks"][0]

    def run_with(self, task, model, effort="high", during=lambda: None, opening=None):
        """The node's own run of a task, by a stand-in for drive.run_task whose program reports `model`."""
        def run(ws, t, **kw):
            if opening:
                kw["started"](model=opening, effort=effort)
            during()
            fake_agent.act(t["prompt_file"][:-3] + ".json")
            ran = drive.Done("ok")
            ran.ran_model, ran.program, ran.effort = model, kw["h"], effort
            return ran
        with unittest.mock.patch.object(drive, "run_task", run), contextlib.redirect_stdout(io.StringIO()):
            self.alice.headless(task)
        res = self.alice.submit(task["id"])
        self.assertTrue(res.get("ok"), res)

    def row(self, role="worker"):
        """(what was asked for, what ran it) of the role's row in the page's Models section."""
        page = httpd.status_html(self.t.hub)
        table = page.split("<section class=card id=models>")[1].split("</section>")[0]
        return re.search(rf"<tr><td><b>{role}</b></td><td>(.*?)</td><td>(.*?)</td></tr>", table).groups()

    def card(self, name="alice"):
        page = httpd.status_html(self.t.hub)
        return next(c for c in page.split("<div class='agent")[1:] if f"<h3>{name} " in c).split("</section>")[0]

    def saved(self):
        return json.loads(self.path.read_text())

    def test_a_workers_model_is_shown_while_it_runs_and_after_and_the_next_run_replaces_it(self):
        t, seen = self.t, []

        def during():
            before = sh(t.ws.root, "rev-parse", STATE)
            self.alice.beat()
            self.assertEqual(sh(t.ws.root, "rev-parse", STATE), before)
            seen.extend((self.row()[1], self.card()))
        self.assertEqual(self.row()[1], "<span class=dim>not reported</span>")
        self.assertIn("model: not reported", self.card())
        self.run_with(self.take(), OPUS, during=during, opening=OPUS)
        for said in seen:
            self.assertIn(OPUS, said)
        self.assertIn(f"model: <span class=id>{OPUS}</span>", seen[1])      # the task it holds
        self.assertEqual(self.saved(), {"alice": {"worker": {"model": OPUS, "program": "claude", "effort": "high",
                                                             "t": t.clock}}})
        self.assertIn("alice", self.row()[1])
        self.assertIn(f"worker <span class=id>{OPUS}</span>", self.card())
        self.assertIn("model: not reported", self.card("bob"))
        s = httpd.status_json(t.hub)
        self.assertEqual(s["members"]["alice"]["models"]["worker"]["model"], OPUS)
        self.assertEqual(next(a for a in s["agents"] if a["name"] == "alice")["models"]["worker"]["model"], OPUS)
        t.clock += 5
        self.run_with(self.take(), HAIKU, effort=None)
        self.assertEqual(self.saved(), {"alice": {"worker": {"model": HAIKU, "program": "claude", "effort": None,
                                                             "t": t.clock}}})
        t.hub._models = None                                    # a hub started again reads it back
        self.assertIn(HAIKU, self.row()[1])
        self.assertNotIn(OPUS, self.row()[1])
        t.hub.cycle(now=t.clock)
        self.assertNotIn("node_models", sh(t.ws.root, "ls-tree", "-r", "--name-only", STATE))

    def test_a_run_that_names_no_model_is_not_reported_and_the_alias_is_only_what_was_asked_for(self):
        self.run_with(self.take(), OPUS)
        self.run_with(self.take(), None)
        asked, ran = self.row()
        self.assertEqual(asked, "claude: opus; codex: gpt-6; effort high")
        self.assertEqual(ran, "<span class=dim>not reported</span>")
        self.assertIn("model: not reported", self.card())
        self.assertNotIn("opus", self.card())
        self.assertIn("the program&#x27;s default", self.row("planner")[0])
        self.t.hub.ws.cfg["models"]["default"] = {"model": "sonnet"}
        self.assertIn("claude: sonnet <span class=dim>(from default)", self.row("planner")[0])

    def test_a_node_of_the_version_before_says_nothing_and_changes_nothing(self):
        task = self.take()
        fake_agent.act(task["prompt_file"][:-3] + ".json")
        self.assertTrue(self.alice.beat()[task["id"]]["ok"])
        self.assertTrue(self.alice.submit(task["id"])["ok"])
        self.assertFalse(self.path.exists())
        self.assertIn("not reported", self.row()[1])

    def test_whatever_a_node_or_the_file_says_the_page_holds(self):
        task, evil = self.take(), "<img src=x onerror=alert(1)>"
        beat = lambda ran: self.assertTrue(self.alice.send("beat", {        # noqa: E731
            "task": task["id"], "lease": self.alice.cfg["leases"][task["id"]]["lease"], "ran": ran})["ok"])
        for ran in ("x", [], {}, {"model": 3, "program": "claude"}, {"model": "", "program": "claude"},
                    {"model": "a\nb", "program": "claude"}, {"model": "x" * 101, "program": "claude"},
                    {"model": "\u202eevil", "program": "claude"}, {"model": "m-1", "program": evil},
                    {"model": "m-1", "program": None}, {"model": {"a": 1}, "program": "claude"}):
            beat(ran)
            self.assertEqual(self.t.hub.node_models(), {}, ran)
        beat({"model": evil, "program": "claude", "effort": [evil], "role": evil})
        self.assertEqual(self.saved()["alice"], {"worker": {"model": evil, "program": "claude", "effort": None,
                                                            "t": self.t.clock}})        # the role is the hub's word
        for where in (self.row()[1], self.card()):
            self.assertIn("&lt;img src=x", where)
            self.assertNotIn("<img", where)
        good = {"model": "m-1", "program": "claude", "effort": None, "t": 1}
        for odd in ("[]", "{", json.dumps({"alice": [1], "bob": {"worker": good, "prover": {**good, "t": "x"},
                                                                 "planner": 1}})):
            self.path.write_text(odd)
            self.t.hub._models = None
            self.assertEqual(self.t.hub.node_models(), {"bob": {"worker": good}} if "bob" in odd else {})
            self.assertIn("<h2>Models</h2>", httpd.status_html(self.t.hub))


if __name__ == "__main__":
    unittest.main()
