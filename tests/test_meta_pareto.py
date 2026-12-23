"""`meta_pareto`: GEPA multi-objective Pareto archive, crowding-distance pruning, parent selection, and JSON."""
from __future__ import annotations

import json
import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hamstercule.meta_pareto import (  # noqa: E402
    OBJECTIVES,
    HarnessVariant,
    ParetoArchive,
    crowding_distances,
    dominates,
)

BAD_NUMBERS = (math.nan, math.inf, -math.inf, True, False, "0.5", None, 10**400)


def _variant(vid, quality, efficiency, robustness, *, patch_sha="", parent_ids=(), failure_traces=(),
             created_at="", metadata=None, extra_metrics=None):
    metrics = {"quality": quality, "efficiency": efficiency, "robustness": robustness}
    if extra_metrics:
        metrics.update(extra_metrics)
    return HarnessVariant(
        variant_id=vid,
        val_metrics=metrics,
        patch_sha=patch_sha or f"sha-{vid}",
        parent_ids=parent_ids,
        failure_traces=failure_traces,
        created_at=created_at,
        metadata=metadata or {},
    )


class DominanceTests(unittest.TestCase):
    def test_strict_pareto_dominance(self):
        a = _variant("H001", 0.80, -100.0, 0.70)
        b = _variant("H002", 0.75, -100.0, 0.70)
        c = _variant("H003", 0.80, -100.0, 0.70)
        d = _variant("H004", 0.85, -120.0, 0.70)

        self.assertTrue(dominates(a, b))
        self.assertFalse(dominates(b, a))
        # Equal vectors do not dominate each other.
        self.assertFalse(dominates(a, c))
        self.assertFalse(dominates(c, a))
        # Trade-off vectors are mutually non-dominated.
        self.assertFalse(dominates(a, d))
        self.assertFalse(dominates(d, a))

    def test_dominates_accepts_dicts_and_tuples(self):
        self.assertTrue(dominates({"quality": 0.9, "efficiency": -50, "robustness": 0.8},
                                  {"quality": 0.8, "efficiency": -50, "robustness": 0.8}))
        self.assertTrue(dominates((0.9, -50, 0.8), (0.8, -60, 0.7)))
        self.assertFalse(dominates((0.9, -60, 0.8), (0.8, -50, 0.8)))

    def test_archive_dominance_filtering_and_replacement(self):
        archive = ParetoArchive(max_size=12)
        h1 = _variant("H001", 0.70, -120.0, 0.60)
        h2 = _variant("H002", 0.80, -150.0, 0.65)
        h3 = _variant("H003", 0.65, -130.0, 0.55)  # dominated by H001
        h4 = _variant("H004", 0.85, -110.0, 0.75, parent_ids=("H001", "H002"))  # dominates both H001 and H002

        self.assertTrue(archive.add(h1))
        self.assertTrue(archive.add(h2))
        self.assertTrue(archive.is_dominated(h3))
        self.assertTrue(archive.is_dominated(h3.val_metrics))
        self.assertTrue(archive.is_dominated((0.65, -130.0, 0.55)))
        self.assertFalse(archive.add(h3))
        self.assertEqual([v.variant_id for v in archive.frontier()], ["H002", "H001"])

        self.assertFalse(archive.is_dominated(h4))
        self.assertTrue(archive.add(h4))
        self.assertEqual([v.variant_id for v in archive.frontier()], ["H004"])
        self.assertEqual(archive.lineage_record("H001")["status"], "dominated")
        self.assertEqual(archive.lineage_record("H002")["status"], "dominated")
        self.assertEqual(archive.lineage_record("H003")["status"], "dominated")
        self.assertEqual(archive.lineage_record("H004")["status"], "frontier")

    def test_duplicate_variant_id_rejected(self):
        archive = ParetoArchive(max_size=4)
        self.assertTrue(archive.add(_variant("H001", 0.8, -100, 0.7)))
        with self.assertRaisesRegex(ValueError, "already exists"):
            archive.add(_variant("H001", 0.9, -90, 0.8))


