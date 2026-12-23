"""Handoffs rebuilt from the record, and lessons that earn their place.

Every handoff (a task's instructions, a takeover note, the planner's digest) carries the rules that bind the task,
copied word for word with their sources; the hub checks at hand-in whatever rules code can check; and what a
finished task learned is kept as a lesson that counts how often it helped and hurt the tasks it was given to."""
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import engine, library, messages, render  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402
from test_rounds import make_repo, run  # noqa: E402
from test_team import Team  # noqa: E402

RULES = """# proj

A calculator.

## Rules

Hard constraints. These outrank every other instruction an agent receives.

- Never push to a remote; the
  human does that.
- Keep check.py passing.
- (competition rules, files that must not change, material that is off limits, …)

### Data

- Do not read data/private/.

## Background

You must read the README first.
"""


def lesson(title, sentence="Run the check on the merged result before handing in.", **more):
    return {"title": title, "sentence": sentence, "content": "Two attempts passed alone and failed merged.", **more}


class Rules(unittest.TestCase):
    def test_rules_are_copied_word_for_word_with_their_source(self):
        self.assertEqual(render.rules_in(RULES), ["Never push to a remote; the human does that.",
                                                  "Keep check.py passing.", "Do not read data/private/."])
        body = ("Add mul(a, b) to calc.py. It must handle negative numbers. Keep it short.\n\n"
                "Must not:\n- touch add()\n- rename calc.py\n\nThanks.")
        self.assertEqual(render.rules_in(body, loose=True),
                         ["touch add()", "rename calc.py", "It must handle negative numbers."])
        self.assertEqual(render.rules_in(body), ["touch add()", "rename calc.py"])     # strict: sections only
        text = render.must_block([render.rule("Never push to a remote.", "problem statement, Rules"),
                                  render.rule("Keep check.py passing.", "problem statement, Rules"),
                                  render.rule("Write the report", "the hub", quoted=False, checked=True)])
        must, never = text.split("Must not:")
        self.assertIn('- "Keep check.py passing." (problem statement, Rules)', must)
        self.assertIn("- Write the report. (the hub; checked)", must)
        self.assertIn('- "Never push to a remote." (problem statement, Rules)', never)


