# T212: refocus notes mid-run, as the A/B arm `refocus`

## What changed

- `hamstercule/drive.py`: new `Refocus` (watcher), `refocus_note` (note text) and `REFOCUS_*` constants. `run_task`
  takes `refocus=`. The watcher reads the same stream bytes as `stream.Stream`, with its own line parser, because
  stream.py is outside this task's scope and K061 pins its classifier. Its notes go into the agent through the same
  stdin feed urgent notes use (`stream.user_message`), only while the turn is open (no result yet). They do not count
  against `STEER_MAX`. Only a piped program (`h.stdin`, streaming) gets them, so codex and agy get no refocus.
  The checks run when each tool call ends:
  - `calls`: every `[drive] refocus_every` calls (default 40).
  - `output`: one result over `refocus_chars` characters (default 20000). Text blocks are counted.
  - `off_task`: `refocus_off_task` placed calls in a row off the footprint (default 8). This uses census focus's own
    rule (`census._call_targets` + `census.on_footprint`). The footprint is the scope, the seed files, the context
    items' paths and the files the run has edited so far. A call that names no path neither breaks nor extends the run.
  - Limits: at most `refocus_max` notes an attempt (default 4), at least 10 calls apart. If several checks fire on
    the same call, one note goes out, picked in the order off_task, output, calls.
  - The note is at most 600 characters: why it fired, the task id and title, the behaviours (cut short first if
    needed), the scope, and "Re-read .hamstercule/progress.md. If what you are doing now does not serve one of these,
    stop it and go back to the task."
- `hamstercule/node.py`:
  - `Node.refocuser(t, ws)` builds the watcher for a `do` worker (`rec.code`) whose record in the worktree's board
    state has no `refocus_off`, unless `[drive] refocus = false`. It reads title, behaviours and scope from the
    descriptor, and seed files and context paths from the prompt.
  - The count is kept in `host/sessions.json` under the lease. A run resumed after a crash still respects
    `refocus_max`.
  - `headless` passes the watcher only when there is one, so the `run_task` call for an off-arm task is unchanged.
  - `beat` sends the notes given since the last beat as `refocus: [{trigger, call}]`.
- `hamstercule/board.py`: `issue` uses bit 4 of the task number. Where `_ab_on(ws, st, "refocus_ab")` holds (by
  default on Hamstercule's own tree, like `context_ab`), a set bit gives `refocus_off`, and `arms["refocus"]` is
  recorded on `task_open` and in `rec["arms"]`. Elsewhere no arm is recorded and the refocus is on.
- `hamstercule/metrics.py`: `"refocus"` added to `ARMS` and `ARM_BITS` (bit 4), and to `context_focus`'s arms. So
  `ham metrics` reports `refocus_on`/`refocus_off` cells (landed, rework, first edit, elapsed), effects, guardrail,
  the A/A check, and the census-focus numbers by arm.
- `hamstercule/hub.py` (**outside the declared scope**): `on_beat` logs each item as event
  `refocus {task, node, trigger, call}`. Only known triggers and integer calls are kept, at most 20 per lease. The
  task asks for a `refocus` event, and only the hub writes the event log. Without this change there was no way to
  log one.
- `tests/test_refocus.py` (new) covers each behaviour.
- Two existing tests are **outside the declared scope**. They break as a direct result of the new arm, and I updated
  them without weakening either:
  - `tests/test_seed.py`: the own-tree test now expects five arms instead of four, plus a new check that `refocus` is
    on for T001–T008 (bit 4 unset).
  - `tests/test_metrics.py`: `set(effects) == set(ARMS)` now excludes `refocus`, because those fixture runs were never
    in the refocus experiment (the same rule `ab_block` uses for skill/context).

Must-not-change: urgent-note delivery, loop detection, Steer and STEER_MAX are untouched. An off-arm task, or one on
a program that cannot read messages mid-run, gets no watcher and the same `run_task` call as before. Prompts and
AGENTS.md are not touched.

## How it was checked

- `ham compute run --heavy -- python3 tests/run.py -j 16 test_refocus test_seed test_metrics test_board test_stream
  test_node test_context test_census`: 192 tests passed (final code).
- Before the last edits (note-text tidy-up and comment rewraps), 23 test modules were run (test_seed, test_refocus,
  test_board, test_board_more, test_team, test_handoffs, test_fix_a–f, test_agents, test_prompts, test_progress,
  test_node_update, test_scope_busy, test_task_scope, test_wide_scope, test_http, test_security, test_rounds,
  test_meet): 487 tests passed. The first run failed in test_seed (the four-arm set). I updated that test as above
  and the run then passed.
- `tests/test_refocus.py`, one test per behaviour:
  - 41 calls give one note, at call 40, naming the title, behaviours and scope (≤600 characters).
  - A 25,000-character result gives one note; 20,000 gives none.
  - 8 reads off the footprint in a row give one note, even with a pathless Bash call between them; reads that keep
    returning to a file the run edited give none.
  - `refocus_max=2` gives notes at calls 1 and 11 only, and `given=4` from an earlier run gives none.
  - End to end through `run_task`, a fake Claude Code gets exactly one note on stdin, and none without a watcher.
  - In a BoardTeam with `refocus_ab`, T001 and T015 are in the on arm and T016 is off. `refocuser` returns None for
    T016 and a watcher with the descriptor's title, behaviours and scope for T001.
  - A beat logs `refocus` events with trigger and call, and drops junk triggers and boolean calls.
- Replay on real data: `files/replay.py` ran 5 saved Claude logs of earlier do tasks (T184, T185, T205, T210, T211)
  through the watcher as the node would build it. Output is in `files/replay.out`; the input logs were removed
  afterwards because they are other tasks' logs of 0.7–1.3 MB each.
  - Each run would get exactly one note: `calls` at 40 for T184, T185 and T211, `output` at call 1 or 4 for T205 and
    T210.
  - No `off_task` note fired on these on-task runs.
  - Notes were 483–599 characters.

## Worth knowing

- The arm splits only where `refocus_ab` is on (by default on Hamstercule's own tree). On other projects every do
  task on a stdin-reading program gets refocus, unless `[drive] refocus = false`.
- A watcher's note counts against `refocus_max` from the moment it fires. If the run ends before the note goes on
  stdin, it is not logged.
- Calls are counted across subagents too, as `stream.Activity` and census focus count them.

## Anchors

DID drive.Refocus watches the stream and gives ≤4 notes (calls/output/off_task) via the stdin feed; arm `refocus` is bit 4; hub logs `refocus` events from beats
WHERE hamstercule/drive.py:889-1024 refocus_note, Refocus
WHERE hamstercule/node.py:2014-2049 Node.refocuser
WHERE hamstercule/hub.py:1554-1563 on_beat refocus events
VERIFY ham compute run --heavy --timeout 900 -- python3 tests/run.py -j 16 test_refocus test_seed test_metrics
