"""round.independent_dead_ends: a dead end closes a direction only when somebody independent re-ran it."""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import engine  # noqa: E402
from hamstercule.ws import DEFAULTS  # noqa: E402
from test_rounds import make_repo  # noqa: E402

PROVE, VERIFY = "R001.prove.P1", "R001.verify.P1"
DEAD = {"kind": "dead_end", "statement": "Random draws never beat the champion on the toy quadratic.",
        "conditions": "ten thousand draws", "evidence": "re-ran the search", "basis": "reran",
        "excludes": ["D2"], "supersedes": ["E001"]}


class IndependentDeadEnds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = ws = make_repo(self.tmp.name, independent_dead_ends=True)
        ws.write_json(ws.p("team.json"), {"members": {
            "n1": {"owner": "ann", "agent": "claude"}, "n2": {"owner": "bob", "agent": "codex"},
            "n3": {"owner": "ann", "agent": "codex"}}})
        team = ws.team()
        for member in team["members"].values():
            member.update(verified=True, login=member["owner"] + "@example.org")
        ws.write_json(ws.p("team.json"), team)
        ws.write_json(ws.p("directions.json"), {
            "D1": {"id": "D1", "title": "descend", "status": "excluded", "excluded_by": "E001"},
            "D2": {"id": "D2", "title": "random", "status": "open"}})
        ws.append_jsonl(ws.p("ledger.jsonl"), {"id": "E001", "kind": "dead_end", "excludes": ["D1"],
                                               "statement": "Gradient steps diverge whenever momentum exceeds one."})
        self.before = ws.directions()

    def enter(self, prover="n1", verifier="n2", self_check=False, status="accepted", verdict="accept", **finding):
        """Close a round whose one verifier confirmed DEAD, changed by `finding`."""
        tasks = {PROVE: {"node": prover}, VERIFY: {"node": verifier, "self_check": self_check}}
        return engine.enter_ledger(self.ws, {"round": 1, "tasks": tasks},
                                   [("P1", VERIFY, {"verdict": verdict, "confirmed": [{**DEAD, **finding}]})],
                                   {"P1": {"slot": "P1", "status": status, "direction": "D2"}})

    def deferred(self):
        return [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "dead_end_deferred"]

    def assert_not_entered(self, added):
        self.assertEqual(added, [])
        self.assertEqual([e["id"] for e in self.ws.ledger()], ["E001"])
        self.assertEqual(self.ws.directions(), self.before)     # D2 not closed, D1 not reopened

    def assert_entered(self, added):
        self.assertEqual([e["kind"] for e in added], ["dead_end"])
        self.assertEqual([e["id"] for e in self.ws.ledger()], ["E001", added[0]["id"]])
        dirs = self.ws.directions()
        self.assertEqual((dirs["D2"]["status"], dirs["D2"]["excluded_by"]), ("excluded", added[0]["id"]))
        self.assertEqual((dirs["D1"]["status"], dirs["D1"]["reopened_by"]), ("open", added[0]["id"]))
        self.assertEqual(self.deferred(), [])

    def assert_deferred(self, added):
        self.assert_not_entered(added)
        events = self.deferred()
        self.assertEqual(len(events), 1, events)
        self.assertTrue(events[0]["source"].startswith("R001/P1"), events)
        self.assertIn("verifier", events[0])
        self.assertEqual(events[0]["statement"], DEAD["statement"])
        self.assertTrue(events[0]["reason"])

    def test_an_independent_rerun_enters_and_closes_the_direction(self):
        added = self.enter()
        self.assert_entered(added)
        self.assertEqual((added[0]["independent"], added[0]["claim_type"]), (1, "reproduced"))

    def test_unverified_owner_cannot_close_an_approach(self):
        team = self.ws.team()
        team["members"]["n2"]["verified"] = False
        self.ws.write_json(self.ws.p("team.json"), team)
        self.assert_deferred(self.enter())

    def test_an_exclusion_cannot_reach_an_unrelated_direction(self):
        self.assert_deferred(self.enter(excludes=["D1", "D2"]))

    def test_an_unknown_producer_defers(self):
        self.assert_deferred(self.enter(prover=None))

    def test_an_unknown_verifier_defers(self):
        self.assert_deferred(self.enter(verifier=None))

    def test_another_node_of_the_same_owner_defers(self):
        self.assert_deferred(self.enter(verifier="n3"))

    def test_a_self_check_defers(self):
        self.assert_deferred(self.enter(self_check=True))

    def test_a_dead_end_that_was_only_read_defers(self):
        self.assert_deferred(self.enter(basis="read"))

    def test_a_dead_end_without_a_basis_defers(self):
        self.assert_deferred(self.enter(basis=None))

    def test_a_draft_that_was_not_accepted_defers(self):
        self.assert_deferred(self.enter(status="in_progress"))

    def test_a_verdict_that_does_not_accept_defers(self):
        self.assert_deferred(self.enter(verdict="reject"))

    def test_a_rejected_draft_and_verdict_defers(self):
        self.assert_deferred(self.enter(status="rejected", verdict="reject"))

    def test_a_draft_another_verifier_rejected_enters_nothing(self):
        self.assert_not_entered(self.enter(status="rejected"))

    def test_other_kinds_are_not_held_to_it(self):
        added = self.enter(prover=None, basis="read", kind="fact", excludes=[], supersedes=[])
        self.assertEqual([e["kind"] for e in added], ["fact"])
        self.assertEqual(self.deferred(), [])

    def test_it_is_off_by_default(self):
        self.assertIs(DEFAULTS["round"]["independent_dead_ends"], False)
        self.ws.cfg["round"]["independent_dead_ends"] = DEFAULTS["round"]["independent_dead_ends"]
        self.assert_entered(self.enter(verifier="n3", self_check=True, basis="read"))


if __name__ == "__main__":
    unittest.main()
