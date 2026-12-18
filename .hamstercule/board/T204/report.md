# T204: context replay scores the selector's picks against what agents used; defaults set from the sweep

## What changed

All in `hamstercule/context.py` and `tests/test_context.py`.

1. **`python3 -m hamstercule.context replay LOG... [--root DIR] [--base B,S,F,W] [--json] [--program agy]`** (`main`, `replay`, `replay_task`, `measure`, `choose`, `replay_text`; the method is in `REPLAY_DOC`). It keeps the landed do tasks among the logs (board state `items[tid].landed`, kind do). Each task's issue time is its first `task_open`, or the n-th one for a log named `T###.do.<n>`. At that time it rebuilds the candidates the selector would have seen:
   - the task thread's agent notes and the team and owner threads written before then (`from_thread`/`from_team` take `before=`);
   - the library entries and open lessons shared before then (`from_library(before=)`), with the status and citation weight they had at that time (`_as_of`, `weights_at`: `library.weights` with only the earlier citing events);
   - the earlier-task notes of the seed the task's prompt showed (`seed_of` parses `## Where to start`).
   It then runs `select()` for every setting in `SWEEP` (budget 2000–6000 in steps of 1000, per-source cap 1–3, score floor 0/0.3/0.5, weight handling add/mul/cap = 135 settings). Each pick is scored against what the agent used, by the census rule (`census.used` over `census.touched` of the log, in `used_by`): a library entry or lesson is used when a ham call names its id; a note or earlier task when a ham call names it, or `ham notes` was run on its thread; an earlier-task note also when one of its files or WHERE paths is touched, or a search holds its WHERE symbol. For each setting it prints precision (used/picked), used-chars share and recall (used picks/used candidates), per source and over all, pooled over tasks. It also prints the base, the chosen setting (best precision at no lower recall than the base; ties go to higher recall, then fewer chars), n, and a plain warning when n < `MIN_N` = 20.
2. **New selector knobs**: `FLOOR` (no pick scores under it) and `WEIGHTING` (`score(weighting=)`: `add` = relevance + weight as before, `mul` = weight × relevance, `cap` = min(weight, relevance)). `select` takes `floor` and `weighting`. Its budget and per-source defaults are now read when it is called, not when the function is defined. `rerank` (ham recall from a worktree) uses the same scorer, so it follows `WEIGHTING`.
3. **Defaults set from the sweep**: `BUDGET` 6000 → **5000**, `PER_SOURCE` **3** (unchanged), `FLOOR` **0.5**, `WEIGHTING` **cap**.
4. Off arm: board.py, messages.py and the prompt code are not touched. A task in the off arm never calls `pick`/`select`, so its prompt is the old one (`Prompt.test_the_off_arm_gets_todays_prompt` still passes; it rebuilds the off-arm prompt and compares it byte for byte).

## The sweep (n = 17)

There are 17 landed do tasks with a log on this node: T038 T046 T057 T060 T061 T074 T075 T077 T081 T153 T180–T185 T192. The other 21 logs are skipped as not landed. Together they have 1,955 candidates; 96 of them were used (anchor 17, lesson 25, library 51, thread 0, team 3). Full table: `files/replay.txt`; per-setting JSON: `files/replay.jsonl`.

| setting (budget/cap/floor/weight) | picked | used | precision | used-chars share | recall | chars/task |
|---|---|---|---|---|---|---|
| 6000/3/0/add (T184, base) | 145 | 27 | 0.19 | 0.18 | 0.28 | 3,598 |
| **5000/3/0.5/cap (chosen, now default)** | 130 | 27 | 0.21 | 0.20 | 0.28 | 3,259 |
| 2000/2/0.5/add (best precision overall) | 61 | 20 | 0.33 | 0.33 | 0.21 | 1,391 |

The chosen setting picks the same 27 used items as T184's defaults. It drops 15 picks nobody used: 5 lessons and 10 team notes. That saves about 340 chars per task. Per source at the chosen setting:
- anchors: precision 0.85, recall 1.00;
- lessons: 0.09 / 0.16;
- library: 0.08 / 0.08;
- team: 0.11 / 0.67.

**n = 17 is too small to choose with confidence, and the replay says so.** The gain is 15 unused items dropped out of 145. Weight handling barely matters on these tasks: at 6000/3/0.5, add, mul and cap all pick the same 27 used items. The defaults follow the stated rule, but treat them as a lead and re-run the replay when more tasks have landed.

## How it was checked

- `ham compute run -- python3 tests/run.py -j 8 test_context test_recall test_census test_board test_prompts`: 78 tests OK (job J7c7e6553ee49). New tests in `tests/test_context.py`, class `Replay`, on a tiny fixture workspace:
  - `test_candidates_are_those_of_issue_time_and_used_is_the_census_rule`: a lesson shared after issue and a note written after issue are not candidates; `ham read K001` and a Read of the anchor's file make exactly those two used.
  - `test_sweep_scores_every_setting_and_prints_per_source`: every setting is scored; precision = used/picked; the base picks 4 with recall 1.0; the chosen setting is at least as good on both; `main(["replay", ...])` prints one row per setting, one `<- chosen`, and the n warning.
  - `test_weight_handling`: the three weight rules.
- Real data: job J22d44cf75220 ran `files/job.sh` (replay with `--base 6000,3,0,add`) over the 38 do-task logs. Job J49e2c5b5079f re-ran it with the new defaults and printed `<- chosen <- base` on the same row, so the defaults are the replay's choice. The 17 MB of inputs were deleted after the runs; `files/inputs.txt` says how to rebuild them.

## Worth knowing

- The "used" rule is the census's, and it is generous. `ham recall` output naming an id marks that id used, and so does `ham notes` on a task's own thread. Agents almost always touch their seed files, so anchors' precision (0.85) is close to a given. 51 library entries count as used, mostly through `ham recall` output, and few of them were candidates the selector would rank: library recall is 0.08 at every budget.
- Not replayed as they were at the time: lesson tallies and entry trust are today's, and no candidate is dropped for naming deleted files (no tree is read).
- Picked chars average about 3.6K per task at T184's settings, not the full budget. The ~4.4K seen on T184 was one task.

## Anchors

DID context replay (`python3 -m hamstercule.context replay`) sweeps budget x cap x floor x weighting on landed tasks; defaults set to its choice 5000/3/0.5/cap (n=17)
WHERE hamstercule/context.py:30-40 BUDGET FLOOR WEIGHTING
WHERE hamstercule/context.py:498-600 replay_task measure choose replay
WHERE hamstercule/context.py:109-160 select
VERIFY python3 tests/run.py test_context
