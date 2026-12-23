# T044: ham read prints an entry's text when its attachments cannot be saved

## What changed

- `Node.read(..., fetch=True)` (`hamstercule/node.py`): making the folder, fetching and writing are now all inside the
  per-attachment error handling. A failure puts the reason in the attachment's `not_saved` instead of raising, and
  the next attachment is still tried. A saved one gets `saved`, as before.
- `cmd_read` (`hamstercule/cli.py`): an attachment line ends in `, saved to <path>` as before, or in
  `, not saved: <reason>`. The entry's text always follows and the exit code is 0.
- `tests/test_team.py`: one test through `cli.main(["read", ...])`.

## How it was checked

- `ham compute run -- python3 -m unittest tests/test_team.py -k attachment -k never_used_as_a_path`: 2 tests, OK.
  The new test covers a read-only library folder (errno 30 raised by `Path.mkdir` under `.ham-node/library`), one
  attachment of two that cannot be written while the other is saved, and a blob the hub answers 404 for. Each prints
  the text and returns 0.
- The fault itself was seen here: the installed `ham read K025` (without this change) ends in OSError 30.
- Not done: the changed code was not run against K025 in this real sandbox, because nothing may be run on this machine;
  the read-only folder is simulated in the test. The whole `tests` and `quick` checks were left to the hub.

## Worth knowing

- `Node.read(fetch=True)` used to raise `HamError` when the hub refused or dropped an attachment; it now reports that in
  `not_saved`, so such a `ham read` exits 0. `cmd_read` is its only caller outside the tests.
- Agents get the fix once the installed `ham` is updated.

## Anchors

DID ham read lists an attachment it could not save with the reason, and still prints the entry
WHERE hamstercule/node.py:3533 Node.read
WHERE hamstercule/cli.py:2563 cmd_read
VERIFY python3 -m unittest tests/test_team.py -k attachment
