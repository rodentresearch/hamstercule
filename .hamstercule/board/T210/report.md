# T210: census focus

## What changed

`hamstercule/census.py` has a new `focus` subcommand. Run it as `python3 -m hamstercule.census focus LOG... [--prompts DIR] [--board DIR] [--repo DIR --state PATH] [--events PATH] [--by-arm] [--json]`. `FOCUS_DOC` sets out the rules, the same way `CONTEXT_DOC` does for `context`. `context`, `stream.classify` and the prompts are unchanged.

- **Footprint** (`focus_row`) is made of four sets of paths:
  - The declared scope. It comes from `--board DIR/<tid>.json` and falls back to the prompt's "Keep the change to …" line.
  - The seed files (`seed_index`).
  - The files the final change touched. These come from `git diff --name-only C^1 C` on the state item's `landed` (or `cand`) commit. Without `--repo` and `--state`, they come from the log's own project edits.
  - The paths in the "Context picked for this task" lines (`prompt_parts` → `context_items`).

  The harness's own files (`.hamstercule/`, `AGENTS.md`, …) always count as on-task.
- **Per task:**
  - `calls`, `rse_calls`, `placed`, `off_task`, `off_share`. A call is off-task when every read, search or list path it names (from `census.units`) and every edit path (from `stream.classify`) falls outside the footprint.
  - `longest_off_run`. The run is counted over placed calls only: a ham, git or run call does not break it.
  - `edits_outside_scope`, with the call indices.
  - `chars_after_last_edit` and `calls_before_first_edit`. The first and last edits are found with `stream.Activity.project_edit`, which is how `census` already finds them.
- **Summary:** one table row per task, then n, median and p90 per program. `--by-arm` splits the summary by every `task_open` arm key, with n per cell (`focus_by_arm`, the same shape as `context_by_arm`). `--json` prints one line per task and then a summary line.
- `tests/test_census.py` has a new `Focus` class with 2 tests covering the 4 behaviours:
  - A log that stays on scope and seed files has an off share of 0.
  - Six consecutive reads of unrelated files give a longest off-task run of 6.
  - A `Write` outside the scope is counted.
  - `--by-arm` splits the summary into `seed=off 1` and `seed=on 1`, with values per cell. Both the table and `--json` are checked.

## How it was checked

- `ham compute run -- python3 tests/run.py test_census test_stream` passed: 50 tests, OK. The final `test_census` run after the last edit also printed OK.
- I ran it on 8 real Claude logs from this node: T186, T187, T188, T192, T198, T200, T202 and T207. Their prompts, board descriptors and `task_open` events are in `files/in/`, and the output is in `files/out/focus.txt` and `files/out/focus.jsonl`.
  - Median `off_share` is 0.07 (p90 0.19).
  - Median `longest_off_run` is 1 (p90 1.3).
  - T207 is the only task with an edit outside its scope: call 27 writes `hamstercule/prompts/board_frame.md`, which is not in its scope.
  - All 8 tasks have seed, map and skill on, so each `--by-arm` table has only one cell.
- `census context` gives the same table as before on the same logs. I only checked the header rows, not a full diff.

## Worth knowing

- `stream.classify` sometimes takes a sed script (`s/a/b/`, `/^X/d`) for an edit path. On the first run this made T192 and T202 show edits outside their scope that were not there. So an edit now counts as outside the scope only when **none** of its paths is in the scope or in the harness's files. For the same reason, paths taken from the log's own edits only enter the footprint when they look like file paths (`IS_PATH`).
- The off-task numbers are low on these logs, and most of the reason is the footprint. The final change, the context paths and directory searches (`grep … hamstercule/`) all count as on-task. A real drift signal will need logs with more calls before anyone can say whether an arm changes it.

## Anchors
DID census focus: footprint (scope, seed, final change, picked context), off-task share and longest run, edits outside scope, `--by-arm`
WHERE hamstercule/census.py:1596-1640 FOCUS_DOC
WHERE hamstercule/census.py:1698-1752 focus_row
WHERE hamstercule/census.py:1819 focus_main
VERIFY python3 tests/run.py test_census
