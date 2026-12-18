"""The context selector (context.py): one budget, one scorer, over every source the team writes to."""
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, context, library, messages  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_census import write_log  # noqa: E402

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

    # T205: relevance is absolute, so the words every candidate has (task, hub, node, agent) bring nothing in
    QUERY = "Executors kill orphaned jobs the hub has forgotten after a restart of pinned compute leases (task, node)"
    FILLER = [cand("library", f"K1{i:02d}", f"task hub node agent {w} the {w} in {v}")
              for i, (w, v) in enumerate([("discord", "webhooks"), ("tailscale", "serve"), ("codemap", "budget"),
                                          ("pagerank", "modules"), ("arxiv", "feeds"), ("mcp", "tools"),
                                          ("gemini", "prompts"), ("selfupdate", "follow"), ("skills", "markdown"),
                                          ("census", "focus")])]

    def test_an_entry_sharing_only_common_words_is_not_picked_and_a_relevant_one_comes_first(self):
        # it names a seed file, as K009 named INFO.md: that alone no longer brings it in
        common = cand("library", "K009", "task hub node agent notes: INFO.md and the help text say things the code "
                                         "no longer does; the docs drifted from the argparse flags")
        good = cand("lesson", "K182", "executors kill orphaned jobs; tsp spooler queue", weight=0.0)
        got = context.select([*self.FILLER, common, good], self.QUERY, ["INFO.md"], NOW)
        self.assertEqual([c["id"] for c in got][:1], ["K182"])
        self.assertNotIn("K009", [c["id"] for c in got])
        rel = dict(zip(("K009", "K182"), context.relevance([*(c["text"] for c in self.FILLER), common["text"],
                                                              good["text"]], self.QUERY + "\nINFO.md")[-2:]))
        self.assertLess(rel["K009"], context.FILE_REL)
        self.assertGreater(rel["K182"], 0.5)

    def test_a_task_whose_candidates_are_all_unrelated_gets_no_section(self):
        got = context.select(self.FILLER + [cand("team", "team#1", "task hub node agent: discord webhooks moved"),
                                            cand("lesson", "K050", "codemap budget for gemini prompts")],
                             self.QUERY, ["hamstercule/executor.py"], NOW)
        self.assertEqual(got, [])
        self.assertEqual(context.section({"budget": context.BUDGET, "items": got}), "")

    def test_relevance_does_not_change_when_a_better_unrelated_candidate_is_added(self):
        texts = [c["text"] for c in self.FILLER] + ["executors kill orphaned jobs; tsp spooler queue"]
        before = context.relevance(texts, self.QUERY)[-1]
        after = context.relevance(texts + ["pinned compute leases forgotten after a restart"], self.QUERY)
        self.assertGreater(after[-1], after[-2])          # the new one matches the task better
        self.assertAlmostEqual(after[-2], before, places=3)
        self.assertGreater(before, 0.3)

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


