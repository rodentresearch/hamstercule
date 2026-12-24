# T067: the node's own git commands never run a hook left in an agent's worktree

## What changed

`hamstercule/node.py`:
- Added `wt_git(wt, *args, rc=False, **kw)` (line 980), which prepends `-c core.hooksPath=/dev/null` and dispatches to `git_rc` when `rc=True` or `git` otherwise.
- Added `no_hooks_env(env=None)` (line 971), which appends `core.hooksPath=/dev/null` to any existing `GIT_CONFIG_*` entries in the environment. Used in `Node.stage` because `instructions.keep_out` runs `git rm --cached` and `git update-index --add --cacheinfo` directly in `wt` with the `env` passed to it, and both trigger `post-index-change` on git 2.47.3 (confirmed by `files/probe.py`).
- Routed every git command that runs in a worktree through `wt_git`:
  - `Node.worktree` (`rev-parse` on `wt`)
  - `Node.rebase` (`cherry-pick --no-commit`, `diff --diff-filter=U`, `cherry-pick --quit`)
  - `Node.markers` (`show`)
  - `Node.submit` (`commit-tree`)
  - `Node.commit_unsent` (`rev-parse`, `commit-tree`)
  - `Node.add` (`ls-files`, `add`, `update-index`)
  - `Node.stage` (`read-tree`, `ls-files`, `update-index`, `write-tree`, plus `no_hooks_env` for `instructions.keep_out`)
  - `Node.scan` (`diff`, `diff --name-only`, `ls-files --others`)
  - `Node.compute_run` (`ls-files -co`)
- Changed both `git push` calls in `Node.submit` (the submission push and the ref-delete push) to run from `self.proj` instead of `wt`, matching `Node.keep_unsent` and `Node.drop_unsent_ref`. A relative `core.hooksPath` now resolves against the member's own clone rather than the worktree; `.git/hooks/pre-push` and an absolute `core.hooksPath` still run as before.

`tests/test_worktree_hooks.py`:
- `test_relative_hooks_path_never_runs_worktree_hooks_and_runs_clone_hook_at_push`: sets `core.hooksPath=.husky`, plants `post-index-change` and `pre-push` in both `wt/.husky` and `node.proj/.husky`, verifies plain git triggers the worktree trap, includes an `AGENTS.md` with the harness block so `instructions.keep_out` runs during staging, then runs `scan`, `unsent`, `rebase`, and `submit`. Checks that no worktree hook ran, `AGENTS.md` was stripped, and `node.proj/.husky/pre-push` ran with the submitted SHA.
- `test_clone_git_hooks_and_absolute_hooks_path_still_run_at_push`: checks that both default `.git/hooks/pre-push` and an absolute `core.hooksPath` still run on `node.submit` with the expected stdin refspec and SHA.

## How it was checked

All probes and tests ran on the cluster via `ham compute run`:
- `J17df7171d5d6` (`python3 .hamstercule/board/T067/files/probe.py`, git 2.47.3): confirmed which bare commands trigger `.husky/post-index-change` (`read-tree`, `add -A`, `rm --cached`, `update-index --cacheinfo`, `update-index --force-remove`, `write-tree`, `diff`, `cherry-pick --no-commit`) and `.husky/pre-push` (both push and ref-delete push from `wt`), that `-c core.hooksPath=/dev/null` and `GIT_CONFIG_*` prevent them, and that pushing from `proj` runs `proj`'s relative `.husky/pre-push`, default `.git/hooks/pre-push` (with remote name, URL, and stdin `<local_sha> <local_sha> <remote_ref> <remote_sha>`), and an absolute `core.hooksPath`.
- `J65bf649efc18` (`python3 -m unittest -v tests.test_worktree_hooks tests.test_security.Submodules tests.test_node`): 20 tests run, 20 passed in 61.0s (exit code 0).
  (Earlier run `J0e103c38da80` failed one assertion because `node.scan` listed the planted untracked `.husky/*` files alongside `calc.py`; updated to assert `"calc.py" in ...` and that `AGENTS.md` was stripped.)
- Grep check in `hamstercule/node.py`: zero remaining direct `git(wt`, `git_rc(wt`, or `rev(wt` calls.

## Worth knowing

- `git-lfs` is not installed in the executor image (`shutil.which("git-lfs")` returned `None`), so an end-to-end LFS binary upload was not run. The commit pushed from `self.proj` lives in the same shared object store (`.git/objects`) and `.git/lfs/objects` lives under the same common git dir, and `J17df7171d5d6` / `test_clone_git_hooks_and_absolute_hooks_path_still_run_at_push` confirmed `.git/hooks/pre-push` receives the exact arguments and stdin lines that `git-lfs pre-push` consumes.
- `instructions.keep_out` runs `git rm --cached` and `git update-index` directly in `wt` (outside `node.py`, not in this task's scope), and both fire `post-index-change`. Passing `no_hooks_env` in `Node.stage` covers those calls without modifying `hamstercule/instructions.py`.
- `git diff` and `git write-tree` also triggered `post-index-change` in git 2.47.3, and `git push :<ref>` triggered `pre-push` when run in `wt`; all are covered by `wt_git` / pushing from `self.proj`.

## Anchors

DID worktree git calls go through wt_git (hooks off) and submit pushes run from self.proj
WHERE hamstercule/node.py:971 no_hooks_env
WHERE hamstercule/node.py:980 wt_git
WHERE hamstercule/node.py:1878 Node.submit
WHERE tests/test_worktree_hooks.py:38 WorktreeHooks
VERIFY python3 -m unittest -v tests.test_worktree_hooks tests.test_security.Submodules tests.test_node
