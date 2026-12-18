# T201: a cluster check records its run time apart from its queue time

## What changed

- `hamstercule/board.py`: new `job_times(job)` reads the compute job record: `queued` = `started - t` (submitted to started), `ran` = `ended - started`; `{}` when the job never started. `run_remote` adds these to what it returns.
- `run_check`, offloaded branch: `seconds` is now the job's run time (`ran`, popped so it is not stored twice) and `queued` is kept beside it. If the job never started (refused, canceled in the queue), `seconds` falls back to the wall time, as before, with no `queued`. The local branch is not changed: `seconds` is still the wall time and there is no `queued`.
- `queued` is passed on where `seconds` is copied: through a new `check_gist()` used for `hot_check`/`required_check` in `judge` and `batch` (same four keys as before, all still present, plus `queued` only when there is one), and on the `checked` event in `record`.
- How checks run, their timeouts and pass/fail are the same as before. `hub.py`'s evaluation path also calls `run_remote`, so its result now carries `ran`/`queued` too. Its `seconds` is still the wall time, because hub.py is outside this task's scope.

## How it was checked

- `tests/test_board_more.py` `CheckTimes`: a fake compute job submitted at 1000, started at 1400 and ended at 1445 gives `seconds == 45` and `queued == 400`, and the gist keeps both. A local check run on the same commit (real `python3 check.py`) passes with `seconds < 60` and has no `queued`. On the old code this test fails: `seconds` would be the wall time (≈0) and there would be no `queued`.
- Cluster job Jc8cff1efd039 (pve1-cpu): `python3 -m unittest test_board_more.CheckTimes`: OK; `python3 -m unittest test_board test_board_more`: 62 tests, OK. The executor has no pytest, so the tests ran under unittest. The full `tests` check was left to the hub.

## Anchors
DID offloaded check: seconds = job ran (started→ended), queued = started − submitted
WHERE hamstercule/board.py:2042-2058 job_times, check_gist
WHERE hamstercule/board.py:2066-2080 run_check
WHERE tests/test_board_more.py:95 CheckTimes
VERIFY cd tests && python3 -m unittest test_board_more.CheckTimes
