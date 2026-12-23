# T040: opt-in [ablation] config

## What changed
The code is the earlier attempt's (59f92ae), reapplied unchanged after review. Its failed check did not come from this code (see below).
- `hamstercule/ws.py`: `DEFAULTS["ablation"]` holds the 15 keys of K003 §2.2 with `enabled = False`; `_BOUNDS` has the eight numeric limits; `load_config` refuses other values of `surface` and `granularity`. Wrong types, booleans as numbers, NaN and inf raise `HamError` through the existing checks.
- An unknown key under `[ablation]` is refused. Other top-level sections still accept unknown keys, as before.
- `hamstercule/templates/config.toml`: an `[ablation]` section with every key commented at its default.
- `tests/test_ablation_config.py`: 7 tests, including one that compares the template's values with the defaults.

## How it was checked
Through `ham compute run`, on this worktree (base b31a332):
- The full check, `python3 tests/run.py -j 16` (job Jcfb29a8c783c, pve2-gpu): 1656 tests, all passing, in 335s (the check's limit is 600s). Tail in `files/full-suite-tail.txt`.
- `test_ablation_config`, `test_next_config` (file unchanged), `test_fix_f` and `test_ablation` together (job Ja4c4def8d51b): 80 tests, OK.

## Worth knowing
- Why the last check failed: it was stopped at 600s on pve1-gpu with 1463 of 1656 results printed and one `F`. By its position, that `F` is `test_parallel_queue.Prefixes.test_four_slots_are_much_faster_than_one`, which asserts a wall-clock ratio above 1.5 and does not use `[ablation]`. It passed in the run above.
- A slow or loaded machine is the likely cause (pve1-gpu showed load 48 when I looked, well after that check), but this was not proven: the test's own error was lost with the timeout, and I did not rerun on pve1-gpu. The same could happen again there; the 600s limit and that test are outside this task's scope.
- `enabled = true` has no effect until Task A3 wires the engine. The template says so in one line, which A3 should delete.
- The `[ablation]` header itself is live in the template (like `[scout]` and `[lessons]`), so a new workspace's config needs a `ham` that has this change.

## Anchors
DID added the [ablation] schema, checks, template section and tests; engine.py and ablation.py are untouched
WHERE hamstercule/ws.py:40 DEFAULTS["ablation"]
WHERE hamstercule/ws.py:234 load_config
WHERE hamstercule/templates/config.toml:87 the "no round acts on them yet" line for A3 to delete
VERIFY ham compute run -- python3 tests/test_ablation_config.py
