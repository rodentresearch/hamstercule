# T193: ham metrics reports the skill and context arms

## What changed
- `hamstercule/metrics.py`: `ARMS = CORE_ARMS + ("skill", "context")`, where `CORE_ARMS = ("seed", "map")` is the pre-registered 2x2 (CELLS, SRM, the count rule and the `units()` "arms unknown" exclusion). In `agents()`, `arms_of` reads every arm; a `task_open` without the `skill`/`context` key leaves that arm out of the run's arms, so the run is "not in that experiment" and still counts for seed/map. `ab_block` adds `skill_on/skill_off` and `context_on/context_off` cells, effects, guardrail and verdict, but only where some unit was in that experiment. These are separate on/off comparisons with no 16-cell cross. Their verdicts are never pre-registered. The A/A check uses `ARM_BITS` (bits 0-3). `agent_lines` and `baseline_lines` print whichever arms a block has. Per-version pooling is unchanged.
- `hamstercule/templates/config.toml`: `[board] context_skill`, `context_skill_ab`, `context` and `context_ab` now sit beside `codemap_ab`, each with a one-line comment.
- `hamstercule/ws.py` (**outside the declared scope**): the same four keys are added to `DEFAULTS["board"]` (True/False/False/False). The first attempt was sent back because `tests/test_fix_f.py` requires every key in the template to exist in `ws.DEFAULTS` with the same default. Behaviour stays the same: board.py already falls back to `cfg.get("context_skill", True)` and `cfg.get("context")`, and `_ab_on` decides "unset" with `ws.explicit_key`, not the value.
- `tests/test_metrics.py`: `Arms.test_skill_and_context_arms_beside_seed_and_map`. Old runs without the new keys still count in seed/map: n=8, 0 "arms unknown", SRM 2 per cell. A run with skill on and context off lands in `skill_on` and `context_off`, and the text output shows the skill and context lines.

## How it was checked
`ham compute run -- python3 tests/run.py test_metrics test_fix_f test_board test_board_more test_fix_d test_seed test_team test_rounds test_context test_prompts` ran 267 tests and printed OK (job J497b9b862c1b). The full `tests` check was not run here.

## Anchors
DID metrics: skill/context arms beside the seed x map 2x2; runs missing a key are left out of that arm only
WHERE hamstercule/metrics.py:239-241 CORE_ARMS/ARMS/ARM_BITS
WHERE hamstercule/metrics.py:714-730 ab_block
WHERE hamstercule/ws.py:58-59 DEFAULTS board context switches
VERIFY python3 tests/run.py test_metrics test_fix_f
