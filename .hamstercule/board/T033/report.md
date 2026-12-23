# T033 — Pure stdlib GEPA multi-objective Pareto archive (`meta_pareto.py`)

## What changed

- Added `hamstercule/meta_pareto.py` (pure Python stdlib, no I/O or external dependencies), implementing Task M1 from `K003`:
  - `HarnessVariant`: frozen dataclass storing `variant_id`, `val_metrics` (validated finite floats for required `("quality", "efficiency", "robustness")` plus optional extra finite metrics), `patch_sha`, `parent_ids`, `failure_traces`, `created_at`, and JSON-safe `metadata`, with lossless `to_dict()` / `from_dict()` and `to_json()` / `from_json()`.
  - `dominates(a, b)` and `crowding_distances(variants)`: strict Pareto dominance and deterministic NSGA-II crowding-distance computation across `(quality, efficiency, robustness)` (skipping zero-span axes so constant objectives do not protect arbitrary IDs).
  - `ParetoArchive(max_size=12)`: maintains a bounded non-dominated frontier with deterministic iterative crowding-distance pruning and tie-breaking (preferring axis-max anchors, higher objective tuples, and earlier `variant_id`s), full lineage tracking (`lineage()`, `lineage_record()`), `add(variant)`, `is_dominated(metrics)`, `frontier()`, and seeded `select_parents(mode="mutate"|"crossover", rng=...)` (favoring variants with `failure_traces` for `"mutate"` and complementary objective-envelope pairs for `"crossover"`).
  - Strict validation and lossless JSON persistence (`to_dict()` / `from_dict()` / `to_json()` / `from_json()`) rejecting `NaN`, `inf`, `-inf`, `bool`, missing objectives, duplicate IDs, oversized frontiers, dominated frontier entries, and malformed payloads.
- Added `tests/test_meta_pareto.py` with 15 unit tests covering strict Pareto dominance, dominance replacement, duplicate ID rejection, crowding-distance pruning, insertion-order determinism, tie-break stability, seeded `"mutate"` and `"crossover"` parent selection, lineage tracking, invalid metric rejection (`NaN`/`inf`/`bool`/missing keys), and lossless JSON round-trip validation.

## How it was checked

- Ran `ham compute run -- python3 -m unittest tests/test_meta_pareto.py -v` (job `Jca0388b4e590` on `localhost/ham-test:py313`): `Ran 15 tests in 0.024s` — `OK`.
- Verified scope via `git status --short` (only `hamstercule/meta_pareto.py` and `tests/test_meta_pareto.py` outside `.hamstercule/`).

## Anchors

DID Added pure stdlib GEPA multi-objective Pareto archive and unit tests
WHERE hamstercule/meta_pareto.py:135-207 HarnessVariant
WHERE hamstercule/meta_pareto.py:250-503 ParetoArchive
WHERE tests/test_meta_pareto.py:1-315 test_meta_pareto
VERIFY python3 -m unittest tests/test_meta_pareto.py -v
