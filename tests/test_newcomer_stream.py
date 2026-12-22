"""A newcomer's library entries wait for the owner: no event stream, planner's digest, INDEX.md or clone has them, a
triage alone uses them, and a vouch or a confirm lets them in (hamstercule/standing.py)."""
import subprocess
import unittest
import unittest.mock
from pathlib import Path

import test_standing                        # first: it puts the repository on the path
import fake_agent
import test_newcomer_influence          # not its classes: their tests would run here again
from hamstercule import board, library, loop, mcp, messages, render, standing
from hamstercule import hub as hubmod
from test_newcomer_influence import SECRET
from test_team import sh

PLACES = ("news", "stream", "everything", "index", "digest", "state", "log")


class Entries(unittest.TestCase):
    for _name in ("setUp", "run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "waits", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests
    for _name in ("start", "idea", "triage", "does", "landed", "vouch"):
        locals()[_name] = getattr(test_newcomer_influence.Influence, _name)

    def rule(self, on):
        self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = on
        self.settle()

    def places(self, word=SECRET):
        """Where the hub puts an entry before others unasked, and whether `word` is there. News is since the last look."""
        ws = self.t.ws
        state = subprocess.run(["git", "-C", str(self.t.remote), "grep", "-l", word, "ham/state"],
                               capture_output=True, text=True).stdout
        got = {"news": mcp.news(self.h, "alice"), "stream": str(self.h.stream("alice", 0)),
               "everything": str(self.h.stream("alice", 0, everything=True)),
               "index": ws.p("library", "INDEX.md").read_text(), "digest": render.digest(ws, ws.state()),
               "log": ws.p("events.jsonl").read_text()}
        return {**{k: word in v for k, v in got.items()}, "state": bool(state)}

    def index(self):
        return self.t.ws.p("library", "INDEX.md").read_text()

    def told(self):
        return [m["text"] for m in messages.read(self.t.ws, "to-maintainers") if m["from"] == "hub" and m["text"].startswith("Library entry")]

    def shared(self, k):
        return sum(e["id"] == k for e in self.t.events("shared"))

    def published(self):
        return [p.rsplit("/", 1)[1] for p in sh(self.t.remote, "ls-tree", "-r", "--name-only", "ham/state").split()
                if "/library/" in p]

    def begin(self, **kw):
        (m,) = self.start("mallory@x", **kw)
        mcp.news(self.h, "alice")                           # the first call only sets where her news starts
        return m

    # ---- what the hub pushes -----------------------------------------------
    def test_no_place_has_it_until_a_vouch_and_an_undo_takes_it_back(self):
        m = self.begin()
        k = m.share("idea", f"{SECRET} title", summary=f"{SECRET} summary", text=f"{SECRET} text")["id"]
        self.settle()
        self.assertEqual(self.places(), dict.fromkeys(PLACES, False))
        self.assertEqual([(e["id"], e["what"], e["node"]) for e in self.t.events("entry_held")], [(k, "idea", m.cfg["name"])])
        self.assertIn(f"library entry {k} waits for you", hubmod.log_line(self.t.events("entry_held")[0]))
        self.vouch("mallory")
        self.assertEqual(self.places(), dict.fromkeys(PLACES, True))
        self.settle()
        self.assertEqual((self.shared(k), self.published()), (1, ["INDEX.md", f"{k}.json", f"{k}.md", "withheld.json"]))
        self.assertEqual(self.t.ws.read_json(self.t.ws.p("library", "withheld.json")), [])
        self.vouch("mallory", undo=True)
        got = self.places()
        self.assertEqual({x: got[x] for x in PLACES[:5]}, dict.fromkeys(PLACES[:5], False))
        self.assertEqual(self.published(), ["INDEX.md", "withheld.json"])           # the history keeps what was out
        self.assertIn(SECRET, sh(self.t.remote, "log", "-p", "ham/state", "--", f".hamstercule/library/{k}.md"))

    def test_with_the_rule_off_every_place_has_it_and_turned_on_later_they_do_not(self):
        m = self.begin(rule=False)
        k = self.idea(m, f"{SECRET} title")
        self.settle()
        self.assertEqual(self.places(), dict.fromkeys(PLACES, True))
        self.assertEqual((self.told(), self.t.events("entry_held")), ([], []))
        self.rule(True)
        self.assertEqual([self.places()[x] for x in ("stream", "everything", "index", "digest")], [False] * 4)
        self.assertNotIn(f"{k}.json", self.published())
        self.rule(False)
        self.assertEqual([self.places()[x] for x in ("stream", "everything", "index", "digest")], [True] * 4)
        self.assertIn(f"{k}.json", self.published())

    def test_a_vouch_before_the_next_sweep_announces_it_all_the_same(self):
        m = self.begin()
        with unittest.mock.patch.object(self.h, "advance"):
            k = self.idea(m, f"{SECRET} title")
        self.vouch("mallory")
        self.assertEqual((self.shared(k), SECRET in self.index()), (1, True))

    def test_the_withheld_set_is_worked_out_only_for_a_stream_with_an_entry_in_it(self):
        m = self.begin()
        self.post()
        with unittest.mock.patch.object(standing, "withheld", side_effect=AssertionError):
            self.h.stream("alice", 0, everything=True)
        self.vouch("mallory")
        with unittest.mock.patch.object(library, "entries", side_effect=AssertionError):    # no newcomer: nothing is read
            self.assertEqual((standing.withheld(self.t.ws), standing.from_strangers(self.t.ws)), (set(), {}))

    # ---- the owner ---------------------------------------------------------
    def test_the_maintainers_get_one_note_a_person_without_the_words(self):
        m, eve = self.start("mallory@x", "eve@x")
        k = self.idea(m, f"{SECRET} one")
        self.settle()
        self.idea(m, f"{SECRET} two")
        self.settle()
        (note,) = self.told()
        for want in (m.cfg["name"], f"`ham read {k}`", "ham hub vouch mallory", f"ham library confirm {k}"):
            self.assertIn(want, note)
        self.idea(eve, f"{SECRET} three")
        self.settle()
        self.assertEqual((len(self.told()), SECRET in str(self.told())), (2, False))
        self.assertIn(SECRET, self.ham("read", k))
        self.assertIn(f"{SECRET} one", self.ham("library"))

    def test_an_error_halfway_is_done_again(self):
        m = self.begin()
        with unittest.mock.patch.object(standing, "_tell", side_effect=OSError("disk full")):
            self.idea(m)
            self.settle()
        self.assertEqual(self.told(), [])
        self.settle()
        self.assertEqual(len(self.told()), 1)

    def test_one_confirmed_entry_is_let_in_and_the_others_stay(self):
        m = self.begin()
        a, b = self.idea(m, "ANVIL a line"), self.idea(m, "BARREL another line")
        self.settle()
        self.ham("library", "confirm", a)
        self.assertEqual((self.places("ANVIL"), self.places("BARREL")),
                         (dict.fromkeys(PLACES, True), dict.fromkeys(PLACES, False)))
        self.assertEqual((self.shared(a), standing.withheld(self.t.ws)), (1, {b}))
        self.ham("library", "confirm", a, "--undo")
        self.assertEqual((standing.withheld(self.t.ws), "ANVIL" in self.index()), ({a, b}, False))

    def test_people_invited_by_name_are_untouched(self):
        self.begin()
        _, code, _ = self.h.add_person("bob@x.com")
        bob = self.join("bob@x.com", code)
        k = self.idea(bob, f"{SECRET} title")
        self.settle()
        self.assertEqual(self.places(), dict.fromkeys(PLACES, True))
        self.assertEqual((self.shared(k), self.told(), self.t.events("entry_held")), (1, [], []))

    # ---- under another name --------------------------------------------------
    def kept(self, k, by, m):
        """An entry in somebody else's name is withheld for m's words, and in no place."""
        e = library.get(self.t.ws, k)
        self.assertEqual((e["by"], m.cfg["name"] in e["behind"]), (by, True))
        self.assertEqual(standing.from_strangers(self.t.ws)[k], {m.cfg["name"]})
        self.settle()
        self.assertNotIn(k, self.index())
        self.assertNotIn(f"{k}.json", self.published())
        self.assertEqual(self.shared(k), 0)
        self.assertEqual((len(self.told()), SECRET in str(self.told())), (1, False))

    def made_of(self, k, m):
        """A task a triage makes of it waits, and lands after a vouch."""
        self.idea(self.alice, "so that a triage is due")
        (a,) = self.triage(k)
        self.assertEqual(self.item(a)["asked_by_node"], m.cfg["name"])
        self.assertIn(k, str(messages.read(self.t.ws, a)))
        self.does(a)
        self.waits(a)
        self.vouch("mallory")
        self.landed(a)

    def test_a_trusted_agents_answer_to_a_newcomers_question(self):
        m = self.begin()
        q = test_standing.approved(self, m.post(f"{SECRET} which line does calc.py lack?", body="x", kind="research")["id"])
        self.does(q)
        k = self.item(q)["finding"]
        self.kept(k, "alice", m)
        self.made_of(k, m)

    def test_a_newcomers_task_the_hub_canceled(self):
        m = self.begin()
        q = m.post(f"{SECRET} one more line", body=SECRET, check="tests")["id"]
        self.t.human(lambda ws, st: board.give_up(ws, st, q, self.t.clock, "stuck"))
        k = library.entries(self.t.ws)[-1]["id"]
        self.kept(k, "hub", m)
        self.made_of(k, m)

    def test_a_pitfall_with_the_title_of_a_newcomers_task(self):
        m = self.begin()
        i = test_standing.approved(self, m.post(f"{SECRET} tidy calc", body="x", check="tests")["id"])
        self.hand_in(self.alice, {i: {"write": {"BROKEN": "x\n"}}})
        self.ham("task", "release", i, "--commit", self.item(i)["sub"])
        (e,) = library.entries(self.t.ws)
        self.assertEqual((e["kind"], SECRET in e["title"]), (library.LESSON, True))
        self.kept(e["id"], "hub", m)
        self.assertEqual(library.pick(self.t.ws, "tidy calc", 5), [])
        self.vouch("mallory")
        self.assertEqual((library.pick(self.t.ws, "tidy calc", 5), self.shared(e["id"])), ([e["id"]], 0))

    def test_a_scouts_find_that_names_a_withheld_entry(self):
        m = self.begin()
        self.t.ws.cfg["board"]["triage"] = self.h.ws.cfg["board"]["triage"] = False
        k = m.share("idea", "a line for calc.py", summary=SECRET, links=["https://example.org/a"])["id"]
        self.settle()
        find = {"kind": "idea", "title": "one more line", "summary": "calc.py would be tidier with one more line, says a page",
                "links": ["https://example.org/a"]}         # the same page: her copy of the library cannot tell her
        other = {**find, "title": "seen elsewhere", "summary": f"{find['summary']} and {k}", "links": ["https://example.org/b"]}
        for cfg in (self.t.ws.cfg, self.h.ws.cfg):
            cfg["scout"].update(every_hours=1, topics=["calc"])
        self.t.clock += 7200
        (task,) = self.lease(self.alice)
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"scout": {"finds": [find, other], "notes": "n",
                                                                      "searched": [{"command": "x", "items": 1}]}})
        self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        free, named = [e["id"] for e in library.entries(self.t.ws) if e["by"] == "alice"]
        self.kept(named, "alice", m)
        self.assertIn(free, self.index())

    # ---- who plans ---------------------------------------------------------
    def test_a_node_accepts_a_withheld_id_in_a_triage(self):
        m = self.begin()
        a, b = self.idea(m, "a line for calc.py"), self.idea(m, "another one")
        self.settle()
        (task,) = self.lease(self.alice)
        wt = Path(task["prompt_file"]).parents[2]
        self.assertFalse((wt / ".hamstercule/library" / f"{a}.json").exists())
        x = {"title": "add the line to calc.py", "body": "x", "kind": "do", "check": "tests"}
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"steward": {
            "tasks": [{**x, "source": a}], "close": [{"id": b, "why": "the same"}], "notes": "n"}})
        self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        self.settle()
        self.assertEqual([library.get(self.t.ws, k)["status"] for k in (a, b)], ["adopted", "resolved"])

    def test_who_holds_a_planning_task_is_refused_the_entry_and_else_gets_it(self):
        m = self.begin()
        k = m.share("idea", "calc line", summary=f"{SECRET} calc line", text=f"calc line {SECRET}")["id"]
        for i in range(6):
            self.alice.share("note", f"calc line {'abcdef'[i] * 6}", summary="a much longer summary that says calc once")
        recall = lambda: mcp.tool_recall(self.h, "alice", "calc line")["found"]
        read = lambda: mcp.tool_library_read(self.h, "alice", k)["text"]
        given = lambda: (len(recall()), SECRET in str(recall()), SECRET in read())
        self.assertEqual(given(), (5, True, True))
        (task,) = self.lease(self.alice)
        self.assertEqual((task["role"], given()), ("steward", (5, True, True)))
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"steward": {"tasks": [], "notes": "none"}})
        self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        for cfg in (self.t.ws.cfg, self.h.ws.cfg):
            cfg["board"]["triage"] = False
        self.t.human(lambda ws, st: loop.start(st))
        (task,) = self.lease(self.alice)
        self.assertEqual(task["role"], "brainstormer")
        self.assertEqual((len(recall()), SECRET in str(recall())), (5, False))
        with self.assertRaisesRegex(mcp.ToolError, "newcomer's.*planning task"):
            read()
        self.assertIn(SECRET, mcp.tool_library_read(self.h, m.cfg["name"], k)["text"])      # it is alice who plans
        self.ham("library", "confirm", k)
        self.assertEqual(given(), (5, True, True))

    def test_which_leases_plan(self):
        for rec, d, want in (({"role": "planner"}, None, True), ({"role": "prover"}, None, False),
                             ({"role": "steward"}, {"kind": "triage"}, False), ({"role": "worker"}, {"kind": "do"}, False),
                             ({"role": "worker"}, {"loop": {"stage": "research"}}, True),
                             ({"role": "worker"}, {"loop": {"stage": "build"}}, False)):
            self.assertEqual(standing.plans(rec, d), want, (rec, d))


if __name__ == "__main__":
    unittest.main()
