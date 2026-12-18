# T192: the context census reads the selector section, anchor paths and every A/B arm

## What changed

All in `hamstercule/census.py` (measure only; no prompt, seed, selector or stream.py change):

1. **New part `context`** for `## Context picked for this task` (PROMPT_PART, CTX_PARTS, `context_items`). Its items are the leading id of each item line (K###, T###, a note's `thread#n` such as `T30#2`) and every path the lines name. An id named only inside an item's quoted words (another member's text) is not an item, because the selector did not pick it. `used`: an id counts when a `ham` call's command or output names it (`ham read`, `ham recall`, `ham task show`), and a note also counts when `ham notes <its thread>` was run. A path counts when it was read, searched or edited (the same rule as `task`). The section no longer counts as `prompt_other`.
2. **Anchor WHERE paths are `seed_notes` items.** Each `  - WHERE path:lines symbol` line under an earlier-task note (the seed.py text format) becomes its own note item `{files: [path], names: [symbol]}`, and the existing note rule applies to it.
3. **Arms and `--by-arm`.** `context_row` now carries `arms` (the task's `task_open` arms from `--events`, all keys). `census context --by-arm` prints the same per-part table split by each arm key found (seed, map, skill, context, …). There is one column group per value (`on`/`off`, or `-` for a task with no such arm), and each cell gives n (handed/known), the median chars and the used share (k/n). With `--json`, the summary line gains `by_arm: {key: {value: {n, summary}}}`. `--events` defaults to `.hamstercule/events.jsonl` when `--by-arm` is given.
4. **`where_to_start` now uses `_sections`**, so a `## Where to start` inside `<task-text>` is ignored. The old `WHERE` regex is removed (nothing else used it). This also fixes `Sources.task`'s `seed_on`, which reads it.
5. CONTEXT_DOC now documents the new part, the anchor items and `--by-arm`.

## How it was checked

- `ham compute run -- python3 tests/run.py test_census`: 13 tests OK (job Jc8b30cc076ec). The two new tests are in `tests/test_census.py`. `Context.test_context_section_anchors_and_by_arm` checks the section's items (K050, T12, T30#2 and two paths; not K099, which appears only inside quoted text), the used ones (T12 by `ham task show`, T30#2 by `ham notes T30`, a path by Read), that `prompt_other` is unchanged, that every prompt character is still counted once, that a WHERE anchor's path is a used seed_notes item, and the `--by-arm` CLI rows with n per cell. `Context.test_where_to_start_inside_task_text_is_no_seed` gives the old regex a prompt whose only `## Where to start` is inside `<task-text>`. The old regex returned that text; the new code returns "".
- Real data (job J3b32cfca5e9a): `census context --by-arm` over 11 saved logs, T180 to T191 without T189, with their prompts and the run's 223 `task_open` events. The abridged output is in `files/real.txt`. It prints the seed, map and skill splits with n per cell.

## Worth knowing

- None of these 11 prompts has a real `## Context picked for this task` section, and no `task_open` in this node's events copy has a `context` arm yet. The new part and the `context=` split were therefore checked only on the test fixture. They will show up on real data once tasks open with `[board] context`/`context_ab` on.
- In these events the `skill` key is either `on` or missing (`-`, 7 tasks); no task records it as `off`. I did not check why it is missing for those tasks.

## Anchors

DID census context: new `context` part, WHERE anchors as seed_notes items, `--by-arm` split by every task_open arm key, where_to_start ignores <task-text>
WHERE hamstercule/census.py:1273 context_items
WHERE hamstercule/census.py:1480-1510 context_by_arm
WHERE hamstercule/census.py:618 where_to_start
VERIFY python3 tests/run.py test_census
