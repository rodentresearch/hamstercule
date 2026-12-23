# T003: where `ham join` puts a new clone, and when it starts the background service

## What changed

`hamstercule/cli.py`:
- Inside a git repository that shares no history with the project, the new clone goes beside that repository. It goes
  to `~/hamstercule-runs` when that repository is the home folder, its parent is in another repository, or its
  parent cannot be written to.
- From a temporary folder (`/tmp`, `/var/tmp`, `/private/tmp`, `/var/folders`, `tempfile.gettempdir()`) or an agent
  program's own (`~/.gemini`, and also `~/.claude` and `~/.codex`), it goes to `~/hamstercule-runs/<project>`. A name
  already taken gets the usual `-<harness>`, `-2` suffix.
- `--dir` still wins everywhere, and a copy of the project is still reused, in a temporary folder too.
- `--background` with no sandbox possible and no `--no-sandbox` starts and registers nothing. `ham join` exits 1, as
  it already did for other failures to start, and the JOINED block says `background service: not started (no sandbox:
  <why>)`. The block is now printed for the other failures to start too.
- A service registered by an earlier join is not removed; the block names it after "from before".

`tests/test_join_dir.py`: new, 3 tests for the above.

## How it was checked

All on macOS, with HOME set to a throwaway folder.
- `tests/test_join_dir.py` and `tests/test_egress.py` pass (10 egress tests skipped: no bubblewrap here).
- Real joins against a real hub (`tests/test_team.py`, the `ServedCode` join test, one of them through `install.sh`)
  pass in a scratch copy with the patch below applied: clones land in `~/hamstercule-runs`. `CommandLine` passes too.
- The `quick` check: 109 tests, 1 failure, in `files/quick-macos.log`. That test reads `/proc/self/fd`, which macOS
  lacks, and it fails the same way on the code before this change. Not run on Linux.

## Worth knowing

**Three existing tests outside the declared scope contradict the new behaviour and need `files/existing-tests.patch`.**
I did not edit them. The patch applies to this tree, and all three pass with it on macOS.
- `tests/test_join_choice.py` (default folder) and `tests/test_team.py` (`ServedCode` join) join from a temporary folder
  and expect the clone there. Until patched they fail (seen for the first; read from the code for
  `test_team.py`, which I ran only patched), and they put clones in the real `~/hamstercule-runs` of whoever
  runs them.
- `tests/test_join_summary.py` expects `--background` to start with no sandbox available, so it fails only on machines
  without one, such as macOS until T001 lands.

None of them is in the `quick` check, so the hub will not catch this.

## Anchors
DID place new clones beside unrelated repos or in ~/hamstercule-runs, and start no background agent without a sandbox
WHERE hamstercule/cli.py:1586-1601 _short_lived, _join_base
WHERE hamstercule/cli.py:1763 _offer_background
VERIFY python3 -m unittest tests/test_join_dir.py
VERIFY git apply --check .hamstercule/board/T003/files/existing-tests.patch
