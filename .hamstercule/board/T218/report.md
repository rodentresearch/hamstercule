# T218: a node whose agent quits at once backs off, and its give-backs never fail other people's tasks

## What changed

Built on attempt 1 (`84f1e5cf`, cherry-picked), plus the fix for why it was sent back.

- **Node sends a structured flag** (`hamstercule/node.py` `Node.release`): when `quit_at_once(measure)` holds, the
  release carries `"quit": true, "elapsed_ms", "calls"` beside the existing `why`.
- **Hub counts a `quit` give-back against the node, not the task** (`hamstercule/hub.py` `Hub.on_release`): it never
  adds to the task's `given_back`/`expiries`/`expired_in_a_row`. `QUIT_RELEASES = 3` in a row (same task or
  different tasks) pause the node with the existing `release_backoffs` doubling (60 s, then doubling, up to 1800 s).
  The owner and maintainers get the `node-backoff` note with the agent's last output. A hand-in resets the count.
  `stuck`/`refused`/`blocked` still win over `quit`. Nodes that send no flag still fall under the lease-time `quick` rule.
- **The node's own pause doubles** (60, 120, ... 1800 s). It resets on the first run with tool calls.
- **Fix for the send-back:** the node's pause now counts only runs that quit at once **and were not handed in**
  (`empty_pause`, decided after `submit`). A successful hand-in resets both the streak and the doubling.
  Before, any run under 10 s with 0 calls counted, even one that handed in fine. The scripted `fake_agent` used
  by `test_team.OneMachine` is such a run, so that test already sat through 60 s pauses: 315 s on every recent check
  (T210-T217 check.json). With doubling, those pauses pushed it past its 400 s timeout.

Unchanged: explained give-backs (`stuck`, `refused`, `blocked`, a real `why`), stalled-lease handling, T203's
usage-limit pause (the `limited` path returns before submit and sends no `quit`).

## How it was checked

`ham compute run -- python3 tests/run.py -j 16 test_node test_stream test_team test_hub` (log in
`files/tests.log`): every test in test_node, test_stream and test_team passed. The one failure was my mistake:
`test_hub` is not a module, so the loader could not find it. `test_team.OneMachine.test_one_command_serves_a_run_and_works_it_with_local_agents`
now takes **35 s** (was 315 s on main and timed out at 400 s on attempt 1).
The new tests in `tests/test_node.py` `GiveBack` cover these cases:
- 54 quit give-backs of one task leave it `open`, with 0 expiries and no `task_failed`. Waits are
  `[60,120,240,480,960]+[1800]*12`, with 18 `node_backoff` events and a note to the maintainers.
- The third quit give-back pauses the node at once.
- A give-back with a real `why` still counts toward the task, as before.
- The node's own pause doubles (third pause 240 s) and the release carries the flag.

I did not run the full `tests` check myself, as the instructions say. The hub runs it.

## Anchors
DID node pause counts only quit-at-once runs not handed in; doubling 60->1800 s; hub counts `quit` give-backs against the node
WHERE hamstercule/node.py:1413-1434 empty_pause
WHERE hamstercule/node.py:1534-1539 Node.serve.work (pause decided after submit)
WHERE hamstercule/hub.py:1276-1307 Hub.on_release (quit branch)
VERIFY ham compute run -- python3 tests/run.py -j 16 test_node test_team.OneMachine