class CrowdingPruningTests(unittest.TestCase):
    def test_crowding_distance_prunes_most_crowded_interior_point(self):
        # All 5 points lie on a 2D trade-off curve (robustness constant at 0.5):
        # H001 (0.0, 1.0) and H005 (1.0, 0.0) are boundary extremes (inf distance).
        # H002 (0.48, 0.52), H003 (0.50, 0.50), H004 (0.52, 0.48) are tightly clustered,
        # with H003 having the smallest neighbor gap (0.04 on each axis -> 0.08 total).
        variants = [
            _variant("H001", 0.00, 1.00, 0.50),
            _variant("H002", 0.48, 0.52, 0.50),
            _variant("H003", 0.50, 0.50, 0.50),
            _variant("H004", 0.52, 0.48, 0.50),
            _variant("H005", 1.00, 0.00, 0.50),
        ]
        dists = crowding_distances(variants)
        self.assertTrue(math.isinf(dists["H001"]))
        self.assertTrue(math.isinf(dists["H005"]))
        self.assertLess(dists["H003"], dists["H002"])
        self.assertLess(dists["H003"], dists["H004"])

        archive = ParetoArchive(max_size=4)
        for v in variants:
            archive.add(v)
        ids = {v.variant_id for v in archive.frontier()}
        self.assertEqual(ids, {"H001", "H002", "H004", "H005"})
        self.assertEqual(archive.lineage_record("H003")["status"], "pruned")

    def test_pruning_is_deterministic_across_insertion_orders(self):
        # 15 non-dominated variants along a 3D simplex; archive capped at default max_size=12.
        variants = []
        idx = 1
        for i in range(5):
            for j in range(5 - i):
                k = 4 - i - j
                variants.append(_variant(f"H{idx:03d}", i / 4.0, j / 4.0, k / 4.0))
                idx += 1
        self.assertEqual(len(variants), 15)

        a1 = ParetoArchive()
        for v in variants:
            a1.add(v)
        a2 = ParetoArchive()
        for v in reversed(variants):
            a2.add(v)
        rng = random.Random(7)
        shuffled = list(variants)
        rng.shuffle(shuffled)
        a3 = ParetoArchive()
        for v in shuffled:
            a3.add(v)

        self.assertEqual(len(a1), 12)
        self.assertEqual([v.variant_id for v in a1.frontier()], [v.variant_id for v in a2.frontier()])
        self.assertEqual([v.variant_id for v in a1.frontier()], [v.variant_id for v in a3.frontier()])

    def test_tie_break_preserves_incumbent_variant_id_on_exact_metric_ties(self):
        archive = ParetoArchive(max_size=2)
        self.assertTrue(archive.add(_variant("H002", 0.8, -100.0, 0.7)))
        self.assertTrue(archive.add(_variant("H001", 0.8, -100.0, 0.7)))
        # Adding H003 with identical metrics should prune H003 (largest variant_id) and return False.
        self.assertFalse(archive.add(_variant("H003", 0.8, -100.0, 0.7)))
        self.assertEqual([v.variant_id for v in archive.frontier()], ["H001", "H002"])
        self.assertEqual(archive.lineage_record("H003")["status"], "pruned")


