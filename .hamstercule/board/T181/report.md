# T181: a finished do task leaves DID/WHERE/VERIFY anchors, and later tasks' seeds show them

## What changed

- `hamstercule/prompts/board_do.md`: the report now ends with `## Anchors`: at most 5 lines, each `DID <one clause>`, `WHERE <path>:<line or line-line> <symbol>` or `VERIFY <exact command>`. `## Worth knowing` is still asked for "if needed".
- `hamstercule/seed.py`:
  - `anchors(report)` reads the `## Anchors` lines. It accepts a leading `- `, backticks and a `:` after the keyword, puts each line on one line, cuts it to 160 chars (`ANCHOR_CHARS`) and keeps at most 5 (`ANCHORS_MAX`). `earlier_tasks()` and `landed_tasks()` (replay) now give `"anchors"` next to the old `"note"`.
  - `rank(..., exists=None)`: each earlier-task note gets `"anchors"`, filtered by `live_anchors()`. A WHERE anchor whose path is not in `exists` is dropped. If no anchors are left, the old first `## Worth knowing` bullet comes back as `note`. `choose()` passes every path of the tree at ham/main (the task's base commit) through `_tree_paths`, which runs one `git ls-tree`, and only when some earlier task has anchors. Replay leaves `exists` unset, which falls back to the indexed files. The ranking itself is unchanged, and so are the A/B arms.
  - `text()`: under `Earlier tasks on these files:`, a task with anchors is shown as `- Txxx (title) changed `path`:` followed by `  - DID ...` sub-lines. A task without anchors shows `. Worth knowing: ...` as before. The cap is still 1500 bytes. When the section is over the cap, the last note's anchor lines are dropped one at a time, then the note, then files from the end.
- `tests/test_seed.py`: `test_anchors_shown_under_their_task_and_where_to_a_deleted_file_left_out` covers three cases. The first is a report with anchors plus a 6th anchor past the limit and a non-anchor line. The second is a WHERE to `broken.py`, which is deleted by the commit that ham/main points at. The third is a report with only Worth knowing, both through `REPORT` and through `rank` when all anchors are dropped. The test also checks the output stays within the cap.

## How it was checked

`ham compute run -- python3 -m unittest -v tests.test_seed.Seed.test_anchors_... tests.test_seed tests.test_prompts`: 28 tests, OK (tail in `files/test_run.txt`). An earlier run of `tests.test_seed tests.test_census tests.test_prompts`: 38 tests, OK. The full `tests` check was left to the hub. On the old seed.py the new test cannot pass, because `seed.anchors` does not exist and notes carry no `anchors`.

## Baseline (T180) and what should move

From T180's `## Baseline`, n = 8 landed do tasks, indicative only. `seed_notes` was handed in 5/8 tasks with median 682 chars and used share 0.80 (4/5). 8 of 10 notes were touched, at about 398 chars per used item. `seed_files` was 679 chars median, 9 of 25 used, 386 chars per used item.

Expected, not measured:
- `seed_notes` chars per note should go up while reports still give 240-char Worth knowing notes, then level off at up to 5 short lines.
- More of a note's items should be WHERE paths that get read. Pre-edit reads should drop, because the WHERE and VERIFY lines answer "where is it / how is it tested".
- No change until tasks landed under the new prompt reach the seed, since older reports have no `## Anchors`.

## Worth knowing

- `census.prompt_parts` counts the indented `  - DID ...` lines in `seed_notes` chars. Its note `files` items come only from the `- Txxx` line, so WHERE paths are not yet items that census can mark as used. Changing that is in census.py, outside this task's scope.
- An agent-written WHERE line number can be stale. Only the path is checked against the base tree.

## Anchors

DID earlier-task notes in the seed carry up to 5 DID/WHERE/VERIFY lines from the report's `## Anchors`
WHERE hamstercule/seed.py:623 anchors
WHERE hamstercule/seed.py:744 text
VERIFY python3 -m unittest tests.test_seed
