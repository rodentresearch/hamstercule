# T218: a node whose agent quits at once backs off; its give-backs never fail the task

## What changed
- **Node** (`hamstercule/node.py`): `Node.release` takes `quit=<measure>` and sends `"quit": true, "elapsed_ms", "calls"`
  beside the existing `why`. The serve loop passes it when `quit_at_once(measure)` holds on the give-back after a
  failed hand-in. The node's own pause after 3 or more empty runs in a row now doubles each time it fires
  (60, 120, 240 ... capped at 1800 s, `self.empty_pauses`). It goes back to 60 s after the first run with tool calls.
  The log line shows the real wait.
- **Hub** (`hamstercule/hub.py`, `Hub.on_release`): a `quit` give-back (not also stuck/refused/blocked) is the node's
  fault. It never sets `looping` and never counts toward the task's `expiries` or `expired_in_a_row`, and it sets no
  `not_before`. Each one adds to the member's `quit_releases`, on one task or several. `QUIT_RELEASES = 3` in a row
  pause the node with the existing `release_backoffs` doubling (60 s doubling to 1800 s). It logs a `node_backoff`
  event and sends a `node-backoff` note to the owner and maintainers, with the release's `why` (which holds the
  agent's last output). A release without the flag resets the count. A hand-in resets it, together with
  `release_backoffs`. `lease_released` records `quit`, `elapsed_ms` and `calls`. `given_back` is still recorded.
- Unchanged: the lease-time `quick` rule for nodes that send no flag; how stuck/refused/blocked and bare or
  unexplained give-backs count; stalled leases (`expire`); T203's usage-limit pause (the `limited` path sends no
  `quit`).

## How it was checked
`ham compute run -- sh -c 'python3 -m unittest tests.test_node; python3 -m unittest tests.test_progress tests.test_stream'`:
9 tests OK and 51 tests OK. New tests are in `tests/test_node.py` `GiveBack`:
- 54 quit give-backs of one task by one node: the task stays `open` with `expiries` 0 the whole time, with no
  `task_failed`. The node is refused a task right after the 3rd. The pauses are `[60, 120, 240, 480, 960] + [1800]*12`
  (18 `node_backoff` events), and a note reaches the maintainers.
- A served agent that quits at once: the release carries `quit/elapsed_ms/calls`, and the node's own third pause is
  about 240 s.
- 3 unexplained give-backs with a real `why` still count once (`expiries` 1) as today, with no node backoff. A `stuck`
  give-back that also carries `quit` still counts.
- The existing T213 and T172 tests (`test_progress` quick releases, give-back loop) still pass.

## Anchors
DID quit-flagged give-backs count against the node (QUIT_RELEASES=3, release_backoffs doubling), never the task
WHERE hamstercule/hub.py:1273-1290 Hub.on_release
WHERE hamstercule/node.py:1426-1436 Node.serve.work
VERIFY python3 -m unittest tests.test_node
