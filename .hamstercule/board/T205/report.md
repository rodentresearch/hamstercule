# T205: the context selector shows only items that concern the task; short or empty when few do

## What changed

All in `hamstercule/context.py` and `tests/test_context.py`.

1. **Relevance is absolute** (`relevance`). It is now the idf-weighted share of the candidate's words that the task's query holds:
   `sum(idf(w) for w in text ∩ query) / sum(idf(w) for w in text)`, with `idf(w) = max(IDF_MIN, log(N/df)/log(N))` over the candidate pool. It always lies in [0, 1], and nothing is divided by the best candidate any more.
   - A word that occurs in every candidate (task, hub, node, agent) weighs `IDF_MIN` = 0.1. A word that only one candidate has weighs 1. So an entry whose distinctive words are absent from the task scores near 0, however many common words it shares with it.
   - Adding another candidate, however well it matches, changes an entry's relevance only through how rare that entry's own words are. The test shows the value stays exactly the same when the new candidate shares none of the entry's words.
2. **Why this measure and not BM25 against the query's own self-score.** Do-task queries are long: 1,200–2,300 characters of title and body. Any share of the *query* (the query-side `qshare` variant, or BM25 divided by the query's self-score) is therefore tiny for every candidate, and its size depends on how long the task is written. On the replay, `qshare` put used lessons at deciles 0.01–0.07 and unused ones at 0.01–0.05, so it could not separate them. The candidate-side share did: used lessons had a median of 0.25 against 0.12 for unused ones, and library entries 0.16 against 0.08 (`files/explore.txt`, "rel cand/qshare/geo"). The geometric mean of the two measures fell in between.
3. **A minimum absolute relevance for library entries, lessons and team notes** (`REL_MIN` = library 0.3, lesson 0.3, team 0.2).
   - An entry that names one of the task's seed files needs at least `FILE_REL` = 0.2. A seed-file hit used to waive the relevance test entirely.
   - Waiving the test was the main leak. At a 0.4 minimum, 132 of the library and lesson picks on the 35 tasks got in through a hit alone, and 6 of those were used (`files/debug.py`).
   - K009 ("INFO.md and `ham task add --help`…") and K008 ("Fragile, central code: board.py, hub.py, cli.py, node.py") hit every task whose seed files include INFO.md, board.py, cli.py or node.py, and both have relevance 0.10–0.19.
   - Anchors and the task's own thread keep their rules: no relevance gate, only the floor.
