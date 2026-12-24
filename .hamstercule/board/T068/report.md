## What changed

Added a one-time retry without `--effort` when an agent quits as it starts because its model takes no effort setting at all (such as Antigravity's `--effort is not supported for model "flash"`).

- `hamstercule/drive.py`:
  - Added `NO_EFFORT = "none"` as a distinct truthy sentinel returned by `unsupported_effort` when a startup error says the model does not support an effort/thinking flag or setting (`EFFORT_NONE`), without listing available efforts.
  - Kept `_efforts_named` checked first across all extracted error texts, so errors that list available efforts behave exactly as before.
  - Updated `run_task` to map `lowered == NO_EFFORT` to `effort = None` (so `command()` omits `--effort`, `started()` and `done.effort` record `None`), guard the retry with `lowered is None` (still keeping the existing `QUICK`, no-tool-call, not-limited, not-login, and single-retry checks), and print a dedicated log line when retrying with no effort flag.
  - Did not change defaults in `hamstercule/ws.py` or `hamstercule/templates/config.toml`.
- `tests/test_effort_fallback.py`:
  - Added `Unsupported.test_no_effort_supported` covering JSON and plain errors stating `--effort` / effort is not supported.
  - Added `Retry.test_retries_once_without_effort_flag` verifying both streaming and non-streaming retry omit `--effort`, record `done.effort` as `None`, and do not retry a third time.

## How it was checked

Ran the targeted test file through `ham compute run`:

- Command: `ham compute run -- python3 -m unittest tests/test_effort_fallback.py` (job `Jcb299b6437f5` on `pve1-gpu`)
- Result: `Ran 10 tests in 16.350s` — `OK` (exit code 0), including log output:
  `T1.do: its model takes no effort setting; trying once more with no effort flag`

## Anchors

DID retry once with no `--effort` flag and `done.effort = None` when a model rejects effort settings without listing alternatives
WHERE hamstercule/drive.py:2460-2471 NO_EFFORT/EFFORT_NONE
WHERE hamstercule/drive.py:2489 unsupported_effort
WHERE hamstercule/drive.py:1777-1968 run_task
VERIFY ham compute run -- python3 -m unittest tests/test_effort_fallback.py
