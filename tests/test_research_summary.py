import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule.metrics import research_summary


def _row(out, node, family, model):
    for row in out:
        if (row["node"], row["family"], row["model"]) == (node, family, model):
            return row
    raise AssertionError(f"missing group {(node, family, model)}")


class ResearchSummaryTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(research_summary([]), [])

    def test_groups_and_counts(self):
        recs = [
            {"node": "a", "family": "f", "model": "m", "gate_ok": True,
             "gate_score": 0.5, "claimed_score": 0.6, "champion": True,
             "status": "accepted", "audit_sample": True},
            {"node": "a", "family": "f", "model": "m", "gate_ok": False,
             "gate_score": 0.2, "claimed_score": 0.1, "status": "rejected"},
        ]
        out = research_summary(recs)
        self.assertEqual(len(out), 1)
        row = _row(out, "a", "f", "m")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["measured"], 1)
        self.assertEqual(row["champions"], 1)
        self.assertEqual(row["rejected"], 1)
        self.assertEqual(row["sampled"], 1)
        self.assertEqual(row["comparable"], 1)
        self.assertAlmostEqual(row["mean_abs_gap"], 0.1)

    def test_mean_abs_gap_over_comparable(self):
        recs = [
            {"node": "a", "family": "f", "model": "m", "gate_ok": True,
             "gate_score": 0.5, "claimed_score": 0.6},
            {"node": "a", "family": "f", "model": "m", "gate_ok": True,
             "gate_score": 0.5, "claimed_score": 0.2},
        ]
        row = _row(research_summary(recs), "a", "f", "m")
        self.assertEqual(row["comparable"], 2)
        self.assertAlmostEqual(row["mean_abs_gap"], 0.2)

    def test_missing_labels_are_unknown(self):
        recs = [{"gate_ok": True, "gate_score": 1.0, "claimed_score": 1.0}]
        row = _row(research_summary(recs), "unknown", "unknown", "unknown")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["measured"], 1)
        self.assertEqual(row["comparable"], 1)
        self.assertEqual(row["mean_abs_gap"], 0.0)

    def test_old_record_without_metrics(self):
        recs = [{"node": "a", "family": "f", "model": "m"}]
        row = _row(research_summary(recs), "a", "f", "m")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["measured"], 0)
        self.assertEqual(row["champions"], 0)
        self.assertEqual(row["rejected"], 0)
        self.assertEqual(row["sampled"], 0)
        self.assertEqual(row["comparable"], 0)
        self.assertIsNone(row["mean_abs_gap"])

    def test_malformed_values_are_excluded(self):
        base = {"node": "a", "family": "f", "model": "m", "gate_ok": True}
        recs = [
            dict(base, gate_score=float("nan"), claimed_score=0.5),
            dict(base, gate_score="0.5", claimed_score=float("inf")),
            dict(base, gate_score=0.4, claimed_score="x"),
        ]
        row = _row(research_summary(recs), "a", "f", "m")
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["measured"], 1)
        self.assertEqual(row["comparable"], 0)
        self.assertIsNone(row["mean_abs_gap"])


if __name__ == "__main__":
    unittest.main()