class ParentSelectionAndLineageTests(unittest.TestCase):
    def _build_frontier(self):
        archive = ParetoArchive(max_size=12)
        # Complementary specialists + balanced middle variant.
        archive.add(_variant("H001", 0.95, -200.0, 0.60, failure_traces=("trace-slow-1", "trace-slow-2")))
        archive.add(_variant("H002", 0.60, -50.0, 0.60))
        archive.add(_variant("H003", 0.70, -130.0, 0.95, failure_traces=("trace-edge-1",)))
        archive.add(_variant("H004", 0.78, -120.0, 0.75))
        return archive

    def test_mutate_is_seeded_deterministic_and_favors_failure_traces(self):
        archive = self._build_frontier()
        p1 = archive.select_parents(mode="mutate", rng=random.Random(42))
        p2 = archive.select_parents(mode="mutate", rng=random.Random(42))
        p3 = archive.select_parents(mode="mutate", rng=42)
        self.assertEqual(len(p1), 1)
        self.assertEqual(p1, p2)
        self.assertEqual(p1, p3)

        # Over many draws, variants with failure traces should be selected more often than those without.
        rng = random.Random(123)
        counts = {"H001": 0, "H002": 0, "H003": 0, "H004": 0}
        for _ in range(400):
            chosen = archive.select_parents(mode="mutate", rng=rng)
            self.assertEqual(len(chosen), 1)
            counts[chosen[0].variant_id] += 1
        self.assertGreater(counts["H001"] + counts["H003"], counts["H002"] + counts["H004"])

    def test_crossover_returns_two_distinct_complementary_variants(self):
        archive = self._build_frontier()
        c1 = archive.select_parents(mode="crossover", rng=random.Random(99))
        c2 = archive.select_parents(mode="crossover", rng=random.Random(99))
        self.assertEqual(len(c1), 2)
        self.assertEqual(c1, c2)
        self.assertNotEqual(c1[0].variant_id, c1[1].variant_id)

        # Strongly complementary specialist pairs (e.g. quality vs efficiency or robustness)
        # should dominate draws over near-middle pairings.
        rng = random.Random(321)
        specialist_ids = {"H001", "H002", "H003"}
        both_specialists = 0
        for _ in range(300):
            a, b = archive.select_parents(mode="crossover", rng=rng)
            self.assertNotEqual(a.variant_id, b.variant_id)
            if a.variant_id in specialist_ids and b.variant_id in specialist_ids:
                both_specialists += 1
        self.assertGreater(both_specialists, 200)

    def test_crossover_with_single_variant_returns_one_parent(self):
        archive = ParetoArchive(max_size=4)
        h1 = _variant("H001", 0.8, -100.0, 0.7)
        archive.add(h1)
        self.assertEqual(archive.select_parents(mode="crossover", rng=0), [h1])
        self.assertEqual(archive.select_parents(mode="mutate", rng=0), [h1])

    def test_empty_archive_and_bad_args_rejected(self):
        archive = ParetoArchive(max_size=4)
        with self.assertRaisesRegex(ValueError, "empty archive"):
            archive.select_parents(mode="mutate", rng=0)
        archive.add(_variant("H001", 0.8, -100.0, 0.7))
        with self.assertRaises(ValueError):
            archive.select_parents(mode="invalid", rng=0)
        for bad_rng in (True, "seed", 1.5, []):
            with self.subTest(bad_rng=bad_rng), self.assertRaises(ValueError):
                archive.select_parents(mode="mutate", rng=bad_rng)

    def test_lineage_tracks_ancestors_across_dominance_and_crossover(self):
        archive = ParetoArchive(max_size=12)
        archive.add(_variant("H000", 0.50, -200.0, 0.50, patch_sha="base000"))
        archive.add(_variant("H001", 0.80, -180.0, 0.60, patch_sha="sha001", parent_ids=("H000",)))
        archive.add(_variant("H002", 0.60, -80.0, 0.60, patch_sha="sha002", parent_ids=("H000",)))
        archive.add(_variant("H003", 0.85, -75.0, 0.75, patch_sha="sha003", parent_ids=("H001", "H002")))

        chain = archive.lineage("H003")
        self.assertEqual([rec["variant_id"] for rec in chain], ["H003", "H001", "H002", "H000"])
        self.assertEqual(chain[0]["patch_sha"], "sha003")
        self.assertEqual(chain[0]["parent_ids"], ["H001", "H002"])
        self.assertEqual(archive.lineage("H999"), [])


