# T010 Report: Island MAP-Elites Archive and Improvement-Signal Bandit

## What changed

- Added pure, stdlib-only module `hamstercule/islands.py` (no edits to `engine.py` or `config.py`):
  - `IslandArchive` (`Candidate`, `AddResult`, `IslandState`): manages K named islands, each with a discrete behavioral-descriptor MAP-Elites niche map (`tuple[int | str, ...]`), per-island `best`, `history`, `evaluations`, and `stagnation`, honoring both `max` and `min` optimization modes and `min_delta` noise floor (plus optional `baseline` and `max_history`). Provides `add()`, `sample_parents()` (`balanced` rank-weighted, `best`, `uniform`), and niche-preserving `migrate_elite()`.
  - `ImprovementBandit` (`ArmStats`): tracks per-arm EMA of normalized positive improvement velocity above incumbent, EMA second moment, attempt/success counts, and Beta posterior parameters. Implements deterministic scale-invariant `select_ucb1()` (with cold-start exploration of untried arms) and seeded `select_thompson(mode="beta" | "normal")` (with optional `beta_decay` and persisted seeded draw counter).
  - `select_slot_plan(...) -> SlotPlan`: returns 4-tuple `(island, parent_ids, model_family, is_migration)` coordinating island/model bandit routing with periodic controlled cross-island crossover (preserving local parents alongside complementary donor elites and avoiding colonization of empty islands).
  - Lossless JSON-compatible `to_dict()` / `from_dict()` on `IslandArchive`, `IslandState`, `Candidate`, `ImprovementBandit`, and `ArmStats`, using type-preserving descriptor lists and strict load-time validation rejecting `NaN`, `inf`, `bool` in numeric/discrete fields, overflowing integers, and inconsistent state.
- Added comprehensive unit test suite in `tests/test_islands.py` covering stdlib-only AST import check, `max`/`min` + `min_delta` semantics, MAP-Elites niche retention and island isolation, parent sampling strategies, UCB1 scale-invariant convergence and non-stationary stall adaptation, seeded Beta/Normal Thompson convergence and reproducibility, periodic migration without single-champion collapse, lossless JSON round-trip persistence, and strict validation rejections.

## How it was checked

- Ran `python3 -m unittest -v tests/test_islands.py`: 17 tests passed in 0.067s (`OK`).
- Ran the `quick` board check (`python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py`): 109 tests passed in 17.476s (`OK`).
- Verified via `git status --short` that only the two declared scope paths (`hamstercule/islands.py` and `tests/test_islands.py`) were created outside `.hamstercule/`.

## Anchors

DID add pure stdlib island MAP-Elites archive, AdaEvolve improvement-velocity bandit, and controlled migration planner
WHERE hamstercule/islands.py:400-828 IslandArchive
WHERE hamstercule/islands.py:904-1272 ImprovementBandit
WHERE hamstercule/islands.py:1333-1478 select_slot_plan
VERIFY python3 -m unittest -v tests/test_islands.py
