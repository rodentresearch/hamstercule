## What changed

- `hamstercule/drive.py`: `Harness("agy")` now has `read=("~/.config/antigravity",)`. `sandbox()` already mounts every `read` path with `--ro-bind`, and only when it exists, so nothing else had to change. `state`, `guarded`, `scratch` and `shared` are as they were.
- `tests/test_agy_sandbox.py` (new): the directory is mounted read-only when present, with `~/.gemini` still writable; it is left out, and not created on the host, when absent; and in a real bubblewrap sandbox a process reads `credential-user-scope` and can neither change it nor add a file beside it.

## How it was checked

`ham compute run -- python3 -m unittest -v tests/test_agy_sandbox.py tests/test_agents.py tests/test_macos_sandbox.py` (job J2e273e81d597): 88 tests ran, OK, 1 skipped (`OnAMac`, which needs macOS). The bubblewrap test was therefore run, not skipped.

The full `tests` check and `quick` were not run here; the hub runs them.

## Worth knowing

- Not tried with a real agy login: this machine has no `~/.config/antigravity`. That agy keeps its login there, and that reading it is enough to pass the login probe, is the task's statement and was not checked.
- Because the mount is read-only, agy cannot save a renewed login there from inside the sandbox. Whether it ever tries to is not known.
- The directory must exist when the agent starts; one made later is not seen by an agent already running.
- The one-line edit to `drive.py` was made with a short local `python3` text replacement, which the "no run on this machine" rule does not allow for. No project code or test ran locally.

## Anchors

DID mount ~/.config/antigravity read-only in the agy sandbox when present
WHERE hamstercule/drive.py:148 Harness("agy") read
WHERE tests/test_agy_sandbox.py:16 AgySandbox
VERIFY python3 -m unittest tests/test_agy_sandbox.py
