"""The audit sample of a round: which scored but unverified candidates are marked, and that marking changes nothing."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from test_rounds import make_repo, run  # noqa: E402

OUTCOME = ("slot", "status", "gate_ok", "gate_score", "champion", "objections", "confirmed")


class AuditSample(unittest.TestCase):
    def play(self, percent):
        """One round with a verified improvement (P1), two unverified regressions (P2, P3) and this audit_percent."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = make_repo(tmp.name, rounds=1, audit_percent=percent)
        self.assertEqual(run(ws, {"prover": {"R001.P2": "regress", "R001.P3": "regress"}})["status"], "done")
        return ws

    def test_audits_are_read_only_and_escape_user_text(self):
        ws = self.play(100)
        ham = [str(Path(__file__).resolve().parents[1] / "bin/ham"), "-C", str(ws.root)]
        ws.event("dead_end_deferred", source="R001/P1", reason="no rerun",
                 statement="unsafe\x1b[0m", verifier="R001.verify.P1")
        files = [ws.p(name) for name in ("state.json", "events.jsonl", "record.jsonl", "ledger.jsonl")]
        before = [f.read_bytes() for f in files]
        rows = json.loads(subprocess.check_output([*ham, "audits", "--json"]))
        self.assertEqual({row["source"] for row in rows if row["kind"] == "sample"}, {"R001/P2", "R001/P3"})
        self.assertEqual(rows[-1]["verifier"], "R001.verify.P1")
        self.assertTrue(rows[-1]["draft"].endswith("P1/draft.md"))
        text = subprocess.check_output([*ham, "audits"], text=True)
        self.assertNotIn("\x1b", text)
        self.assertIn("no rerun", text)
        self.assertEqual([f.read_bytes() for f in files], before)
        metrics = json.loads(subprocess.check_output([*ham, "metrics", "--json"]))
        self.assertEqual(sum(r["sampled"] for r in metrics["research"]), 2)

    def test_a_full_audit_marks_every_unverified_candidate_and_changes_nothing_else(self):
        plain, audited = self.play(0), self.play(100)
        before, after = plain.record(), audited.record()
        self.assertEqual({e["slot"]: e["status"] for e in after}, {"P1": "accepted", "P2": "scored", "P3": "scored"})
        self.assertEqual([e["slot"] for e in before if e.get("audit_sample")], [])
        self.assertEqual({e["slot"] for e in after if e.get("audit_sample") is True}, {"P2", "P3"})
        self.assertFalse(after[0].get("audit_sample"))            # P1 was verified: nothing to sample

        a, b = plain.state(), audited.state()
        self.assertEqual([k for k in b["issued"] if ".verify." in k], ["R001.verify.P1"])
        self.assertEqual((b["issued"], b["calls"]), (a["issued"], a["calls"]))
        self.assertEqual([{k: e[k] for k in OUTCOME} for e in after], [{k: e[k] for k in OUTCOME} for e in before])
        for k in ("score", "source"):
            self.assertEqual(b["champion"][k], a["champion"][k])
        self.assertEqual((b["selected"], b["stall"]), (a["selected"], a["stall"]))
        self.assertEqual([e["statement"] for e in audited.ledger()], [e["statement"] for e in plain.ledger()])


if __name__ == "__main__":
    unittest.main()
