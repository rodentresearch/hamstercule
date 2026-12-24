## What changed

- Added `_sandbox_name()` in `hamstercule/cli.py` and used it in both `_in_sandbox()` and the `--no-sandbox` help text (`sandbox_flags`) so macOS names `a Seatbelt (sandbox-exec) sandbox`, Linux names `a bubblewrap sandbox`, and other platforms name `a sandbox`.
- Updated `_agent_nodes()` in `hamstercule/cli.py` so a movable start line says `will follow the hub's code when it offers any` instead of `follows the hub`.
- Added `Node.offer_state` in `hamstercule/node.py` and updated `heard()` inside `Node.serve()` (plus `moves_to()`) so that:
  - When a hub offers a `code` commit, `offer_state` is set to `True` and nothing extra is logged.
  - When the first real hub reply (`beat` with `ok`, or `ask` with `"code"` in the dict) arrives without a `code` offer and `self.keep` is set, the node logs once that this hub offers no code, so its code moves only when the clone does (`git merge --ff-only`).
  - Duplicate `ask()` replies (no `"code"` key) and empty `self.hub_code` checks do not trigger the no-offer message.
- `hamstercule/selfupdate.py` needed no changes.
- Added `tests/test_agent_start_lines.py` covering platform sandbox wording, `--no-sandbox` help text, `_agent_nodes()` summary wording, and the one-time no-offer notice behavior.

## How it was checked

- Ran `ham compute run -- python3 -m unittest tests/test_agent_start_lines.py` on `pve1-gpu` (`Je4a4fdd4d1b1`): 7 tests passed (`OK`).
- Verified with `git status --short` that only `hamstercule/cli.py`, `hamstercule/node.py`, and `tests/test_agent_start_lines.py` were changed/added.

## Anchors

DID made `ham agent` name the platform's real sandbox and say once when a hub offers no code
WHERE hamstercule/cli.py:2687 _sandbox_name
WHERE hamstercule/cli.py:3009 _agent_nodes
WHERE hamstercule/node.py:2435-2442 Node.serve.heard
VERIFY python3 -m unittest tests/test_agent_start_lines.py
