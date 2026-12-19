# T219: a check that fails because its executor or the cluster failed is rerun, not blamed on the change

## What changed

All in `hamstercule/board.py`, with two tests in `tests/test_board.py`.

1. **Classifier, one place for the signatures.** `INFRA` (board.py:2394) lists the job errors that mean
   the check's machinery failed: `no longer runs it` (executor restarted), `went silent`,
   `it ran past its time` (the hub's wait gave up), `the job is gone`, `not run on the cluster` (submit
   failed, cluster unreachable), `has not been heard from` (named host gone). `infra(check)` (board.py:2398)
   returns the matching signature only when `ok is False` and `exit is None`. It reads the job's `error`.
   For older records that have no `error`, it reads the last line of the tail. If the executor itself timed
   the check out (`timed_out`, no error), that is **not** counted as infra, because a change can hang.
   `run_remote` now also returns the job's `error`.
2. **Rerun once.** `checked(hub, name, commit, tasks)` (board.py:2407) wraps `hub.check_runner`. After an
   infra failure it reruns the check once on the same commit. If the rerun gives a verdict, that verdict
   counts (a pass lands the change, tagged `reran`). If the rerun is infra again, the result is
   `ok: None, infra: <sig>`. Each infra failure writes a `check_infra` event (`tasks, name, commit, why,
   executor, rerun`). `judge` and the merge queue (`batch.run`) both go through it.
   - An infra result in `judge` returns `{"infra": ...}`.
   - In `batch`, an infra result on the first combined run, or on any group in `settle`, holds every change
     in that group (`hold`). The group is not halved, so no change is blamed.
   - `record` (board.py:2546) leaves a held change in its current state (checking or integrating),
     unchanged: it is not sent back, gets no bounce and no pitfall. The first infra hold sends one note to
     `to-maintainers` and to the task's thread. `item["infra"]` counts the passes, and a later verdict
     clears it.
   - `work` keeps a `held` set, so a held change is tried again at the next landing pass (the next `work`
     call), not again in the same one.
3. **Comparison with the base.** If a change fails with an exit code, `blamed()` (board.py:2452) asks
   `base_result()` about the tree the change was merged onto (`ham/main` in `judge`, the settled `base`
   inside a batch). Base runs are bounded:
   - If an item landed exactly that tree through the same check, the base counts as passing and nothing runs.
   - If that tree passed the same check earlier in the batch, the cached pass is used.
   - Otherwise the check runs on the base, at most once per check per landing pass (`_BASE_RUN`, cleared in
     `work`). Results are cached per (repository, check, commit). Infra or no-verdict base runs are not cached.

   If the base fails with the **same exit code**, a second reason line is added ("fails the same way on the
   integration branch without this change ...") and the maintainers get a `check-base` note
   (+ a `check_base_fails` event). The change is still sent back. In every other case the reason is exactly
   `failed_check(d, check)`, as before.

Not changed: what a real failure sends back and its reason text; batching and halving when results are
real failures. `ham metrics` does not yet count `check_infra` / `check_base_fails`: hamstercule/metrics.py is
outside this task's scope, but the events carry what it needs.

## How it was checked

- New tests in `tests/test_board.py` (class `Repairs`, using the existing `Hub` stub with a scripted runner):
  - `test_a_check_whose_machinery_failed_is_rerun_and_twice_waits_in_checking`: classifier cases (lost
    executor, hub timeout, unreachable cluster match; an exit code or an executor-side `timed_out` does
    not). One lost executor followed by a passing rerun lands the change (2 runs). Two lost executors in
    each of two passes leave the change in `checking`, attempt 1, no `why`, `infra == 2`, one maintainers
    note, 5 `check_infra` events. Once the cluster is back, the next pass lands it and clears `infra`.
  - `test_a_real_failure_goes_back_as_today_and_one_the_base_shares_says_so`: a genuine failure goes back
    with `why == failed_check(...)` exactly, after 2 runs (change + base once). When `ham/main` itself fails
    the same way, the reason gets the extra line and a `check-base` note goes to the maintainers.
- `ham compute run -- sh -c 'cd tests && python3 -m unittest test_board test_board_more test_fix_e
  test_gate_review test_fix_f test_meet'`: **Ran 137 tests, OK** (log: `files/near-tests.log`). These
  are all the test files that use `check_runner`, `run_remote`, `failed_check`, `board.work` or `board.batch`.
  The full `tests` check was not run here; the hub runs it.
- The real T174, T175 and T179 `check.1.json` records (exit None; tails ending in `it ran past its time`
  or `pve1-gpu no longer runs it ...`) have the shapes the classifier matches through the tail fallback.

## Worth knowing

- A hub stopping during `compute.wait` cancels the job with "it ran past its time". That now counts as infra
  and holds the change instead of sending it back, which is the better outcome.
- A failing change now costs one extra check run on its base unless the base is already known. When the base
  is the tip a change just landed through that check, no extra run is needed.

## Anchors
DID infra check failures are rerun once, then held in checking with one maintainers note; real failures compare with the base
WHERE hamstercule/board.py:2394-2468 INFRA infra checked base_result blamed
WHERE hamstercule/board.py:2546-2558 record infra hold
WHERE tests/test_board.py:1146-1195 Repairs infra and base tests
VERIFY cd tests && python3 -m unittest test_board.Repairs
