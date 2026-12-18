# T206: credit a lesson only when its agent used it; every used item is a citation

## What changed

- **census** (`census.used_ids`): for one attempt's log, the prompt and the harness's AGENTS.md section, returns (shown, used) ids: K-ids from the lessons section and the AGENTS.md library section, ids from the "Context picked" section (K###, T###, thread#n; paths left out), and earlier tasks' seed notes as their T-id (a `WHERE` anchor under a note counts for that note's task). "Used" is decided by the existing `census.used(part, item, t)`. The census's own rule is unchanged.
- **node**: `Node.context_used(tid, ran)` runs it on the agent's log (`ran.log`, harness stream `claude` or `agy`), the worktree's `.hamstercule/prompts/<tid>.md` and `AGENTS.md`. It returns `{shown, used}`, or `{}` on any failure or for a log it can't read. `work()` merges this across the agent's runs and sends it with every `submit`/`release` from the work loop. Nothing is sent when it is empty, so a hand-in never waits on this step, and existing callers or mocks with the old signature still work.
- **hub**: `Hub.context_used` keeps only id-shaped strings (max 400). It logs one `context_used` {task, attempt, shown, used} event per submit or release that carries `used`, and calls `library.cite`. On a successful submit, `rec["used"]` is set; if the node sent no `used` field, any old value is removed.
- **board**: when a do or ask attempt is checked, `item["used"]` is copied from `rec["used"]`. `learned` tallies helped/hurt only on `briefed ∩ used`. Lessons that were briefed but not used get `seen += 1` (`library.shown`). With no `used` field (older node), it tallies as before. `used` is dropped wherever `briefed` is dropped.
- **library**: `cite(ws, ids, task, now)` appends `{t, task}` to `used_by` (keeps the last 200). An entry whose `origin.task` is the citing task is skipped. `weights` now counts each `used_by` record as a citing event at its time, in the same way as `adopted_by`.

Unchanged: what agents are shown, the A/B arms, the retire margin, and the census rule for "used".

## How it was checked

`ham compute run -- python3 tests/run.py -j 8 test_recall test_census test_board test_agents test_handoffs test_node_update` ran 186 tests, all OK.
New tests:
- `tests/test_recall.py::test_only_lessons_the_agent_used_are_credited_and_a_used_entry_is_cited`: a lesson that was used is credited as helped (1,0); one shown but unused gets only `seen` 2, not helped; an attempt with no `used` field is tallied as before (hurt on both); a used K-id gets weight > 0; the `context_used` event has the right task, attempt and used; malformed ids are dropped; a body with no `used` returns None.
- `tests/test_census.py::test_used_ids_of_an_attempt`: the shown/used ids for a prompt with lessons, context and seed-note anchors.

The full `tests` check was not run here; the hub runs it.

## Worth knowing

- `seen` used to count only how often a lesson was learned again (`library.learn` twin). It now also counts unused showings, as the task asks. Nothing reads `seen` for ranking today.
- A release (node stopping, stuck, out of usage) also logs `context_used` and cites. Lessons are still tallied only on the check paths, as before.

## Anchors
DID only lessons a node reports as used are credited; used ids are kept as `used_by` citations for library.weights
WHERE hamstercule/node.py:1193-1211 Node.context_used
WHERE hamstercule/hub.py:1296-1314 Hub.context_used
WHERE hamstercule/board.py:1762-1776 learned
VERIFY python3 tests/run.py -j 8 test_recall test_census