4. **The fill stops below `FLOOR`**, now 0.3 on the absolute scale (it was 0.5 on the relative one).
   - A task with few relevant candidates gets a short section.
   - When nothing passes, `select` returns `[]`, so `section()` returns `""` and the prompt has no `## Context picked for this task`. The off arm likewise has no such section.
   - `select` takes `rel_min=` and `file_rel=` (None means the module's defaults), so the replay and the tests can vary them. `TEAM_MIN` is replaced by `REL_MIN["team"]`.
5. Not changed:
   - the off arm and the A/B bits (board.py and messages.py are not touched);
   - the sources and the candidate gathering (`from_*`);
   - `rerank` and `library.recall`;
   - T204's replay code.

   One expectation in T204's replay test now reads 3 picks instead of 4. The 4th was K002 ("A multiply helper for calc"), which is unused and too little about the fixture's task to be picked.

## Replay: before and after (n = 35 landed do tasks)

This is `python3 -m hamstercule.context replay` on this node's 55 do-task logs, of which 35 are landed: T038 … T215. The pool has 5,524 candidates, of which 109 were used: anchor 29, lesson 26, library 51, thread 0, team 3. "Before" is ham/main's context.py (`files/context_before.py`) at its defaults, 5000/3/0.5/cap. "After" is this change at its defaults, 5000/3/0.3/cap. Both runs use the same tasks and logs (`files/replay_before.txt`, `files/replay_after.txt`, job J702937a18df3).

| source | before: precision / used-chars share / recall (used/picked) | after |
|---|---|---|
| **all** | **0.15 / 0.14 / 0.36 (39/263)** | **0.21 / 0.21 / 0.36 (39/185)** |
| anchor | 0.78 / 0.79 / 1.00 (29/37) | 0.78 / 0.79 / 1.00 (29/37) |
| lesson | 0.04 / 0.04 / 0.15 (4/92) | 0.06 / 0.05 / 0.19 (5/90) |
| library | 0.04 / 0.04 / 0.08 (4/101) | 0.07 / 0.08 / 0.06 (3/45) |
| team | 0.06 / 0.06 / 0.67 (2/33) | 0.15 / 0.15 / 0.67 (2/13) |
| thread | none picked, none used | same |

Overall:
- Items per task fall from 7.5 to 5.3, and characters per task from 3,201 to 2,155 (−33%).
- Recall is unchanged: the same number of used items is picked (39). Library recall drops by one item and lesson recall gains one: T184:K009 and T183:K002 are lost, and other used items are gained.
- Tasks with an empty section rise from 1 to 2.

The three tasks named in the task (`files/picks.txt`; `*` = used):
- T200: before T160\* K009 K069 K008 K040 (2,348 chars); after T160\* K048 K138 K043 (1,462). The three lessons left are about `ham compute run` outputs, on a compute task.
- T202: before 8 items, 3,445 chars, with K009, K008 and team#1; after T175\* K061 K182 K112 (1,519).
- T204: before 7 items, 2,939 chars, with K009, K008 and K002; after T184\* K195 K175 (1,297).

**How the thresholds were chosen** (`files/explore2.py`, `files/explore2.txt`):
- The grid was library/lesson minimum 0.3–0.6 (or off) × seed-hit minimum 0–0.4 × team minimum 0.2–0.3 × floor 0.3–0.7, at budget 5000, cap 3, weighting cap.
- 0.3 / 0.2 / 0.2 / 0.3 is the only point that keeps recall at 0.36 (39 used). It is also the lowest-threshold point that raises precision.
- Higher thresholds raise precision further but lose recall. For example, floor 0.5 gives 0.24 / 0.32, and seed-hit minimum 0.3 with floor 0.7 gives 0.41 / 0.28.
- **n = 35 is above T204's 20, but the per-source counts are small**: 26 used lessons, 51 used library entries and 3 used team notes. I therefore chose the conservative (lowest) thresholds that hold recall, not the best precision.
- In T204's own sweep on the new code, floor 0 / mul ties the chosen defaults: same precision and recall, 2 characters a task fewer. I kept floor 0.3 because it is what stops the fill (the task asks for that stop), and it binds only on thread notes, of which none were candidates in these 35 tasks.
- Adding `IDF_MIN` = 0.1 did not change a single number on the replay. It was needed so that tiny test pools, where every candidate shares the task's words, do not score 0 everywhere.

## How it was checked

- `ham compute run -- python3 tests/run.py -j 8 test_context test_recall test_prompts test_board test_census test_board_more`: 102 tests, OK (in job J702937a18df3, `files/job.sh`). After the last docstring edit, `test_context test_recall test_prompts` ran again: 22 OK.
- New tests in `tests/test_context.py` `Select`, on a fixture of 10 unrelated library entries that all share "task hub node agent":
  - `test_an_entry_sharing_only_common_words_is_not_picked_and_a_relevant_one_comes_first`: a K009-like entry names the seed file INFO.md but otherwise shares only common words. It is not picked, and its relevance is below `FILE_REL`. A relevant lesson is picked first, with relevance above 0.5.
  - `test_a_task_whose_candidates_are_all_unrelated_gets_no_section`: `select` returns `[]` and `section()` returns `""`.
  - `test_relevance_does_not_change_when_a_better_unrelated_candidate_is_added`: the entry's relevance is the same to 3 places, and the added candidate scores higher.
- Following K083, I ran the three new tests against ham/main's context.py (`files/oldtests.sh`). All three fail there: the unrelated team note and the K009-like entry are picked, and the relevance drops from 0.63 to 1.0-normalised.
- The replay numbers above come from real logs (job J702937a18df3). The inputs (25 MB) were deleted afterwards; `files/inputs.txt` says how to rebuild them.

## Worth knowing

- The census's "used" rule is generous for anchors (agents touch their seed files anyway) and strict for prompt lessons: an id must be named in a ham call. A lesson that was read in the prompt and acted on without `ham read` counts as unused. For example, T200's after-picks K048, K138 and K043 are about compute-out, on a compute task, but count as unused. Precision for lessons and library entries is therefore a lower bound.
- A compute job ships only the worktree's own part of `.hamstercule` (its board folder). `Workspace(".")` on a job fails, so replay inputs must sit under `files/in/ws`.

## Anchors

DID context.relevance is absolute (idf-weighted share of a candidate's words in the task, IDF_MIN 0.1); library/lesson/team need REL_MIN (0.3/0.3/0.2) or FILE_REL 0.2 with a seed-file hit; FLOOR 0.3 (n=35 replay: precision 0.15→0.21, recall 0.36 kept)
WHERE hamstercule/context.py:38-45 FLOOR REL_MIN FILE_REL IDF_MIN
WHERE hamstercule/context.py:84-110 relevance
WHERE hamstercule/context.py:133-186 select
VERIFY python3 tests/run.py test_context
