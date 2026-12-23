## What changed

The two files are attempt 2's (`769409c4`), unchanged. I read and probed them and found nothing to fix. The hub's logs of both failed checks name no `test_novelty` test.

- `hamstercule/novelty.py` (new, stdlib only, reads no workspace, nothing calls it yet as the task asks):
  - `check_novelty(candidate, archive, threshold=0.95, weights=None)` returns a `NoveltyVerdict` (`novel`, `similarity`, `nearest_id`, `method_scores`, `reason`, `to_dict()`). A similarity at or above the threshold is a near duplicate. Ties go to the lowest id, numbers before text.
  - `tokens`: weighted Jaccard over 5-token shingles, without comments or whitespace. When both sides are Python it uses the renamed tree, so a rename does not hide a copy.
  - `ast`: weighted Jaccard over tree nodes, with variables and arguments renamed by scope and docstrings dropped. It is `None` for text that is not Python or does not parse, and `tokens` then decides.
  - Unified diffs are compared by their added and removed lines. `fingerprint()` ignores line numbers, context and index lines.
- `tests/test_novelty.py` (new): 28 tests.

## How it was checked

On the cluster with `ham compute run` (pve1-gpu, Python 3.13.18). Job `Je525478a4d1b`; log in `files/run.log`, script in `files/probe.py`.

- `python3 tests/test_novelty.py`: 28 tests, OK.
- `probe.py`, run with two hash seeds, same scores both times:
  - 10 kinds of rename (async, nested comprehensions, type parameters, lambda defaults, shadowing and others) all score 1.0. Returning the other variable scores 0.856.
  - All 49 `hamstercule/*.py` files against each other: scores symmetric and in [0, 1], each file 1.0 with itself, the highest pair of different files 0.236.
  - 300 randomly damaged Python texts: no crash, and every verdict is valid JSON.

Not run: the full `tests` check and `quick` (left to the hub), and this change together with T019's.

## Worth knowing

- **`tests` cannot pass until T019 lands.** Its last two failures were the same 8 tests, in `test_install_reuse`, `test_join_choice` and `test_team.ServedCode`. The hub's notes say the check also fails on `ham/main` (`d0baa48`) without this change. The causes are outside this task's scope: no `curl` in the image, and T003's new clone folder. T019 fixes them and reports the full suite passing (1240 tests; I did not rerun it). It was still in checking, submitted before this one, when I handed in. If this comes back with those same 8 tests, land T019 and check again; another attempt at T009 will not help.
- Cost: profiling the 49 files took 6 to 7 s, so a caller should keep each archive entry's `profile(text)`; `check_novelty` accepts profiles.
- A changed constant in a long file scores close to 1. Runs that tune constants should raise `threshold` or compare diffs.
- Renaming an import alias (`import a as b`) is not treated as cosmetic.

## Anchors

DID added the pure novelty module and its 28 tests; engine.py and ws.py are not touched
WHERE hamstercule/novelty.py:53 NoveltyVerdict
WHERE hamstercule/novelty.py:330 profile
WHERE hamstercule/novelty.py:442 check_novelty
VERIFY python3 tests/test_novelty.py
