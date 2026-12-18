# T208: an earlier task's WHERE anchor is re-checked when its file changed

## What changed

- `hamstercule/seed.py`: `earlier_tasks` keeps each task's landed commit (`"landed"`). After `rank`, `choose` passes each note's anchors through the new `recheck_anchors(repo, since=<task's landed commit>, head=<base>, lines)`:
  - one `git diff --name-only --no-renames <landed> <head>` per earlier task (skipped when there is no WHERE anchor or landed == head);
  - a WHERE anchor to a path not in that diff is passed unchanged;
  - for a changed path, the file at the base is read once (`git show head:path`, cached per path) and the symbol's last dotted part is looked up: first as a definition (`def`/`class`/assignment/Markdown heading), then as a plain whole-word match. If it is found, the line number (or `a-b` range, same length) is rewritten. If not, the anchor is kept with ` (may have moved)` appended. The line is cut so the suffix stays within ANCHOR_CHARS;
  - any git failure returns the anchors unchanged. At most ANCHORS_MAX lines, each at most ANCHOR_CHARS long.
- Deleted files are still dropped by `live_anchors` inside `rank`. The ranking, how anchors are written and context.py are untouched. `rank`/`replay` do not recheck (no base per task there).
- `tests/test_seed.py`: `test_where_anchor_to_a_changed_file_is_rechecked_at_the_base` covers four cases. An anchor to unchanged `a.py` is passed as is. `retry`, moved down 20 lines, goes from `c.py:8-9` to `c.py:28-29`. The removed `parse_config` gets "(may have moved)". The deleted `broken.py` is dropped. An unknown commit (git fails) leaves the anchors unchanged.

## How it was checked

`ham compute run -- python3 -m unittest tests.test_seed tests.test_context`: 34 tests OK (log in `files/unittest.log`). The first run caught a bug: `^\s*def` under re.M matched across blank lines and gave 26 instead of 28. The fix uses `[ \t]*`. The new test fails on the old code, which passes `c.py:8-9` unchanged. The full `tests` check was not run (the hub runs it).

## Worth knowing

- The symbol lookup is plain text. When a definition is gone but the name is still used elsewhere in the file, the anchor moves to that first use and is not marked. This is the "plain text search" the task asked for.

## Anchors

DID seed.choose re-checks earlier tasks' WHERE anchors against the base: line moved to the symbol's new line, or " (may have moved)"
WHERE hamstercule/seed.py:668 recheck_anchors
WHERE hamstercule/seed.py:786-789 choose
VERIFY python3 -m unittest tests.test_seed
