"""`depends_on`: a ledger entry falls with the entries it rests on, and what it alone excluded is open again."""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import engine, render  # noqa: E402
from test_rounds import make_repo  # noqa: E402

PROVE, VERIFY = "R001.prove.P1", "R001.verify.P1"
BASE = "The evaluator is deterministic for every candidate file."
STEP = "Rounding coordinates to integers never lowers a toy score."
DEAD = "Random search cannot beat gradient descent within budget."
NEWS = "Two runs on one machine gave different numbers last week."


def finding(statement, kind="fact", **kw):
    return {"kind": kind, "statement": statement, "evidence": "ran it", "basis": "reran", **kw}


class DependsOn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = make_repo(self.tmp.name)
        self.ws.write_json(self.ws.p("directions.json"), {
            d: {"id": d, "title": d, "claim": "c", "source": "human", "status": "open", "round": 1} for d in ("D1", "D2")})

    def enter(self, *findings):
        st = {"round": 1, "tasks": {PROVE: {"node": None}, VERIFY: {"node": None}}}
        return engine.enter_ledger(self.ws, st, [("P1", VERIFY, {"verdict": "accept", "confirmed": list(findings)})],
                                   {"P1": {"slot": "P1", "status": "accepted", "direction": "D1"}})

    def problems(self, *findings):
        path = self.ws.p("rounds", "v.json")
        self.ws.write_json(path, {"verdict": "accept", "summary": "ok", "reading": "yes, it does", "objections": [],
                                  "checks": [{"what": "ran", "result": "pass"}], "confirmed": list(findings)})
        return engine.Task(VERIFY, "verifier", {"verdict": path}, engine.check_verdict).problems(self.ws, self.ws.state())

    def chain(self):
        """E001 <- E002 <- E003, a dead end that excludes D2."""
        self.enter(finding(BASE))
        self.enter(finding(STEP, depends_on=["E001", "E001"]))
        self.enter(finding(DEAD, "dead_end", excludes=["D2"], depends_on=["E002"]))

    def overturn(self, old="E001"):
        return engine.ledger_add(self.ws, "fact", NEWS, "", ["log"], supersedes=[old])

    def test_dependencies_are_recorded_only_when_given(self):
        self.chain()
        led = self.ws.ledger()
        self.assertNotIn("depends_on", led[0])
        self.assertEqual([e["depends_on"] for e in led[1:]], [["E001"], ["E002"]])
        self.assertEqual(engine.superseded(led), {})
        self.assertIn("- Depends on: E002", render.ledger_md(self.ws))

    def test_an_overturned_ancestor_takes_its_descendants_with_it(self):
        self.chain()
        before = self.ws.ledger()
        new = self.overturn()
        led = self.ws.ledger()
        self.assertEqual(led[:3], before)                       # nothing old was changed
        self.assertEqual(engine.superseded(led), {"E001": new, "E002": new, "E003": new})
        d2 = self.ws.directions()["D2"]
        self.assertEqual((d2["status"], d2["reopened_by"]), ("open", new))
        self.assertNotIn("excluded_by", d2)
        text = self.ws.p("ledger.md").read_text()
        self.assertIn(f"### E001 (superseded by {new})", text)
        self.assertIn(f"### E002 (stale: depends on E001, overturned by {new})", text)
        self.assertIn(f"### E003 (stale: depends on E002, overturned by {new})", text)
        digest = render.digest(self.ws, self.ws.state())
        self.assertIn(NEWS, digest)
        self.assertNotIn(STEP, digest)
        self.assertNotIn(DEAD, digest)
        self.assertEqual(engine.near(STEP, led), [])
        self.assertEqual([e["id"] for e in self.enter(finding(STEP))], ["E005"])    # it can be established afresh

    def test_only_descendants_fall(self):
        self.chain()
        new = self.overturn("E002")
        self.assertEqual(engine.superseded(self.ws.ledger()), {"E002": new, "E003": new})

    def test_a_direction_another_live_dead_end_excludes_stays_excluded(self):
        other = engine.ledger_add(self.ws, "dead_end", "A bound on sampling rules this whole line out.", "", ["proof"],
                                  excludes=["D2"])
        self.enter(finding(BASE))
        self.enter(finding(DEAD, "dead_end", excludes=["D2"], depends_on=["E002"]))
        self.assertEqual(self.ws.directions()["D2"]["excluded_by"], "E003")
        self.overturn("E002")
        d2 = self.ws.directions()["D2"]
        self.assertEqual((d2["status"], d2["excluded_by"]), ("excluded", other))
        self.assertNotIn("reopened_by", d2)

    def test_a_verdict_may_depend_only_on_live_entries(self):
        self.chain()
        self.assertEqual(self.problems(finding(NEWS, depends_on=["E001", "E003"])), [])
        for bad in ("E001", [1], None, ["E404"], ["R001/P1"]):
            self.assertTrue(any("confirmed[0].depends_on" in p for p in self.problems(finding(NEWS, depends_on=bad))), bad)
        # resting on what it overturns, directly or not
        self.assertTrue(any("no longer stands" in p for p in
                            self.problems(finding(NEWS, supersedes=["E001"], depends_on=["E003"]))))
        self.overturn()
        self.assertTrue(any("E003 no longer stands" in p for p in self.problems(finding(STEP, depends_on=["E003"]))))

    def test_a_dependency_that_fell_after_the_check_keeps_the_finding_out(self):
        self.enter(finding(BASE))
        self.overturn()
        added = self.enter(finding(DEAD, "dead_end", excludes=["D2"], depends_on=["E001"]))
        self.assertEqual(added, [])
        self.assertEqual(self.ws.directions()["D2"]["status"], "open")
        events = [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "finding_unsupported"]
        self.assertEqual([e["depends_on"] for e in events], [["E001"]])


if __name__ == "__main__":
    unittest.main()
