# T055: an opt-in budget on `eval.final_cmd`

## What changed

New setting `eval.final_budget` (default 0: no limit, the run ends as before): how many times `eval.final_cmd` may score a candidate in the whole run.

- **Who gets the uses.** One candidate is scored at a time, the champion first, then the others by their `eval.cmd` score. A champion that ablation reduced takes a second use for the version handed in, if one is left.
- **Who can be the result.** A finalist that `final_cmd` did not score is never chosen over one it did. If the champion has no such score, it stays the result with its `eval.cmd` score, whatever the others have.
- **What counts.** The use is saved in `state.json` (`final_uses`, counted by `gates.HoldoutBudget`) before the command starts, so it survives `ham extend`, a restart and a stop midway. A `gate.NoVerdict` gives it back.
- **Scored before.** A candidate is recognised by its content. It keeps its result, a failure included, and costs no use.
- **Two processes.** `run_final` holds a file lock (`local/final.lock`) while a candidate is scored. A second scorer waits, and the phase does not move on meanwhile. The lock of a process that died is free.
- **What is said.** `ham status` and the final report say which command the result's score is from and how many uses are left. The harness adds that line to `final/report.md` itself, and the writer and the auditor are told it.
- **Refused at load:** a budget without a `final_cmd`, a negative or a fractional one.
- `ham stop` now changes the state under the workspace lock. Without it, it could write back an old state and lose a use.

## How it was checked

All through `ham compute run`; all passed.

- `tests/test_final_budget.py` (new, 7 tests) covers the three behaviours of the task, plus: budgets of 2 and 3, a champion that fails `final_cmd`, a reduced champion, a stop midway, a `NoVerdict`, two scorers at once, the refused settings. It ran with the rounds, ablation, promotion, config and gates suites: 149 tests (job `J946542ac15cf`; no log kept in `files/`).
- The six files of the `quick` check, run through `tests/run.py`: 109 tests (`files/quick.log`).
- Suites near the change (platform, private state, metrics, team, ablation, replay and others): 186 and 178 tests (`files/near1.log`, `files/near2.log`).
- The real `ham status`, `extend` and `stop` on a toy run with a budget of 1 (`files/cli_check.py`, `files/cli.log`): `final_cmd` ran once over two finishes, and the second report says its result was not scored by it.
- Not run: the full `tests` check, which the hub runs. The stop midway was simulated with an exception inside the evaluator call, not by killing a process.

## Worth knowing

- **Two sentences of the task pull apart.** "Cannot be selected over one that was [scored]" would keep the old champion after an extend, yet the listed behaviour wants the new one presented without a `final_cmd` score. I followed the behaviour: the rule holds between finalists once the champion has had its look, and a champion without one stands.
- **A stop midway spends the use** though nobody saw a score. With a budget of 1 that run ends on the `eval.cmd` score. Raising the setting (then `ham freeze`) allows another look.
- Uses made before the setting was switched on are not counted; `config.toml` says so.
- A candidate that cannot be read file by file (a link inside it, say) is never recognised later, so scoring it again costs another use.
- `prompts/writer.md` still says that the last evaluation chose the result. It is outside the scope, so the text put in below it corrects that when a budget is set. `INFO.md` does not mention the setting, for the same reason.
- My edits were applied with two small Python scripts on this machine, not through `ham compute`; no project code or test ran here.

## Anchors

DID add eval.final_budget: a saved, locked count of eval.final_cmd uses, the champion first
WHERE hamstercule/engine.py:1010 final_look
WHERE hamstercule/engine.py:1060 run_final
WHERE hamstercule/render.py:723 final_score
VERIFY python3 tests/run.py -j 8 test_final_budget
