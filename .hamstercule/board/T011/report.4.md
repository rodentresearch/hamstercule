# T011: opt-in promotion gates and holdout budget

## What changed

Two new files, byte-identical to attempt 3 (`19c7f7c`), as the orchestrator's answer asked. Nothing imports the module yet.

- `hamstercule/gates.py` (stdlib only):
  - `bootstrap_delta_ci(...)` returns `DeltaCI(delta, low, high)`, seeded, paired or unpaired, with above 0 meaning better in both modes. Empty, non-finite, bool and non-numeric scores raise `ValueError`.
  - `evaluate_gates(...)` returns `GateReport(passed, gates, summary)` with `passed_gates`, `failed_gates`, `to_dict()` and `to_json()`. Gates: `samples`, `mean_delta`, `bootstrap_ci`, and optionally `runtime`, `complexity` and `secondary`.
  - `HoldoutBudget(max_uses=1)`: `check()` before the holdout runs, `record()` after it. Both raise `HoldoutExhausted` once the budget is spent. It round-trips through JSON.
- `tests/test_stat_gates.py`: 19 tests.

## How it was checked

On the cluster with `ham compute run`, in this worktree (base `d0baa48`):

- `python3 -m unittest -v tests/test_stat_gates.py`: 19 tests, OK (job `Ja4816ad8bdd0`, `files/targeted.log`).
- The `quick` check's command: 109 tests, OK (job `Jd28935dea423`, `files/quick.log`).
- Read the import lines of `gates.py`: standard library only.
- Not run: the full `tests` suite. The answer asked for it only if T019 had landed.

## Worth knowing

- **The `tests` check is expected to fail until T019 lands.** The hub recorded it failing the same way on `d0baa48` without this change (8 failures). T019 is the fix: it was still `checking` when I looked, and the local `ham/ham/main` ref was `d0baa48`. I could not refresh that ref (`git fetch` and `git ls-remote` failed here). Please check T011 after T019 lands. T019's test fixes are not copied here.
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
