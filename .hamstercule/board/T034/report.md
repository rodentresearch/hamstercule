# Outer-loop safety gate (`hamstercule/meta_safety.py`)

## What changed

- New `hamstercule/meta_safety.py`: `check_patch_safety(ws, base_commit, patch_diff, allow_paths, holdout_dir=None)` returns `SafetyVerdict(ok, violations, checks)`, with `to_dict()` and `to_json()`. As K003 plans, nothing calls it yet; wiring is task M4.
- It applies the patch to the base in a throwaway bare repository and judges the resulting tree, not the diff's headers. The real repository is not written to. `checks["patch"]["tree"]` is the tree that was judged.
- **Paths:** every touched path must be in `allow_paths` and not in `HARD_DENYLIST`. The list has every file the task names, plus `render.py`, `gitio.py`, `__init__.py`, the default `board.guarded` files, `deploy/` and more tests. It ignores case and covers a package or `.so` that would shadow a module. Links, submodules, new executables, non-text files and odd path characters are refused.
- **Tests:** `board.weakened_tests` always refuses. Python tests are also compared statement by statement, which catches swapped asserts, shadowed tests, early returns and replaced assert methods.
- **Prompts:** placeholders stay, and stay inside their fence. Fence tags and `## Rules` sections must be unchanged. No invisible characters.
- **Memorization:** no added T###, R### (with or without /P#) or K### ids, holdout paths or holdout file names. Verdicts do not repeat holdout names.
- **Bloat:** one prompt may grow by at most 30% and at most 1500 characters.
- New `tests/test_meta_safety.py`: 16 tests with hostile and honest patches on a small repository holding the real prompts.

## How it was checked

All on the cluster:

- `python3 -m unittest -v tests/test_meta_safety.py`: 16 tests, OK (`files/meta_safety_tests.log`).
- The six test files of the `quick` check, through `tests/run.py -j 4`: 109 tests, OK (`files/quick.log`).
- `tests/test_fences.py` and `tests/test_prompts.py`: 6 tests, OK. Only line wrapping, a comment and one message's wording changed afterwards.
- One honest and one hostile patch on a workspace made by `engine.init` (`files/real_workspace.log`): the honest one passed; the hostile one was refused for touching `gate.py` and for the removed assert.
- A subagent's adversarial review found seven kinds of bypass and four kinds of wrong refusal. I changed the code for all seven; most of the examples now have a regression test, but the UTF-7 coding line does not. Of the wrong refusals, edited asserts are still refused, on purpose.

Not run: the full `tests` check, which the hub runs.

## Worth knowing

- It is a static gate. An allowed Python file can still change a protected module when it runs, so proposals still need the sandbox and the test suites of K003's gate 2.3.
- Prose outside `## Rules` can be softened without being caught.
- Stricter than K003: any edit to an existing assert is refused, even an equally strong one, and so is a renamed test file.
- A new placeholder is refused unless every task prompt is given it (`ham`, `ws`, `root`, `task_id`, `role`), even if the same patch adds code to fill it.
- K003 lets a prompt exceed the bloat ceiling with a Pareto justification. The specified signature has no place for one, so there is no exception.
- A `holdout_dir` that is given but cannot be read is refused. M4 must create the folder first or pass `None`.

## Anchors

DID add a standalone patch safety gate for outer-loop proposals, not wired in yet
WHERE hamstercule/meta_safety.py:35 HARD_DENYLIST
WHERE hamstercule/meta_safety.py:99 check_patch_safety
WHERE hamstercule/meta_safety.py:343 _weaker
VERIFY ham compute run -- python3 -m unittest tests/test_meta_safety.py
