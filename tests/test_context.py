"""The context selector (context.py): one budget, one scorer, over every source the team writes to."""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, context, library, messages  # noqa: E402
from test_board import BoardTeam  # noqa: E402

NOW = 1_800_000_000


def cand(source, cid, text, **kw):
    return context.candidate(source, cid, text, t=kw.pop("t", NOW - 86400), **kw)


class Select(unittest.TestCase):
    def test_the_budget_is_never_exceeded(self):
        cands = [cand(s, f"{s}{i}", f"multiply numbers in calc.py helper {i} " + "word " * (i * 7))
                 for s in context.SOURCES for i in range(40)]
        for budget in (300, 1500, 6000):         # 300: not even the heading fits, so nothing is picked
            got = context.select(cands, "add a multiply helper to calc.py", ["calc.py"], NOW, budget=budget)
            text = context.section({"budget": budget, "items": got})
            self.assertEqual(bool(got), budget > 300)
            self.assertLessEqual(len(text), budget)
            for s in context.SOURCES:
                self.assertLessEqual(sum(c["source"] == s for c in got), context.PER_SOURCE)

    def test_a_superseded_entry_never_appears(self):
        cands = [cand("library", "K001", "multiply helper for calc", status="superseded", weight=0.9),
                 cand("library", "K002", "multiply helper for calc, newer", weight=0.0)]
        ids = [c["id"] for c in context.select(cands, "multiply helper calc", [], NOW)]
        self.assertEqual(ids, ["K002"])

    def test_an_item_naming_a_seed_file_outranks_an_equally_old_one_that_does_not(self):
        cands = [cand("thread", "T001#1", "the multiply helper goes beside add in other.py"),
                 cand("thread", "T001#2", "the multiply helper goes beside add in calc.py")]
        got = context.select(cands, "add a multiply helper", ["calc.py"], NOW)
        self.assertEqual([c["id"] for c in got], ["T001#2", "T001#1"])
        self.assertGreater(got[0]["score"], got[1]["score"])

    def test_dropped_deleted_files_and_unverified_results_of_other_tasks(self):
        exists = {"calc.py", "pkg/live.py"}
        cands = [cand("thread", "a", "see pkg/gone.py for the multiply helper"),
                 cand("thread", "b", "see pkg/live.py for the multiply helper"),
                 cand("library", "K003", "multiply helper result", unverified=True),
                 cand("library", "K004", "multiply helper result in calc.py", unverified=True)]
        ids = {c["id"] for c in context.select(cands, "multiply helper", ["calc.py"], NOW, exists)}
        self.assertEqual(ids, {"b", "K004"})

    def test_recall_reranks_with_the_same_scorer(self):
        found = [{"id": "K1", "where": "library", "kind": "note", "title": "multiply", "summary": "elsewhere",
                  "relevance": 1.0, "weight": 0.0, "score": 1.0},
                 {"id": "K2", "where": "library", "kind": "note", "title": "multiply", "summary": "in calc.py",
                  "relevance": 0.8, "weight": 0.0, "score": 0.8}]
        self.assertEqual([f["id"] for f in context.rerank(found, ["calc.py"], 5)], ["K2", "K1"])
        self.assertEqual([f["id"] for f in context.rerank(found, [], 1)], ["K1"])


class Prompt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)

    def setup_run(self, **cfg):
        t = self.t
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            ws.cfg["board"].update(cfg)
        old = library.share(t.ws, "finding", "mul in calc.py: old advice", summary="multiply helper mul goes in calc",
                            now=t.clock)
        library.share(t.ws, "finding", "mul in calc.py: new advice", summary="multiply helper mul goes in calc",
                      supersedes=[old["id"]], now=t.clock)
        library.share(t.ws, library.LESSON, "Keep calc.py small", summary="add mul beside add in calc.py",
                      lesson=True, now=t.clock)
        ids = [t.post(f"add mul {i}", body="Add mul(a, b) to calc.py.", check="tests") for i in range(8)]
        for tid in ids:
            messages.append(t.ws, tid, "human", "note", f"PERSON-SAYS-{tid}: keep the signature mul(a, b)", t.clock)
            for k in range(40):
                messages.append(t.ws, tid, "bob", "note", f"agent note {k} on mul in calc.py " + "x" * 200, t.clock)
        t.hub.cycle(now=t.clock)
        return ids, old["id"]

    def prompt(self, tid):
        return self.t.ws.p("prompts", f"{tid}.do.md").read_text()

    def test_selector_arm_has_one_section_within_budget_keeps_the_person_and_never_the_superseded(self):
        ids, old = self.setup_run(context_ab=True)
        st = board.load(self.t.ws)
        rec = st["tasks"]["T001.do"]
        self.assertIn("context", rec)
        text = self.prompt("T001")
        self.assertEqual(text.count(context.SECTION), 1)
        self.assertNotIn("## Lessons from earlier tasks", text)
        sec = context.section(rec["context"])
        self.assertIn(sec.rstrip(), text)
        self.assertLessEqual(len(sec), context.BUDGET)
        self.assertIn("PERSON-SAYS-T001", text)
        self.assertNotIn(f'id="{old}"', text)
        self.assertLessEqual(text.count("agent note"), context.PER_SOURCE)
        self.assertEqual(rec["lessons"], context.lessons(rec["context"]))
        # a node that rewrites the notes block looks the pick up in the board state and shows the same notes
        self.assertEqual(messages.render(self.t.ws, "T001"), messages.render(self.t.ws, "T001", context=rec["context"]))
        self.assertIn("PERSON-SAYS-T001", messages.render(self.t.ws, "T001"))
        arms = {e["task"]: e["arms"] for e in self.t.ws.read_jsonl(self.t.ws.p("events.jsonl"))
                if e["event"] == "task_open"}
        self.assertEqual({a: arms[f"{a}.do"]["context"] for a in ids}, {a: a != "T008" for a in ids})

    def test_the_off_arm_gets_todays_prompt(self):
        ids, _ = self.setup_run(context_ab=True)
        st = board.load(self.t.ws)
        self.assertNotIn("context", st["tasks"]["T008.do"])
        text = self.prompt("T008")
        self.assertNotIn(context.SECTION, text)
        self.assertEqual(text.count("agent note"), messages.KEEP)
        for ws in {id(self.t.ws): self.t.ws, id(self.t.hub.ws): self.t.hub.ws}.values():
            ws.cfg["board"].update(context_ab=False)
        st["tasks"]["T008.do"].pop("context", None)
        self.assertEqual(board.prompt(self.t.ws, st, board.task(self.t.ws, st, "T008.do"), []), text)


if __name__ == "__main__":
    unittest.main()
