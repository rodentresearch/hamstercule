import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule.audits import sample


def entry(**kw):
    base = {"id": 1, "status": "scored", "gate_ok": True, "gate_score": 0, "champion": False, "note": "x"}
    base.update(kw)
    return base


class AuditSampleTests(unittest.TestCase):
    def test_zero_percent_samples_nothing(self):
        entries = [entry(id=i) for i in range(3)]
        sample(entries, 0, draw=lambda n: 0)
        self.assertFalse(any(e.get("audit_sample", False) for e in entries))

    def test_hundred_percent_samples_all_eligible(self):
        entries = [entry(id=i) for i in range(3)]
        sample(entries, 100, draw=lambda n: 99)
        self.assertTrue(all(e.get("audit_sample") is True for e in entries))

    def test_threshold_is_strict_less_than(self):
        below, at = entry(id=1), entry(id=2)
        draws = iter([9, 10])
        sample([below, at], 10, draw=lambda n: next(draws))
        self.assertIs(below.get("audit_sample"), True)
        self.assertFalse(at.get("audit_sample", False))

    def test_unaffected_entries_not_sampled(self):
        entries = [
            entry(id=1, status="pending"),
            entry(id=2, gate_ok=False),
            entry(id=3, champion=True),
        ]
        sample(entries, 100, draw=lambda n: 0)
        self.assertFalse(any(e.get("audit_sample", False) for e in entries))

    def test_preserves_other_fields_in_place(self):
        e = entry(id=7, note="keep")
        sample([e], 100, draw=lambda n: 0)
        self.assertIs(e["audit_sample"], True)
        self.assertEqual((e["id"], e["note"], e["status"]), (7, "keep", "scored"))


if __name__ == "__main__":
    unittest.main()
