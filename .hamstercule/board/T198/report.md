# T198: a no-change finish is settled, not landed, in ham metrics

## What changed

- `hamstercule/metrics.py` `agents()`: a run whose verdict is a `task_completed` with `outcome: "no change"` now gets outcome `"no_change"` (with `settled_at` at that event, like landed). A `task_completed` without `outcome` (old events, real landings) stays `"landed"`.
- Per-program tally (`by_program[prog][vN]`) and each A/B cell in `ab_block` gain a `no_change` count; `settled` and `rework_rate` count it in the denominator, so their values are exactly what they were before (they used to count it as landed). Only `landed` moves.
- Board block (`compute()["board"]`): new `landed` (= completed − no change) and `no_change`; `completed` and `rework_rate` unchanged. Text: `Board: N posted, N completed (L landed, K no change), ...`; the per-program agent line ends `, L landed, K no change`; each A/B block prints an `outcomes (landed/no change/sent back):` line per cell under the cells line.
- `units()` needed nothing: it already keeps any run that is not pending or not handed in, so a no-change attempt stays a first settled A/B unit. Pooling per version, the arms, first-edit and time measures are untouched.
- `tests/test_metrics.py`: `Compute.test_a_no_change_completion_is_settled_but_not_landed`: one completion with `outcome: "no change"` (no_change, settled, counted in board/tally/A/B cell) and one without (landed).

## How it was checked

`ham compute run -- sh -c 'cd tests && python3 -m unittest test_metrics test_context'`: Ran 47 tests, OK (skipped=1) (`files/unittest.log`). pytest is not installed on the cluster, so the whole `tests` check was left to the hub.

## Worth knowing

- `hamstercule/context.py:414` (outside this scope) keeps only runs with outcome `landed` or `sent_back`, so its context-arm replay now leaves out no-change attempts instead of counting them as landed. To count them as settled there, add `"no_change"` to that tuple.

## Anchors

DID give no-change completions outcome "no_change" (settled, not landed) in metrics runs, tallies, A/B cells and the board block
WHERE hamstercule/metrics.py:125-128 agents
WHERE hamstercule/metrics.py:1048-1052 compute
VERIFY ham compute run -- sh -c 'cd tests && python3 -m unittest test_metrics'
