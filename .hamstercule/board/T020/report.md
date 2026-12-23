# T020: routing module

## What changed

- New `hamstercule/routing.py`: standard library only, imports nothing else of Hamstercule's, touches no files or processes. Nothing calls it yet; wiring it into node/drive/cli is the follow-up the task names.
  - `RouteRule` and `RoutingPolicy`: `from_dict` / `to_dict` for a `routing` table (`{"rules": [...]}`, the same in JSON and TOML). `RoutingPolicy.from_models` reads a `[models]` table (role -> hint, plus `default`).
  - The rule with the most match keys wins; ties go to the first declared. `None` or `"*"` matches anything.
  - `resolve_route(...)` returns `RouteDecision(harness, model, effort, copies, matched_rule, fallback_reason)`. Programs are tried in the order the rule names them, then the defaults, then as available.
  - A program cooling down is taken only if all are. One of the avoided family is taken only if no other family is left among those not cooling down.
  - `RoutingError` (a `ValueError`) names the bad rule, e.g. `routing.rules[1]: copies must be ...`.
- New `tests/test_routing.py`: 17 tests.

## How it was checked

All on the cluster with `ham compute run`, on the final code:

- `python3 -m unittest -v tests/test_routing.py`: 17 tests, OK (`files/test_routing.log`).
- The `quick` check's six test files, split over two jobs: both exited 0 (`files/quick.log`).
- The whole `tests` check was not run here; the hub runs it.

## Worth knowing

Choices the task left open:

- **Models are never passed to another program.** A plain `model` is for the first program the rule names (Claude Code if it names none, as in `[models]`); `codex_model`, `agy_model` and so on are for the others. A fallback program with no model of its own gets the defaults' model for it, or `None` (its own default). So `harness = ["agy", "gemini"], model = "flash"` gives `flash` to agy only.
- Only one rule applies: what it leaves out comes from `defaults`, not from less specific rules. `defaults` may be one hint or a whole `RoutingPolicy`, so a node's policy can be laid over the run's.
- `difficulty` and `effort` accept only the known words. `role` and `kind` accept any name, so a misspelt one is not caught: it just never matches.
- A task without a difficulty does not match a rule that asks for one, `medium` included.
- `copies = 0` is allowed and means none.

For the follow-up:

- `ws.load_config` refuses a `[routing]` section until `DEFAULTS` in `ws.py` has one.
- Program aliases (`claude-code`, `antigravity`) are not resolved here: apply `drive.ALIASES` first, or the rule falls back as "not available".
- `routing.FAMILIES` repeats the four families in `drive.HARNESSES` that differ from the program's name; a test fails if they drift apart.

## Anchors

DID add a pure routing module: rules by role, kind and difficulty to harness, model, effort and copies; not wired in yet
WHERE hamstercule/routing.py:68 RouteRule
WHERE hamstercule/routing.py:142 RoutingPolicy
WHERE hamstercule/routing.py:196 resolve_route
VERIFY python3 -m unittest tests/test_routing.py
