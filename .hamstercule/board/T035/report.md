# T035: the status page names the exact model that runs each role and agent

## What changed

- **drive.py**: a finished run carries `Done.ran_model` and `Done.effort`. A streaming program's opening event is read as it arrives (`Opening`), and the model it names goes to the existing `started` callback while the agent is still running. `reported_model` answers as before, and `Done.model` still holds its answer.
- **node.py**: heartbeats (once a model is named) and hand-ins carry a new field `ran`: `{role, model, program, effort}`. It is separate from the provers' `model` / `model_source`, which are untouched.
- **hub.py**: checks every field and keeps the latest record per node and role in memory and in `local/node_models.json`, in the shape the task gives. The role is the hub's own for the leased task, not the node's word. `live.json` (also unpublished) holds the model of the task in progress.
- **httpd.py**: `status_json` has `models` per member and per agent, `model` per task held, and a top-level `models` list with one row per role. The page has a "Models" section and a model line on each agent's card.
- **INFO.md**: says where the page shows models.
- **tests/test_node_models.py**: 6 tests for the behaviours.

## How it was checked

All on the cluster with `ham compute run`; the full `tests` check was left to the hub.

- On the final code: `test_node_models`, `test_next_ident` and `test_local_copies` (19 tests), `test_multi_harness` (49), `test_stream` (35), and `test_node`, `test_drive` and `test_progress` (41) pass.
- Before the last edit: the `quick` check's files (109 tests), `test_board`, `test_hostile_outputs` and `test_team` (106), `test_http`, `test_fix_a`, `test_agents` and `test_node_update` (139), and `test_drive`, `test_egress`, `test_progress`, `test_refocus` and `test_stopnote` (84) pass. That edit touched drive.py, node.py and the new tests: the model now goes through `started` instead of a new `run_task` argument, because `test_multi_harness` pins the argument set and had failed on it.
- Not done: a live run with a real agent program. The tests use stand-in programs. I read 14 of this node's real Claude Code logs, and every one names its exact model in its opening event.

## Worth knowing

- **Runs that used two models.** Two of those 14 logs (T001.do.3, T010.do.3) list both `claude-opus-5-6` and `claude-haiku-5-5` in their usage, so `reported_model` answers None. For the status page only, such a run shows the model its session opened with, if that is among those used (`session_model`). Otherwise it is "not reported".
- **A hand-in that names no model removes the earlier record** for that role on that node, so the page never shows an older run's model as the last one. A node of the version before sends no `ran`, and changes nothing.
- A program that names no model as it starts shows one only after its run ends.
- `effort` is what the program was given, in its own terms: Codex gets `xhigh` for `max`. It is null for a program that takes none.
- The "asked for" column shows `[models]` only, not the efforts `[board.effort]` sets by difficulty.

## Anchors

- DID the node sends `ran` on beats and hand-ins; the hub keeps it in local/node_models.json and the page shows it
- WHERE hamstercule/hub.py:2063 Hub.record_model
- WHERE hamstercule/httpd.py:180 models_now
- WHERE hamstercule/drive.py:2506 session_model
- VERIFY python3 -m unittest tests/test_node_models.py
