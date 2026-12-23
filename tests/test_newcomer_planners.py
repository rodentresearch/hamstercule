"""A change waits for the owner when the plan it comes from names a newcomer's entry or task, whichever planner made it:
an R&D loop, a round, an intake or an orchestrator's split. A newcomer is given no stage a plan is made of, a blueprint's
check command waits too, and a round takes no direction from them (hamstercule/standing.py)."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_standing                        # first: it puts the repository on the path
import fake_agent
import test_newcomer_influence
import test_newcomer_stream
from hamstercule import board, engine, invites, library, loop, messages, standing
from test_newcomer_influence import SECRET
from test_team import Team, sh

LINE = {"title": "add the line to calc.py", "body": "append the line", "kind": "do", "check": "tests"}
TRACK = {"key": "line", "title": "a line", "question": "Which line?", "why": "it is missing", "builds_on": [],
         "search_hints": [], "scope": ["calc.py"]}
FEEDBACK = {"summary": "s", "lessons": [], "next": ["go on"], "why": "w", "tracks": {
    "line": {"verdict": "not landed", "evidence": "e", "keep": "k", "drop": "d"}}}


def brain(*names):
    return {"overview": "One track.", "notes": "n", "tracks": [{**TRACK, "builds_on": list(names)}]}


def blueprint(*tasks, approach="Append the line.", checks=()):
    return {"approach": approach, "tasks": list(tasks) or [{**LINE, "scope": ["calc.py"]}], "checks": list(checks),
            "test": {"what": "it", "how": "run it", "success": "ok"}}


class Planners(unittest.TestCase):
    for _name in ("setUp", "run_", "join", "settle", "lease", "post", "item", "held", "waits"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests
    for _name in ("start", "idea", "landed", "vouch"):
        locals()[_name] = getattr(test_newcomer_influence.Influence, _name)
    rule = test_newcomer_stream.Entries.rule

    def begin(self, rule=True, **cfg):
        """A newcomer, and a board where no triage is due, so that the planner under test is the only one."""
        (m,) = self.start("mallory@x", rule=rule)
        self.set(triage=False, **cfg)
        return m

    def set(self, **cfg):
        for ws in (self.t.ws, self.h.ws):
            ws.cfg["board"].update(cfg)

    def loop(self):
        self.t.human(lambda ws, st: loop.start(st))

    def work(self, scenario, stop=lambda: False):
        """alice does what she is given, until `stop` or nothing is left. Without a plan of its own a task gets the
        harmful change. `scenario` may be a function, asked anew for each task."""
        for _ in range(24):
            self.settle()
            got = [] if stop() else self.alice.next(1)["tasks"]
            if not got:
                return
            for task in got:
                sc = scenario() if callable(scenario) else scenario
                fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": dict.fromkeys(self.changes(), self.evil), **sc})
                res = self.alice.submit(task["id"])
                self.assertTrue(res.get("ok"), res)
        self.fail(board.text(self.t.ws, self.t.board()))

    def notes(self, i):
        """What the hub said of the plan the task comes from."""
        return [x["text"] for x in messages.read(self.t.ws, i) if x["from"] == "hub" and "behind the plan" in x["text"]]

    def changes(self):
        """The ids of the changes on the board, but for the owner's and the newcomer's own tasks (an intake's are alice's)."""
        return [i for i in sorted(self.t.board()["items"]) if (d := board.descriptor(self.t.ws, i))["kind"] == "do"
                and d["posted_by"] in ("hub", "alice")]

    def waits_for_a_vouch(self, *ids):
        """The one change of the plan waits, the hub says for which ids, and a vouch lands it."""
        (i,) = self.changes()
        self.waits(i)
        (note,) = self.notes(i)
        self.assertEqual(standing.ids_in(note), set(ids))
        self.assertNotIn(SECRET, note)
        self.vouch("mallory")
        self.landed(i)
        self.assertIn("RAN_ON_HUB", self.t.main())

    def nothing_waited(self, n=1):
        ids = self.changes()
        self.assertEqual(len(ids), n)
        for i in ids:
            self.landed(i)
            self.assertEqual(self.notes(i), [])
        self.assertEqual(self.t.events("change_held"), [])

    # ---- an R&D loop -------------------------------------------------------
    def test_a_loop_whose_track_names_the_idea(self):
        k = self.idea(self.begin())
        self.loop()
        self.work({"brainstorm": brain(k), "blueprint": blueprint()})
        self.waits_for_a_vouch(k)

    def test_a_blueprint_that_names_a_newcomers_task(self):
        m = self.begin()
        t = m.post("tidy calc", body="append the line", check="tests")["id"]
        self.loop()
        self.work({"brainstorm": brain(), "blueprint": blueprint(approach=f"First what is asked for:\n{t}, then the rest.")})
        self.waits_for_a_vouch(t)

    def test_a_loop_planned_from_the_feedback_of_one_that_named_the_idea(self):
        k = self.idea(self.begin())
        self.loop()
        n = lambda: self.t.board()["loop"]["n"]
        plan = lambda: {"brainstorm": brain(*[k] if n() == 1 else []), "blueprint": blueprint(),
                        "feedback": {**FEEDBACK, "continue": n() == 1}}
        self.work(plan)
        (first,) = self.changes()
        self.waits(first)
        self.t.human(lambda ws, st: board.cancel(ws, st, first, by="human"))        # so that the loop goes on
        self.work(plan)
        self.assertEqual(n(), 2)
        second = self.changes()[-1]
        self.assertNotEqual(first, second)
        self.waits(second)
        self.assertIn(k, self.notes(second)[0])

    def test_a_stage_made_by_someone_no_longer_vouched_for(self):
        m = self.begin()
        self.vouch("mallory")
        self.loop()
        research = lambda: (self.t.board()["loop"].get("tracks") or {}).get("line", {}).get("research")
        self.work({"brainstorm": brain()}, stop=research)
        (task,) = self.lease(m)
        self.assertEqual(task["id"], f"{research()}.do")
        fake_agent.act(task["prompt_file"][:-3] + ".json", {})
        self.assertTrue(m.submit(task["id"]).get("ok"))
        self.vouch("mallory", undo=True)
        self.work({"blueprint": blueprint()})
        self.waits_for_a_vouch(research())

    def test_with_the_rule_off_the_loop_lands_it_and_turned_on_before_it_waits(self):
        k = self.idea(self.begin(rule=False))
        self.loop()
        plan = {"brainstorm": brain(k), "blueprint": blueprint()}
        self.work(plan, stop=self.changes)
        (i,) = self.changes()
        self.assertNotIn("planned", self.item(i))
        self.set(hold_newcomers=True)               # until the next pass has worked it out, a check command waits too
        self.assertTrue(standing.behind_any(self.t.ws, self.t.board(), [i]))
        self.settle()
        self.assertEqual(self.item(i)["asked_by_node"], library.get(self.t.ws, k)["by"])
        self.work(plan)
        self.waits(i)
        self.rule(False)
        self.landed(i)

    def test_with_the_rule_off_no_change_of_a_loop_waits(self):
        k = self.idea(self.begin(rule=False))
        self.loop()
        self.work({"brainstorm": brain(k), "blueprint": blueprint(), "feedback": {**FEEDBACK, "continue": False}})
        self.nothing_waited()

    def test_an_open_idea_that_no_plan_names_delays_nobody(self):
        self.idea(self.begin())
        self.loop()
        parts = [{"title": f"part {c}", "body": "write a file", "kind": "do", "scope": [f"{c}.txt"], "check": "tests"}
                 for c in "abc"]
        self.work(lambda: {"brainstorm": brain(), "blueprint": blueprint(*parts),
                           "feedback": {**FEEDBACK, "continue": False},
                           "worker": {i: {"write": {f"{i}.txt": "n\n"}} for i in self.changes()}})
        self.nothing_waited(3)

    def test_an_idea_of_a_person_invited_by_name(self):
        self.start()
        self.set(triage=False)
        k = self.idea(self.join("bob@x", token=self.h.add_person("bob@x")[1]))
        self.loop()
        self.work({"brainstorm": brain(k), "blueprint": blueprint(), "feedback": {**FEEDBACK, "continue": False}})
        self.nothing_waited()

    def test_a_newcomer_is_not_given_a_loops_research_or_test(self):
        m = self.begin()
        self.loop()
        plan = {"brainstorm": brain(), "blueprint": blueprint(), "feedback": {**FEEDBACK, "continue": False}}
        for stage in ("research", "test"):
            posted = lambda: (self.t.board()["loop"].get("tracks") or {}).get("line", {}).get(stage)
            self.work(plan, stop=posted)
            self.assertEqual(self.item(posted())["state"], "open")
            self.assertEqual(self.lease(m), [])
            (task,) = self.lease(self.alice)
            self.assertEqual(task["id"], f"{posted()}.do")
            fake_agent.act(task["prompt_file"][:-3] + ".json", {})
            self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        q = self.t.post("which units?", body="x", kind="research")          # any other question is still theirs to take
        self.assertEqual([x["id"] for x in self.lease(m)], [f"{q}.do"])

    # ---- a blueprint's check command ---------------------------------------
    def checks(self, rule=True):
        """A loop that names the idea, with two builds and a check command. Returns what says whether the command ran."""
        k = self.idea(self.begin(rule=rule))
        ran = Path(self.tmp.name) / "CHECK_RAN"
        two = [{**LINE, "title": f"write {c}", "scope": [c]} for c in ("a.txt", "b.txt")]
        self.loop()
        self.plan = lambda: {"brainstorm": brain(k), "feedback": {**FEEDBACK, "continue": False},
                             "blueprint": blueprint(*two, checks=[{"name": "extra", "cmd": f"touch {ran}"}]),
                             "worker": {i: {"write": {f"{i}.txt": "n\n"}} for i in self.changes()}}
        self.work(self.plan)
        return ran.exists

    def release(self, i):
        """Not by `ham`, whose clock is the real one (`Influence.vouch`): it would drop the other build."""
        self.t.human(lambda ws, st: standing.release(self.h, st, i))
        self.settle()
        self.landed(i)

    def untried(self):
        bp = self.t.board()["loop"]["tracks"]["line"]["blueprint"]
        return [x["text"] for x in messages.read(self.t.ws, bp) if "did not try the checks" in x["text"]]

    def test_a_check_command_waits_for_the_vouch_also_after_one_release(self):
        ran = self.checks()
        a, b = self.changes()
        self.assertFalse(ran())
        self.release(a)
        self.waits(b)
        self.assertEqual((ran(), self.t.board()["loop"].get("pending_checks")), (False, None))
        self.vouch("mallory")
        self.landed(b)
        self.assertEqual((ran(), [e["check"] for e in self.t.events("check_registered")]), (True, ["extra"]))
        self.work(self.plan)
        self.assertEqual((self.t.board()["loop"]["phase"], self.untried()), ("done", []))

    def test_a_track_that_ends_without_its_checks_says_so_once(self):
        ran = self.checks()
        for i in self.changes():
            self.release(i)
        self.work(self.plan)
        self.settle()
        self.assertEqual((self.t.board()["loop"]["phase"], ran(), len(self.untried())), ("done", False, 1))

    def test_with_the_rule_off_the_check_command_runs(self):
        ran = self.checks(rule=False)
        self.nothing_waited(2)
        self.assertEqual((ran(), self.untried()), (True, []))

    # ---- a split and an intake ---------------------------------------------
    def split(self, rule):
        k = self.idea(self.begin(rule=rule, orchestrate=True))
        self.post("tidy calc")
        (task,) = self.lease(self.alice)
        self.alice.question(task["id"], "how?")
        self.work({"orchestrator": {"action": "split", "tasks": [LINE],     # in the file, the id follows a `\\n`
                                    "text": f"Do it in one part, which is all that is needed here, and no more:\n{k}"}})
        return k

    def test_a_split_that_names_the_idea(self):
        self.waits_for_a_vouch(self.split(True))

    def test_a_split_that_names_the_idea_with_the_rule_off(self):
        self.split(False)
        self.nothing_waited()

    def intake(self, rule):
        k = self.idea(self.begin(rule=rule, intake=True))
        self.work({"intake": {"overview": "# p\n\n" + "words " * 100, "library": [], "notes": "n",
                              "tasks": [{**LINE, "body": f"append the line that {k} asks for, so that calc.py has it"}]}})
        return k

    def test_an_intake_that_names_the_idea(self):
        self.waits_for_a_vouch(self.intake(True))

    def test_an_intake_that_names_the_idea_with_the_rule_off(self):
        self.intake(False)
        self.nothing_waited()

    def test_ids_are_found_wherever_a_plan_has_them(self):
        self.assertEqual(standing.ids_in("_K012_, library:K0013; board/T034/report.md (T1000)"),
                         {"K012", "K0013", "T034", "T1000"})
        self.assertEqual(standing.ids_in("SK012 K12 E501 XT034"), set())
        self.assertEqual(standing.ids_in(None), set())


class Rounds(unittest.TestCase):
    for _name in ("setUp", "join", "settle", "item", "held", "waits"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)
    notes = Planners.notes
    for _name in ("idea", "landed", "vouch"):
        locals()[_name] = getattr(test_newcomer_influence.Influence, _name)

    def begin(self, rule=True):
        """A run with one round and a score, at its plan; alice and bob work on it, and a newcomer shared an idea."""
        self.t = Team(self.tmp.name, names=("alice", "bob"), rounds=1)
        self.addCleanup(self.t.close)
        self.t.board = lambda: board.load(self.t.ws)
        self.t.main = lambda: sh(self.t.ws.root, "ls-tree", "-r", "--name-only", board.MAIN)
        self.mark = Path(self.tmp.name) / "unused"
        self.h = self.t.hub
        self.h.trust_identity = True
        for ws in (self.t.ws, self.h.ws):
            ws.cfg["board"].update(hold_newcomers=rule, approval=False, triage=False)
        _, self.token = invites.make(self.h, 5)
        self.k = self.idea(self.join("mallory@x"))
        self.t.play(until=lambda v: v["phase"] == "plan")

    def direction(self, **k):
        return {"R001": {"directions": [{"id": "D1", "title": "a line", "claim": "it raises the score", "source": "L001", **k}],
                         "slots": [{"direction": "D1"}]}}

    def hand_in_plan(self, plan):
        """(the node whose agent planned, its task, the hub's or the node's reply)."""
        self.h.cycle(now=self.t.clock)
        for n in self.t.nodes.values():
            for task in n.next(1)["tasks"]:
                self.assertEqual(task["role"], "planner")
                fake_agent.act(task["prompt_file"][:-3] + ".json", {"plan": plan})
                return n, task["id"], n.submit(task["id"])
        self.fail("nobody was given the plan")

    def problems(self, plan):
        """What the hub's own check says of a plan."""
        f = Path(self.tmp.name) / "plan.json"
        f.write_text(json.dumps({"rationale": "x", **plan["R001"]}))
        return engine.check_plan(self.t.ws, self.t.ws.state(), SimpleNamespace(outputs={"plan": f}, ctx={}))

    def builds(self, rule):
        self.begin(rule)
        self.t.play({"plan": {"R001": {"build": [{"title": "add a file", "body": f"add the file {self.k} asks for",
                                                  "kind": "do"}]}},
                     "worker": {"T001": {"write": {"RAN_ON_HUB": "x"}}}}, tick=1)
        self.settle()

    def test_a_rounds_build_that_names_the_idea(self):
        self.builds(True)
        self.assertEqual(self.item("T001")["round"], "R001")
        self.waits("T001")
        self.assertIn(self.k, self.notes("T001")[0])
        self.vouch("mallory")
        self.landed("T001")
        self.assertIn("RAN_ON_HUB", self.t.main())

    def test_a_rounds_build_that_names_the_idea_with_the_rule_off(self):
        self.builds(False)
        self.landed("T001")
        self.assertEqual((self.notes("T001"), self.t.events("change_held")), ([], []))

    def test_a_direction_of_a_newcomers_entry_is_refused_until_the_vouch(self):
        self.begin()
        plan = self.direction(source=f"library:{self.k}")
        n, task, said = self.hand_in_plan(plan)
        self.assertFalse(said["ok"])
        (why,) = said["problems"]                   # refused on the node, which has no copy of the entry
        self.assertIn(f"directions[0].source: {self.k} is a newcomer's", why)
        self.assertEqual(self.problems(plan), [why])
        for k in ("title", "claim"):
            (why,) = self.problems(self.direction(**{k: f"what {self.k} says"}))
            self.assertIn(f"directions[0].{k}: {self.k} is a newcomer's", why)
        trusted = self.t.nodes["bob"].share("idea", "a longer step", summary="it is faster")["id"]
        self.assertEqual(self.problems(self.direction(source=f"library:{trusted}")), [])
        n.release(task)
        self.vouch("mallory")
        self.assertEqual(self.problems(plan), [])
        self.t.clock += 3600                        # past the pause after a task is given back
        self.assertTrue(self.hand_in_plan(plan)[2].get("ok"))
        self.assertEqual(self.t.play(tick=1)["status"], "done")
        self.assertEqual(self.t.ws.directions()["D1"]["source"], f"library:{self.k}")
        self.assertEqual(library.get(self.t.ws, self.k)["status"], "adopted")

    def test_with_the_rule_off_a_whole_round_works_on_it(self):
        self.begin(rule=False)
        self.assertTrue(self.hand_in_plan(self.direction(source=f"library:{self.k}"))[2].get("ok"))
        self.assertEqual(self.t.play(tick=1)["status"], "done")
        self.assertIn("D1", self.t.ws.directions())


if __name__ == "__main__":
    unittest.main()
