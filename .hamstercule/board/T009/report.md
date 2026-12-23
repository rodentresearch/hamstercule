## What changed

- Added pure, stdlib-only `hamstercule/novelty.py` (no workspace I/O, not wired into `engine.py` or `ws.py`), building on attempt 1 (`8935f3d12e9d387ffbbb12a143a9d35b21c14da0`):
  - `check_novelty(candidate, archive, threshold=0.95, weights=None)` returns a frozen, JSON-serializable `NoveltyVerdict` (`novel`, `similarity`, `nearest_id`, `method_scores`, `reason`, `to_dict()`).
  - `tokens`: weighted Jaccard over 5-token shingles with comments and whitespace removed; uses scope-normalized Python tokens when both sides parse as Python so alpha-renames score 1.0 on both methods.
  - `ast`: weighted Jaccard over normalized Python AST node-child pairs plus whole-tree digest after alpha-normalizing local variables/arguments by scope and stripping docstrings; falls back cleanly (`None`) on non-Python or unparseable inputs so `tokens` decides.
  - Unified-diff fingerprinting (`fingerprint(text)`, `profile(text)`, `is_diff(text)`) ignoring line numbers, context, and index headers while preserving file paths and add/remove direction.
  - Deterministic tie-breaking by lowest candidate id (integers before strings); inclusive threshold (`score < threshold` is novel).
  - Hardened from attempt 1: rejects `bool` values for `threshold` and `weights`, treats empty context-only diffs as non-AST (`ast_similarity` is `None`), explicitly checks `MatchMapping` in `_Normalize.bindings`, and normalizes lone `\r` line endings.
- Added `tests/test_novelty.py` with 28 unit tests covering empty archives, exact/comment/whitespace/alpha-rename duplicates across Python scopes, semantic/interface differences, non-Python and broken-syntax fallbacks, unified diffs (including empty and multi-file diffs), threshold boundaries, weights, deterministic tie-breaking, precomputed `Profile` reuse, and stdlib-only imports.

## How it was checked

- Cluster job `Jce1267d3da2d` on `pve1-gpu` (`localhost/ham-test:py313`, Python 3.13.18) via `ham compute run`:
  - `python3 -m unittest -v tests/test_novelty.py`: 28 tests in 0.341s, `OK`.
  - `quick` check (`python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py`): 109 tests in 20.529s, `OK`.
- Left the full `tests` check (`python3 tests/run.py -j 16`) to the hub per task rules.

## Worth knowing

- Attempt 1 failed `tests` solely on 8 pre-existing failures already present on `ham/main` (`d0baa48d5653`: `test_join_choice`, `test_install_reuse` without `curl`, and `test_team.ServedCode`), which are being fixed separately by `T019` outside `T009`'s scope. All `test_novelty` tests passed on attempt 1 as well.
- Callers integrating `novelty.py` into `engine.py` should cache `profile(text)` per archive entry so archive items are parsed once; `check_novelty` accepts `Profile` instances directly.
- Single-constant edits in long files score high (e.g. >0.99); hyperparameter-tuning runs should raise `threshold` or compare unified diffs.

## Anchors

DID added pure stdlib-only pre-eval novelty module and 28-test suite without touching engine.py or ws.py
WHERE hamstercule/novelty.py:53 NoveltyVerdict
WHERE hamstercule/novelty.py:330 profile
WHERE hamstercule/novelty.py:442 check_novelty
VERIFY python3 -m unittest -v tests/test_novelty.py