class BoardHandoffs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, **k):
        t = BoardTeam(self.tmp.name, **k)
        self.addCleanup(t.close)
        t.ws.p("problem.md").write_text(RULES)
        t.ws.freeze()
        return t

    def test_a_task_ends_with_its_rules_and_the_opening_stays_the_same(self):
        t = self.team()
        a = t.post("add mul", body="Add mul(a, b) to calc.py. It must handle negative numbers.", check="tests")
        t.post("add sub", body="Add sub(a, b) to calc.py.", check="tests")
        t.hub.cycle(now=t.clock)
        texts = {task["id"]: Path(task["prompt_file"]).read_text() for n in t.nodes.values() for task in n.next(1)["tasks"]}
        mine = texts[f"{a}.do"]
        block = mine[mine.index("## Must / Must not"):mine.index("## Output files")]
        self.assertIn('"Never push to a remote; the human does that." (problem statement, Rules)', block)
        self.assertNotIn("negative numbers", block)                 # the poster's words stay in the task text
        self.assertIn("It must handle negative numbers.", mine[mine.index("<task-text>"):mine.index("</task-text>")])
        self.assertIn(f"Pass the check `tests` on the change merged onto the integration branch. (task {a}'s check; "
                      "checked)", block)
        self.assertIn("Change the protected files (check.py)", block.split("Must not:")[1])
        self.assertNotIn("competition rules", block)                # a template's placeholder is not a rule
        self.assertIn("## Lessons you leave", mine)
        shared = len(os.path.commonprefix(list(texts.values())))
        self.assertGreater(shared, mine.index("## The task"))       # everything before the task is shared
        opening = mine[:shared].replace(shlex.quote(str(render.HAM)), "<ham>")
        self.assertNotIn(a, opening)                          # everything particular comes after the opening

    def test_a_takeover_note_is_written_from_the_record_with_the_rules(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        task = alice.next(1)["tasks"][0]
        with open(Path(task["worktree"]) / "calc.py", "a") as f:
            f.write(MUL)
        (Path(task["worktree"]) / ".hamstercule" / "progress.md").write_text(
            "Plan: write mul, then test it. Next: tests.\nDid: mul written.\n")
        t.clock += 600
        self.assertTrue(alice.beat()[task["id"]]["ok"])
        t.clock += 16 * 60                                          # then nothing: the machine is gone
        t.hub.cycle(now=t.clock)
        notes = [m for m in messages.read(t.ws, a) if m["kind"] == "takeover"]
        self.assertEqual([m["from"] for m in notes], ["hub"])
        note = notes[0]["text"]
        for part in ("Did: alice held", "changed calc.py", "Now true: its lease lapsed: no heartbeat came for 15 "
                     "minutes", "Open: the whole task", 'Pointers: `ham task show', '"Plan: write mul, then test it.'):
            self.assertIn(part, note)
        self.assertIn('"Never push to a remote; the human does that." (problem statement, Rules)', note)
        t.clock += 10
        got = bob.next(1)["tasks"][0]
        text = Path(got["prompt_file"]).read_text()
        self.assertIn("[takeover] from hub:", text)
        self.assertIn("Did: alice held", text)
        self.assertEqual(text.count("Never push to a remote"), 1)  # the rules once: at the end, as they stand now


class HandIn(unittest.TestCase):
    """What the hub checks in code when a task is handed in: outputs, sections, cited ids, lessons."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_draft_needs_its_sections_and_cites_only_live_ledger_entries(self):
        ws = make_repo(self.tmp.name, rounds=2)
        run(ws, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        st = ws.state()
        t = engine.task(ws, st, "R002.prove.P1")
        fake_agent.act(str(ws.p("prompts", "R002.prove.P1.json")))
        self.assertEqual(t.problems(ws, st), [])
        draft, claim = t.outputs["draft"], t.outputs["claim"]
        draft.write_text(draft.read_text().replace("## What did not work", "## Notes"))
        self.assertIn('draft.md has no section "## What did not work"', " ".join(t.problems(ws, st)))
        fake_agent.act(str(ws.p("prompts", "R002.prove.P1.json")))
        c = json.loads(claim.read_text())
        engine.ledger_add(ws, "fact", "the score is minus the squared distance to the target, always", "toy", ["x"],
                          supersedes=["E001"])
        for uses, said in ((["E999"], "E999 is not in the ledger"), (["E001"], "superseded by E002"), ("E001", "a list")):
            claim.write_text(json.dumps({**c, "uses": uses}))
            self.assertIn(said, " ".join(t.problems(ws, st)), uses)
        claim.write_text(json.dumps({**c, "uses": ["E002"]}))
        self.assertEqual(t.problems(ws, st), [])
        mine = draft.with_name("lessons.json")
        for bad, said in (([lesson("a")] * 4, "at most 3"), ([lesson("a", content="Traceback (most recent call last)")], "not a lesson"),
                          ([{"title": "x"}], "sentence: required"), ([lesson("a", amends="K404")], "not a lesson in the library"),
                          ({"title": "x"}, "a JSON list")):
            mine.write_text(json.dumps(bad))
            self.assertIn(said, " ".join(t.problems(ws, st)), bad)
        mine.write_text(json.dumps([lesson("Measure first")]))
        self.assertEqual(t.problems(ws, st), [])

    def test_a_plan_and_a_verdict_cite_only_what_the_run_has(self):
        ws = make_repo(self.tmp.name, rounds=2)
        run(ws, until=lambda v: v["phase"] == "plan")
        st = ws.state()
        t = engine.task(ws, st, "R001.plan")
        fake_agent.act(str(ws.p("prompts", "R001.plan.json")))
        plan = json.loads(t.outputs["plan"].read_text())
        self.assertEqual(t.problems(ws, st), [])
        plan["directions"][0]["source"] = "L009, candidate 2"
        plan["standing"] = {"add": [{"role": "prover", "text": "Say which seed.", "evidence": ["R000/P7"]}]}
        t.outputs["plan"].write_text(json.dumps(plan))
        errs = " ".join(t.problems(ws, st))
        self.assertIn("directions[0].source: L009 is not in this run", errs)
        self.assertIn("standing.add[0].evidence: R000/P7 is not in this run", errs)
        run(ws, until=lambda v: v["phase"] == "verify" or ".verify." in str(v["tasks"]))
        st = ws.state()
        tid = next(x for x in st["tasks"] if ".verify." in x)
        v = engine.task(ws, st, tid)
        fake_agent.act(str(ws.p("prompts", f"{tid}.json")))
        verdict = json.loads(v.outputs["verdict"].read_text())
        verdict["confirmed"][0]["supersedes"] = ["E404"]
        v.outputs["verdict"].write_text(json.dumps(verdict))
        self.assertIn("supersedes: E404 is not in the ledger", " ".join(v.problems(ws, st)))

    def test_a_change_report_needs_its_sections(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        task = t.nodes["alice"].next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json")
        report = Path(task["worktree"]) / ".hamstercule" / "board" / a / "report.md"
        report.write_text("# done\n\n" + "I added mul and ran the check, which passed. " * 5)
        res = t.nodes["alice"].submit(task["id"])
        self.assertFalse(res["ok"])
        self.assertIn('report.md has no section "## What changed", "## How it was checked"', " ".join(res["problems"]))


class Lessons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_only_the_hub_adds_a_lesson(self):
        ws = make_repo(self.tmp.name)
        with self.assertRaises(HamError):
            library.share(ws, library.LESSON, "a lesson", summary="from a request")
        with self.assertRaises(HamError):
            library.mark(ws, library.share(ws, "note", "n", summary="s")["id"], "open", helped=9)

    def test_a_near_duplicate_counts_once_more_and_a_lesson_that_hurts_is_retired(self):
        ws = make_repo(self.tmp.name)
        one = library.learn(ws, [lesson("Run the check on the merged result")], "T001.do", None, "alice", "alice", 1)
        seed = lesson("Pin the random seed", "Set the seed before a run.", content="Two runs differed in the third digit.")
        two = library.learn(ws, [lesson("Run the check on the merged result!"), seed],
                            "T002.do", None, "bob", "bob", 2)
        self.assertEqual(two[0], one[0])                            # the same lesson, seen again: not a second entry
        e = library.get(ws, one[0])
        self.assertEqual((e["seen"], e["links"], e["kind"], e["trust"]), (2, ["T001.do", "T002.do"], "lesson", "provisional"))
        self.assertEqual(library.pick(ws, "merged check", 3), [one[0]])
        library.learn(ws, [{"amends": one[0], "sentence": "Run every check on the merged result."}], "T003.do", None,
                      "carol", "carol", 3)
        e = library.get(ws, one[0])
        self.assertEqual((e["summary"], e["amended"][0]["was"]),
                         ("Run every check on the merged result.", "Run the check on the merged result before handing in."))
        library.tally(ws, [one[0]], True, 4)
        for n in range(3):
            library.tally(ws, [one[0]], False, 5 + n)
        self.assertEqual(library.get(ws, one[0])["status"], "open")     # hurt 3, helped 1: not clearly worse yet
        self.assertEqual(library.tally(ws, [one[0]], False, 9), [one[0]])
        self.assertEqual(library.get(ws, one[0])["status"], "retired")
        self.assertEqual(library.pick(ws, "merged check", 3), [])     # no task is given it again
        self.assertNotIn(one[0], ws.p("library", "INDEX.md").read_text())
        self.assertEqual(library.learn(ws, [lesson("Run the check on the merged result")], "T004.do", None, "dan",
                                       "dan", 10), [one[0]])      # learnt again, it stays retired
        self.assertIn("[lesson, open; provisional, bob, origin not recorded; helped 0, hurt 0] Pin the random seed",
                      ws.p("library", "INDEX.md").read_text())

    def test_a_board_task_leaves_lessons_when_it_lands_and_a_pitfall_when_it_is_sent_back(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        st = t.go({"worker": {a: [{"write": {"BROKEN": "x"}, "lessons": [lesson("Advice from a broken attempt")]},
                                  {"append": {"calc.py": MUL}, "lessons": [lesson("Append beside add, do not rewrite calc.py")]}]}})
        self.assertEqual(st["items"][a]["attempt"], 2)
        es = {e["title"]: e for e in library.entries(t.ws) if e["kind"] == "lesson"}
        self.assertNotIn("Advice from a broken attempt", es)        # an attempt sent back leaves no lessons of its own
        pit = es["add mul: failed its check `tests`"]
        self.assertEqual((pit["tags"], pit["origin"]["hub"], pit["origin"]["task"]), (["pitfall"], True, f"{a}.do"))
        self.assertEqual(library.body(t.ws, pit["id"]), "The check `tests` failed (exit 1) on the change merged onto the "
                         "integration branch. Run it on the merged result before handing in.")
        self.assertEqual((pit["helped"], pit["hurt"]), (1, 0))      # the second attempt was given it, and landed
        kept = es["Append beside add, do not rewrite calc.py"]
        self.assertEqual((kept["origin"]["node"], kept["origin"]["task"], kept["trust"]), (st["items"][a]["by"], f"{a}.do", "provisional"))
        b = t.post("add mul for floats", body="Make mul(a, b) in calc.py take floats.", check="tests")
        t.hub.cycle(now=t.clock)
        task = next(task for n in t.nodes.values() for task in n.next(1)["tasks"])
        text = Path(task["prompt_file"]).read_text()
        self.assertIn(f'<shared-entry id="{pit["id"]}" from="the hub, from the reason a task was sent back" '
                      'trust="provisional">', text)
        self.assertIn(f"- {kept['id']} (lesson; helped 0, hurt 0): <shared-entry", text)
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {b: {"write": {"BROKEN": "x"}}}})
        holder = next(n for n in t.nodes.values() if task["id"] in n.cfg["leases"])
        self.assertTrue(holder.submit(task["id"])["ok"])
        t.hub.cycle(now=t.clock)
        self.assertEqual((library.get(t.ws, kept["id"])["hurt"], library.get(t.ws, pit["id"])["hurt"]), (1, 1))


class RoundLessons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_round_credits_and_blames_what_its_provers_were_given(self):
        ws = make_repo(self.tmp.name, rounds=2)
        run(ws, {"lessons": {"R001.P1": [lesson("Measure the baseline first", "Score the start with ham score.")]},
                 "verifier": {"R002.P2": "reject"}})
        k = next(e for e in library.entries(ws) if e["title"] == "Measure the baseline first")
        self.assertNotIn("origin", k)                               # driven without a hub: nobody to stamp it
        given = [p for p in ("P1", "P2") if k["id"] in ws.p("prompts", f"R002.prove.{p}.md").read_text()]
        self.assertEqual(given, ["P1", "P2"])
        self.assertEqual((k["id"], library.get(ws, k["id"])["helped"], library.get(ws, k["id"])["hurt"]),
                         (k["id"], 1, 1))                           # P1 was accepted, P2 rejected
        pit = next(e for e in library.entries(ws) if "pitfall" in e["tags"])
        self.assertTrue(pit["title"].endswith(": rejected by its verifier"), pit["title"])
        self.assertIn("claimed score does not match", pit["summary"])
        self.assertNotIn(k["id"], ws.p("prompts", "R002.plan.md").read_text())
        self.assertNotIn("lesson", ws.p("rounds", "R002", "digest.md").read_text().split("## Shared in the library")[-1])


class RoundTakeover(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_provers_lease_that_runs_out_leaves_a_note_on_its_own_thread(self):
        t = Team(self.tmp.name, names=("alice", "bob"), rounds=1)
        self.addCleanup(t.close)
        t.play(until=lambda v: v["phase"] == "prove")
        task = t.nodes["alice"].next(1)["tasks"][0]
        t.clock += 91 * 60                                          # past the lease's 90 minutes, with no heartbeat
        t.hub.cycle(now=t.clock)
        notes = messages.read(t.ws, task["id"])
        self.assertEqual([m["kind"] for m in notes], ["takeover"])
        self.assertIn("Now true: its lease ran to its end without a hand-in", notes[0]["text"])
        t.clock += 10
        again = next(x for x in t.nodes["bob"].next(3)["tasks"] if x["id"] == task["id"])
        self.assertIn("## Where earlier holders of this task left it", Path(again["prompt_file"]).read_text())


if __name__ == "__main__":
    unittest.main()
