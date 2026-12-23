"""Blind pairs and revisits: slots of an ordinary round that work from a bare start (engine.independent)."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import test_team  # noqa: E402
from hamstercule import codemap, engine, hub as hubmod, instructions, library, skills  # noqa: E402
from hamstercule.node import Node  # noqa: E402
from test_codemap import make, package  # noqa: E402
from test_rounds import make_repo, run  # noqa: E402

PROVING = lambda r: lambda v: v["round"] == r and v["phase"] == "prove"     # noqa: E731


class Blind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def repo(self, **percent):
        ws = make_repo(self.tmp.name, rounds=3)
        ws.cfg["round"].update(percent)
        return ws

    def prompt(self, ws, tid):
        return ws.p("prompts", f"{tid}.md").read_text()

    def test_off_by_default(self):
        ws = self.repo()
        run(ws, until=PROVING(1))
        slots = engine.slots(ws, 1)
        self.assertEqual([s["direction"] for s in slots], ["D1", "D3", "D2"])
        self.assertEqual({s["mode"] for s in slots}, {"explore"})
        self.assertFalse(any("blind_pair" in s or "revisit_of" in s for s in slots))
        self.assertFalse(any("blind" in rec or "pair" in rec for rec in ws.state()["tasks"].values()))

    def test_a_pair_reuses_two_slots_and_neither_hears_of_the_other(self):
        ws, same = self.repo(blind_pair_percent=100), "local search: halve the step"
        run(ws, until=PROVING(1))
        slots, st = engine.slots(ws, 1), ws.state()
        self.assertEqual([s["direction"] for s in slots], ["D1", "D3", "D3"])
        self.assertEqual([bool(s.get("blind_pair")) for s in slots], [False, True, True])
        self.assertEqual({(s["mode"], s["base"], s["note"]) for s in slots[1:]}, {("control", None, "")})
        self.assertEqual(st["tasks"]["R001.prove.P3"]["pair"], "R001.prove.P2")
        self.assertIn("-38", self.prompt(ws, "R001.prove.P1"))
        for tid in ("R001.prove.P2", "R001.prove.P3"):
            text = self.prompt(ws, tid)
            self.assertIn("This slot is a control", text)
            for hint in ("-38", "second line", "champion's work"):
                self.assertNotIn(hint, text)
            free, said = engine.reserve(ws, st, tid, same, 1)
            self.assertTrue(free)
            self.assertNotIn("P2", said)
            self.assertNotIn("approach", st["tasks"][tid])
        self.assertTrue(engine.reserve(ws, st, "R001.prove.P1", same, 2)[0])
        run(ws, {"approach": {"R001.P2": same, "R001.P3": same}}, until=lambda v: v["round"] == 2)
        by = {e["slot"]: e for e in ws.record()}
        self.assertEqual([by[p].get("blind_pair") for p in ("P1", "P2", "P3")], [None, True, True])
        self.assertEqual({by[p]["approach"] for p in ("P2", "P3")}, {same})
        self.assertEqual([ws.state()["issued"][f"R001.prove.{p}"] for p in ("P1", "P2", "P3")], [1, 1, 1])

    def independent(self, ws, asked, **st):
        begin = [{"mode": "refine", "base": None, "also": []} for _ in asked]
        dirs = {f"D{n}": {"title": f"line {n}", "claim": "it works", "status": "open"} for n in range(1, 5)}
        dirs["D4"]["status"] = "parked"
        engine.independent(ws, {"created": 1, "round": 2, **st}, asked, begin, dirs)
        return asked, begin

    def test_what_is_left_alone(self):
        ws = self.repo(blind_pair_percent=100, revisit_percent=100)
        for slot, did, status in (("P1", "D1", "accepted"), ("P2", "D4", "rejected")):      # D4 is parked
            ws.append_jsonl(ws.p("record.jsonl"), {"round": 1, "slot": slot, "direction": did, "status": status})
        for plan in ([{"direction": "D1"}, {"direction": "D2"}],                            # D2 is the only new one
                     [{"direction": "D2"}, {"direction": "D1", "from": "R001/P2"}],         # pinned by the plan
                     [{"direction": "D1"}]):
            asked, begin = self.independent(ws, [dict(s) for s in plan])
            self.assertEqual(asked, plan)
            self.assertEqual({b["mode"] for b in begin}, {"refine"})
        ws.cfg["round"]["control"] = "independent"
        plan = [{"direction": "D2"}, {"direction": "D3"}]
        self.assertEqual(self.independent(ws, [dict(s) for s in plan])[0], plan)

    def test_a_revisit_spends_one_slot_on_an_open_direction_that_failed(self):
        ws = self.repo(revisit_percent=100)
        run(ws, {"prover": {"R001.P3": "regress"}}, until=lambda v: v["round"] == 2)
        old = next(e for e in ws.record() if e["slot"] == "P3")
        self.assertEqual((old["status"], old["direction"]), ("scored", "D2"))
        ws.append_jsonl(ws.p("record.jsonl"), {**old, "family": "acme"})
        run(ws, until=PROVING(2))
        slots = engine.slots(ws, 2)
        self.assertEqual([(s["direction"], s.get("revisit_of")) for s in slots], [("D1", None), ("D2", "R001/P3")])
        self.assertEqual((slots[1]["mode"], slots[1]["base"]), ("control", None))
        self.assertEqual(ws.state()["tasks"]["R002.prove.P2"]["avoid_family"], "acme")
        text = self.prompt(ws, "R002.prove.P2")
        for hint in ("R001/P3", "familyR001P3", "Quote the output of ham score"):
            self.assertNotIn(hint, text)
        run(ws, {"approach": {"R002.P2": old["approach"]}}, until=lambda v: v["round"] == 3)
        new = next(e for e in ws.record() if (e["round"], e["slot"]) == (2, "P2"))
        self.assertEqual((new["revisit_of"], new["approach"]), ("R001/P3", old["approach"]))
        self.assertIn("revisits the direction of R001/P3", ws.p("record.md").read_text())

    def test_the_second_of_a_pair_waits_a_moment_for_another_family(self):
        t = test_team.Team(self.tmp.name, names=("alice", "bob", "carol", "dave"), rounds=1)
        self.addCleanup(t.close)
        t.hub.ws.cfg["round"]["blind_pair_percent"] = 100
        # dave sits this out: `until` is asked once per pass over the nodes, and a fourth one would do P1 in this pass
        t.play(until=lambda v: v["phase"] == "prove", nodes=[t.nodes[n] for n in ("alice", "bob", "carol")])
        team = t.hub.team()
        for name, m in team["members"].items():
            m["family"] = "other" if name == "carol" else "same"
        t.hub.save_team(team)

        def want(node):
            got = t.hub.handle([{"proto": hubmod.PROTO, "node": node, "seq": 0, "type": "want", "body": {}}], now=t.clock)
            return [x["task"] for x in got[0]["leases"]]
        self.assertEqual((want("alice"), want("bob")), (["R001.prove.P1"], ["R001.prove.P2"]))
        self.assertEqual(want("dave"), [])                      # carol, of another family, is around
        t.clock += t.hub.cfg("spread_seconds") + 1
        self.assertEqual(want("dave"), ["R001.prove.P3"])       # she did not come: anyone may have it
        tasks = t.ws.state()["tasks"]        # the lease table is kept apart from state.json
        self.assertEqual(tasks["R001.prove.P2"]["base"], tasks["R001.prove.P3"]["base"])


RULES = "# Project rules\n\nKeep score.py free of imports.\n"
TRUSTED = ("halving the step reaches minus nine", "warm starts beat cold ones", "restarts are worth their cost",
           "sweep-the-step")             # a ledger finding, a confirmed and a verified library entry, a skill
STANDING = "Never trust a single seed again"
POINTERS = ("ham recall", "ask-peer", "library index", "Shared by the Hamstercule run")


def research(ws):
    """What a run knows after some rounds, one of each kind."""
    found, warm, restarts, name = TRUSTED
    ws.append_jsonl(ws.p("ledger.jsonl"), {"id": "E001", "kind": "fact", "statement": found, "claim_type": "checked"})
    library.confirm(ws, library.share(ws, "finding", warm, summary="seen in round 1")["id"], "tester", 1, "ran it")
    library.share(ws, "finding", restarts, summary="seen in round 1", origin={"family": "acme"}, reviewed_by="bob",
                  reviewed_family="other")
    skills.propose(ws, {"SKILL.md": f"---\nname: {name}\ndescription: how round 1 did it\n---\n\nSweep.\n"},
                   "alice", "alice", 1)
    skills.approve(ws, name, "tester", 1)
    ws.p("standing").mkdir(exist_ok=True)
    ws.p("standing", "prover.md").write_text(f"- {STANDING}\n")


def with_rules(tmp, **cfg):
    """A project with instructions of its own, and enough code for a code map."""
    ws, remote = test_team.project(tmp, **cfg)
    for rel, text in {**package(), "AGENTS.md": RULES}.items():
        (ws.root / rel).parent.mkdir(exist_ok=True)
        (ws.root / rel).write_text(text)
    test_team.sh(ws.root, "add", "AGENTS.md", "pkg")
    test_team.sh(ws.root, "commit", "-qm", "rules and code")
    test_team.sh(ws.root, "push", "-q", "origin", "main")
    return ws, remote


class SharedInstructions(unittest.TestCase):
    """The instructions files the harness writes into a blind task's worktree hold nothing the run has found."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def files(self, wt):
        return {f: (Path(wt) / f).read_text() for f in instructions.FILES if (Path(wt) / f).exists()}

    def assert_blind(self, wt):
        files = self.files(wt)
        for name, text in files.items():
            for words in (*TRUSTED, STANDING, *POINTERS, "E001", "K001", "K002"):
                self.assertNotIn(words, text, name)
        return files

    def assert_told(self, wt):
        agents = self.files(wt)["AGENTS.md"]
        for words in (*TRUSTED, *POINTERS, "E001", "K001", "K002"):
            self.assertIn(words, agents)
        return agents

    # ---- instructions.py
    def test_the_section_of_a_blind_task_keeps_the_map_and_the_projects_own_rules(self):
        ws = make_repo(self.tmp.name)
        research(ws)
        for blind in (False, True):
            wt = make(Path(self.tmp.name) / f"wt-{blind}", {**package(), "AGENTS.md": RULES})
            self.assertEqual(sorted(instructions.write(wt, ws, blind=blind)), sorted(instructions.FILES))
            agents = (self.assert_blind(wt)["AGENTS.md"] if blind else self.assert_told(wt))
            self.assertTrue(agents.startswith(RULES))
            self.assertIn(codemap.HEADER, agents)
            self.assertIn("## Managing your context", agents)
            self.assertEqual(instructions.unchanged(wt, "HEAD"), set(instructions.FILES))    # none is handed in

    def test_a_blind_task_in_a_small_repository_gets_no_section_at_all(self):
        ws = make_repo(self.tmp.name)
        research(ws)
        wt = make(Path(self.tmp.name) / "wt", {"a.py": "x = 1\n", "AGENTS.md": RULES})
        self.assertEqual(instructions.section(ws, wt=wt, with_skill=True, blind=True), "")
        self.assertEqual(instructions.write(wt, ws, blind=True), [])
        self.assertEqual(self.files(wt), {"AGENTS.md": RULES})
        self.assertIn("AGENTS.md", instructions.write(wt, ws))
        self.assert_told(wt)

    # ---- node.py
    def test_which_tasks_are_blind(self):
        def blind(role="prover", slot=None, lease=None, rec=None):
            return Node.blind(lease or {}, SimpleNamespace(role=role, ctx={"slot": slot} if slot else {}), rec)
        for yes in ({"lease": {"blind": True}}, {"rec": {"blind": True}}, {"slot": {"blind_pair": True}},
                    {"slot": {"revisit_of": "R001/P3"}}, {"slot": {"mode": "control"}}):
            self.assertIs(blind(**yes), True, yes)
        for no in ({}, {"rec": {}}, {"slot": {"mode": "explore"}}, {"role": "worker", "rec": {"item": "T001"}},
                   {"role": "verifier", "slot": {"mode": "control", "blind_pair": True}}):
            self.assertIs(blind(**no), False, no)

    def team(self, **cfg):
        t = test_team.Team(self.tmp.name, make=with_rules, rounds=3, **cfg)
        self.addCleanup(t.close)
        return t

    def worktrees(self, t, r):
        """Every prover's worktree of round `r`, each made by a node from a lease: {slot: path}."""
        got = {}
        for n in t.nodes.values():
            for task in n.next(1)["tasks"]:
                if task["id"].startswith(f"R{r:03}.prove."):        # not a task the hub put on the board itself
                    got[task["id"].rsplit(".", 1)[1]] = Path(task["worktree"])
        return got

    def test_a_blind_pair_is_told_nothing_and_the_slot_beside_it_everything(self):
        t = self.team()
        t.hub.ws.cfg["round"]["blind_pair_percent"] = 100
        research(t.ws)
        t.play(until=lambda v: v["phase"] == "prove")
        wts = self.worktrees(t, 1)
        self.assertEqual(sorted(wts), ["P1", "P2", "P3"])
        self.assertTrue(self.assert_told(wts["P1"]).startswith(RULES))
        for p in ("P2", "P3"):
            agents = self.assert_blind(wts[p])["AGENTS.md"]
            self.assertTrue(agents.startswith(RULES))
            self.assertIn(codemap.HEADER, agents)

    def test_a_blind_revisit_is_told_nothing_of_the_rounds_before_it(self):
        t = self.team()
        t.hub.ws.cfg["round"]["revisit_percent"] = 100
        t.play({"prover": {"R001.P3": "regress"}}, until=lambda v: v["round"] == 2)
        research(t.ws)
        t.play(until=PROVING(2))
        slots = {s["slot"]: s for s in engine.slots(t.ws, 2)}
        self.assertEqual([p for p, s in slots.items() if s.get("revisit_of")], ["P2"])
        wts = self.worktrees(t, 2)
        self.assertEqual(sorted(wts), ["P1", "P2"])
        self.assert_told(wts["P1"])
        self.assertTrue(self.assert_blind(wts["P2"])["AGENTS.md"].startswith(RULES))

    def test_a_control_round_tells_none_of_its_provers(self):
        t = self.team(control="independent")
        research(t.ws)
        t.play(until=lambda v: v["phase"] == "prove")
        wts = self.worktrees(t, 1)
        self.assertEqual(len(wts), 3)
        for wt in wts.values():
            self.assertTrue(self.assert_blind(wt)["AGENTS.md"].startswith(RULES))


if __name__ == "__main__":
    unittest.main()
