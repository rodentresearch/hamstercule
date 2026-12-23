# T048: near-duplicate candidates are not evaluated, when the owner asks for it

## What changed

K002's premise still holds: `nearest` in `engine.py` compares only the text of `approach`, never the candidate's code.

This is attempt 1 (7c1ffb8) with its two failures fixed:

- `run_gates` read `ws.cfg` before looking whether there was anything to score, which broke `test_fix_d` (`run_gates(None, [])`). It now looks at `todo` first.
- The new test's helper read `state()["gates_due"]`, which is not set until a round first reaches the prove phase. It now uses `.get`.

I also corrected the setting's description: only the candidate's own file is compared, and 1 still matches copies that differ in names, comments or layout.

Two settings in `[round]`:

- `skip_repeats = false`: the switch. Off, rounds go as before.
- `repeat_similarity = 0.95` (0 to 1, checked on load). Its description says when to raise it.

With the switch on:

- Before the evaluator runs, each candidate is compared with this run's candidates that have a score. One at or above the threshold gets a `gate.json` without a score that names the earlier candidate, its score and the similarity.
- Its record entry has the new status `repeat`, no gate result and no objection. It cannot become champion, is not verified, and is neither a failure nor a dead end.
- `record.md`, the round summary, the planner's digest and the provers' list of tried approaches name what it repeats.
- Of two alike in one round the first is evaluated and the second waits. The second is a repeat if the first got a score, and is evaluated if the first failed.
- Profiles and the decision to evaluate are kept in `.hamstercule/local/novelty/`, so a restart neither decides again nor profiles again.
- Folders, links, binary or non-UTF-8 files, files above 512 KB and files whose profile takes over 30 seconds are evaluated as usual.

## How it was checked

All through `ham compute run`; every job ended OK:

- 243 tests: `test_novelty_gate`, `test_fix_d`, `test_novelty`, `test_ablation_engine`, `test_ablation_config`, `test_next_config`, `test_rounds`, `test_research_flow`, `test_fix_f`, `test_gate_review`, `test_lineage`, `test_metrics`, `test_prompts`.
- 364 tests in four jobs after the last edit (the config description), some of them repeated from above: logs `files/a.log` to `files/d.log`.
- `test_novelty_gate` runs whole rounds with a real evaluator that logs each run. A draft that only renames variables is not evaluated and `record.md` names `R001/P1`; with the setting off the same draft is evaluated. It also covers two alike in one round, a restart, a failed twin, the threshold, and folders and binary files.
- The whole `tests` check was not run here, as the task says the hub runs it.

## Worth knowing

- Only the artifact's own file is compared. If candidates load other files that drafts change, two that differ only there look the same: leave the setting off for such runs.
- A small repair of a candidate that got a score but was rejected by a verifier can be skipped at 0.95 when the file is long. The threshold is the only guard.
- The baseline is not compared with: no draft made it. Blind pairs and control rounds are compared, as the task makes no exception.
- `INFO.md` and the hub's event text are outside the scope: the new event `repeat` is in `events.jsonl`, but the hub has no wording for it.

## Anchors

DID With `round.skip_repeats` on, near copies of scored candidates never reach the evaluator and are recorded as `repeat`
WHERE hamstercule/engine.py:1073 without_repeats
WHERE hamstercule/engine.py:1038 scored_before
WHERE hamstercule/render.py:744 _repeat
VERIFY python3 tests/run.py -j 4 test_novelty_gate test_fix_d
