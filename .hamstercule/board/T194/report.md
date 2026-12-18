# T194: each attempt's log folder keeps the AGENTS.md and prompt its agent was handed

## What changed

- `hamstercule/drive.py`: new `keep_handed(log, root, prompt)`. `run_task` calls it just before it starts the agent's process (after the sandbox command is built, before `Popen`). It writes, beside the log `<task>.<attempt>.json`:
  - `<task>.<attempt>.AGENTS.md`: a byte copy of the worktree's `AGENTS.md` as it is at that moment (skipped if the worktree has no AGENTS.md);
  - `<task>.<attempt>.prompt.md`: the exact prompt the agent is handed (for a resumed run, that is the carry-on words).
  The names follow the log's stem, so a second run of the same attempt (`T1.do.1.2.json`) gets `T1.do.1.2.AGENTS.md`. An OSError while saving is ignored, so saving never stops a run. What agents are handed is unchanged, and there are no new hub calls.
- `hamstercule/census.py`: `census context --agents DIR` now accepts a node's logs folder. For each log, `_handed` first looks for `<log stem>.AGENTS.md`, then `<tid>.do.<attempt>.AGENTS.md` (the attempt is read from the log's name), and then the old names (`<tid>.do.AGENTS.md`, `<tid>.AGENTS.md`, `<tid>/AGENTS.md`). If there is no `prompts/<tid>.do.md`, `context_row` also reads the prompt from the `.prompt.md` kept beside the log, so a row is no longer skipped as "no prompt". I updated the docstring and the `--agents` help to match.
- `tests/test_drive.py` (new):
  - One test runs two attempts of a fake agent through `run_task`. The worktree has a different AGENTS.md for each attempt, and the agent overwrites AGENTS.md while it runs. The test checks that each kept file equals the file as it was at agent start and that each prompt is kept. It then checks that `census.context_row(..., agents_dir=logs)` takes the AGENTS.md parts from the file of the right attempt (1 and 3 library entries) and gets the prompt with no prompts folder.
  - A second test checks that a worktree without AGENTS.md keeps only the prompt.

## How it was checked

- `ham compute run -- python3 tests/run.py -j 8 test_drive test_census test_agents test_progress`: 95 of 96 passed. The one failure was an assertion in my new test: I had expected 2 map items, but a single-file map gives 1. After fixing that, `test_drive test_census`: 15 tests OK.
- I did not run the full `tests` check here; the hub runs it.

## Worth knowing

- Only nodes running this code keep these files. Older logs still need the earlier fallbacks (an AGENTS.md read in the log, or a map rebuilt at the base). Nodes do not update on landing (K047).
- To measure a node's logs: `python3 -m hamstercule.census context <node>/.ham-node/logs/T*.do.*.json --agents <node>/.ham-node/logs`.

## Anchors

DID run_task keeps <task>.<attempt>.AGENTS.md and .prompt.md beside the log just before the agent starts
WHERE hamstercule/drive.py:1222 keep_handed
WHERE hamstercule/census.py:1378-1408 _handed, _agents_text
VERIFY ham compute run -- python3 tests/run.py test_drive test_census