class Replay(unittest.TestCase):
    """`python3 -m hamstercule.context replay` on one landed task: what existed at its issue, what its agent used."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.root = Path(self.tmp.name).resolve()
        d = root / ".hamstercule"
        for sub in ("board", "prompts", "library", "messages"):
            (d / sub).mkdir(parents=True)
        (d / "config.toml").write_text("")
        ws = self.ws = Workspace(root)
        (d / "board" / "state.json").write_text(json.dumps({"items": {"T005": {"landed": "c0ffee"}, "T006": {}}}))
        for tid in ("T005", "T006"):
            (d / "board" / f"{tid}.json").write_text(json.dumps(
                {"id": tid, "kind": "do", "title": "add mul to calc", "body": "Add mul(a, b) beside add in calc.py."}))
            (d / "prompts" / f"{tid}.do.md").write_text(
                "## The task\n\nadd mul\n\n## Where to start\n\nChosen by word match.\n"
                "- `calc.py` (named in the task): `add` :1\n\nEarlier tasks on these files:\n"
                "- T002 (Add add to calc) changed `calc.py`:\n  - DID add(a, b) in calc.py\n"
                "  - WHERE calc.py:1-2 add\n\n## Rules\n\nnone\n")
        ws.append_jsonl(ws.p("events.jsonl"), {"t": 1000, "event": "task_open", "task": "T005.do", "arms": {}})
        library.share(ws, library.LESSON, "Keep mul in calc.py beside add", summary="mul goes beside add in calc.py",
                      lesson=True, now=500)                                                  # K001: used
        library.share(ws, "note", "A multiply helper for calc", summary="mul helper notes", now=500)  # K002
        library.share(ws, library.LESSON, "mul in calc overflows", summary="mul calc", lesson=True, now=2000)  # later
        messages.append(ws, "T005", "bob", "note", "mul goes in calc.py, said before issue", 900)
        messages.append(ws, "T005", "bob", "note", "mul landed in calc.py, said after issue", 1100)
        self.log = write_log(root / "T005.do.1.json", root, [
            ("Bash", {"command": "ham read K001"}), ("Read", {"file_path": f"{root}/calc.py"})])
        self.other = write_log(root / "T006.do.1.json", root, [])

    def test_candidates_are_those_of_issue_time_and_used_is_the_census_rule(self):
        st = json.loads(self.ws.p("board", "state.json").read_text())
        r, why = context.replay_task(self.ws, st, self.ws.read_jsonl(self.ws.p("events.jsonl")), "T005", self.log)
        self.assertIsNone(why)
        self.assertEqual({(c["source"], c["id"]) for c in r["cands"]},
                         {("lesson", "K001"), ("library", "K002"), ("thread", "T005#1"), ("anchor", "T002")})
        self.assertEqual(r["used"], {("lesson", "K001"), ("anchor", "T002")})
        self.assertEqual(r["files"], ["calc.py"])

    def test_sweep_scores_every_setting_and_prints_per_source(self):
        out = context.replay(self.ws, [self.log, self.other], base=(6000, 3, 0.0, "add"))     # T184's settings
        self.assertEqual((out["n"], out["used"]), (1, 2))
        self.assertEqual(out["skipped"], [{"task": "T006", "why": "not landed"}])
        self.assertEqual(len(out["results"]), len(context.settings()))
        for m in out["results"].values():
            a = m["all"]
            self.assertEqual(a["picked"], sum(m[s]["picked"] for s in context.SOURCES))
            self.assertLessEqual(a["used"], 2)
            if a["picked"]:
                self.assertAlmostEqual(a["precision"], a["used"] / a["picked"])
        base = out["results"][out["base"]]["all"]
        # K002 (unused: "A multiply helper for calc") is too little about the task to be picked (T205)
        self.assertEqual((base["picked"], base["used"], base["recall"]), (3, 2, 1.0))
        chosen = out["results"][out["chosen"]]["all"]
        self.assertGreaterEqual(chosen["recall"], base["recall"])
        self.assertGreaterEqual(chosen["precision"], base["precision"])
        buf = io.StringIO()
        context.main(["replay", str(self.log), str(self.other), "--root", str(self.root)], out=buf)
        text = buf.getvalue()
        self.assertIn("precision used-chars-share recall", text)
        rows = [ln for ln in text.splitlines() if re.match(r"\s*\d+ +\d +[\d.]+ +[a-z]+ ", ln)]
        self.assertEqual(len(rows), len(context.settings()))
        self.assertEqual(sum("<- chosen" in ln for ln in rows), 1)
        self.assertIn("too small", text)

    def test_weight_handling(self):
        self.assertAlmostEqual(context.score(0.2, 0.9, weighting="add"), 1.1)
        self.assertAlmostEqual(context.score(0.2, 0.9, weighting="mul"), 0.2 + 0.18)
        self.assertAlmostEqual(context.score(0.2, 0.9, weighting="cap"), 0.4)


if __name__ == "__main__":
    unittest.main()
