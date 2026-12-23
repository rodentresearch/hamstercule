"""Islands decide where the slots of a round start (round.islands): who gets the slots, what keeps its own rule, and what
the planner, the provers and the summary are told. Scripted agents, and an evaluator that really runs."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import engine, render  # noqa: E402
from hamstercule.ws import DEFAULTS, HamError, Workspace, load_config  # noqa: E402
from test_rounds import make_repo, run  # noqa: E402

PLAN = """import json, sys
from hamstercule import engine
from hamstercule.ws import Workspace
ws = Workspace(sys.argv[1])
print(json.dumps(engine.starts(ws, ws.state(), [{}] * 8)))
"""


def attempt(name, score, approach="greedy: one", direction="D1", **kw):
    """A line of the record; with score None the evaluator refused the candidate."""
    return {"round": int(name[1:4]), "slot": name[5:], "direction": direction, "approach": approach, "artifact": "x.json",
            "status": "rejected" if score is None else "scored", "gate_ok": score is not None, "gate_score": score,
            "objections": [], "parent": None, "also": [], **kw}


class IslandRounds(unittest.TestCase):
    def repo(self, islands=2, record=(), **cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = make_repo(tmp.name, **{"rounds": 12, **cfg})
        at = ws.p("config.toml")
        text = at.read_text().replace("\n# islands = 0", f"\nislands = {islands}")
        at.write_text(text if islands else at.read_text())
        ws = Workspace(ws.root)
        ws.freeze()
        for e in record:
            ws.append_jsonl(ws.p("record.jsonl"), e)
        return ws

    def play(self, ws, rounds, how=lambda island: "good", **scenario):
        """Play the next `rounds` rounds. `how`: what a prover does, by the island of its slot. Each round's slots."""
        sc, out = {"slots": 3, "prover": {}, **scenario}, []
        for r in range(ws.state()["round"], ws.state()["round"] + rounds):
            run(ws, sc, until=lambda v: v["round"] == r and v["phase"] == "prove")
            out.append(engine.slots(ws, r))
            sc["prover"].update({f"R{r:03}.{s['slot']}": how(s.get("island")) for s in out[-1]})
            run(ws, sc, until=lambda v: v["round"] > r)
        return out

    def starts(self, ws, n=3):
        return engine.starts(ws, ws.state(), [{}] * n)

    def islands(self, ws):
        """{attempt: its island}"""
        return engine.island_state(ws, ws.state(), ws.record())[2]

    def test_the_island_that_improves_gets_more_slots_and_the_others_still_get_some(self):
        ws = self.repo(islands=3, stall_rounds=0)       # no combining slots: they are on no island
        rounds = self.play(ws, 12, {"1": "good", "2": "regress", "3": "invalid"}.get)
        self.assertEqual([(s["island"], s["mode"]) for s in rounds[0]], [(i, "explore") for i in "123"])
        got = Counter(s["island"] for slots in rounds for s in slots)
        late = Counter(s["island"] for slots in rounds[6:] for s in slots)
        self.assertGreater(got["1"], 2 * max(got["2"], got["3"]), got)
        self.assertTrue(late["2"] and late["3"], late)
        # each builds on results of its own, and one that never had a score has none to build on
        at = self.islands(ws)
        for s in (s for slots in rounds[1:] for s in slots):
            self.assertEqual((s["mode"], at.get(s["base"])), ("explore", None) if s["island"] == "3" else ("refine", s["island"]))
        self.assertEqual([e["island"] for e in ws.record()], [s["island"] for slots in rounds for s in slots])
        # to the bandit each attempt counts, those without a score too
        bandit = engine.island_state(ws, ws.state(), ws.record())[1]
        self.assertEqual({k: a.attempts for k, a in bandit.arms.items()}, got)
        self.assertEqual([bandit.velocity(i) > 0 for i in "123"], [True, False, False])

    def test_the_summary_and_the_prover_are_told_of_a_parent_from_another_island(self):
        ws = self.repo()
        rounds, crossed = self.play(ws, 5), 0
        at = self.islands(ws)
        for r, slots in enumerate(rounds, 1):
            text = ws.p("rounds", f"R{r:03}", "summary.md").read_text()
            for s in slots:
                me, i = f"R{r:03}/{s['slot']}", s["island"]
                self.assertRegex(text, rf"(?m)^- {me} .* on {s['direction']}, island {i}: ")
                prompt = ws.p("prompts", f"R{r:03}.prove.{s['slot']}.md").read_text()
                self.assertEqual("a result from another line of attack" in prompt, bool(s["also"]))
                for k in s["also"]:
                    self.assertNotEqual(at[k], i)
                    self.assertIn(f"  - It also had a parent from island {at[k]}: {k}\n", text)
                    self.assertIn(f"\n- {k}: gate score", prompt)
                    crossed += 1
            self.assertEqual(text.count("also had a parent"), sum(len(s["also"]) for s in slots))
        self.assertGreater(crossed, 0)

    def test_off_a_round_is_planned_as_it_was(self):
        self.assertEqual(DEFAULTS["round"]["islands"], 0)
        ws = self.repo(islands=0)
        rounds = self.play(ws, 4)
        slot = lambda r, n, mode, base: {       # noqa: E731
            "slot": f"P{n}", "direction": f"D{(1, 3, 2)[n - 1]}", "note": "second line" if (r, n) == (1, 2) else "",
            "dir": f".hamstercule/rounds/R{r:03}/P{n}", "work": f".hamstercule/rounds/R{r:03}/P{n}/work", "mode": mode,
            "base": base, "also": []}
        self.assertEqual(rounds, [[slot(r, n, *x) for n, x in enumerate(row, 1)] for r, row in enumerate((
            [("explore", None)] * 3, [("explore", None)] * 3,
            [("refine", "R002/P1"), ("refine", "R002/P2"), ("explore", None)],
            [("refine", "R003/P1"), ("refine", "R003/P2"), ("explore", None)]), 1)])
        self.assertFalse([e for e in ws.record() if "island" in e])
        self.assertNotIn("sland", "".join(p.read_text() for p in ws.dir.rglob("*.md")))

    def test_the_same_record_gives_the_same_plan_after_a_restart(self):
        ws = self.repo()
        self.play(ws, 4)
        want = self.starts(ws, 8)
        self.assertTrue(any(s["also"] for s in want))           # what is drawn at random is in it
        for seed in "12":
            got = subprocess.run([sys.executable, "-c", PLAN, str(ws.root)], cwd=HERE.parent, capture_output=True,
                                 text=True, env={**os.environ, "PYTHONHASHSEED": seed})
            self.assertEqual(json.loads(got.stdout or "0"), want, got.stderr)
        self.assertEqual([self.starts(ws, n) for n in (1, 3)], [want[:1], want[:3]])

    def test_the_planner_is_told_what_happens_and_only_fresh_starts_need_directions_of_their_own(self):
        ws = self.repo(islands=4, stall_rounds=0)

        def problems(*directions):
            st = ws.state()
            t = engine.tasks_for(ws, st)[0]
            new = [{"id": d, "title": d, "claim": "c", "source": "L001"} for d in ("D1", "D2", "D3") if d not in ws.directions()]
            t.outputs["plan"].write_text(json.dumps({"rationale": "r", "directions": new, "slots": [
                {"direction": d} for d in directions]}))
            return t.problems(ws, st)
        run(ws, until=lambda v: v["phase"] == "plan")
        self.assertEqual(problems("D1", "D2", "D3"), [])
        said, = problems("D1", "D2", "D1")
        self.assertIn("slots: D1 goes to more than one of the slots that start afresh", said)
        self.assertIn("slots[1].direction: expected str", problems(["D1"], ["D1"]))
        rounds = self.play(ws, 5)
        for r, slots in enumerate(rounds, 1):
            text = ws.p("prompts", f"R{r:03}.plan.md").read_text()
            to = re.search(r"in the order you list them, to: (.+?)\.(?: Give|\n)", text).group(1)
            self.assertEqual(to, "; ".join(f"island {s['island']}, " + (f"from {s['base']}" if s["base"] else "afresh")
                                           + "".join(f" with {k} of another island" for k in s["also"]) for s in slots))
            fresh = sum(s["mode"] == "explore" for s in slots)
            self.assertEqual("a different direction each" in text, fresh > 1)
            self.assertNotIn("This round spreads out", text)
        self.assertEqual([sum(s["mode"] == "explore" for s in slots) for slots in rounds], [3, 1, 0, 0, 0])
        ws.cfg["round"]["spread"] = 99          # the fixed rules would refuse this: they still spread out
        self.assertEqual(engine.stage(ws, ws.state()), "spread")
        self.assertEqual(problems("D1", "D1", "D1"), [])

    def test_what_has_a_rule_of_its_own_keeps_it(self):
        ws = self.repo(islands=3)
        self.play(ws, 2, lambda island: "regress")
        st, free, dirs = ws.state(), self.starts(ws), ws.directions()
        # a slot that continues an attempt, and the others as if it was not there
        self.assertEqual(engine.starts(ws, st, [{}, {"from": "R001/P3"}, {}]),
                         [free[0], {"mode": "refine", "base": "R001/P3", "also": []}, free[1]])
        # a blind pair
        ws.cfg["round"]["blind_pair_percent"] = 100
        asked, begin, bare = [{"direction": d} for d in ("D1", "D2", "D3")], self.starts(ws), {"mode": "control", "base": None, "also": []}
        engine.independent(ws, st, asked, begin, dirs)
        self.assertEqual(begin, [free[0]] + [{**bare, "blind_pair": True}] * 2)
        # a revisit, of the direction this plan leaves out
        ws.cfg["round"].update(blind_pair_percent=0, revisit_percent=100)
        asked, begin = [{"direction": d} for d in ("D1", "D2")], self.starts(ws, 2)
        engine.independent(ws, st, asked, begin, dirs)
        self.assertIn(begin[1].pop("revisit_of", None), [engine.key(e) for e in ws.record() if e["direction"] == "D3"])
        self.assertEqual(begin, [free[0], bare])
        # a control round
        ws.cfg["round"]["control"] = "independent"
        self.assertEqual(self.starts(ws), [bare] * 3)
        self.assertNotIn("sland", render._planner(ws, st, engine.Task("", "planner", {}, None, {"digest": ""}), {})["starts"]
                         + render.round_summary(ws, {**st, "round": 2}))
        # the combination after a stall: beside the islands' slots, and on the island of the better result
        ws = Workspace(ws.root)
        a, b = engine.combination(ws)
        slots, = self.play(ws, 1, lambda island: "better" if island is None else "regress")
        self.assertEqual([{k: s[k] for k in f} for s, f in zip(slots, free)], free)
        self.assertEqual({k: slots[3].get(k) for k in ("mode", "base", "also", "island")},
                         {"mode": "combine", "base": engine.key(a), "also": [engine.key(b)], "island": None})
        at, text = self.islands(ws), ws.p("rounds", "R003", "summary.md").read_text()
        self.assertEqual(at["R003/P4"], at[engine.key(a)])
        self.assertRegex(text, rf"(?m)^- R003/P4 .*, island {at[engine.key(a)]}: ")
        self.assertIn(f"also had a parent from island {at[engine.key(b)]}: {engine.key(b)}", text)

    def test_a_stuck_result_is_no_start_and_an_island_without_another_starts_afresh(self):
        tries = [attempt(f"R00{n}/P1", 1.0, direction="D1", parent="R001/P1") for n in (2, 3, 4)]
        ws = self.repo(1, [attempt("R001/P1", 5.0), *tries[:2]])
        self.assertEqual(self.starts(ws, 1), [{"mode": "refine", "base": "R001/P1", "also": [], "island": "1"}])
        ws.append_jsonl(ws.p("record.jsonl"), tries[2])
        self.assertEqual(self.starts(ws, 1), [{"mode": "explore", "base": None, "also": [], "island": "1"}])
        ws.append_jsonl(ws.p("record.jsonl"), attempt("R005/P1", 2.0, direction="D2", island="1"))
        self.assertEqual({s["base"] for s in self.starts(ws, 6)}, {"R005/P1"})

    def test_attempts_that_no_island_placed_have_one_all_the_same(self):
        fatal = [{"severity": "fatal", "text": "it reads the answer"}]
        less = {"adopted": True, "artifact": "y.json", "after": -4.5}      # what ablation left of a champion
        rec = [
            attempt("R001/P1", -9.0, "greedy: one"), attempt("R001/P2", -8.0, "annealing: slow"),
            attempt("R001/P3", 99.0, "tabu: short", objections=fatal),
            attempt("R002/P1", None, "Annealing: two"), attempt("R002/P2", -7.0, "tabu: warm", parent="R001/P1"),
            attempt("R002/P3", None, "", status="no_draft"), attempt("R003/P1", -6.0, "exact: cuts", island="9"),
            attempt("R003/P2", -5.0, "greedy: three", island="3", ablation=less),
            attempt("R003/P3", None, "", status="no_draft", island="3")]
        ws = self.repo(3)
        home, bandit, at = engine.island_state(ws, ws.state(), rec)
        self.assertEqual(at, {"R001/P1": "1", "R001/P2": "2", "R001/P3": "3",       # three methods, an island each
                              "R002/P1": "2", "R002/P2": "1",                       # its method's; its parent's
                              "R003/P1": "3",                                       # the one tried least
                              "R003/P2": "3", "R003/P3": "3"})                      # where the harness put it
        self.assertEqual([a.attempts for a in bandit.arms.values()], [2, 2, 4])
        self.assertEqual([[c.candidate_id for c in home.elites(i)] for i in "123"],
                         [["R002/P2", "R001/P1"], ["R001/P2"], ["R003/P2", "R003/P1"]])    # not the fatally wrong one
        self.assertEqual((home.baseline, home.best().score), (-38.0, -4.5))
        # better than its island's best, but no better than its parent from another island: that is no gain
        hits = lambda **kw: engine.island_state(ws, ws.state(), rec + [         # noqa: E731
            attempt("R004/P1", -5.5, island="1", parent="R002/P2", **kw)])[1].arms["1"].hits
        self.assertLess(hits(also=["R003/P2"]), hits())

    def test_the_lower_score_is_the_better_one_where_the_run_says_so(self):
        for mode, first in (("max", "R001/P2"), ("min", "R001/P1")):
            ws = self.repo(1, [attempt("R001/P1", 1.0), attempt("R001/P2", 2.0)], mode=mode, min_delta=-1.0)
            self.assertEqual(self.starts(ws, 1)[0]["base"], first)

    def test_a_champion_set_by_hand_during_the_run_is_built_on(self):
        ws = self.repo()
        self.play(ws, 2)
        self.assertNotIn("baseline", [s["base"] for s in self.starts(ws, 8)])
        (ws.root / "mine.json").write_text('{"x": [3.0, -2.0, 4.9]}')
        led = self.islands(ws)[ws.state()["champion"]["source"]]
        engine.set_baseline(ws, "mine.json")
        self.assertEqual({s["island"] for s in self.starts(ws, 40) if s["base"] == "baseline"}, {led})
        for n in range(3):
            ws.append_jsonl(ws.p("record.jsonl"), attempt(f"R002/P{n + 7}", -30.0, parent="baseline", island=led))
        self.assertNotIn("baseline", [s["base"] for s in self.starts(ws, 40)])      # stuck, like any other

    def test_a_config_with_no_count_of_islands_is_refused(self):
        at = self.repo().root / "x.toml"
        for bad in ("-1", "1.5", "true", '"4"'):
            at.write_text(f"[round]\nislands = {bad}\n")
            with self.subTest(bad), self.assertRaises(HamError):
                load_config(at)


if __name__ == "__main__":
    unittest.main()
