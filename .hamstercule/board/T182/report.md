# T182: a context-management skill in AGENTS.md, switched on for half the do tasks

## What changed

- `hamstercule/instructions.py`
  - New `CONTEXT_SKILL` (858 characters, under the 1,200 limit): a `## Managing your context` section written for any agent program. It covers:
    - a running progress note in `.hamstercule/progress.md` (verified / ruled out / next), re-read instead of scrolling back;
    - starting from the files and anchors that "Where to start" names;
    - no whole files or long logs in the conversation: grep or read only the lines needed, and cut long output down to what matters;
    - at a subtask boundary, write down the result and drop the details;
    - `ham recall` with a precise query instead of reading the library index top to bottom.
  - `section()` takes a new `with_skill` argument (default False). The skill goes after the trusted records and before the code map. Its length is taken out of the map's room, so the whole section still fits `BUDGET`.
    - If there is neither a trusted record nor a map, `section()` still returns "". The skill alone never adds an AGENTS.md to a small project that has nothing else to put there. This keeps the existing `write(tiny, …) == []` behaviour.
  - `_map_enabled` is now a thin wrapper over a shared `_arm_on(ws, wt, tid, key, off)`. A new `_skill_enabled` uses the same helper with `[board] context_skill` and the record's `context_skill_off`.
  - `write()` passes `with_skill=_skill_enabled(...)`. The node calls `write()` without any change.
- `hamstercule/board.py` (`issue`): a third A/B switch, alongside T089's seed and map switches.
  - Bit 2 of a do task's number puts it in the off arm: T004–T007, T012–T015, … get `rec["context_skill_off"] = True`. This holds when `_ab_on(ws, st, "context_skill_ab")` is true: set in config.toml, or left unset on Hamstercule's own live R&D loop, as for the other two switches.
  - Bit 2 is independent of the seed bit (0) and the map bit (1), so the three switches do not confound each other.
  - `task_open` now records `arms={"seed", "map", "skill"}`. `[board] context_skill = false` turns the skill off for every task, and the arm is then recorded as false.
- `tests/test_seed.py`, in the `ABSplit` class:
  - The 2x2 test now expects `"skill": True` in the arms.
  - New: T001–T005 with `context_skill_ab` on. T004 and T005 are off, the rest on, and `task_open` says so.
  - New: AGENTS.md written for a record with or without `context_skill_off`. The off arm has no `## Managing your context`. The on arm has it, before the code map, under 1,200 characters.

## How it was checked

- Compute job J5270d40f9dd5 (pve1-cpu) ran `python3 -m unittest test_seed test_codemap test_fix_d test_metrics` from `tests/`: 90 tests, OK (1 skipped).
- Compute job J8f89f348aa60 (pve1-cpu) ran `test_board test_board_more test_prompts test_team test_census`: 119 tests, OK (`files/job2.log`).
- The full `tests` check was not run here; the hub runs it.

## Which T180 baseline numbers this should move

These are the numbers from T180's `## Baseline` (n = 8). Compare skill-on against skill-off tasks with `python3 -m hamstercule.census context`, split by `task_open.arms.skill`.

- **`prompt_lessons` used share: 0.12 (1/8), 15,624 chars per used item.** The skill points agents to `ham recall` with a precise query, so `ham recall`/`ham read` of lesson and library ids should go up.
- **`seed_files` and `seed_notes` used share (1.00 and 0.80).** These are already high. The skill should keep them there while reads outside the seed go down. Look at bytes read per task (the existing census's read bytes) and at module reads not named by the seed or map. These should fall in the on arm.
- **`map` chars per used item (1,799).** This should fall if agents use the map's line anchors instead of opening whole files.
- The skill's own size will count under `agents_other`. census.py has no part for this heading (`AGENTS_PART` in census.py), and census.py is outside this task's scope. Its use cannot be read from logs anyway, except through the progress-note writes.

## Worth knowing

- `hamstercule/templates/config.toml` documents `seed_ab`/`codemap_ab`, but it is outside this task's scope, so it was not changed. The new keys are `[board] context_skill` (default true) and `context_skill_ab` (default: unset, which means on only on Hamstercule's own live loop). They should be added to the template beside `codemap_ab`.
- `metrics.ARMS` is still `("seed", "map")`, so `ham metrics` ignores the new `skill` key: `arms_of` reads only the keys it knows. To show the skill effect in `ham metrics`, add `"skill"` to `ARMS` in a follow-up. That change would also change the cell labels and `units()`'s exclusions (it excludes runs whose arm is unknown), so it is out of scope here.
