## What changed

Two new files, taken unchanged from `ham/try/T009.3` (`dc33167a`), as the answer on this task asked. Their blob hashes match that ref.

- `hamstercule/novelty.py` (stdlib only; reads no workspace, and nothing calls it yet, as the task asks):
  - `check_novelty(candidate, archive, threshold=0.95, weights=None)` returns a `NoveltyVerdict` (`novel`, `similarity`, `nearest_id`, `method_scores`, `reason`, `to_dict()`). A similarity at or above the threshold is a near duplicate. Ties go to the lowest id, numbers before text.
  - `tokens`: weighted Jaccard over 5-token shingles, without comments or whitespace. When both sides are Python it uses the renamed tree, so a rename does not hide a copy.
  - `ast`: weighted Jaccard over tree nodes, with variables and arguments renamed by scope and docstrings dropped. It is `None` for text that is not Python or does not parse, and `tokens` then decides.
  - Unified diffs are compared by their added and removed lines. `fingerprint()` ignores line numbers, context and index lines.
- `tests/test_novelty.py`: 28 tests.

## How it was checked

- `ham compute run -- python3 tests/test_novelty.py`: 28 tests, OK (job `J1407467a7ae2`, pve2-gpu). Log: `files/test_novelty.4.log`.
- Not run in this attempt: the full `tests` check, `quick`, and this change together with T019's.
- From attempt 3, not repeated: a probe of renames, all pairs of `hamstercule/*.py`, and damaged Python texts (`files/probe.py`, `files/run.log`, `report.3.md`).

## Worth knowing

- **T019 had not landed when I handed in.** I checked it every minute for 20 minutes (23:14 to 23:35 EST, 2026-12-22) and once more after; it was `checking` throughout. The answer said to hand in anyway in that case.
- **The earlier `tests` failures were on the base without this change.** The hub's notes record the check failing the same way on `d0baa48` alone. The failure they quote is about clone folder paths, which this change does not touch. T019 is the fix; I copied none of it here. If this comes back with the same failures, land T019 and check again: another attempt at T009 will not help.
- Profiling is the main cost (attempt 3 measured 6 to 7 s for 49 files). A caller should keep each archive entry's `profile(text)`; `check_novelty` accepts profiles.
- A changed constant in a long file scores close to 1. Runs that tune constants should raise `threshold` or compare diffs.
- Renaming an import alias (`import a as b`) is not treated as cosmetic.

## Anchors

DID added the pure novelty module and its 28 tests; engine.py and ws.py are not touched
WHERE hamstercule/novelty.py:53 NoveltyVerdict
WHERE hamstercule/novelty.py:330 profile
WHERE hamstercule/novelty.py:442 check_novelty
VERIFY python3 tests/test_novelty.py
