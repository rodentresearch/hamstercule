# T081: Guard tracked files named in `[board.checks]`

## What changed

- Added `_check_tokens`, `_blobs_at`, and `check_runners` in `hamstercule/board.py` to parse `[board.checks]` commands with `shlex.split`, keep normalized repository-relative words that exist as blobs on `base` (ignoring unparseable commands, directories, globs, absolute/`..`/workspace paths, and files only imported indirectly), and exclude files that match `board.tests` and define tests on `base` (using `_code_lines` and `defines_tests`, reusing `_TEST`).
- Updated `touches` in `hamstercule/board.py` to union explicit `board.guarded` matches with `check_runners(ws, item["base"], files)` into `item["guarded"]`, keeping them checked alone (via `alone`) and noting their source (`board.guarded`, `[board.checks]`, or both) in the `guarded` task message.
- Added `with_base_files` and `base_cannot_run` in `hamstercule/board.py` (without changing `run_check`, so hub, cluster, and GitHub check runners all work through the same commit overlay), added optional `base=False` forwarding on `checked` and `run_checked`, and updated `judge` and `record` to re-run a passing check with the base's version of changed runner files on the candidate tree:
  - if the base's version fails while the change's own version passes, the change is sent back (`state="open"`) with `check.base_runner` recording `ok: false`, `own_ok: true`;
  - if the base's version cannot run (unknown/unrecognized/invalid CLI option or exit 126/127 without test failure lines), the change is not blamed, `check.base_runner` records `skipped: true`, and a `base-runner` hub note is posted on the task;
  - `infra` and `interrupted` outcomes on the base-runner run wait or re-judge like the primary check.
- Updated the `guarded` comment in `hamstercule/templates/config.toml` to document automatic guarding and base-version re-runs for check-command files.
- Added `tests/test_guarded_runner.py` covering discovery filtering, solo guarded checking vs unguarded test files, catching a runner that hides a failure, noting an unrunnable base runner without blaming, and `base_cannot_run` classification.

## How it was checked

- Ran `test_guarded_runner`, `test_gate_review`, `test_next_config`, `test_board_more`, `test_base_fails`, and `test_flaky_report` via `ham compute run` (`Jdcde43c5fbde`): all 44 existing tests passed; 3 new tests failed in test setup because `_submit` wrote too short a report (fixed immediately in `tests/test_guarded_runner.py`, and moved `base_notes = []` initialization above `if item["state"] == "checking" or moved:` in `judge`).
- Re-ran via `ham compute run` (`J9c107eb9b416`): `python3 tests/run.py -j 4 test_guarded_runner test_standing test_parallel_queue test_next_blind test_next_monitor test_next_replay test_next_wrap test_next_release` passed (136 tests, `OK`), and an inline assertion confirmed `board.defines_tests` is `False` for `tests/run.py` and `True` for all six test files listed in `quick` (`QUICK_AND_RUN_OK`).
- Did not run the full `tests` check (`python3 tests/run.py -j 16`), leaving it for the hub.
- Verified with `git status --short` that only the three declared scope paths (`hamstercule/board.py`, `hamstercule/templates/config.toml`, `tests/test_guarded_runner.py`) were changed.

## Worth knowing

- Overlaying the base's runner files into a temporary commit (`with_base_files`) avoids modifying `run_check` at all, so the second run works identically on the hub, on cluster executors (`git archive`), and on GitHub Actions.
- `base_cannot_run` intentionally matches CLI option errors (`unrecognized`/`unknown`/`unexpected`/`no such` arguments/options/flags, `invalid` option/flag/choice, `flag provided but not defined`, `option ... not recognized`, `the following arguments are required`) and exits 126/127 only when no test failure lines appear; it does not match `OSError: [Errno 22] Invalid argument` or `ImportError`.
- On `tests/test_guarded_runner.py` alone, `test_gate_review` / `test_next_config` / `test_board_more` / `test_base_fails` / `test_flaky_report` passed in `Jdcde43c5fbde` and were not re-run in `J9c107eb9b416` because no code in `hamstercule/` changed between those two runs.

## Anchors

DID Guard tracked check-command files automatically (excluding test files that define tests) and re-run passing checks with the base's version of those files.
WHERE hamstercule/board.py:1928-1995 check_runners, touches
WHERE hamstercule/board.py:2661-2711 with_base_files, base_cannot_run
WHERE hamstercule/board.py:3109-3215 judge, record
VERIFY python3 tests/run.py -j 4 test_guarded_runner test_gate_review test_next_config test_board_more test_base_fails test_flaky_report
