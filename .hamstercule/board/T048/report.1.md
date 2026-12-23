# T048: near-duplicate candidates are not evaluated, when the owner asks for it

**None of this has been run: neither the change nor its new tests.** Compute refused all four uploads (see "How it was checked").

## What changed

K002's premise still holds: `nearest` in `engine.py` and every caller of it compare only the text of `approach`, never the candidate's code.

Two settings in `[round]`, described in the config template:

- `skip_repeats = false`: the switch. Off, `run_gates` goes straight to what it did before.
- `repeat_similarity = 0.95` (0 to 1, checked on load; the default is the novelty module's own). Its description says to raise it when drafts tune constants or make small changes to long files.

With the switch on, in `run_gates`, outside the workspace lock:

- Each candidate is compared with the candidates of this run that have a score. One at or above the threshold gets a `gate.json` with no score that names the earlier candidate, its score and the similarity.
- Its record entry has the new status `repeat`, with `gate_ok` and `gate_score` empty and no objection. So it cannot become champion, no verifier is asked, no lesson is marked down and no direction is excluded. It does not count towards the three attempts after which a parent is dropped as a starting point.
- `record.md`, the round summary, the planner's digest and the provers' list of tried approaches all name what it repeats. A plan cannot continue `from` a repeat.
- Two alike in one round: the first is evaluated and the second waits for the next step. It is then a repeat if the first got a score, and is evaluated if the first failed.
- The profile of each candidate sent to the evaluator is kept in `.hamstercule/local/novelty/` (never published). That file also records the decision to evaluate, so a restart does not decide again; `gate.json` does the same for a repeat.
- Folders, links, binary or non-UTF-8 files, files above 512 KB, and files whose profile takes over 30 seconds are evaluated as usual. Profiles are made in a separate process, since an agent wrote the text.
- Candidates scored before the switch was turned on are profiled once, only if their file has not been written since and no other candidate uses its path.

`tests/test_novelty_gate.py` is new, with 8 tests, including the two behaviours the task lists.

## How it was checked

- By reading only: the callers of `gate.json`, the uses of an attempt's status, and the tests against the scripted agent.
- `ham compute run` was tried four times, for the new tests and, the last two times, also `test_fix_f`, `test_next_config`, `test_ablation_config`, `test_rounds`, `test_research_flow` and `test_ablation_engine`. Each time the hub refused the upload: the account's attachments are at `team.blob_quota_mb` (500 MB). Both executors were online and idle.
- Nothing was run on this machine instead, as the task forbids it. The hub's checks will be the first run of this code.

## Worth knowing

- A candidate whose evaluation failed is not something to repeat: a one-line repair of it is evaluated. The baseline is not compared with either, since no draft made it.
- A small repair of a candidate that got a score but was rejected by a verifier can be skipped at 0.95 when the file is long. The threshold is the only guard.
- Blind pairs and control rounds are compared too, as the task makes no exception. The second of a blind pair that agrees gets no score.
- `INFO.md` and the hub's event text are outside the scope: the new event `repeat` is written to `events.jsonl`, but the hub's feed does not show it.

## Anchors

DID `round.skip_repeats` keeps near copies of scored candidates from the evaluator; not run before hand-in
WHERE hamstercule/engine.py:1073 without_repeats
WHERE hamstercule/engine.py:1038 scored_before
WHERE hamstercule/render.py:744 _repeat
VERIFY python3 tests/test_novelty_gate.py
