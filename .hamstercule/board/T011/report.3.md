## What changed

Added the pure, stdlib-only multi-gate statistical promotion and single-use holdout budget module and its unit test suite (carrying forward the verified implementation from attempt 2, `0c9d188`):

- `hamstercule/gates.py`:
  - `bootstrap_delta_ci(candidate_scores, incumbent_scores, mode="max", paired=True, confidence=0.95, resamples=2000, seed=0) -> DeltaCI`: deterministic seeded percentile bootstrap CI over mean improvement, oriented so `> 0` is better in both `"max"` and `"min"` modes, supporting paired and unpaired (including unequal-length) score vectors while rejecting empty, non-finite, bool, `str`/`bytes`/`bytearray`/`memoryview`/`dict`, non-bool `paired`, overflow, and out-of-range inputs.
  - `GateReport(passed, gates, summary)` + `evaluate_gates(...) -> GateReport`: conjunction-of-gates promotion check covering `samples` (`>= min_samples`, default `2`), `mean_delta` (`> min_delta`), `bootstrap_ci` (`ci.low > 0`), and optional `runtime` (`<= max_runtime_s`, rejecting negative runtimes), `complexity` (`<= max_complexity`), and `secondary` (`>=` or `<=` per `secondary_mode`, defaulting to `mode`) gates, where a configured threshold with a missing measurement fails. Provides `passed_gates`, `failed_gates`, `to_dict()`, and `to_json()`.
  - `HoldoutBudget(max_uses=1)` + `HoldoutExhausted`: append-only holdout accounting with `check()`, `record(candidate_id, evaluator, score, timestamp=None)`, `used`, `remaining`, `exhausted`, `entries` (deep-copied tuple), and strict `to_dict()` / `from_dict()` / `to_json()` / `from_json()` round-tripping that rejects malformed, overspent, out-of-order, bool-`use`, or `NaN`-containing records.
- `tests/test_stat_gates.py`: 19 unit tests covering determinism, paired/unpaired max and min modes, exact small-sample bootstrap percentiles, noisy false-positive rejection, valid improvement acceptance, strict `min_delta`, sample count gating, runtime/complexity ceilings, secondary validation score, `NaN`/`inf`/`bool`/negative/overflow rejection, `GateReport` JSON serialization, and `HoldoutBudget` single-use enforcement, immutability, persistence, and damaged-record refusal.

## How it was checked

Executed on the compute cluster (`localhost/ham-test:py313`, job `Jec26a772d574`):

1. Stdlib-only AST import check on `hamstercule/gates.py`: confirmed only stdlib imports (`['__future__', 'copy', 'dataclasses', 'datetime', 'json', 'math', 'random', 'typing']`).
2. `python3 -m unittest -v tests/test_stat_gates.py`: 19 tests passed in 0.092s (`OK`).
3. `quick` check (`python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py`): 109 tests passed in 20.601s (`OK`).

## Worth knowing

- Earlier attempts (`3bd0727`, `0c9d188`) passed all `tests/test_stat_gates.py` tests and were only sent back because `ham/main` at `d0baa48` had 8 pre-existing failures in `test_join_choice.py`, `test_team.py`, and `test_install_reuse.py` (fixed by T019, in `checking`).
- Kept self-contained as requested (not wired into `engine.py` or `ws.py`).

## Anchors

DID Implemented stdlib-only bootstrap CI, multi-gate conjunction evaluation, and single-use JSON HoldoutBudget with unit tests
WHERE hamstercule/gates.py:85-126 bootstrap_delta_ci
WHERE hamstercule/gates.py:129-202 GateReport, evaluate_gates
WHERE hamstercule/gates.py:205-280 HoldoutBudget
VERIFY python3 -m unittest -v tests/test_stat_gates.py
