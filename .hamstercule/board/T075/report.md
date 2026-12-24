# T075: `meta.promote = "ab_arm"`

## What changed

Added support for `meta.promote = "ab_arm"` (the third promotion mode described in K003 sections 3.3 and 3.6) under the same safety gates as `"board_pr"`, without touching `ham/main` directly or exposing holdout task IDs or per-task holdout results:

- **`hamstercule/ws.py`** (`_check_meta`): Accepted `"ab_arm"` alongside `"archive_only"` and `"board_pr"` (error message updated to `"archive_only, board_pr or ab_arm"`), and required `board.hold_newcomers` or `board.approval` when `meta.enabled = true` and `meta.promote` is `"board_pr"` or `"ab_arm"`.
- **`hamstercule/meta_analyst.py`**:
  - Updated `_carry()` and `_look()` so `"ab_arm"` enforces the same shared-run (`hub is not None`), up-to-date serving hub (`_outdated`), and `board.max_proposed` (`board.proposals_full`) checks as `"board_pr"`.
  - Extended `_text()` with `promote="board_pr"`: when `promote == "ab_arm"`, the posted task carries the verified `patch.diff` reference/sha256 and inline diff (within `board.MAX_TEXT`), keeps holdout reporting to pass/no-leakage only, forbids writing to `ham/main` directly or changing defaults, and instructs the agent to gate the change behind a new opt-in bit-packed A/B flag via `board._ab_on()` (next free bit in `board.issue()` / `metrics.ARM_BITS`) and report it in `metrics.ab_block()` (`ARMS` in `hamstercule/metrics.py`).
  - Extended `_post()` with `promote="board_pr"`: titles `ab_arm` tasks `Harness patch {vid} (A/B arm): ...`, sets `difficulty="medium"`, and expands `scope` to include the patch's files plus `hamstercule/board.py`, `hamstercule/metrics.py`, `hamstercule/ws.py`, and `hamstercule/templates/config.toml`. Tasks stay `approved=False` with `held_task=True`.
  - Updated `_not_posted()` to recognize both `Harness patch {vid}:` and `Harness patch {vid} (A/B arm):` so switching between `"board_pr"` and `"ab_arm"` does not duplicate-post a variant.
  - Updated module docstring to mention `"ab_arm"`. (`status()` already formats `promote = "{m['promote']}"` verbatim.)
- **`hamstercule/templates/config.toml`**: Documented `"ab_arm"` and its shared-run / approval-gate requirements under `[meta].promote` while leaving `# promote = "archive_only"` as the commented default.
- **`tests/test_meta_loop.py`**:
  - Updated `Config.test_what_is_refused` so `"ab_arm"` is no longer rejected and invalid values report `archive_only, board_pr or ab_arm`.
  - Parameterized `Config.test_a_promoted_patch_must_have_something_that_makes_it_wait` over both `"board_pr"` and `"ab_arm"`.
  - Added `OnTheBoard.test_ab_arm_posts_approval_gated_task_and_status_shows_mode` covering `ham meta status`, shared-run refusal when `hub=None`, approval-gated `do` task posting (`state="proposed"`, `held_task=True`, `ham/main` untouched), required instructions (`board._ab_on()`, `metrics.ab_block()`, `Never write to ham/main directly`, `.diff`, `+FLOOR = 0.3`, `holdout: passed`, no `T90\d` leak via `Ham.tearDown`), scope, and cross-mode duplicate prevention.

## How it was checked

- Ran `tests/test_meta_loop.py` via `ham compute run`:
  - First job `J9cbe62f726b4` failed during `py_compile` because the compute container mounts the repo read-only (`Permission denied: 'hamstercule/__pycache__'`).
  - Re-ran with `python3 -B -m unittest -v tests/test_meta_loop.py` (job `Jdb17e9480261`): `Ran 29 tests in 23.040s`, `OK`.
- Verified `git status --short` and `git diff --stat`: only the 4 declared scope files changed (`hamstercule/ws.py`, `hamstercule/meta_analyst.py`, `hamstercule/templates/config.toml`, `tests/test_meta_loop.py`).

## Anchors

DID Enabled meta.promote = "ab_arm" with the same approval/shared-run safety gates as "board_pr", posting approval-gated A/B flag trial tasks instead of direct applies.
WHERE hamstercule/ws.py:291-319 _check_meta
WHERE hamstercule/meta_analyst.py:639-720 _not_posted/_text/_post
WHERE tests/test_meta_loop.py:561 test_ab_arm_posts_approval_gated_task_and_status_shows_mode
VERIFY ham compute run -- "python3 -B -m unittest -v tests/test_meta_loop.py"
