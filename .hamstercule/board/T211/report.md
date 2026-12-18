# T211: each handed-in do task is scored for context use and focus, and ham metrics shows it

## What changed

- **hamstercule/node.py** has a new `Node.context_scored(tid, ran, out)`. When a node hands in a `.do` attempt, it scores the attempt's Claude or agy log against the worktree:
  - It runs `census.context_row` on the prompt's "Context picked for this task" part. That gives items handed, items used and chars handed. `used_chars` is the chars of the item lines that name at least one used item.
  - It runs `census.focus_row` (T210), using the board descriptor's scope or the prompt's scope line. That gives the off-task share (`off_share`) and the longest off-task run.
  - `serve()`'s `work()` calls it after each run and passes the summary to `submit(..., scored=...)`, which sends it in the `submit` body as `scored`.
  - If the log or prompt cannot be read, or anything fails, the method returns `{}` and writes `T…: context and focus not scored: …` to the node log. The hand-in still goes through.
  - Programs whose logs the census cannot read (codex, custom) return `{}` without a message.
- **hamstercule/hub.py** has a new `Hub.context_scored`, called from `on_submit` after `context_used`. It checks that the counts are whole numbers ≥ 0 and that `off_task` is in [0, 1] or null. It then logs `context_scored {task, attempt, arms, handed, used, chars, used_chars, off_task, longest_off}`. A missing or malformed summary logs nothing and never refuses the hand-in.
- **hamstercule/board.py**: `issue` now keeps a do task's arms on its record (`rec["arms"]`, the same dict as `task_open`'s), so the hub can attach them. The bit layout and what agents are shown are unchanged.
- **hamstercule/metrics.py** has a new `context_focus(ev, ended)` and `context_focus_lines`, wired into `compute()` as `context_focus` and into `text()`. This adds a "Context and focus" block:
  - It shows all tasks, per ISO week, and per arm (context, skill, seed, map; on/off).
  - Each cell gives precision (used / handed, over tasks handed any items), unused chars per task (mean of chars − used_chars), the off-task share median, and n.
  - Only the latest event per (task, attempt) counts. Arms come from the event, or for older events from the task's `task_open`.
  - While the A/B window is open (`agents.ab_window_ended` false), each per-arm cell's numbers read `MASKED2` and only n is shown, as AMEND-2 masks the A/B blocks. The per-week and all-task numbers are pooled over arms, so they compare no arms and stay unmasked.
- **Tests:**
  - `tests/test_node.py` (new): one test hands in with a readable fixture log and gets exactly one `context_scored` event with the expected counts. Another hands in with a missing log: the hand-in succeeds, one node-log line is written, and no event is logged.
  - `tests/test_metrics.py`, `ContextFocus`: checks the block's numbers by week and arm, masking while the window is open, and that `ham metrics` text prints the block.

These were not changed: prompts and AGENTS.md, the A/B bits, the hand-in's validation (`problems`/`ingest`), and the T204 replay (`context.py` and `census.py` are untouched).

## How it was checked

All runs went through `ham compute run --heavy` on pve1-gpu:
- `python3 tests/run.py -j 16 test_node test_metrics.ContextFocus test_recall test_census`: 25 tests, OK.
- `python3 tests/run.py -j 16 test_metrics test_board test_board_more test_agents test_context test_seed`: 206 tests, OK.

The whole `tests` check was left to the hub.

## Worth knowing

- `used_chars` counts whole item lines. A line naming a used id and an unused path counts in full.
- `precision` in the block is pooled (Σused / Σhanded). Context-off tasks have 0 handed and count in n, but not in precision.
- Nodes must run this code before any `context_scored` events appear (see K047). Until then the block reads "no do task scored at hand-in yet".

## Anchors

DID node scores each do attempt's context use and focus at hand-in; hub logs context_scored; metrics shows it by week and arm
WHERE hamstercule/node.py:1262-1294 Node.context_scored
WHERE hamstercule/hub.py:1315-1334 Hub.context_scored
WHERE hamstercule/metrics.py:1038-1110 context_focus
VERIFY ham compute run --heavy --timeout 900 -- python3 tests/run.py -j 16 test_node test_metrics.ContextFocus
