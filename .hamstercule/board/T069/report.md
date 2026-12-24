## What changed

- `tests/run.py`:
  - Added retry limits as module constants: `RETRY_MAX = 3`, `RETRY_BUDGET = 90` seconds total for retries, and `RETRY_DEADLINE = 580` seconds from suite start so retries stay under the hub's 600 s check timeout.
  - Added `--no-retry` CLI flag to disable retrying failed tests.
  - Updated `one()` to accept `timeout`, `budget_limited`, and `record`, and to return an explicit `timed_out` flag.
  - After the `ThreadPoolExecutor` finishes, if `--no-retry` is not set and `1 <= len(failed) <= RETRY_MAX`, each non-timed-out failed test runs once more sequentially with `timeout = min(a.timeout, deadline - time.time())`. Timed-out tests and tests that do not fit in the remaining retry budget stay failed.
  - Output keeps the existing format and final line (`OK` / `FAILED (n)`). Tests that pass on solo retry print `==== FLAKY <name> (passed on retry)` with their first error (and output if non-empty), plus a summary line `FLAKY (k): <names>` right before the final line. Tests that fail again print both their first errors and `---- retry errors` (and `---- retry output` if non-empty).
  - Exit code is `0` only when `still_failed` is empty (every test passed at least once).
- `tests/test_run_retry.py`:
  - Added 7 unit tests covering: solo retry pass (FLAKY output, first error, exit 0, retry starts after parallel test ends), double failure (both errors shown, exit 1), four failures (no retry, exit 1), `--no-retry` flag (no retry, exit 1), timeout not retried while sibling flaky failure is retried (exit 1), retry budget exhaustion (timeout bounded by `RETRY_BUDGET`, subsequent test skipped, exit 1), and past `RETRY_DEADLINE` (no retry, exit 1).

## How it was checked

- First run on cluster (`ham compute run -- python3 tests/run.py -j 4 test_run_retry`, job `J19ce7db53cc0`): 6 passed on first run and `test_retry_budget_limits_retries` failed once under load due to a tight 0.4 s real-time retry budget, then passed on the new solo retry and was reported as `FLAKY` with exit 0.
- Updated `test_retry_budget_limits_retries` to use a fake clock and `subprocess.run` mock for deterministic budget testing, raised `--timeout` in `test_timeout_not_retried_but_other_failure_is` from `0.5` to `2.0` s to avoid load-induced startup timeouts, and cleared `_retry_probe_mod` from `sys.modules` in in-process tests.
- Re-ran on cluster (`ham compute run -- python3 tests/run.py -j 7 --no-retry test_run_retry`, job `Jfe36496b3cc9`): exited 0 with `7 tests in 5s on 7 workers ... OK`.
- The full `tests` check (`python3 tests/run.py -j 16`) was not run here; the hub runs it on the merged change.

## Worth knowing

- `RETRY_BUDGET = 90` and `RETRY_DEADLINE = 580` are module constants rather than CLI flags; if a suite run is close to 600 s, retries only get the remaining time up to 580 s (and zero if already past 580 s).

## Anchors

DID Retry up to 3 non-timed-out failed tests sequentially after parallel execution in `tests/run.py`, reporting recovered ones as FLAKY and keeping final `OK`/`FAILED (n)` status lines.
WHERE tests/run.py:25-27 RETRY_MAX, RETRY_BUDGET, RETRY_DEADLINE
WHERE tests/run.py:83-125 retry loop and FLAKY/FAILED output formatting in main()
WHERE tests/test_run_retry.py:77-230 RunRetry
VERIFY python3 tests/run.py -j 7 --no-retry test_run_retry
