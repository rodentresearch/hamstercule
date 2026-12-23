# Chronological split and two-tier replay benchmark (`hamstercule/meta_replay.py`)

## What changed

- New `hamstercule/meta_replay.py`, standard library only. No other module was edited and nothing calls it yet; K003 leaves the wiring to M4.
- **Split:** `build_splits(ws, discovery_before, val_before, holdout_dir)` cuts settled board tasks and round attempts by the time they settled.
  - It refuses inverted, equal, non-finite or future cutoffs, an empty split, and an item that is there twice.
  - `holdout_dir` must be below `.hamstercule/local/`, or an absolute path outside the repository and all its worktrees. A folder with files git tracks is refused.
  - The cut is frozen in `<holdout_dir>/manifest.json` (mode 0600). The same cutoffs give it back; other cutoffs are refused.
  - The returned `Splits` has the discovery and validation items and only a count for the holdout. Errors name no item.
- **Tier A:** `run_tier_a(items, baseline, candidate)` scores each item with `context.measure`, or with a function that gives the three metrics.
  - It returns plain JSON: paired lists with deltas for `precision`, `recall` and `chars_per_task`, and `quality`, `efficiency` and `robustness` (worst slice) for each side.
  - `prompts=` adds rendered length and a placeholder and fence check for each template.
  - `gate(result)` runs `gates.evaluate_gates` on the pairs, and also requires that recall does not drop and no prompt breaks.
- **Tier B:** `run_tier_b(ws, base_commit, patch_diff)` refuses without a `[runner] wrap` that has `{cmd}`.
  - Otherwise it runs `selfupdate.TRY`, then the fence, prompt, hostile-output and security tests, each in a fresh scratch copy of the patched tree.
  - Exit 0 is not enough: the import step must reach its end, and at least one test must have run.
  - It keeps the last 4,000 characters of each step's stdout and stderr. Variables that look like credentials are not passed on.
- **Holdout:** `holdout_gate(...)` spends one use in `<holdout_dir>/budget.json` under `flock` before it reads any score, then returns pass or fail for each gate, with no numbers. `HoldoutExhausted` is raised once the uses are spent.
- New `tests/test_meta_replay.py`: 24 tests.

## How it was checked

All on the cluster:

- `python3 tests/run.py -j 4 test_meta_replay`: 24 tests, OK (`files/meta_replay_tests.log`). They cover 16 spends from 8 threads and 20 from 4 processes, with no use spent twice.
- The six files of the `quick` check: 109 tests, OK (`files/quick.log`).
- Tier B with its default tests, on a throwaway repository made from this worktree, with a one-line patch to `context.py`: passed in about 28 s, 24 security and fence tests ran, and `git status` there was clean afterwards (`files/tier_b_real_package.log`).

Not run: the full `tests` check, which the hub runs, and Tier B under a real sandbox. The wraps used here were `sh -c {cmd}` and `env WRAPPED=1 sh -c {cmd}`, which isolate nothing.

## Worth knowing

- **Tier A cannot score a patched `context.py`.** It runs in the hub's process, so it compares settings of the current selector. A policy given as a function must never be built from a patch.
- Settings can only be replayed on tasks with a saved log: pass `logs=` to the first `build_splits` call. Items without one are skipped and counted.
- An item belongs to the split it settled in, so a validation task may have been opened before `discovery_before`.
- A look that crashes still costs its use. `max_uses` is fixed by the first use, and a deleted `budget.json` is refused, not read as unused. Deleting the whole folder does start afresh.
- `run_tier_b` does not call `meta_safety.check_patch_safety`. M4 must call it first, since a patch that edits the security tests would pass them.
- It uses private helpers of `meta_safety` (`_apply`, `_slots`, `_fence_lines`, `_balanced`) and `gate` (`_drain`, `_end`), so that both modules judge the same tree by the same rules.
- `fake_agent` scenarios, which K003 mentions and this task does not, are not in the default tests. `tests=` takes other files.

## Anchors

DID add the chronological split, Tier A and B replay and the locked holdout gate, not wired in yet
WHERE hamstercule/meta_replay.py:185 build_splits
WHERE hamstercule/meta_replay.py:308 run_tier_a
WHERE hamstercule/meta_replay.py:397 run_tier_b
VERIFY ham compute run -- python3 tests/run.py -j 4 test_meta_replay
