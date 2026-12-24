## What changed

Made `Node.materialise(dest, clean=True)` in `hamstercule/node.py` replace `dest/.hamstercule` atomically instead of deleting it before unpacking:

- Added `_state_lock(dest)` to serialize clean refreshes across threads and processes via a dedicated `flock` file at `dest/.hamstercule.lock` (opened with `O_NOFOLLOW`, regular-file/nlink check, and timeout), leaving `Node`'s edit lock untouched.
- Added `_exchange_paths(a, b)` using atomic directory exchange (`renameat2(..., RENAME_EXCHANGE)` on Linux, `renamex_np(..., RENAME_SWAP)` on macOS) and `_swap_path(staged, live, backup)` to fall back to a two-rename swap with rollback when atomic exchange is unsupported by the kernel/filesystem.
- Updated `Node.materialise(dest, clean=True)` to:
  - Restore any leftover `.hamstercule.old.*` directory if `dest/.hamstercule` is missing (recovering from a killed fallback swap) and remove any leftover `.hamstercule.tmp.*` / `.hamstercule.old.*` folders under the lock.
  - Unpack into a private staging directory beside `dest/.hamstercule`, verify the archive produced a real `.hamstercule` directory (not missing or a symlink), swap it into place, and remove the staging directory (now holding the old copy) in `finally`.
  - Leave local-only files inside `.hamstercule` discarded as before while leaving files outside `.hamstercule` untouched.
  - Leave `clean=False` calls completely unchanged.
- Added `tests/test_state_swap.py` covering concurrent reading during repeated refreshes, failed/truncated/empty refreshes preserving the old copy, local-only file semantics (`clean=True` vs `clean=False`), repair and cleanup of interrupted-refresh leftovers, two concurrent subprocesses refreshing at once, and the fallback two-rename path including rollback.

## How it was checked

- Verified `renameat2(..., RENAME_EXCHANGE)` works in the CI container (`pve2-gpu`, job `J56dac19494df`, `rc: 0 errno: 0`).
- Ran `ham compute run -- python3 -m unittest tests.test_state_swap tests.test_fix_c` (job `Jb4418eddd5be`, `pve2-gpu`): 23 tests in 3.358s, `OK`.
- Ran `ham compute run -- python3 -m unittest tests.test_multi_harness tests.test_node_update` (job `Jab39588f2418`, `pve1-gpu`): 93 tests in 157.673s, `OK`.
- Verified `git status -s` shows only `hamstercule/node.py` and `tests/test_state_swap.py` changed (besides harness files).

## Anchors

DID Replaced clear-then-unpack in `Node.materialise(dest, clean=True)` with locked staging unpack, atomic directory exchange (`renameat2`/`renamex_np`), fallback rollback swap, and stale-folder recovery.
WHERE hamstercule/node.py:1040-1128 _state_lock, _exchange_paths, _swap_path
WHERE hamstercule/node.py:1418-1450 Node.materialise
WHERE tests/test_state_swap.py:62-235 StateSwap
VERIFY python3 -m unittest tests.test_state_swap