class ValidationAndSerializationTests(unittest.TestCase):
    def test_invalid_metrics_rejected_on_variant_and_is_dominated(self):
        archive = ParetoArchive(max_size=4)
        archive.add(_variant("H001", 0.8, -100.0, 0.7))

        for bad in BAD_NUMBERS:
            for axis in OBJECTIVES:
                metrics = {"quality": 0.8, "efficiency": -100.0, "robustness": 0.7}
                metrics[axis] = bad
                with self.subTest(axis=axis, bad=bad), self.assertRaises(ValueError):
                    HarnessVariant(variant_id="H002", val_metrics=metrics)
                with self.subTest(axis=axis, bad=bad), self.assertRaises(ValueError):
                    archive.is_dominated(metrics)

        # Missing required objective key.
        with self.assertRaisesRegex(ValueError, "missing required objective"):
            HarnessVariant(variant_id="H002", val_metrics={"quality": 0.8, "efficiency": -100.0})

        # Invalid max_size.
        for bad_size in (0, -1, True, False, 1.5, "12", None):
            with self.subTest(bad_size=bad_size), self.assertRaises(ValueError):
                ParetoArchive(max_size=bad_size)

    def test_lossless_json_round_trip(self):
        archive = ParetoArchive(max_size=6)
        archive.add(_variant(
            "H000", 0.60, -150.0, 0.55,
            patch_sha="abc000",
            created_at="2026-12-22T00:00:00Z",
            metadata={"surface": "baseline", "promoted": False},
        ))
        archive.add(_variant(
            "H001", 0.85, -140.0, 0.70,
            patch_sha="abc001",
            parent_ids=("H000",),
            failure_traces=("T014:timeout",),
            created_at="2026-12-22T01:00:00Z",
            metadata={"surface": "prompts/do.md", "chars": 4200, "tags": ["concise"]},
            extra_metrics={"recall": 0.94},
        ))
        archive.add(_variant(
            "H002", 0.75, -80.0, 0.80,
            patch_sha="abc002",
            parent_ids=("H000",),
            failure_traces=("T019:missed_file",),
            created_at="2026-12-22T02:00:00Z",
            metadata={"surface": "context.py"},
        ))

        as_dict = archive.to_dict()
        as_json = archive.to_json()
        self.assertEqual(json.loads(as_json), as_dict)

        restored_from_dict = ParetoArchive.from_dict(as_dict)
        restored_from_json = ParetoArchive.from_json(as_json)
        self.assertEqual(restored_from_dict.to_dict(), as_dict)
        self.assertEqual(restored_from_json.to_dict(), as_dict)
        self.assertEqual(restored_from_json.frontier(), archive.frontier())
        self.assertEqual(restored_from_json.lineage("H001"), archive.lineage("H001"))
        self.assertEqual(restored_from_json.get("H001").val_metrics["recall"], 0.94)

    def test_from_dict_and_from_json_reject_malformed_and_nan_inf_bool(self):
        archive = ParetoArchive(max_size=2)
        archive.add(_variant("H001", 0.8, -100.0, 0.7))
        valid = archive.to_dict()

        # Raw JSON NaN / Infinity rejected.
        for bad_const in ("NaN", "Infinity", "-Infinity"):
            raw = archive.to_json().replace("0.8", bad_const, 1)
            with self.subTest(bad_const=bad_const), self.assertRaises(ValueError):
                ParetoArchive.from_json(raw)

        # Bool metric in frontier dict rejected.
        bad_bool = json.loads(archive.to_json())
        bad_bool["frontier"][0]["val_metrics"]["quality"] = True
        with self.assertRaises(ValueError):
            ParetoArchive.from_dict(bad_bool)

        # NaN in lineage rejected.
        bad_lineage = json.loads(archive.to_json())
        bad_lineage["lineage"]["H001"]["val_metrics"]["robustness"] = math.nan
        with self.assertRaises(ValueError):
            ParetoArchive.from_dict(bad_lineage)

        # Corrupted frontier containing a dominated pair rejected.
        dominated_frontier = {
            "version": 1,
            "max_size": 4,
            "frontier": [
                _variant("H001", 0.9, -90.0, 0.9).to_dict(),
                _variant("H002", 0.8, -100.0, 0.8).to_dict(),
            ],
        }
        with self.assertRaisesRegex(ValueError, "dominates"):
            ParetoArchive.from_dict(dominated_frontier)

        # Oversubscribed frontier rejected.
        oversized = {
            "version": 1,
            "max_size": 1,
            "frontier": [
                _variant("H001", 0.9, -120.0, 0.7).to_dict(),
                _variant("H002", 0.7, -80.0, 0.9).to_dict(),
            ],
        }
        with self.assertRaisesRegex(ValueError, "exceeds max_size"):
            ParetoArchive.from_dict(oversized)

        # Unknown top-level key rejected.
        bad_key = dict(valid, extra=123)
        with self.assertRaisesRegex(ValueError, "unknown key"):
            ParetoArchive.from_dict(bad_key)

        # Unsupported version rejected.
        bad_ver = dict(valid, version=2)
        with self.assertRaisesRegex(ValueError, "unsupported archive version"):
            ParetoArchive.from_dict(bad_ver)

        # Non-finite metadata rejected.
        with self.assertRaises(ValueError):
            _variant("H009", 0.8, -100.0, 0.7, metadata={"score": math.nan})


if __name__ == "__main__":
    unittest.main()
