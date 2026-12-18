# T180: context census, per part of a do task's context

## What changed

`hamstercule/census.py` gains a context census, run as `python3 -m hamstercule.census context LOG... [--root DIR]`.
It takes the existing CLI's inputs (`--prompts --repo --state --events --program`) plus `--agents DIR` and `--json`.
- **Parts.** Each part is sized in characters:
  - from the prompt: `task` (the `## The task` section), `seed_files` (`## Where to start` up to "Earlier tasks on these files:"), `seed_notes` (the earlier-task note lines), `seed_pack` (`## Code to start from`), `prompt_lessons` (`## Lessons from earlier tasks`) and `prompt_other` (the rest of the prompt);
  - from AGENTS.md: `map`, `agents_library` (the lessons and findings there), `agents_ledger`, `agents_skills` and `agents_other`.
  - A `## ` heading inside `<task-text>` is not treated as a section. (T060's task text has its own "## Where to start".)
- **Used.** The rule is in the `CONTEXT_DOC` docstring. Every call in the log counts, before and after the first edit.
  - Seed, pack and map files count as used when the agent read them.
  - A note counts as used when the agent read, searched or edited one of its files, or a search pattern names one of its backticked symbols.
  - Task paths count as used when the agent read, searched or edited them.
  - Library and ledger ids count as used when a `ham` call's command or output names them.
- **Where AGENTS.md comes from**, in this order:
  - `--agents DIR`;
  - a read of the root's AGENTS.md/CLAUDE.md in the log that returned the harness's section;
  - otherwise only the map, rebuilt at the task's base with `Repo.code_map` (map-on by arms, or by codemap.py existing at base). The trusted AGENTS.md parts are then null, never guessed.
- **Summary per part:** tasks handed / known, median chars over the handed tasks, used share (with tasks used/of), items, used items, and chars per used item. The CLI prints this as a table, or as JSON lines with `--json`.
- `_calls` now keeps each tool result's text (`out`); `out_bytes` is unchanged.
- `tests/test_census.py` gets one test. A seed file the agent read counts as used and one it never opened as unused. A seed heading inside task text is ignored. It also covers note, lesson and map use, that the prompt part sizes sum to the prompt, and the CLI table rows.

Nothing in stream.py, the seed or the prompts changed.

## How it was checked

Compute job J2884efe89533 on pve1-gpu (`files/job.sh`, output in `files/job.log`, per-task JSON in `files/context.jsonl`, inputs in `files/inputs.txt`):
- `python3 tests/run.py -j 4 test_census`: 11 tests, OK.
- The CLI with every input exited 0, as a table and with `--json`.
  - Without `--repo`/`--state` it also exited 0, and the map shows as unknown (0/0).
  - No `census-*` temp directories were left behind.

The whole `tests` check was not run here; the hub runs it.

Second attempt (the change is the first attempt's, commit 5d66fb04, unchanged): the first was sent back because `test_board.StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works` failed in the full check.
Compute job Jbc495bb34d47 on pve1-gpu (`files/job2.sh`, `files/job2.log`), with this change in the tree:
- `test_census`: 11 tests, OK.
- The failed test alone, 3 runs: OK each time, 3.6 s each. The whole `StandingAgent` class: 3 tests, OK.
In the failed check, that test ran for 61 s. It waits up to 20 s for four agent starts, so it fails when the 16-worker run is under heavy load. `test_board` and the code it drives (board, node, hub) do not import `census`, and this change touches only `hamstercule/census.py` and `tests/test_census.py`. I take it to be a timing flake that has nothing to do with this change. The test was left as it is.


## Baseline

**n = 8 landed do tasks:** T057 T060 T061 T074 T075 T077 T081 T153. Their base commits run from c5798a09 (T057) to 97b71aff (T153), and the code is at b1fdcfd6.

These are all of the landed do-task logs this node has. The hub owner's ~37–67 saved logs are only on their disk (K158) and were not available here. **n is small. Read the shares as indicative only.**

| part | handed/known | median chars | used share | items | used items | chars/used item |
|---|---|---|---|---|---|---|
| task | 8/8 | 3952 | 1.00 (8/8) | 73 | 29 | 1348 |
| seed_files | 5/8 | 679 | 1.00 (5/5) | 25 | 9 | 386 |
| seed_notes | 5/8 | 682 | 0.80 (4/5) | 10 | 8 | 398 |
| seed_pack | 0/8 | - | - | 0 | 0 | - |
| prompt_lessons | 8/8 | 1904 | 0.12 (1/8) | 27 | 1 | 15624 |
| prompt_other | 8/8 | 3896 | - (size only) | - | - | - |
| map (rebuilt at base) | 6/8 | 6000 | 1.00 (6/6) | 402 | 20 | 1799 |
| agents_library / ledger / skills / other | 0/0 | unknown | - | - | - | - |

What the table shows:
- The prompt's lessons are the costliest part per use. In 8 tasks they cost about 15.6K characters for each entry an agent looked up; only T153 ran `ham read`/`recall` on a given id (1 of 27).
- Seed files and notes cost about 0.4K characters per used item. Each seeded task read at least one seed file: 9 of 25 seed files were read, and 8 of 10 notes were touched.
- The map names about 67 files per task, and agents read about 3 of them (20 of 402). Every map task read at least one, so its used share is 1.00. That says little, since an agent reads the files it edits anyway.

## Worth knowing

- **The trusted AGENTS.md parts cannot be measured from saved logs.** AGENTS.md is not saved per task, and none of these 8 agents read it. To get these rows, have nodes keep each task's AGENTS.md and pass the folder as `--agents`. The library rows above are the prompt's `## Lessons from earlier tasks`, not AGENTS.md's.
- **The map is rebuilt, not the one handed.** It is what the base's codemap.py builds at MAP_BUDGET. A node on older code (K047) may have handed none.
- **"Used" is not "helped".** An agent reads the files it edits whether or not a part named them. Treat used shares for seed and map as upper bounds on value; only an on/off comparison shows what a part adds.
- **An existing census bug.** `census.where_to_start` (the existing census) also matches a `## Where to start` inside `<task-text>`, so it marks T060 as seeded. The context census guards against this; the old function was left unchanged.
