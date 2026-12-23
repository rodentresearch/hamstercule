# T011: opt-in promotion gates and holdout budget

## What changed

- `hamstercule/gates.py` (new, stdlib only, imported by nothing yet, as asked):
  - `bootstrap_delta_ci(...)` returns `DeltaCI(delta, low, high)`, oriented so above 0 is better in both modes. Paired scores resample the differences; unpaired ones resample each side. Empty, non-finite, bool and non-numeric scores raise `ValueError`.
  - `evaluate_gates(...)` returns `GateReport(passed, gates, summary)`, with `passed_gates`, `failed_gates` and a JSON-ready `to_dict()`. Gates: `samples`, `mean_delta`, `bootstrap_ci`, and optionally `runtime`, `complexity`, `secondary`.
  - `HoldoutBudget(max_uses=1)`: `check()` before the holdout runs, `record()` after it. Both raise `HoldoutExhausted` once the budget is spent. It round-trips through `to_json`/`from_json`.
- `tests/test_stat_gates.py` (new): 19 tests.

## How it was checked

- `python3 tests/run.py -j 4 test_stat_gates`: 19 tests, OK. They include an interval compared with its hand-worked exact value.
- The `quick` check's command: 109 tests, OK.
- The full `tests` check was not run here; the hub runs it.

## Worth knowing

Choices the task left open:
- Added a `samples` gate (`min_samples=2` by default): one score a side gives a zero-width interval, which would otherwise always pass the bootstrap gate.
- Two samples are still weak evidence: when every paired difference is positive, the bootstrap lower bound is always above 0. Set `min_samples` higher (5 or more, say) when wiring this in.
- A limit set without its measurement fails its gate. A measurement given without a limit is not gated.
- The interval is two-sided, so at 0.95 the gate uses the 2.5th percentile.
- A holdout run that gave no score is recorded with score `None` and still uses up the budget.
- `HoldoutBudget` does no file I/O or locking: the caller must save it and keep two processes from spending the same saved budget. Loading refuses overspent, malformed or misnumbered records, but it is not tamper-proof: removing the newest entries is not detected.

## Anchors
DID add standalone promotion gates and a holdout budget, not wired into engine.py or ws.py
WHERE hamstercule/gates.py:82 bootstrap_delta_ci
WHERE hamstercule/gates.py:146 evaluate_gates
WHERE hamstercule/gates.py:191 HoldoutBudget
VERIFY python3 tests/run.py -j 4 test_stat_gates
