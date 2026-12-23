## What changed

- `hamstercule/hub.py`, `set_mirror`: all existing values of `credential.https://github.com.helper` in the hub clone's own git config are cleared (`--unset-all`, `check=False` since there are none the first time) before the empty reset and the `!gh auth git-credential` entry are written. Repeating `ham hub mirror owner/name` no longer fails.
- `tests/test_mirror_retry.py` (new): the first mirror is refused because `ham/state` is already on the repository; that branch is deleted; the mirror is then set twice more. Both must succeed, leaving exactly `['', '!gh auth git-credential']`. It uses a stand-in `gh` and an `insteadOf` rewrite to a local bare repository, so there are no network calls.

## How it was checked

- `python3 tests/run.py test_mirror_retry`: OK with the fix (`files/with-fix.txt`).
- The same test with the `--unset-all` line disabled fails with "cannot overwrite multiple values with a single value", the reported error (`files/without-fix.txt`). The line was then restored.
- `python3 tests/run.py -j 4 test_mirror_retry test_private_state.Mirrors`: 11 tests, OK.
- Not run: the full `tests` check (left to the hub), and a mirror to the real GitHub. The test calls `set_mirror`, the function behind `ham hub mirror`, not the command line.

## Worth knowing

- Any other helper someone had set by hand for github.com in that clone's local config is replaced too. Before, a single one was already overwritten; global git config is not touched.

## Anchors

- DID clear the github.com credential helper before writing it, so `ham hub mirror` can be repeated
- WHERE hamstercule/hub.py:3181-3185 set_mirror
- WHERE tests/test_mirror_retry.py:45 MirrorRetry.test_retry_after_a_conflicting_branch_is_cleared
- VERIFY python3 tests/run.py test_mirror_retry
