# T079: Distinguish offline and stopped agents and show all agent programs

## What changed

- **`hamstercule/hub.py`** (`MAX_AGENTS`, `known_agents`, `Hub.__init__`, `Hub.apply`, `Hub.on_bye`, `Hub.heard_presence`, `Hub.node_presence`, `Hub.record_presence`, `Hub.presence_view`):
  - Added `known_agents(x)`: validates a list against `drive.HARNESSES` (canonicalizing aliases via `drive.harness_name`), rejects non-strings and strings over 40 chars, inspects at most `MAX_AGENTS * 4` items, deduplicates in order, and caps at `MAX_AGENTS` (16).
  - Stored unpublished per-node presence (`{"programs": [...], "stopped_at": <int|None>}`) in `local/node_presence.json` (loaded once into `self._presence`, written only when changed).
  - Recorded `agents` from `register`, `want`, `beat`, and `ping` envelopes without modifying `member["agent"]` or `member["family"]` (preserving T061 and task dispatch). A missing, invalid, or empty-after-filtering `agents` field leaves any prior record unchanged.
  - Added `on_bye` to mark a node `stopped_at = int(now)` immediately without releasing held leases; any subsequent non-`bye` envelope clears `stopped_at`.
- **`hamstercule/node.py`** (`Node.agents_report`, `Node.BYE_TIMEOUT`, `Node.bye`, `Node.register`, `Node.ask`, `Node.beat`, `Node.drain`, `Node.serve`, `Node.shutdown`):
  - Added `agents_report()` returning ordered known program names from `self.fleet.programs` (or `[self.harness.name]` for a single-program node), and included `"agents"` (when non-empty) on `register`, `want`, `beat`, and `ping`.
  - Added `bye()` (best-effort `POST /v1/envelope` with `seq: 0`, `type: "bye"`, `BYE_TIMEOUT = 2`, bypassing `outbox`, idempotent per instance, swallowing errors so an unreachable or old hub never blocks stopping). Skips sending when `self.handed` is set (handoff onto new code); `selfupdate` exec restarts bypass `shutdown()` entirely.
  - Called `self.bye()` at the end of `Node.shutdown()` (after joining working threads), and in `Node.serve()`'s `finally` when `stop.is_set()` and not `self.handed` (while `_serve_nodes` already calls `n.shutdown()` on `KeyboardInterrupt`/`SIGTERM` even for idle nodes).
- **`hamstercule/httpd.py`** (`_is_stopped`, `format_agents`, `_is_online`, `status_json`, `agents_now`, `STATUS_CSS`, `status_html`, `agent_card`):
  - Exposed `"agents"` and `"stopped"` on `status_json` members and `agents_now` entries; kept `"agent"` and `"family"` unchanged.
  - Updated `agent_card` to render `stopped` (`p-mute`) with last-seen time when stopped, `offline` (`p-bad`) with last-seen time (or `never seen`) when `last_seen_minutes is None` or `> ONLINE_MINUTES`, and `idle` (`p-warn`) only when online and not stopped; added `.agent.off` styling.
  - Formatted ordered programs with `format_agents` (`", then ".join(...)`, filtered through `known_agents` and falling back to `a.get("agent")`), always HTML-escaped via `esc()`.
  - Ranked agent cards working first, then online idle, then stopped/offline below them; counted working and online agents in the top tile (`{busy}/{online_n}`) and `Agents now` count (`{busy} working of {online_n} online`).
  - Excluded stopped members from the Members table online indicator/count and the online stale-code warning banner.
- **`hamstercule/cli.py`** (`cmd_status`):
  - Read `agents` from `/v1/status` (joined node) or `h.presence_view(k)["programs"]` (hub), filtered through `httpd.known_agents`, and appended `, programs <agy, then claude>` when a member reports more than one known program.
- **`tests/test_agent_presence.py`**:
  - Added 12 unit tests covering `agent_card` states and sanitization, `known_agents`, hub presence persistence and `bye`/resume transitions, lease preservation on `bye`, status page ordering/counts/stale banner, `cmd_status` hub and joined-node output, `Node.agents_report()`, `Node.bye()` (outbox bypass, timeout, handoff skip, unreachable hub), and idle-node shutdown on `KeyboardInterrupt`.

## How it was checked

- Compute job `J2eff7cd1ab5d` (`pve2-gpu`, `python3 tests/run.py -j 8 test_agent_presence test_http test_hostile_outputs test_node_update test_multi_harness test_team`): all 162 existing tests passed (`test_http`, `test_hostile_outputs`, `test_node_update`, `test_multi_harness`, `test_team`). The 4 initial failures in `test_agent_presence.py` were because the test helper started `seq` at `1` after `Team` had already registered members at `seq=1` (causing `Hub.apply` to return the cached registration reply); fixed the test helper to start after `outbox.acked` and added a fresh un-registered node `dave` for the legacy-node test.
- Compute job `J55e8e03178ba` (`pve2-gpu`, `python3 -m unittest tests/test_agent_presence.py && python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py`):
  - `tests/test_agent_presence.py`: 12 tests in 6.176s, OK.
  - `quick` check: 109 tests in 17.366s, OK.
- Not run: the full `tests` suite (`python3 tests/run.py -j 16`), which the hub runs on merge.

## Worth knowing

- `Team` in `tests/test_team.py` registers nodes via `Node.register()`, which now includes `"agents": ["claude"]`. In `test_agent_presence.py`, legacy nodes (sending no `agents`) are tested with a newly invited member that never sent `agents`.
- `on_bye` intentionally does not release leases so it cannot race with `Node.shutdown()` finishing `give_back()`.

## Anchors

DID track per-node ordered programs and clean stops in local/node_presence.json and show offline/stopped cards and multi-program lists
WHERE hamstercule/hub.py:275 known_agents
WHERE hamstercule/hub.py:2192 Hub.on_bye
WHERE hamstercule/node.py:1553 Node.bye
WHERE hamstercule/httpd.py:622 agent_card
VERIFY ham compute run --heavy -- python3 -m unittest tests/test_agent_presence.py
