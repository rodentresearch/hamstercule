# T040: opt-in [ablation] config

## What changed
- `hamstercule/ws.py`: `DEFAULTS["ablation"]` holds the 15 keys of K003 §2.2 with `enabled = False`; `_BOUNDS` has the eight numeric limits; `load_config` refuses other values of `surface` and `granularity`. Wrong types, booleans as numbers, NaN and inf raise `HamError` through the existing checks.
- An unknown key under `[ablation]` is refused. Other top-level sections still accept unknown keys, as before.
- `hamstercule/templates/config.toml`: an `[ablation]` section with every key commented at its default.
- `tests/test_ablation_config.py`: 7 tests, including one that compares the template's values with the defaults.

## How it was checked
Through `ham compute run` (job J51f0259284d8), all passing: `test_ablation_config` (7), `test_next_config` (7, file unchanged), `test_fix_f` (23, compares the template with `DEFAULTS`), `test_independent_dead_ends` (15), `test_ablation` (43). The full `tests` check was not run here; the hub runs it.

## Worth knowing
- `enabled = true` has no effect until Task A3 wires the engine. The template says so in one line, which A3 should delete.
- The `[ablation]` header itself is live in the template (like `[scout]` and `[lessons]`), so a new workspace's config needs a `ham` that has this change.

## Anchors
DID added the [ablation] schema, checks, template section and tests; engine.py and ablation.py are untouched
WHERE hamstercule/ws.py:40 DEFAULTS["ablation"]
WHERE hamstercule/ws.py:234 load_config
WHERE hamstercule/templates/config.toml:87 the "no round acts on them yet" line for A3 to delete
VERIFY ham compute run -- python3 tests/test_ablation_config.py
