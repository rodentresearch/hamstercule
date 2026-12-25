# T079: offline agents told from idle ones, and all of an agent's programs named

## What changed

Built on attempt 1 (`4c9b1946`), with its fault fixed and several parts reworked.

**Why attempt 1 failed.** Its `Node.serve` called `shutdown()` whenever `stop` was set. That left `closing` on, so a node
served a second time did nothing, which is what `test_kept_work` saw. `serve` ends as it did before the task again. Attempt 1
also added a hub envelope type (`bye`), which `tests/test_fences.py` refuses unless that file is edited; there is no new type now.

**Status page (`httpd.py`)**
- An agent not heard from within `ONLINE_MINUTES` shows `offline`, one that stopped on purpose `stopped`, each with when it was
  last seen, below those that are there. This also holds for one that went silent with a task: its card says `holds`, not `working`.
- The headline and the first tile count working and online agents: `0 working of 1 online`.
- Cards and the members table name the programs in order: `agy, then claude`.

**Stopping (`node.py`, `cli.py`, `hub.py`)**
- On Ctrl-C or SIGTERM (which `ham agent --stop` sends) the node, after its tasks went back, sends a `ping` with
  `stopping: true`. It is sent once, outside the outbox, and given about 4 s at most.
- A crash, a restart onto new code and a handed-over process send nothing.
- The mark goes when the node asks for work, beats, pings or registers again. A task given back late leaves it.

**Programs**
- A node sends `agents` with register, want, beat and ping. An agent's own `ham` command does not know them and sends none.
- The hub keeps only known program names, without repeats, at most 16, in `local/node_presence.json` (not published).
- `ham status` adds `programs agy, then claude` for a member with several.

**Older hubs and nodes.** An older hub takes the stopping message as a plain ping; a node that sends none of this shows its `agent`
as before. `agent` and `family` are untouched.

## How it was checked

All on the cluster. Files marked * ran before the last edit, one `except` clause in `Node.still_here`; the rest ran after it:
- The `quick` check passes. `tests/test_agent_presence.py`: 15 tests pass.
- `tests/test_kept_work.py`, which failed last time: 7 pass. `tests/test_fences.py`: 2 pass.
- `node_update` (41), `multi_harness` (52), `handoffs`, `node_models`, `worktree_hooks`: pass. All of `team`* (45) and `board`*
  (54), `http`*, `platform`*, `compute_cluster`*,
  `rounds`*, `stream`*, `egress`* and others that touch these files*: pass.
- `tests/test_agents.py`: 67 pass. It first failed on an account out of usage, because the new poll let an unexpected error into
  the serve loop; that `except` clause is the fix.
- A script* with real nodes and a hub over HTTP: `0 working of 2 online`, then `stopped` and `0 working of 1 online` once one node
  said it stops, then idle again when it asked for work.

Not run: the whole `tests` check (the hub does), and a real `ham agent --stop` of a background service. The Ctrl-C path is
tested through `cli._serve_nodes`.

## Worth knowing

- A node that is out of usage asks for no work, so it would have shown as offline while running. It now reads `/v1/tasks` once a
  minute, and the page counts that. It is kept apart from `seen`, which decides whom a task waits for, so no work is given differently.
- `ham agent --idle N` ending by itself is not reported as a stop: it shows as offline after 10 minutes.
- I once started my own edit script with this machine's `python3`, against the Compute rule. It stopped at an assertion before
  writing anything; I ran it on the cluster instead.

## Anchors

WHERE hamstercule/node.py:1546-1587 Node.agents_report, Node.bye, Node.still_here
WHERE hamstercule/hub.py:2192 Hub.heard_presence (and presence_view at 2231)
WHERE hamstercule/httpd.py:611 agent_card
DID a purposeful stop is a `ping` with `stopping: true`, sent only from the Ctrl-C path of cli._serve_nodes
VERIFY python3 tests/test_agent_presence.py
