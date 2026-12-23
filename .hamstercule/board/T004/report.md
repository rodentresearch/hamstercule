## What changed

- `install.sh`: when piped with `join` and `HAM_HOME` is unset or empty, an executable `$HAM_BIN_DIR/ham` (default
  `~/.local/bin/ham`) whose `--help` succeeds and names Hamstercule is used as it is. There is no clone, no pull and no
  relink, and the script goes on to `ham join`. It says which install it is using and that it was not updated.
- Everything else takes the old path: `HAM_HOME` set, no `ham`, a broken or dangling one, an unrelated program called
  `ham`, no `join`, or the script run as a file.
- If `ham` links to the default `~/hamstercule`, that clone is still updated, as before.
- `tests/test_install_reuse.py`: 7 tests that pipe the script into `sh` with a temporary HOME and a local git upstream.

## How it was checked

- `python3 -m unittest tests/test_install_reuse.py`: 7 tests, OK. `/bin/sh` here is dash; no other shell was tried.
- The same tests against the old `install.sh`: the two reuse tests fail and the other five pass.
- Piped `install.sh` with `join http://127.0.0.1:9`, a temporary HOME and a link to this worktree's real `bin/ham`: it
  reused the link, created no `hamstercule` folder and reached `ham join`, which stopped with "cannot reach the hub"
  (expected, nothing listens there). A join to a live hub was not tried.
- The `quick` check was not run here; the hub runs it.

## Worth knowing

- The hub's own `/join.sh` (`JOIN_SH` in `hamstercule/httpd.py`) is not covered: it calls `install.sh --quiet` and then
  runs `${HAM_HOME:-$HOME/hamstercule}/bin/ham`, so that route still makes the second clone and relinks `ham`. Fixing it
  means changing `httpd.py`, which is outside this task's scope.
- A reused clone is not updated, so an old one joins with its old code.
- A copy of `install.sh` saved outside a clone and run as a file with `join` still clones; the task names the piped form.

## Anchors

DID reuse a working ham in BIN_DIR for piped join when HAM_HOME is unset
WHERE install.sh:90 reuse
WHERE tests/test_install_reuse.py:18 InstallReuse
WHERE hamstercule/httpd.py:31 JOIN_SH
VERIFY python3 -m unittest tests/test_install_reuse.py
