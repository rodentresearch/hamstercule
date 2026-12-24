"""Which model family each draft of a round is meant for (round.family_bandit): who gets more of them, what keeps a rule
of its own, how the hub hands them out, and what the summary says. Scripted agents, and an evaluator that really runs."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
import test_team  # noqa: E402
from hamstercule import engine, hub as hubmod  # noqa: E402
from hamstercule.ws import DEFAULTS, Workspace  # noqa: E402
from test_island_rounds import attempt  # noqa: E402
from test_rounds import make_repo, run  # noqa: E402

PROVING = lambda r: lambda v: v["round"] == r and v["phase"] == "prove"     # noqa: E731
CHOICE = """import json, sys
from hamstercule import engine
from hamstercule.ws import Workspace
ws, begin = Workspace(sys.argv[1]), [{"mode": "explore"} for _ in range(8)]
engine.prefer_families(ws, ws.state(), begin)
print(json.dumps(begin))
"""


def member(family, qualified=True, roles=("prove", "verify")):
    return {"family": family, "qualified": qualified, "roles": list(roles)}


class FamilyRounds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    # ---- the choice, without a hub
    def repo(self, *members, record=(), on=True, **cfg):
        """A run that nodes of these families work on, with this record."""
        ws = make_repo(tempfile.mkdtemp(dir=self.tmp.name), **{"rounds": 12, **cfg})
        if on:
            at = ws.p("config.toml")
            at.write_text(at.read_text().replace("\n# family_bandit = false", "\nfamily_bandit = true"))
            ws = Workspace(ws.root)
            ws.freeze()
        ws.write_json(ws.p("team.json"), {"members": {
            f"n{i}": member(m) if isinstance(m, str) else m for i, m in enumerate(members)}})
        for e in record:
            ws.append_jsonl(ws.p("record.jsonl"), e)
        return ws

    def meant(self, ws, slots=1):
        """What the last of so many slots is meant for, in each of 300 runs that differ in their draws alone."""
        out, st = Counter(), ws.state()
        for n in range(300):
            begin = [{"mode": "explore"} for _ in range(slots)]
            engine.prefer_families(ws, {**st, "created": n}, begin)
            out[begin[-1].get("prefer_family")] += 1
        return out

    def test_the_family_that_improves_gets_more_drafts_and_the_other_still_gets_some(self):
        for islands in (0, 3):
            ws, sc, late = self.repo("claude", "gemini", stall_rounds=0), {"slots": 3, "prover": {}}, Counter()
            ws.cfg["round"]["islands"] = islands
            with ws.lock():
                ws.save_state({**ws.state(), "created": 1})     # the same draws every time
            for r in range(1, 13):
                run(ws, sc, until=PROVING(r))
                slots = engine.slots(ws, r)
                with ws.lock():                                 # each draft is written by whom it is meant for
                    st = ws.state()
                    for s in slots:
                        sc["prover"][f"R{r:03}.{s['slot']}"] = {"claude": "good", "gemini": "regress"}[s["prefer_family"]]
                        st["tasks"][f"R{r:03}.prove.{s['slot']}"]["family"] = s["prefer_family"]
                    ws.save_state(st)
                run(ws, sc, until=lambda v: v["round"] > r)
                late.update(s["prefer_family"] for s in slots if r > 6)
                text = ws.p("rounds", f"R{r:03}", "summary.md").read_text()
                for s in slots:
                    self.assertIn((f", island {s['island']}" if islands else f" on {s['direction']}")
                                  + ", meant for {0}, taken by {0}: ".format(s["prefer_family"]), text)
            with self.subTest(islands=islands):
                self.assertGreater(late["claude"], 2 * late["gemini"])
                self.assertGreater(late["gemini"], 0)

    def test_gains_are_what_islands_count_as_gains(self):
        """Eight drafts, by turns from two families; only what a draft gained tells them apart."""
        def rec(claude, gemini, **kw):
            return [attempt(f"R{n:03}/P1", (claude, gemini)[n % 2](n), family=("claude", "gemini")[n % 2],
                            **(kw if n % 2 == 0 else {})) for n in range(1, 9)]
        up, down, fatal = lambda n: -30.0 + n, lambda n: -40.0 - n, [{"severity": "fatal", "text": "it reads the answer"}]
        for what, record, cfg, least, most in (
                ("claude improves", rec(up, down), {}, 240, 300),
                ("and gemini has no scores", rec(up, lambda n: None), {}, 240, 300),
                ("the lower score is better", rec(up, down), {"mode": "min"}, 0, 60),
                ("claude's drafts are all fatally wrong", rec(up, down, objections=fatal), {}, 100, 200),
                ("neither improves", rec(down, down), {}, 100, 200)):
            for islands in (0, 2):
                ws = self.repo("claude", "gemini", record=record, **cfg)
                ws.cfg["round"]["islands"] = islands
                with self.subTest(what, islands=islands):
                    got = self.meant(ws)["claude"]
                    self.assertTrue(least <= got <= most, got)

    def test_a_family_that_had_none_of_the_last_slots_comes_first(self):
        by = lambda n, family, **kw: attempt(       # noqa: E731
            f"R{n:03}/P1", -30.0 + n if family == "claude" else -40.0, family=family, **kw)
        ws = self.repo("claude", "gemini", record=[by(1, "gemini"), *(by(n, "claude") for n in range(2, 8))])
        self.assertEqual(self.meant(ws), {"gemini": 300})       # none of the last six, three for each family
        self.assertGreater(self.meant(ws, slots=2)["claude"], 210)
        # before there is a record, each has one before any has two, and which is first is drawn
        ws = self.repo("claude", "gemini", "gpt")
        self.assertEqual({len(self.meant(ws, n)) for n in (1, 2, 3)}, {3})
        begin = [{"mode": "explore"} for _ in range(3)]
        engine.prefer_families(ws, ws.state(), begin)
        self.assertEqual({b["prefer_family"] for b in begin}, {"claude", "gemini", "gpt"})
        # the nodes of gpt are gone, though it is on the roster: it had its turn, and is not first again in every round
        ws = self.repo("claude", "gpt", record=[by(n, "claude", prefer_family="gpt" if n == 3 else "claude") for n in range(1, 8)])
        self.assertGreater(self.meant(ws)["claude"], 150)

    def test_who_is_there_to_choose_from(self):
        for what, members, names in (
                ("two families", ("claude", "gemini"), {"claude", "gemini"}),
                ("codex is gpt", ("codex", "claude", "gpt"), {"claude", "gpt"}),
                ("one family", ("claude", "claude"), {None}),
                ("the other's node is not qualified", ("claude", member("gemini", qualified=False)), {None}),
                ("or does not prove", ("claude", member("gemini", roles=["verify"])), {None}),
                ("or says nothing one can use", ("claude", member("a\nb: c"), member(None), member(7)), {None}),
                ("nobody", (), {None})):
            with self.subTest(what):
                self.assertEqual(set(self.meant(self.repo(*members))), names)
        ws = self.repo("claude", "gemini")
        ws.cfg["round"]["control"] = "independent"
        self.assertEqual(set(self.meant(ws)), {None})

    def test_what_has_a_rule_of_its_own_keeps_it(self):
        ws, bare = self.repo("claude", "gemini"), {"mode": "control", "base": None, "also": []}
        ws.cfg["round"]["islands"] = 2
        begin = [{**bare, "blind_pair": True}, {**bare, "revisit_of": "R001/P1"}, {"mode": "refine", "base": "R001/P2", "also": []},
                 {"mode": "combine", "base": "R001/P1", "also": ["R001/P2"]}, *engine.starts(ws, ws.state(), [{}])]
        was = [dict(b) for b in begin]
        engine.prefer_families(ws, ws.state(), begin)
        self.assertEqual([bool(b.pop("prefer_family", None)) for b in begin], [False, False, True, True, True])
        self.assertEqual(begin, was)                            # and where the slots start is as it was

    def test_the_same_record_gives_the_same_choice_after_a_restart(self):
        ws = self.repo("claude", "gemini", "gpt", record=[
            attempt(f"R{n:03}/P1", -30.0 + n, family=("claude", "gemini", "gpt")[n % 3]) for n in range(1, 10)])
        want = [{"mode": "explore"} for _ in range(8)]
        engine.prefer_families(ws, ws.state(), want)
        for seed in "12":
            got = subprocess.run([sys.executable, "-c", CHOICE, str(ws.root)], cwd=HERE.parent, capture_output=True,
                                 text=True, env={**os.environ, "PYTHONHASHSEED": seed})
            self.assertEqual(json.loads(got.stdout or "0"), want, got.stderr)

    def test_off_nothing_is_said_of_families(self):
        self.assertIs(DEFAULTS["round"]["family_bandit"], False)
        for members, on in ((("claude", "gemini"), False), (("claude", "claude"), True)):
            ws = self.repo(*members, on=on)
            run(ws, until=PROVING(3))
            text = "".join(p.read_text() for p in ws.dir.rglob("*") if p.is_file() and p.name != "config.toml")
            self.assertIn("R002/P1", text)
            for words in ("prefer_family", "meant for"):
                self.assertNotIn(words, text)

    # ---- with a hub
    def team(self, rounds, **families):
        t = test_team.Team(self.tmp.name, names=tuple(families), rounds=rounds, stall_rounds=1)
        self.addCleanup(t.close)
        t.hub.ws.cfg["round"]["family_bandit"] = True
        team = t.hub.team()
        for name, family in families.items():
            team["members"][name]["family"] = family
        t.hub.save_team(team)
        with t.ws.lock():
            t.ws.save_state({**t.ws.state(), "created": 1})      # the same draws every time
        return t

    def play(self, t, how, until):
        """Each node takes what it is given, up to three tasks at a time. `how`: {node: what its drafts are like}."""
        for _ in range(200):
            for name, does in how.items():
                v = t.hub.cycle(now=t.clock)         # between two turns too: the first may open the next phase
                if v["done"] or until(v):
                    return
                sc = {"slots": 3, "prover": {f"R{r:03}.P{p}": does for r in range(1, 20) for p in range(1, 5)}}
                for task in t.nodes[name].next(3)["tasks"]:
                    fake_agent.act(task["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(t.nodes[name].submit(task["id"]).get("ok"))
        self.fail("the rounds did not end")

    def test_the_record_and_the_summary_say_whom_a_draft_was_meant_for_and_who_wrote_it(self):
        t, both = self.team(2, alice="claude", bob="gemini"), {"alice": "good", "bob": "regress"}
        self.play(t, both, PROVING(1))
        del t.hub.asking["alice"]                               # she is not there for the first round's drafts
        self.play(t, {"bob": "regress"}, lambda v: v["phase"] != "prove")
        self.play(t, both, lambda v: False)
        self.assertEqual(engine.slots(t.ws, 2)[-1]["mode"], "combine")      # added after the round that gave nothing
        rec, meant = t.ws.record(), {}
        for r in (1, 2):
            text = t.ws.p("rounds", f"R{r:03}", "summary.md").read_text()
            for s in engine.slots(t.ws, r):
                meant[f"R{r:03}/{s['slot']}"] = f = s["prefer_family"]
                self.assertRegex(text, rf"(?m)^- R{r:03}/{s['slot']} .*, meant for {f}, taken by {'gemini' if r == 1 else f}: ")
        self.assertEqual({engine.key(e): e["prefer_family"] for e in rec}, meant)
        self.assertEqual([e["family"] for e in rec if e["round"] == 1], ["gemini"] * 3)
        self.assertEqual({v for k, v in meant.items() if k < "R002"}, {"claude", "gemini"})
        self.assertEqual([e["family"] for e in rec if e["round"] == 2], [e["prefer_family"] for e in rec if e["round"] == 2])

    def test_a_draft_waits_a_moment_for_a_free_node_of_the_family_it_is_meant_for(self):
        t = self.team(1, alice="claude", bob="gemini", carol="gemini", dave="claude")
        self.play(t, dict.fromkeys(("alice", "bob"), "good"), PROVING(1))
        opened = {k: v for k, v in t.ws.state()["tasks"].items() if ".prove." in k}
        self.assertEqual({k[-2:]: v["prefer_family"] for k, v in opened.items()},
                         {s["slot"]: s["prefer_family"] for s in engine.slots(t.ws, 1)})

        def fresh(asked, families=("claude", "gemini", "claude"), **kw):
            """The three drafts as just opened, for these families, with these nodes waiting for work."""
            with t.ws.lock():
                st = t.ws.state()
                st["tasks"].update({k: {**v, "opened": t.clock, "prefer_family": f, **kw}
                                    for (k, v), f in zip(sorted(opened.items()), families)})
                t.ws.save_state(st)
            t.hub.asking = {n: (t.clock, 1) for n in asked}
            for n in ("alice", "bob", "carol", "dave"):
                t.hub.seen(n, t.clock)

        def want(node, n=1):
            got, = t.hub.handle([{"proto": hubmod.PROTO, "node": node, "seq": 0, "type": "want", "body": {"n": n}}], now=t.clock)
            return "+".join(sorted(x["task"][-2:] for x in got["leases"])) or got["reason"]
        kept = "the open tasks are kept, for a moment, for a node of another model family"

        fresh(["alice"])
        self.assertEqual([want("bob", 2), want("carol")], ["P2", kept])         # the one for its family first
        t.clock += t.hub.cfg("spread_seconds") + 1
        self.assertEqual(want("carol"), "P1")                                   # alice did not come: anyone may have it
        fresh(["alice"])
        self.assertEqual([want("alice"), want("carol"), want("bob")], ["P1", "P2", "P3"])   # she has all she can do
        fresh([])
        self.assertEqual([want("bob"), want("carol")], ["P2", "P1"])            # nobody of that family asks for work
        fresh(["alice"], node_not_before={"alice": t.clock + 300})
        self.assertEqual([want("bob"), want("carol")], ["P2", "P1"])            # one does, and may not have it
        # among themselves the nodes of a family share as before; they leave nothing of theirs to another family's
        fresh(["bob", "carol", "dave"])
        self.assertEqual([want("alice", 3), want("dave", 3), want("bob")], ["P1", "P3", "P2"])
        fresh(["bob", "carol"])
        self.assertEqual([want("alice", 3), want("bob")], ["P1+P3", "P2"])


if __name__ == "__main__":
    unittest.main()
