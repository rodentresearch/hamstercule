# T213: every give-back says why; `ham metrics` shows give-backs by reason and node

## What changed

- **hamstercule/node.py**: the two releases that sent no reason now send one, clipped to 400 chars:
  - output not handed in (after the second try): `its output was not valid: missing file: .hamstercule/board/T001/report.md; its agent ran 90 s and made 12 calls`. When the hub gave an error and no problems, it says `it could not be handed in: <error>` instead.
  - exception on the node: `it failed on this node: RuntimeError: <message>`.
  - a run that ended in under 10 s with no tool calls (the existing `empty` test, now `quit_at_once()`) puts this first: `its agent quit at once (1.5 s, no tool calls); its last output: API Error: 429 rate limit reached; its output was not valid: ...`. The last output comes from the last line of the run's log, or from the `result`/`error`/`message` of a JSON line. It is only included when it names an error (rate limit, usage, auth/login, 401/403/429, crash, traceback and similar; regex `ERRORISH`).
  - Both releases also send `unexplained: true`. This is a new `Node.release(..., unexplained=False)` parameter. Older hubs ignore the key.
- **hamstercule/hub.py** (outside the declared scope; option A from the answer on T213's thread): `on_release` treats a `why` marked `unexplained` the same as no `why` in its two places: the `quick` test (QUICK_RELEASES node pause) and the `bare`/`given_back` count (GIVE_BACKS loop, max_expiries). The why is still logged on `lease_released`, which now also carries `unexplained: true`, and is still posted to the task's thread. Without the flag, behaviour is exactly as before. Releases from old nodes are unchanged.
- **hamstercule/metrics.py**: a new "Give-backs" block:
  - `give_back_class()` classifies each `lease_released`. The stuck, refused and blocked flags are checked first, then the why text. The classes are: out of usage, quit at once, output not valid, failed on the node, could not be set up, stopping, stuck, refused, blocked, no slot, other, and no reason given (old events with no why).
  - `give_backs(ev, now)` counts releases per class and per node. Each node also gets its leases, hand-ins, give-backs and leases per hand-in. This is done for the whole run and for the last 7 days.
  - The block is added to `compute()` as `give_backs` and printed by `text()`.
  - I added one class the task did not list, **failed on the node**, so exceptions do not disappear into "other". It is a small change and easy to undo.

## How it was checked

- New tests:
  - `tests/test_node.py` `GiveBack`: four tests that run the real `Node.serve` against a hub:
    - Output invalid twice: the why names `.hamstercule/board/T001/report.md`, carries `unexplained`, and the hub's `given_back` counts every one of these releases.
    - A raising agent: the why is exactly `it failed on this node: RuntimeError: ...`, and it is still counted as bare.
    - A quit-at-once run (stub measure of 1.5 s and 0 calls, and a log ending in a 429 result line): the why starts `its agent quit at once` and quotes the error.
    - A why with no flag is still not counted as bare, which is the existing behaviour.
  - `tests/test_metrics.py` `test_give_backs_by_reason_and_node_with_old_events_as_no_reason_given`: a fixture with 9 releases of 8 kinds across two nodes, one 30 days old. It checks the per-class and per-node counts (including 2 "no reason given"), the leases per hand-in, the 7-day window and the printed lines.
- `ham compute run -- python3 -m unittest -v tests.test_node`: 6 tests OK in 7.5 s.
- `ham compute run --heavy -- python3 tests/run.py -j 8 test_node test_metrics test_board test_board_more test_progress test_fix_a test_fix_b test_fix_d test_team test_rounds test_handoffs test_agents test_stream`: **390 tests OK** (315 s). Log: `files/tests.txt`.

## Worth knowing

- hub.py is outside the declared scope on purpose. Without the `unexplained` flag, adding a why to these releases would turn off the quick-release pause and the GIVE_BACKS loop count for exactly the releases they exist for. That would break the "must not change how the hub counts or backs off releases" rule. The orchestrator's answer on T213's thread (option A) allowed this minimal hub edit.
- With `idle=0`, `Node.serve` takes a released task straight back. The new node tests therefore wrap `release` so the node stops after its first give-back. Without that, each test took about 40 s.

## Anchors
DID give node give-backs a why plus `unexplained`, counted by the hub as before, and add the metrics Give-backs block
WHERE hamstercule/node.py:58-91 quit_at_once/last_said/how_it_ran
WHERE hamstercule/node.py:1520-1538 serve.work releases
WHERE hamstercule/metrics.py:1114-1178 give_back_class/give_backs/give_back_lines
VERIFY ham compute run -- python3 -m unittest tests.test_node tests.test_metrics
