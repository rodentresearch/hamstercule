## What changed

Enabled post-win block-level ablation for repository-commit winners (`[ablation]` with `enabled = true` and `surface = "auto"` or `"repo"`), completing K003's task A4 without mutating the hub's working tree or index:

- [hamstercule/engine.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T073.do/hamstercule/engine.py):
  - Added `repo_base`, `_repo_diff` (using `git diff --raw --no-abbrev -z --no-renames`, excluding `.hamstercule/` and `eval.protected`, refusing symlinks/submodules, and tracking mode-only changes), `repo_has_changes`, `ablation_surface`, `repo_cut_up`, and `RepoCut` (reusing `_block_name` shared with `Cut`, `ablation.decompose_diff`, and the isolated `decompose` subprocess).
  - In `decide`, `left_whole`, `stale`, `take_apart`, `exit_ablate`, `unfit`, `close_round`, `put_back`, `adopt_selected`, `ablated`, and `ablation_facts`:
    - When `surface == "repo"` (or `"auto"` and `base..winner` changes files outside `.hamstercule/` and protected paths), stores `surface = "repo"` and `repo = {"base": base_sha, "winner": winner_sha}` in `ablation.json`, keeping `artifacts` / `others` seals so tampering with any draft artifact is still detected in `exit_ablate`.
    - Evaluates each subset in a fresh detached `git worktree` under `.hamstercule/wt/ablate-<src>-<hex>/repo` (cleaned up and pruned in `finally:` and on leftover recovery in `exit_ablate`), copying only workspace-scoped `e["artifact"]` into the trial worktree after verifying its seal and symlink safety.
    - Runs evaluations through `gate.run_eval` (respecting `[runner] wrap` and `eval_timeout`) and wraps `ws.offload` via `_offload_with_root` so cluster offloads tar the scratch worktree rather than `hub.root`; treats repo-surface evaluations as sensitive to the checked-out files in `told()` even when `eval.cmd` omits `{artifact}`; tracks file modifications via `_repo_times` (ignoring `.git` and `__pycache__`).
    - When a pruned subset passes verification, `confirm_pruned` / `noise_gate`, `heldout_pruned` (executed in a scratch worktree), and `drop_tolerance`, `RepoCut.commit` materializes a workspace-stripped commit on top of `base_sha` using a scratch `GIT_INDEX_FILE` under `.hamstercule/local/`, `close_round` records both `commit` (pruned) and `unpruned_commit` (original winner) on `st["champion"]`, and `Hub.move_refs()` / `Hub.land()` land the pruned commit onto `ham/champion` and `ham/main` while leaving `ham/draft/<R>-<P>` intact.
    - On any failure, timeout, `unfit` refusal, stale state, or drop past `drop_tolerance`, falls back to the original winning commit (without `unpruned_commit`) and records why via `ablated` / `record.md`. `put_back` restores `unpruned_commit` to `champion.commit` if `eval.final_cmd` undoes a reduction, and `adopt_selected` preserves pruned `commit` / `unpruned_commit`.
    - Kept `ablation.enabled = false` and artifact-only rounds unchanged (`test_a_win_that_is_only_in_commits_is_promoted_with_an_event` and `test_off_a_round_leaves_the_events_and_files_it_always_did` pass as before).
- [hamstercule/hub.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T073.do/hamstercule/hub.py):
  - Added optional `root=None` to `Hub.offload_eval` so repo-commit ablation tars files from the scratch worktree (`git ls-files -z --cached --others` to include newly added files) rather than `self.root`, and raises `gate.NoVerdict` instead of scoring `self.root` when `board.place` chooses GitHub Actions for another root.
- [hamstercule/templates/config.toml](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T073.do/hamstercule/templates/config.toml):
  - Updated the `[ablation]` documentation and `surface` comment to describe repository-commit reduction and `champion.unpruned_commit`.
- [tests/test_ablation_hub.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T073.do/tests/test_ablation_hub.py):
  - Added end-to-end hub tests covering `surface = "auto"` and `"repo"` pruning (with `[runner] wrap`, `.hamstercule/wt/` scratch worktrees, concurrent board commit preservation on `ham/main`, `unpruned_commit`, `ham/draft/R001-P1` preservation, `record.md`, and checked ledger facts), fallbacks (`drop_tolerance`, `heldout`, `confirm` failure, and `eval_timeout` timeout), `Hub.offload_eval` scratch-worktree tarring (including newly added files) and GitHub Actions refusal, checkpointing and `NoVerdict` retry through `Hub.score()`, and unchanged commits/refs/events when `ablation.enabled = false` or omitted.

## How it was checked

All test runs executed on the compute cluster via `ham compute run`:

- Final verification job `J043be6379110` (exit 0, on `pve1-gpu`):
  - `python3 -B -m unittest tests/test_ablation_hub.py tests/test_ablation_engine.py tests/test_ablation_config.py tests/test_ablation.py -v` -> `Ran 83 tests in 59.713s — OK`.
  - `python3 -B -m unittest tests/test_team.py -k "champion" -v` -> `Ran 2 tests in 13.186s — OK`.
- Earlier compute jobs caught and verified fixes for:
  - `Ja69f445e070c`: read-only `__pycache__` in the container (switched to `python3 -B`).
  - `J4f85097dcc9f`: 78/78 existing ablation tests passed; fixed test setup ordering (`env_patch` before `set_baseline` and `st.get("gates_due")`) in `tests/test_ablation_hub.py`.
  - `Jeb0067f2a5e7`: fixed `sub_ws = copy.copy(ws); sub_ws.root = wt` in `tests/test_ablation_hub.py`.
  - `J14c03f3667b9`: caught a real bug in `_repo_diff` (`git diff --raw` abbreviates blob SHAs, causing `KeyError` against `gitio.blob_sizes`); fixed with `--no-abbrev`, and used `fake_agent.act` for valid prover claims plus early round exit in `tests/test_ablation_hub.py`.
- Full test suite (`tests` / `quick`) was not run here; the hub runs it at hand-in.

## Worth knowing

- `ablation.surface = "auto"` selects `"repo"` whenever `repo_base` finds a valid ancestor base commit and `base..winner` changes at least one path outside `.hamstercule/` and `eval.protected` (even if `candidate.artifact` under `slot["dir"]/` also differs from baseline, as required by `Hub.vet`). When `base..winner` has no non-workspace, non-protected changes, `"auto"` falls back to artifact ablation.
- `Hub.offload_eval(..., root=wt)` refuses GitHub Actions (`gate.NoVerdict`) when `root` differs from `self.root` because `actions.score_eval` operates on `hub.root` and `HEAD`.
- For cluster offloads of scratch worktrees, `Hub.offload_eval` passes `--cached --others` to `git ls-files -z` so newly added files written by `RepoCut.write` (untracked in `base_sha`) are included in the uploaded tar.

## Anchors

DID Enabled opt-in repository-commit ablation in scratch worktrees with pruned champion commit landing and unpruned fallback.
WHERE hamstercule/engine.py:1791 RepoCut
WHERE hamstercule/engine.py:1957 _repo_diff
WHERE hamstercule/engine.py:2023 repo_cut_up
WHERE hamstercule/hub.py:3142 offload_eval
VERIFY python3 -B -m unittest tests/test_ablation_hub.py tests/test_ablation_engine.py tests/test_ablation_config.py tests/test_ablation.py
