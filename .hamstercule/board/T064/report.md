# T064: Waiting calls are no longer stopped at `loop_repeats` in `loop_window`

## What changed

- Added module-level `WAITING` (`frozenset`) in `hamstercule/stream.py` (lines 1163-1170) listing tools that wait or ask for the state/output of other work across the three programs `stream.py` reads:
  - Claude Code: `ListAgents`, `TaskOutput`, `BashOutput`, `AgentOutputTool`, `TaskList`, `TaskGet`, `ScheduleWakeup`
  - Antigravity: `command_status`, `manage_task`, `manage_subagents`
  - Codex: `wait_agent`, `list_agents`
- Added `Stream.WAIT_LIMIT = 20` and `self.waits` (mapping waiting-call key to count since the last non-waiting call, capped at `MAX_OPEN`) in `hamstercule/stream.py`.
- Updated `Stream.step` (lines 1239-1259) so calls in `WAITING`:
  - are not appended to `self.steps` (so they neither trip `repeats` in `window` nor flush ordinary repeated calls out of the window),
  - stop the run once the same `(name, args, output)` key appears `max(WAIT_LIMIT, self.repeats)` times with no non-waiting call in between (even if interleaved with other waiting calls),
  - reset `self.waits` as soon as any non-waiting call runs.
- Every other call (including `Bash` / shell commands) is checked by `self.steps` exactly as before, `loop_repeats = 0` still disables both checks, and no config setting was added.
- Added `Parsing.test_waiting_calls_do_not_stop_a_run_until_the_higher_limit` in `tests/test_stream.py` (lines 180-211) covering:
  - `ListAgents` three times with one result interleaved with `Read` and `Edit` (goes on),
  - `Bash` repeated three times with the same output, even with `ListAgents` between (stopped),
  - `ListAgents` alone stopped at `Stream.WAIT_LIMIT` (and not at `WAIT_LIMIT - 1`),
  - alternating `ListAgents` and `TaskOutput` with no other work (stopped),
  - Antigravity `command_status` repeated four times (goes on),
  - `loop_repeats = 0` disabling the waiting limit too.

## How it was checked

- Ran on compute (`pve1-gpu`, job `J1058a828f5e2`):
  `'/Users/andrew/Rodent Research/hamstercule-dev/bin/ham' compute run -- python3 tests/run.py -j 8 test_stream`
  Result: `36 tests in 21s on 8 workers` — `OK` (exit code 0), including the pinned classifier digest test (`test_the_classifiers_rules_are_pinned`) and the new waiting-call test.
- Verified `git status -s` / `git diff --stat`: only `hamstercule/stream.py` and `tests/test_stream.py` are modified.

## Worth knowing

- `WAITING` and `Stream.step` are outside `_rules_digest()`, so `CLASSIFIER` and `RULES_DIGEST` did not change.
- `on_codex` currently forwards only `command_execution` (as `"shell"`), `mcp_tool_call` (as `"server.tool"`), and `web_search` to `step()`; `wait_agent` and `list_agents` are included in `WAITING` so they are covered if Codex multi-agent items are forwarded later.
- In Antigravity, `manage_task` and `manage_subagents` multiplex read-only (`status`/`list`) and mutating (`kill`/`kill_all`/`send_input`) actions under one tool name; `Stream.step` receives only the digest of `args`, so the tool names are kept together in `WAITING` as requested.
- In Claude Code, `TaskOutput` was removed in v2.1.277 (with `BashOutput` as an earlier alias and `AgentOutputTool` for earlier subagent output reads); all three are kept so older Claude Code versions are covered too. `Task`/`Agent`, `KillShell`/`TaskStop`, `SendMessage`, and `Monitor` were intentionally excluded because they start/stop/message work rather than waiting or reading state.

## Anchors

DID exempt WAITING tool calls from the `repeats`-in-`window` loop check and stop them only at `max(Stream.WAIT_LIMIT, repeats)` repeats with no non-waiting call in between
WHERE hamstercule/stream.py:1163-1170 WAITING
WHERE hamstercule/stream.py:1182 Stream.WAIT_LIMIT
WHERE hamstercule/stream.py:1239-1259 Stream.step
VERIFY python3 tests/run.py -j 8 test_stream
