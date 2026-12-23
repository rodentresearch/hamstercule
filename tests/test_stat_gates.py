"""`gates`: bootstrap intervals on multi-seed scores, the conjunction of promotion gates, and the holdout budget."""
from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hamstercule.gates import HoldoutBudget, HoldoutExhausted, bootstrap_delta_ci, evaluate_gates  # noqa: E402

OLD = [0.70, 0.72, 0.69, 0.71, 0.70]
BETTER = [0.75, 0.76, 0.74, 0.77, 0.75]
NOISY = [0.95, 0.60, 0.68, 0.72, 0.66]      # a higher mean than OLD, from one lucky seed
BAD = (math.nan, math.inf, -math.inf, True, "0.7", None, 10 ** 400)


class Bootstrap(unittest.TestCase):
    def test_same_seed_same_interval(self):
        for paired in (True, False):
            a = bootstrap_delta_ci(NOISY, OLD, paired=paired, seed=3)
            self.assertEqual(a, bootstrap_delta_ci(NOISY, OLD, paired=paired, seed=3))
            self.assertNotEqual(a, bootstrap_delta_ci(NOISY, OLD, paired=paired, seed=4))
            self.assertTrue(a.low < a.delta < a.high)

    def test_above_zero_is_better_in_both_modes(self):
        for paired in (True, False):
            up = bootstrap_delta_ci(BETTER, OLD, "max", paired)
            self.assertAlmostEqual(up.delta, 0.05)
            self.assertGreater(up.low, 0)
            self.assertLess(bootstrap_delta_ci(BETTER, OLD, "min", paired).high, 0)
            self.assertEqual(up, bootstrap_delta_ci([-v for v in BETTER], [-v for v in OLD], "min", paired))

    def test_pairing_removes_the_spread_between_seeds(self):
        old = [1.0, 5.0, 9.0, 13.0]
        new = [v + 0.5 for v in old]
        self.assertEqual(bootstrap_delta_ci(new, old), (0.5, 0.5, 0.5))
        self.assertLess(bootstrap_delta_ci(new, old, paired=False).low, 0)

    def test_matches_the_exact_interval(self):
        # Two differences, 0 and 1: resampled means are 0, .5 and 1 with chances 1/4, 1/2 and 1/4.
        self.assertEqual(bootstrap_delta_ci([0, 1], [0, 0], confidence=0.95), (0.5, 0.0, 1.0))
        self.assertEqual(bootstrap_delta_ci([0, 1], [0, 0], confidence=0.3), (0.5, 0.5, 0.5))

    def test_unpaired_takes_unequal_lengths(self):
        self.assertGreater(bootstrap_delta_ci(BETTER, OLD[:3], paired=False).low, 0)
        with self.assertRaisesRegex(ValueError, "equal lengths"):
            bootstrap_delta_ci(BETTER, OLD[:3])

    def test_bad_input_is_refused(self):
        for bad in BAD:
            for args in (([0.7, bad], [0.7, 0.7]), ([0.7, 0.7], [0.7, bad])):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    bootstrap_delta_ci(*args)
        for args in (([], [1]), ([1], []), ([], []), ("12", [1, 2]), (bytearray(b"12"), [1, 2]), (1, [1])):
            with self.subTest(args=args), self.assertRaises(ValueError):
                bootstrap_delta_ci(*args)
        for kw in ({"mode": "up"}, {"paired": "false"}, {"paired": 1}, {"confidence": 1}, {"confidence": 0},
                   {"confidence": math.nan}, {"resamples": 0}, {"resamples": True}, {"seed": None}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                bootstrap_delta_ci(BETTER, OLD, **kw)
        for paired in (True, False):
            with self.assertRaisesRegex(ValueError, "too large"):
                bootstrap_delta_ci([1.7e308] * 2, [-1.7e308] * 2, paired=paired)


class Gates(unittest.TestCase):
    def failed(self, *args, **kw):
        report = evaluate_gates(*args, **kw)
        self.assertEqual(report.passed, not report.failed_gates)
        self.assertEqual(json.loads(report.to_json()), report.to_dict())
        for name in report.failed_gates:
            self.assertIn(name, report.summary)
        return report.failed_gates

    def test_improvement_passes_in_both_modes(self):
        self.assertEqual(self.failed(BETTER, OLD), [])
        self.assertEqual(self.failed(OLD, BETTER, "min"), [])
        self.assertEqual(self.failed(BETTER, OLD, "min"), ["mean_delta", "bootstrap_ci"])

    def test_lucky_seed_is_rejected_by_the_bootstrap_alone(self):
        for paired in (True, False):
            self.assertEqual(self.failed(NOISY, OLD, paired=paired), ["bootstrap_ci"])
            self.assertEqual(self.failed([-v for v in NOISY], [-v for v in OLD], "min", paired=paired),
                             ["bootstrap_ci"])

    def test_min_delta_is_strict(self):
        self.assertEqual(self.failed([2, 3], [1, 2], min_delta=1), ["mean_delta"])
        self.assertEqual(self.failed([2, 3], [1, 2], min_delta=0.9), [])
        self.assertEqual(self.failed(OLD, OLD), ["mean_delta", "bootstrap_ci"])

    def test_one_score_a_side_is_no_evidence(self):
        self.assertEqual(self.failed([2], [1]), ["samples"])
        self.assertEqual(self.failed([2], [1], min_samples=1), [])

    def test_ceilings(self):
        for value, limit, name in (("runtime_s", "max_runtime_s", "runtime"),
                                   ("complexity", "max_complexity", "complexity")):
            self.assertEqual(self.failed(BETTER, OLD, **{value: 10, limit: 10}), [])
            self.assertEqual(self.failed(BETTER, OLD, **{value: 10.1, limit: 10}), [name])
            self.assertEqual(self.failed(BETTER, OLD, **{limit: 10}), [name])      # not measured

    def test_secondary_score(self):
        self.assertEqual(self.failed(BETTER, OLD, secondary_score=0.7, secondary_threshold=0.7), [])
        self.assertEqual(self.failed(BETTER, OLD, secondary_score=0.6, secondary_threshold=0.7), ["secondary"])
        self.assertEqual(self.failed(BETTER, OLD, secondary_threshold=0.7), ["secondary"])
        self.assertEqual(self.failed(OLD, BETTER, "min", secondary_score=0.8, secondary_threshold=0.7), ["secondary"])
        self.assertEqual(self.failed(BETTER, OLD, secondary_score=0.6, secondary_threshold=0.7, secondary_mode="min"),
                         [])

    def test_every_gate_is_named(self):
        report = evaluate_gates(NOISY, OLD, runtime_s=9, max_runtime_s=5, complexity=1, max_complexity=5,
                                secondary_score=1, secondary_threshold=0)
        self.assertEqual(report.passed_gates, ["samples", "mean_delta", "complexity", "secondary"])
        self.assertEqual(report.failed_gates, ["bootstrap_ci", "runtime"])
        self.assertFalse(report.passed)

    def test_bad_input_is_refused(self):
        for bad in (math.nan, math.inf, True):
            for kw in ({"min_delta": bad}, {"runtime_s": bad, "max_runtime_s": 5}, {"runtime_s": 1, "max_runtime_s": bad},
                       {"complexity": bad}, {"secondary_score": bad, "secondary_threshold": 0}):
                with self.subTest(kw=kw), self.assertRaises(ValueError):
                    evaluate_gates(BETTER, OLD, **kw)
            with self.assertRaises(ValueError):
                evaluate_gates([bad, 1], [0, 0])
        for kw in ({"min_delta": -0.1}, {"runtime_s": -1, "max_runtime_s": 5}, {"runtime_s": 1, "max_runtime_s": -1}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                evaluate_gates(BETTER, OLD, **kw)


class Holdout(unittest.TestCase):
    def test_single_use(self):
        b = HoldoutBudget()
        self.assertEqual((b.used, b.remaining, b.exhausted), (0, 1, False))
        b.check()
        e = b.record("c1", "python3 final.py", 0.8)
        self.assertEqual((e["use"], e["candidate_id"], e["evaluator"], e["score"]), (1, "c1", "python3 final.py", 0.8))
        self.assertTrue(e["timestamp"].endswith("+00:00"))
        for spend in (b.check, lambda: b.record("c2", "python3 final.py", 0.9)):
            with self.assertRaisesRegex(HoldoutExhausted, "1 of 1 uses spent, last on c1"):
                spend()
        self.assertEqual((b.entries, b.used, b.remaining, b.exhausted), ((e,), 1, 0, True))

    def test_saved_budget_stays_spent(self):
        b = HoldoutBudget(max_uses=2)
        b.record("c1", "final", 0.8, timestamp="2026-01-02T03:04:05+00:00")
        b = HoldoutBudget.from_json(b.to_json())
        b.record("c1", "final", None)           # the same candidate again, and a run with no score, both count
        again = HoldoutBudget.from_json(b.to_json())
        self.assertEqual(again.to_dict(), b.to_dict())
        self.assertEqual([e["score"] for e in again.entries], [0.8, None])
        with self.assertRaises(HoldoutExhausted):
            again.record("c2", "final", 0.9)

    def test_entries_cannot_be_changed_from_outside(self):
        b = HoldoutBudget()
        b.record("c1", "final", 0.8)["score"] = 1
        b.entries[0]["score"] = 1
        b.to_dict()["entries"].clear()
        self.assertEqual((b.entries[0]["score"], b.remaining), (0.8, 0))

    def test_bad_input_spends_nothing(self):
        b = HoldoutBudget()
        for args in (("", "final", 1), ("c1", None, 1), ("c1", "final", math.nan), ("c1", "final", True),
                     ("c1", "final", 1, 5)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                b.record(*args)
        self.assertEqual(b.remaining, 1)
        for bad in (0, -1, True, 1.5, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                HoldoutBudget(bad)

    def test_damaged_record_is_refused(self):
        b = HoldoutBudget(2)
        b.record("c1", "final", 0.8)
        b.record("c2", "final", 0.9)
        good = b.to_dict()
        for bad in ({}, [], {"max_uses": 2}, {**good, "max_uses": 1}, {**good, "entries": good["entries"][1:]},
                    {**good, "entries": [{**good["entries"][0], "timestamp": None}]},
                    {**good, "entries": [{**good["entries"][0], "use": True}]},
                    {**good, "entries": [{"use": 1}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                HoldoutBudget.from_dict(bad)
        for bad_json in ("{not json", '{"max_uses": 1, "entries": [{"use": 1, "timestamp": "t", "candidate_id": "c", '
                                      '"evaluator": "e", "score": NaN}]}'):
            with self.subTest(bad_json=bad_json), self.assertRaises(ValueError):
                HoldoutBudget.from_json(bad_json)


if __name__ == "__main__":
    unittest.main()
