# T193: ham metrics reports the skill and context arms beside seed and map

## What changed

- `hamstercule/metrics.py`
  - `CORE_ARMS = ("seed", "map")` is the pre-registered 2x2. `ARMS = CORE_ARMS + ("skill", "context")`. `ARM_BITS` maps each arm to the task-number bit that board.issue uses to switch it off (0, 1, 2, 3).
  - `arms_of` takes an `arms` argument, seed and map by default (as `tests/test_seed.py` expects), and `agents()` passes all of `ARMS`. It always gives seed and map (`unknown` if not recorded). It gives `skill` and `context` only when the task_open/leased `arms` names them as a bool. A missing key means the run was not in that experiment, so it is left out rather than marked `unknown`.
  - `units()` excludes a run as "arms unknown" only when seed or map is unknown. The run-wide `opened` counts behind the SRM check do the same. So runs from before T182/T184 still count in the seed and map comparisons.
  - `_cell_of`, `CELLS`, SRM, balance and the count rule (`by_count`) still use the seed x map 2x2 only. Per-version pooling (T077), freezing and masking are unchanged.
  - `ab_block` covers the seed and map arms, plus skill and context wherever at least one unit has them on or off. For each of those it adds `skill_on`/`skill_off`/`context_on`/`context_off` cells, an effect for each metric, a guardrail and a verdict. Each arm is its own on/off comparison; there is no 16-cell cross. PREREG covers only seed x map, so the skill and context verdicts read "not pre-registered". The sensitivity split picks the arms up through `ab_block`.
  - The text output (`agent_lines`) now loops over the arms each block actually has, not a fixed list. `ham metrics` therefore prints effect, guardrail and verdict lines for skill and context, and their cells sit in the cells line. The A/A check (`aa`) now also tests bits 2 and 3.
  - A block with no skill or context data is exactly what it was before: only the seed and map keys appear.
- `hamstercule/templates/config.toml`: added `context_skill`, `context_skill_ab`, `context` and `context_ab` with one-line comments, beside `codemap_ab`. I checked the defaults against `board.issue` and `_ab_on`.
- `tests/test_metrics.py`: added `Arms.test_skill_and_context_arms_beside_seed_and_map`. It uses four old runs (seed/map only) and four new ones. It checks that:
  - all 8 count as units, with 0 "arms unknown", seed guardrail n = 8 and SRM units 2/2/2/2;
  - the cells hold skill on 2 / off 2 and context on 1 / off 3;
  - a run with skill on and context off (T306) lands in exactly `seed_off/map_on`, `skill_on` and `context_off`;
  - the text has skill and context guardrail and verdict lines;
  - a block without the new arms has only the seed and map effects.

`cli.cmd_metrics` still prints `context.ab` as well. cli.py and context.py are outside this task's scope, so they are unchanged.

## How it was checked

- A first full-suite run (job J7cbd1dcdbce3, `python3 tests/run.py`) ran 203 tests with 1 failure: `tests.test_seed.ABSplit.test_four_do_tasks_land_in_the_four_cells_and_task_open_says_which`. That test calls `metrics.arms_of` directly and expects only seed and map back, but board.issue always records `skill: True`. Rather than touch that test (out of scope), I made the extra arms opt-in through `arms_of(..., arms=ARMS)`, which only `agents()` uses.
- After that fix, `ham compute run -- python3 -m unittest tests.test_metrics tests.test_seed tests.test_context` (job J0e54eccc7361) ran 68 tests: OK (1 skipped). The other 135 tests in the first run had already passed. The hub runs the full `tests` check.
- My first version marked missing arms as `unknown`. The existing `test_arms_from_task_open_then_seed_scored_else_unknown` failed on that, because it expects only seed and map for old runs. I changed `arms_of` to leave a missing arm out, which is also what the task text asks for, and left that test as it was.

## Worth knowing

board.issue writes `skill: True` into every task_open, even when `context_skill_ab` is off. Without the split, the skill comparison therefore has only on-cells, and its effect stays n/a until off-runs exist.

## Anchors

DID metrics reports skill and context as separate on/off arms beside the seed x map 2x2; runs missing those keys still count for seed/map
WHERE hamstercule/metrics.py:239-241 CORE_ARMS/ARMS/ARM_BITS
WHERE hamstercule/metrics.py:463 arms_of (arms= opt-in), :714 ab_block
WHERE hamstercule/templates/config.toml:188-192 context switches
VERIFY ham compute run -- python3 -m unittest tests.test_metrics tests.test_seed
