# T010: island MAP-Elites archive and improvement-signal bandit

## What changed

Two new files, `hamstercule/islands.py` (stdlib only, imported by nothing yet, as the task asks) and `tests/test_islands.py`.
They are attempt 1's files (`fd8b6eac`) plus the fixes below.

- `IslandArchive`: named islands, each with a niche map keyed by descriptor tuples, a best, a history and a stagnation
  count; `max` and `min` modes; a gain must exceed `min_delta`.
- `ImprovementBandit`: per-arm EMA of normalized positive gains and attempt counts; UCB1 (untried arms first) and seeded
  Beta/Normal Thompson sampling.
- `select_slot_plan(...)` returns `(island, parent_ids, model_family, is_migration)`. A migration slot keeps a local parent
  and adds a donor from another island; a periodic migration never fills an empty island.
- `to_dict()` / `from_dict()` on both classes, rejecting NaN, inf, bools in numeric fields, unknown keys and inconsistent state.

Fixed since attempt 1:
- `add()` with an empty candidate id or model family raised an error but had already advanced the archive's step counter.
  A rejected `add()` now changes nothing.
- `from_dict()` accepted an island best that its own elite beats, and candidates with a step later than the archive's. Both
  are now rejected.
- The Thompson docstring states the Beta limit described below.

## How it was checked

All on the cluster with `ham compute run`; logs are in `files/`.

- This worktree as handed in (`check.log`): `tests/test_islands.py` 17 tests OK; `quick` 109 tests OK; the full `tests`
  check **fails, 8 of 1257**. The 8 are 6 in `test_install_reuse`, 1 in `test_join_choice` and `test_team.ServedCode`. None
  import `islands.py`. The hub's note says the check fails the same way on `d0baa48d` without this change.
- The same worktree plus T019's test fixes (`files/t019.patch`, from its commit `c43f7a9c`): all 1257 tests pass, run as
  three disjoint parts, 44 + 1180 + 33 (`merged-A.log`, `merged-B.log`, `merged-C.log`; script `part.sh`).

## Worth knowing

- **This needs T019 to land first.** T019 was still in checking when I last looked. Until it is on `ham/main`, `tests` fails
  here whatever this change contains. Its patch is not part of this change.
- Beta Thompson sampling uses g / (1 + g) of the normalized gain, so with gains around 1% it barely separates arms. Pass
  `scale` to `update()`, or use UCB1 (the default in `select_slot_plan`) or Normal, which rescale by the best arm.
- A migration slot returns at least two parents when the target island has elites, even with `parents_per_slot=1`.

## Anchors

DID add pure island MAP-Elites archive, improvement bandit and migration planner; rejected add() leaves no trace
WHERE hamstercule/islands.py:400 IslandArchive
WHERE hamstercule/islands.py:911 ImprovementBandit
WHERE hamstercule/islands.py:1344 select_slot_plan
VERIFY python3 -m unittest tests/test_islands.py
