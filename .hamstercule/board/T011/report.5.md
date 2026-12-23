# T011: opt-in promotion gates and holdout budget

## What changed

Two new files, byte-identical to attempt 4 (`4591a06`), as the orchestrator's answer asked. Nothing imports the module yet.

- `hamstercule/gates.py` (stdlib only):
  - `bootstrap_delta_ci(...)` returns `DeltaCI(delta, low, high)`, seeded, paired or unpaired, with above 0 meaning better in both modes. Empty, non-finite, bool and non-numeric scores raise `ValueError`.
  - `evaluate_gates(...)` returns `GateReport(passed, gates, summary)` with `passed_gates`, `failed_gates`, `to_dict()` and `to_json()`. Gates: `samples`, `mean_delta`, `bootstrap_ci`, and optionally `runtime`, `complexity` and `secondary`.
  - `HoldoutBudget(max_uses=1)`: `check()` before the holdout runs, `record()` after it. Both raise `HoldoutExhausted` once the budget is spent. It round-trips through JSON.
- `tests/test_stat_gates.py`: 19 tests.

## How it was checked

On the cluster with `ham compute run`, in this worktree (base `d0baa48`), job `J52b13d81ceed`, log in `files/checks.log`:

- `python3 -m unittest -v tests/test_stat_gates.py`: 19 tests, OK.
- The six `tests/test_next_*.py` files that earlier reports give as the `quick` check: 109 tests, OK.
- Read the import lines of `gates.py`: standard library only.
- Not run: the full `tests` suite, which the answer asked for only once T019 has landed.

## Worth knowing

- **The `tests` check is expected to fail again until T019 lands.** The 8 tests that failed in the last check (`check.4.json`) are in `test_join_choice`, `test_install_reuse` and `test_team`; none is in `test_stat_gates`. The hub recorded the check failing with the same exit code on `d0baa48` without this change.
- T019 is the fix. It was still `checking` when I looked, and the local `ham/ham/main` ref was `d0baa48`; I could not refresh that ref (`git fetch` failed here). Its test fixes are outside this task's scope and are not copied here. Please check T019 first, then T011.
- The `samples` gate (`min_samples=2` by default) is an addition: one score a side gives a zero-width interval, which would pass the bootstrap gate on any improvement.
- Two samples are still weak evidence: if every paired difference is positive, the lower bound is always above 0. Use a higher `min_samples` when wiring this in.
- A limit set without its measurement fails its gate. A measurement without a limit is not gated.
- `HoldoutBudget` does no file I/O or locking. The caller saves it and keeps two processes from spending the same saved budget. Removing the newest entries from a saved budget is not detected.

## Anchors

DID add standalone promotion gates and a holdout budget, not wired into engine.py or ws.py
WHERE hamstercule/gates.py:85 bootstrap_delta_ci
WHERE hamstercule/gates.py:154 evaluate_gates
WHERE hamstercule/gates.py:205 HoldoutBudget
VERIFY python3 -m unittest -v tests/test_stat_gates.py
