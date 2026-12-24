## What changed

- **`hamstercule/node.py`**:
  - Added `Node.keep_unsent(tid, out)` and `Node.drop_unsent_ref(ref)`, and updated `Node.commit_unsent` to attach `Ham-Agent`/`Ham-Owner` trailers and agent author metadata matching `submit`.
  - Added optional `kept` commit SHA to `Node.release(..., kept=None)`.
  - In `Node.serve`'s `work()` loop, runs stopped as stuck (`loop`), handed back because the account is out of usage (`limited`), stopped because the node is stopping (`closing`), or ending while waiting on a compute job (`ending() and not fatal.is_set()`) now go through `give_back()`, which keeps work via `unsent`, pushes the commit to `refs/heads/ham/sub/<name>/unsent.<tid>.<attempt>` (passing the existing push guard), passes `kept=<sha>` on `release`, and removes the temporary `ham/sub/` ref once `release` returns (not on exception, so queued outbox deliveries still find it).
  - Keeping or pushing failures never block releasing the task: exceptions in `unsent` or `git push` are caught, logged, and `release` still runs. Push uses a shorter timeout (`min(NET, 15)`) during node shutdown.
  - Updated `Node.sync()` to fetch `+refs/heads/ham/wip/*:refs/ham/wip/*`, leaving local `refs/ham/unsent/*` untouched.
- **`hamstercule/hub.py`**:
  - Added `WIP_REFS = 20`, `WIP_PREFIX = "refs/heads/ham/wip/"`, and `WIP_HELD_PREFIX = "refs/ham/wip-held/"`.
  - Updated `Hub.preinspect` to fetch `release` envelopes' `kept` commits outside the workspace lock.
  - Added `Hub.keep_wip`, `Hub.prune_wip`, `Hub._wip_held`, and `Hub._wip_settled`. On `Hub.on_release`, after verifying the lease is still the node's (a lapsed lease returns `{"ok": False, "error": "no such lease"}` cleanly with no ref kept and no error), `keep_wip` validates the commit using the same checks as `on_submit` (`HEX40`, `base`, `attempt`, commit presence, task lookup, `Ham-Agent` trailer match, and `Hub.inspect` covering `merge-base`, `scan`, workflow/secret edits, paths, symlinks/submodules, allow-list, protected files, `max_file_mb`, and `vet`), without calling `ingest`, setting `submitted`, or triggering checks. Non-empty commits from trusted authors/askers are stored at `refs/heads/ham/wip/<tid>.<attempt>` and passed to `takeover(..., wip=wip)`. Commits from newcomers (or tasks a newcomer asked for) stay hub-local under `refs/ham/wip-held/<tid>.<attempt>`, emit `wip_held` with no SHA/ref/files, and are omitted from `takeover` notes.
  - `Hub.on_release` now writes a takeover note when either `stuck` or a trusted `wip` commit was accepted; releases without a kept commit (and non-stuck) keep existing behavior unchanged.
  - `Hub.prune_wip` (run on `keep_wip`, `move_refs`, and before `push` when newcomer holds exist) deletes refs for settled tasks (`board.SETTLED`, round task `done`/`failed`, closed rounds), moves refs whose author or asker is no longer trusted to `refs/ham/wip-held/`, and bounds each namespace separately to `WIP_REFS` newest commits using `local/wip.json`'s monotonic `seq` (with `creatordate` fallback).
  - `Hub.push()` pushes (and prunes) `refs/heads/ham/wip/*` to the run's remote only—never into `push_mirror()`'s `specs`.
  - `Hub.takeover` clears `wip` alongside `beat["note"]` and `beat["files"]` if `last_node` is in `standing.strangers`.
- **`hamstercule/render.py`**:
  - Added optional `kept=None` to `render.takeover(...)`. When absent, output is unchanged. When present, the note replaces `"without those changes"`, names the commit SHA, base SHA, and ref, describes it as unfinished and unchecked (next holder decides whether to use it), warns not to use `git cherry-pick` (read-only `.git` in sandboxes, K042), and gives `git diff <base> <sha> | git apply --check` then `git diff <base> <sha> | git apply`.
- **`tests/test_kept_work.py`**:
  - Added 7 unit/integration tests covering stuck/out-of-usage/stopping keeping and `git diff <base> <sha> | git apply`, keeping/sending/staging failures still releasing the task, lapsed lease handling without error, hub scan rejections (protected file and `max_file_mb`), bounded retention and deletion on task completion/cancel, and newcomer withholding plus unvouch withdrawal.

## How it was checked

- Ran `ham compute run -- python3 tests/run.py -j 4 test_kept_work test_node test_handoffs test_stream test_multi_harness` (job `J05bca2512f2c`): all 115 tests in `test_node`, `test_handoffs`, `test_stream`, and `test_multi_harness` passed; 4 assertions in the new `test_kept_work.py` failed because `release` does not increment `attempt` (expected `.2`/`.3` instead of `.1`) and clock needed advancing before `release` in the bounding test so `T002`..`T023` were leased in order.
- Fixed those test expectations in `tests/test_kept_work.py` and ran `ham compute run -- python3 tests/run.py -j 4 test_kept_work` (job `J8e97ced7794a`): `7 tests in 44s on 4 workers ... OK`.
- The full `tests` suite was left to the hub per task instructions.

## Worth knowing

- `Hub.keep_wip` reuses `Hub.inspect`/`Hub.scan` verbatim (including GitHub workflow secret checks, path rules, symlinks/submodules, protected files, allow-list, and `max_file_mb`). `stream.SECRET` was not applied to file diffs because it is a broad log-redaction regex that would reject ordinary source lines such as `key = ...` or `token = ...`.
- Hub kept refs use separate namespaces (`refs/heads/ham/wip/` and `refs/ham/wip-held/`), each bounded to `WIP_REFS = 20`, so newcomer activity cannot evict trusted kept commits and `node.sync()` never collides with node-local `refs/ham/unsent/`.

## Anchors

DID keep unfinished work on stuck, out-of-usage, and stopping releases locally and on the hub, naming `git diff <base> <sha> | git apply` in the takeover note
WHERE hamstercule/node.py:1938-1979 keep_unsent
WHERE hamstercule/hub.py:1631-1738 keep_wip
WHERE hamstercule/render.py:443-478 takeover
VERIFY ham compute run -- python3 tests/run.py -j 4 test_kept_work
