## What changed

Extended `ham meta run` to parse, validate, replay, archive, holdout-gate, and promote changes to the six top-level literal ranking constants in `hamstercule/seed.py` (`K`, `WEIGHTS`, `PROSE_WEIGHTS`, `PRIOR_TITLE`, `PRIOR_BODY`, `PRIOR_DECAY`) alongside the existing `hamstercule/context.py` selector support, without importing or executing patched code in the hub process.

- `hamstercule/seed.py`: extracted `_fuse` and `rank_signals` from `rank`, and added keyword-only `settings=None` to `rank` so offline replay evaluates ranking constants through the same fusion and scoring code path (`_fuse` / `rank` and `metrics`) without mutating module globals.
- `hamstercule/meta_replay.py`:
  - Added `SEED_SETTINGS`, `SEED_METRICS` (`mrr`, `recall`, `precision`, `chars_per_task`), `SEED_LIST_LENGTHS`, and `_valid_seed_settings` (non-negative finite non-bool numbers; length 3 for `WEIGHTS`, length 4 for `PROSE_WEIGHTS`).
  - Extended `settled_items` (with `seed_cases=True`) via `_seed_cases` to attach compact, strictly chronological `seed_case` records (setting-independent ranking lists plus `gold` and `n_files: 5`) for landed board tasks whose commit and first parent resolve.
  - Added `_policy_surface` to distinguish `context` vs `seed` settings (refusing mixed settings) and updated `_policy`, `_replayable`, `run_tier_a`, `gate`, and `holdout_gate`. Seed replays support both compact `seed_case` records (calling `seed._fuse`) and full `seed_case` records with `files` (calling `seed.rank`), scoring with `seed.metrics`. Seed `gate` checks paired `mrr` improvement (default) with non-regressing `recall` (`R@5`) and non-regressing `cost` (files picked per task), or paired `recall` with non-regressing `mrr` and `cost`, plus prompt contract checks when prompts change. `holdout_gate` defaults to `mrr` for seed and `precision` for context, spending one locked budget use and returning only pass/fail, gate names, error class, and remaining count.
- `hamstercule/meta_analyst.py`:
  - Added `SEED_SELECTOR = "hamstercule/seed.py"` and `SEED_NAMES`, and updated `SCORABLE_NOTE` to describe both scorable files while preserving all substrings asserted by `tests/test_prompts.py` (`BUDGET`, `PER_SOURCE`, `FLOOR`, `WEIGHTING`, `prompts alone`).
  - Generalized `_selector` into `_parse_settings` using `ast.parse` + `ast.literal_eval` (never importing or running patched code), verifying the AST dump of all remaining code matches both `base` and the running module (`context.__file__` or `seed.__file__`), refusing duplicate/non-literal/out-of-range/extra edits, and refusing patches touching both `context.py` and `seed.py` together.
  - Scoped variant IDs and Pareto archive `basis` separately for `seed.py` while keeping `context.py`'s existing IDs and `basis` unchanged; updated `splits` (checking `seed_case` when `surface="seed"`), `_change`, `_numbers`, `_gain`, `_split_line`, and `_stage_repo` (staging `seed.py` when `meta.allow_paths` allows it); passed `seed_cases=False` on `history`'s second `agy` pass and unfrozen `_discovery_data` pass; stripped `seed_case` from inline `propose` manifest items.
- `hamstercule/templates/config.toml`: updated the `[meta]` prose comment to document `hamstercule/seed.py`'s six scorable ranking settings, seed MRR/R@5/cost replay gating, separate archive basis, and refusal of patches touching both Python files; left `# key = value` default lines unchanged.
- `tests/test_meta_loop.py`: updated the `test_what_cannot_be_shown_to_be_better_is_refused_and_never_run` non-scorable file check to use `hamstercule/feed.py` plus a combined `context.py` + `seed.py` refusal case, and added `test_seed_ranking_settings_are_scored_archived_and_gated`, `test_seed_non_ranking_edits_are_refused_without_running_or_spending_holdout`, and `test_seed_holdout_failure_and_isolation_and_real_git_settled_items` (covering `PRIOR_TITLE`, `K`, equivalent numeric formatting, no-op `WEIGHTS`, non-ranking/code/side-effect/duplicate/bad-type/bad-length refusals without running patched code or spending holdout, holdout failure leaking no scores/IDs, full `seed_case` calling `seed.rank` / `seed.metrics`, `cost` and `recall` regression guards, and real git `settled_items`).

## How it was checked

- Compute job `Jc39e3c9500bb`: `ham compute run -- python3 tests/run.py -j 4 test_meta_loop test_meta_replay test_meta_safety test_prompts test_seed test_fences` — 102 tests run in 85s; 99 passed (all of `test_meta_replay`, `test_meta_safety`, `test_prompts`, `test_seed`, `test_fences`, and 25 of 28 in `test_meta_loop`). The 3 failures were all test-fixture issues in `tests/test_meta_loop.py` (a double `@quick` decorator left above `test_seed_ranking_settings_are_scored_archived_and_gated` leaving `test_one_that_fails_the_holdout_leaves_the_archive_and_gets_no_second_look` unpatched, and `hamstercule/feed.py` lacking `import re`).
- Fixed those 3 lines in `tests/test_meta_loop.py` and ran compute job `Je67713e1f887`: `ham compute run -- python3 tests/run.py -j 4 test_meta_loop` — 28 tests in 23s, `OK`.
- Confirmed `git status --short` lists only the 5 declared scope files (`hamstercule/meta_analyst.py`, `hamstercule/meta_replay.py`, `hamstercule/seed.py`, `hamstercule/templates/config.toml`, `tests/test_meta_loop.py`). Full `tests` and `quick` checks were left to the hub as instructed.

## Worth knowing

- `holdout_dir/manifest.json` files frozen before this change contain only `case` entries (not `seed_case`); `context.py` proposals continue to replay on them unchanged, while `seed.py` proposals require a holdout split containing `seed_case` entries.
- No `seed.py` ranking replays can mix with `context.py` variants in the same Pareto archive frontier because the archive `basis` includes `hamstercule/seed.py` and its untouched AST hash.
- `ham meta status` prints `; seed replay: N of M` at the end of the `splits:` line only when at least one validation item has a `seed_case`, preserving existing output verbatim otherwise.

## Anchors

- DID added AST-parsed `hamstercule/seed.py` ranking-constant replay, gating, separate archive basis, and holdout support to `ham meta run`
- WHERE hamstercule/seed.py:348-403 _fuse, rank_signals, rank
- WHERE hamstercule/meta_replay.py:125-701 _seed_cases, _policy_surface, run_tier_a, gate, holdout_gate
- WHERE hamstercule/meta_analyst.py:71-521 SCORABLE_NOTE, _parse_settings, _measured, splits
- VERIFY ham compute run -- python3 tests/run.py -j 4 test_meta_loop test_meta_replay test_meta_safety test_prompts test_seed test_fences
