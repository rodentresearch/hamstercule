# T184: one context selector per do task

## What changed

- **`hamstercule/context.py` (new, stdlib only).** The selector has four parts.
  - **Candidates.** Each candidate has a source, id, text, age, author kind (person/hub/agent) and the files or symbols it names. There are five sources:
    - `thread`: agents' notes on the task's own thread.
    - `team`: notes on the `team` thread and on the poster's owner thread.
    - `library`: library entries.
    - `lesson`: lessons in force.
    - `anchor`: earlier tasks' DID/WHERE/VERIFY anchors, or their Worth knowing note, as the seed found them.
  - **Score.** `score()` adds five terms:
    - BM25 relevance to the title, body and seed files, using `seed.BM25`/`seed.words`, normalised to [0, 1].
    - T183's citation weight (`library.weights`).
    - 0.3 × a usage prior per source, taken from T180's `## Baseline`: anchors 0.8 (seed notes, 8 of 10 used), lessons and library 1/27 (1 of 27 used), own thread 0.5, team 0.3. Those last two were not measured. A lesson's prior is scaled by its tally: 2·(helped+1)/(helped+hurt+2).
    - 0.5 × a seed-file match, weighted idf-style by how rare naming that file is among the candidates.
    - 0.1 × recency, with a one-week half-life.
  - **Dropped.**
    - Superseded or retired entries.
    - Items whose project paths all name files deleted at ham/main.
    - Other tasks' unconfirmed findings that name none of this task's seed files.
    - Duplicate texts; the latest is kept.
    - Team notes with relevance under 0.25 that name no seed file.
    - Library entries with relevance 0 that name no seed file.
  - **Selection.** A greedy fill by score per character of `BUDGET = 6000` characters, counting the whole section including its heading. At most `PER_SOURCE = 3` items come from any one source, and each item is clipped to 500 characters. Each item keeps its id (K###, T###, `T184#3`, `team#1`) and its fence (`<shared-entry>` or `<member-notes>`).
- **`board.issue`.** The selector arm uses bit 3 of the task number, which is orthogonal to the seed, map and skill bits.
  - It is on where `[board] context = true`.
  - Where `context_ab` is on (by default only on Hamstercule's own live loop, via `_ab_on`), tasks with bit 3 set get today's prompt.
  - Anywhere else nothing changes, and no `context` arm is recorded. This keeps `test_seed`'s exact arms dict.
  - `task_open` carries `arms["context"]`.
  - The pick is kept with the lease as `rec["context"]`, and `rec["lessons"]` becomes the lessons picked, so the lessons shown are the ones credited or blamed.
- **`board.prompt` / `inline_prompt`.** In the selector arm, the prompt shows:
  - the notes block with only the hub's and people's notes (always kept) and notes left after the pick;
  - then one `## Context picked for this task` section;
  - `## Where to start` without its earlier-task notes;
  - no `## Lessons from earlier tasks` (`## Lessons you leave` stays).

  The off arm takes exactly the old code path.
- **`messages.render(..., context=AUTO)`.** By default it looks the pick up in `board/state.json`. That way a node that rewrites a prompt's notes block (`node.with_notes`, outside the scope) shows the same filtered notes. `give_up` and the steer prompt pass `context=None` to get every note.
- **`cli.py`.**
  - `ham recall`: when run from a node's `wt/<task>/` (or given `--task`), it fetches 4×n hits and reranks them with the same `score()`, using that task's seed files (`context.rerank`).
  - `ham metrics` prints a context A/B block, and `--json` adds `context_ab` (`context.ab`): items per arm, and per program and arm the first settled attempt's median first edit, total time, calls and number sent back.

## How it was checked

- **New tests.** `tests/test_context.py` has 7 tests, all passing on the cluster:
  - the budget is never exceeded, and no source has more than 3 items;
  - a superseded entry never appears;
  - an item naming a seed file outranks an equally old one;
  - items about deleted files and other tasks' unverified results are dropped;
  - recall reranks with the same scorer;
  - end to end through `BoardTeam` with `context_ab`:
    - T001–T007 get one section within budget;
    - a person's note is in the prompt despite 40 agent notes;
    - the superseded entry is absent;
    - `task_open` arms are `context: True` for T001–T007 and `False` for T008;
    - a node-style `messages.render` matches the hub's;
  - T008's prompt (off arm) has 30 agent notes and no section, and is byte-for-byte the prompt with the selector unconfigured.
- **Regression run.** One job on the cluster (J227456569864) ran `python3 tests/run.py -j 16` on test_context, provenance, mcp, board, board_more, seed, census, metrics, prompts, handoffs, recall, team, http, progress, agents, skills, task_scope, wide_scope and scope_busy: **310 tests OK**.
- **On this run's real data.** `files/demo_pick.py` was run on a copy of the hub workspace (library, messages, board, events; the copy has since been deleted). For T184 itself the section came to **4,417 characters**: 2 anchors (T183, T180), 3 library entries, 3 lessons and 2 team notes. Today's pushes for T184 would be 2,164 characters of lessons plus about 823 of seed notes. Before the fix, library entries counted a seed-file match anywhere in their 4K body, and 170 of 177 candidates got the bonus. Now it counts only on the shown title and summary, idf-weighted. The selector also dropped the duplicate team note (team#2 = team#3).

## A/B numbers

- **No units yet.** `context.ab` on this run's events gives `opened: on 0, off 0`: no task has been issued with the selector yet.
- **Units needed for a verdict.** I measured the spread of log times over first settled do attempts on this run (`files/ab_probe.py`, metrics.agents):
  - claude: first edit median 71 s, sd(log) 0.83, n=44; total time median 263 s, sd(log) 0.88, n=45;
  - agy: first edit sd(log) 0.57, n=9.
- To detect a 25% change in the median at α=0.05 two-sided and power 0.8 (log-normal, two-sample), you need about **131 claude units per arm for first edit** and 147 for total time. That is about 260–300 claude do tasks settled at first attempt. For agy it is about 63 per arm.
- A 40% change would need about 45 per arm.
- Because the bit split is orthogonal, every do task counts toward this factor as well as toward seed, map and skill, assuming the factors don't interact.

## Worth knowing

- **The census does not see the arm yet.** `census.py` is outside this task's scope, so `census context` counts the new section as `prompt_other`. Two changes would make the census judge the selector against T180's baseline:
  - a `PROMPT_PART["Context picked for this task"]` part whose items are the K/T ids in it;
  - reading `arms.context` from `task_open`.

  `metrics.py` was also outside the scope, so the arm is reported from `cli.cmd_metrics` through `context.ab`, not from `metrics.ARMS`.
- **The budget is a ceiling, but the greedy fills it.** On T184 the section (4.4K) is larger than today's per-source pushes (about 3K). If T180's finding (lessons cost about 15.6K characters per use) holds for the selector too, lower `BUDGET` or add a score floor. The scale needs data first.
- **Heavily cited entries still win on weight.** The citation weight is uncapped, as in T183, so K016/K009 (adopted, weight 0.43/0.24) get in with relevance about 0.26–0.29.

## Anchors

DID one context selector (context.py) picks thread/team notes, library entries, lessons and earlier-task anchors for a do task within BUDGET, arm on bit 3
WHERE hamstercule/context.py:96-138 select
WHERE hamstercule/board.py:1477-1489 issue
WHERE hamstercule/messages.py:139-163 picked
VERIFY python3 tests/run.py -j 16 test_context
