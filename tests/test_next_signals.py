"""signals.inspect_records: same-round comparisons between models, claimed-score gaps, and what to look at again."""
import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule.signals import inspect_records  # noqa: E402


def entry(r, slot, family, score, **kw):
    return {"round": r, "slot": slot, "direction": "D1", "family": family, "model": "m", "status": "scored",
            "gate_ok": True, "gate_score": score, "claimed_score": score, **kw}


def duel(rounds, a=1, b=2):
    return [e for r in rounds for e in (entry(r, "P1", "a", a), entry(r, "P2", "b", b))]


def group(out, family):
    return next(g for g in out["groups"] if g["family"] == family)


class SignalsTests(unittest.TestCase):
    def tally(self, out, family):
        return tuple(group(out, family)[k] for k in ("wins", "losses", "ties", "peers"))

    def test_outcomes_follow_the_mode(self):
        rec = [entry(1, "P1", "a", 1), entry(1, "P2", "b", 2), entry(1, "P3", "c", 2)]
        self.assertEqual(self.tally(inspect_records(rec, "max", 5, 0), "a"), (0, 2, 0, 2))
        self.assertEqual(self.tally(inspect_records(rec, "max", 5, 0), "b"), (1, 0, 1, 2))
        self.assertEqual(self.tally(inspect_records(rec, "min", 5, 0), "a"), (2, 0, 0, 2))
        self.assertEqual(self.tally(inspect_records(rec, "satisfy", 5, 0), "a"), (0, 0, 0, 0))

    def test_only_the_same_round_and_direction_and_another_label_compare(self):
        rec = [entry(1, "P1", "a", 1), entry(1, "P2", "a", 2), entry(1, "P3", "b", 3, direction="D2"),
               entry(2, "P1", "b", 3)]
        out = inspect_records(rec, "max", 1, 0)
        self.assertEqual(self.tally(out, "a"), (0, 0, 0, 0))
        self.assertEqual(out["investigate"], [])

    def test_incomplete_or_unmeasured_attempts_are_left_out(self):
        for bad in ({"model": None}, {"family": " "}, {"gate_ok": False}, {"gate_score": math.nan},
                    {"gate_score": math.inf}, {"gate_score": True}, {"gate_score": 10 ** 400}, {"direction": None}):
            with self.subTest(bad=str(bad)[:40]):
                rec = [entry(1, "P1", "a", 1), {**entry(1, "P2", "b", 2), **bad}]
                self.assertEqual(self.tally(inspect_records(rec, "max", 1, 0), "a"), (0, 0, 0, 0))
        self.assertEqual(inspect_records([None, {}, {"round": "1", "slot": "P1"}], "max", 1, 1),
                         {"groups": [], "investigate": []})

    def test_a_gap_must_exceed_the_limit_and_zero_disables_it(self):
        rec = [entry(1, "P1", "a", 1, claimed_score=3), entry(1, "P2", "a", 1, claimed_score=4),
               entry(1, "P3", "", 1, claimed_score=-9), entry(1, "P4", "a", 1, claimed_score=math.inf),
               entry(1, "P5", "a", -1e308, claimed_score=1e308)]
        out = inspect_records(rec, "max", 5, 2)
        self.assertEqual(out["investigate"], ["R001/P2", "R001/P3", "R001/P5"])
        self.assertEqual((group(out, "a")["gaps"], group(out, "a")["reported"]), (2, 3))
        json.dumps(out, allow_nan=False)
        off = inspect_records(rec, "max", 5, 0)
        self.assertEqual((off["investigate"], group(off, "a")["gaps"]), ([], 0))

    def test_underperformance_needs_enough_rounds(self):
        few, enough = (inspect_records(duel(range(1, n)), "max", 3, 0) for n in (3, 4))
        self.assertFalse(group(few, "a")["underperforming"])
        self.assertEqual(few["investigate"], [])
        self.assertTrue(group(enough, "a")["underperforming"])
        self.assertFalse(group(enough, "b")["underperforming"])
        self.assertEqual(enough["investigate"], ["R001/P1", "R002/P1", "R003/P1"])

    def test_only_the_latest_rounds_count(self):
        out = inspect_records(duel(range(1, 6)), "max", 2, 0)
        self.assertEqual(out["investigate"], ["R004/P1", "R005/P1"])
        for last in (duel([6], a=3), duel([6], a=2)):       # a win, and a tie, both clear it
            out = inspect_records(duel(range(1, 6)) + last, "max", 2, 0)
            self.assertFalse(group(out, "a")["underperforming"])
            self.assertEqual((group(out, "a")["rounds"], group(out, "a")["rounds_lost"]), (6, 5))
            self.assertEqual(out["investigate"], [])

    def test_many_attempts_in_one_round_are_one_sample(self):
        rec = [entry(1, f"P{i}", "a", 1) for i in range(1, 9)] + [entry(1, "P9", "b", 2)]
        out = inspect_records(rec, "max", 2, 0)
        self.assertEqual((group(out, "a")["losses"], group(out, "a")["rounds"]), (8, 1))
        self.assertFalse(group(out, "a")["underperforming"])


if __name__ == "__main__":
    unittest.main()
