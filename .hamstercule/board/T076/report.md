# T076: Do not re-check after a no-file-change upstream merge

## What changed

Kept `board.result_key` commit-scoped (unchanged) and deferred advancing `ham/main` for upstream commits whose tree equals `ham/main`'s while checks run, taking them in as soon as a check finishes or none is running.

- [hamstercule/hub.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T076.do/hamstercule/hub.py):
  - Added `self._upstream_deferred = None` and `self._board_working = 0` on `Hub.__init__`.
  - Split `Hub.track_upstream` into fetching `refs/ham/upstream` (still immediately calling `_upstream_moved()` when `refs/ham/upstream` changes so `mirror_tasks()` retires completed task branches even while `ham/main` waits) and `_merge_upstream_locked(up, theirs, now, defer)`, which re-reads `ham/main` under `self.ws.lock()`.
  - Added `_checking_now(st)` returning `bool(getattr(self, "_board_working", 0)) or bool(st.get("checks"))`, covering both in-process `board.work` (including the gap between `under_way` exiting and `land` executing) and checks running in another process. Did not gate on `self.busy.locked()` so unrelated `score()` runs do not stall upstream merges.
  - Handled all three `update-ref` paths in `_merge_upstream_locked`:
    1. Resolved conflict merge (`upstream_unmerged` with `state == "completed"`, which always writes `main^{tree}`).
    2. Fast-forward (`main` is an ancestor of `theirs` and no `.hamstercule/` entry in `theirs`) when `theirs^{tree} == main^{tree}`.
    3. Three-way `merge-tree` (after stripping `.hamstercule/` when present) when the resulting tree equals `main^{tree}`.
    When `defer` and `_checking_now(st)` are true on any of these, `self._upstream_deferred` is set to `theirs` and `ham/main` is left alone; commits with file changes and conflicts still land/post immediately and clear `_upstream_deferred`.
  - Added `_take_upstream_locked(now)` (called under `self.ws.lock()`, passing `defer=False`) and `_upstream_moved()` (clears `self.pushed` under `self.publishing` and sets `self.dirty`). If `update-ref` fails with `defer=False`, `_upstream_deferred` is kept for retry.
- [hamstercule/board.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T076.do/hamstercule/board.py):
  - Added `_work_enter(hub)` and `_work_leave(hub, now, take=True)` (no-ops on fake hubs without `_board_working`) to track active `board.work` calls under `hub.ws.lock()`.
  - In `work()`, right after `record()` and `save(ws, st)` inside the same `ws.lock()` hold, calls `hub._take_upstream_locked(now)` when `hub._upstream_deferred` is set, not interrupted, and no result in the iteration is in `integrating`, `review`, `infra`, or `base_wait`. That applies a deferred no-op upstream commit immediately after a landing (or send-back) and before the next queued change merges, so a steady queue never starves it and the next change starts from it with a single check.
  - In `work()`'s `finally`, `_work_leave` decrements `_board_working` under `hub.ws.lock()` and drains `_upstream_deferred` in the same lock hold when exiting cleanly (`done and not interrupted` and `_board_working == 0`).
- [tests/test_upstream_recheck.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T076.do/tests/test_upstream_recheck.py):
  - Added 7 real-repository tests covering: fast-forward no-op merge during check (including `self.pushed` reset, commit-scoped `result_key`, and `hub.push()` to the bare mirror), non-fast-forward `merge-tree` no-op merge with `.hamstercule/` stripped, steady queue (`batch=1`) draining between consecutive checks, upstream file change arriving after a deferred no-op commit and forcing a re-check, resolved-conflict path deferral, cross-process deferral via `st["checks"]` plus immediate landing when idle, and `batch=8` merge queue deferral.

## Worth knowing

- **Mirror, push, and workflow callers checked**:
  - `Hub.mirror_tasks()` reads `refs/ham/upstream`, not `ham/main`, and `track_upstream()` still calls `_upstream_moved()` as soon as `refs/ham/upstream` moves, so completed task branches still retire immediately.
  - `Hub.pull_request()` and `githubapp.workflow_edits()` read `self.upstream_rev(team)` (`refs/ham/upstream`), so they see the new upstream commit even while `ham/main` waits.
  - `Hub.push()`, `push_mirror()`, and `push_code()` push `ham/main` non-force; because `ham/main` only moves forward, pushes stay valid.
  - `.github/workflows/land-tasks.yml` checks `merge-base --is-ancestor origin/main origin/ham/main`. While a check waits on `M0`, `M0` is already an ancestor of `origin/main` so the workflow exits 0. Because `board.work()` takes in the deferred upstream commit inside the same `ws.lock()` hold as `record()` saving `st`, `ham/main` already contains upstream before the next `commit_state` / `push`; if an already-dirty publisher tick happened to push `CA` in the brief gap between `land()` and `record()`, `land-tasks.yml` reports divergence once without touching `main` and the next push of the merged `ham/main` clears it.
- **Who runs beside `board.work`**: `httpd.py` runs `hub.cycle()` -> `hub.track_upstream()` on the main thread, `hub.work()` on the worker thread, `commit_state` + `push` and `stepper` in `start_publisher` threads, and `follow.poll()` only restarts when `hub.busy` is free. Separate CLI processes invoking `track_upstream()` see `st["checks"]` in `board.json`.
- **Deferral scope**: Deferring applies while `board.work()` or `st["checks"]` is active, not while an item sits idle in `review` waiting for another model family (which could otherwise stall upstream for up to `4 * most`).
- **Why this approach**: Deferring in `track_upstream` and draining inside `board.work()` keeps `board.result_key` untouched, requires no force-push or tree-equivalence cache, and closes the starvation gap under a steady queue without extra locks.

## How it was checked

- Ran a single batched job via `ham compute run` (`J76856fad9341`, container `localhost/ham-test:py313` on `pve1-gpu`, exit 0, 3m14s) with `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest`:
  - `tests/test_upstream_recheck.py`: 7 tests in 3.064s, OK
  - `tests/test_mirror_retry.py tests/test_base_fails.py tests/test_parallel_queue.py`: 23 tests in 48.351s, OK
  - `tests.test_team.ServedCode tests.test_private_state.Leaks tests.test_platform.Publishing`: 15 tests in 103.540s, OK
  - `tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py` (`quick` check): 109 tests in 24.340s, OK
- Did not run the full `tests` check (`python3 tests/run.py -j 16`); the hub runs it.
- Earlier compute jobs during iteration: `Ja4ae2402d0f4` failed because the container workspace is read-only for `__pycache__` during `py_compile`; `J2bf144b10bb9` failed in the new tests because test setup had not registered `alice` in `team["members"]` and queried `event["type"]` instead of `event["event"]`; `J056d2893f968` passed 6/7 new tests and failed `test_batch_defers_noop_merge_and_takes_it_after_landing` because it mutated `self.ws.cfg` instead of `self.hub.ws.cfg`.

## Anchors

DID Defer no-file-change upstream merges in all three `track_upstream` update-ref paths while checks run, and drain them right after `board.work` finishes each landing or exits.
WHERE hamstercule/hub.py:2870-3007 _checking_now/_take_upstream_locked/_merge_upstream_locked/track_upstream
WHERE hamstercule/board.py:3405-3501 _work_enter/_work_leave/work
WHERE tests/test_upstream_recheck.py:20 UpstreamRecheck
VERIFY ham compute run -- sh -c 'PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest -v tests/test_upstream_recheck.py'
