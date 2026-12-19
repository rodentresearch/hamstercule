# T214: stop note after a passing check, and termination lag in ham metrics

## What changed

- **hamstercule/drive.py**
  - `stop_note(name, behaviours)` builds the note from the task, with no model involved, in at most 400 characters. It opens with "Your task's check `<name>` passed after your last edit. If every behaviour below is met, write the report and stop now; do not polish or widen the change." and then lists the behaviours, one per line. When space runs out, the behaviours are cut, never the opening words.
  - `runs_check(command, check)` decides whether a shell command runs the task's check command (`board.check_cmd`) in full, so that the call's exit code is the check's own. It accepts the check run directly or through `ham compute run [opts] -- …`, including the form where the check is passed as one quoted string. It also accepts the check after `cd … &&`, after `;`, after environment assignments, with redirections after it, or followed by `&&`. It does not accept extra arguments (a subset of the tests), `| tail`, `|| true`, `; echo`, or the check's text inside `echo` or `grep`.
  - `CheckWatch` reads the run's stream for Claude Code, Codex and Antigravity. It counts tool calls, uses `stream.Activity.project_edit` to spot project edits (it is given the worktree root, as K051 warns), and finds passing checks.
    - The first pass after an edit queues one note. Another note needs a new edit and a new pass, and an attempt gets at most `STOP_NOTES = 2`. Notes given by an earlier run of the same lease, before a crash-resume, count toward that limit through `sessions.json` `stopnoted`, as refocus does.
    - `take()` returns, once and only after the run ends: `{run, program, call, calls_total_at_end, seconds_after, notes, note_on}`. Here `call` is the first pass after the run's last project edit.
  - `run_task(..., watch=)` feeds the watcher from every program that streams, and calls `watch.end()` when the process exits. Notes go through the stdin feed, the same way refocus notes do, separately from urgent notes, their `STEER_MAX`, and refocus. A program that is not piped gets `watch.notes = False`: it is measured but never told.
- **hamstercule/node.py**
  - `Node.watcher(t, ws)` builds a `CheckWatch` for each board-task worker whose descriptor names a check.
  - Notes are on only when `harness.stdin` is set and `[drive] stop_note` is not false. The measurement runs either way.
  - `headless` passes the watcher to `run_task`.
  - `beat` sends `check_passed` (plus the lease's attempt and the node's code commit) once the run has ended. The final beat after the run carries it.
- **hamstercule/hub.py** (outside the declared scope; see Worth knowing)
  - `check_passed()` validates what the node sends.
  - `on_beat` logs `check_passed_in_run` {task, node, attempt (the hub's own), run, program, call, calls_total_at_end, seconds_after, notes, note_on, commit}, once per run.
- **hamstercule/metrics.py**
  - `termination_lag(ev)` and `termination_lag_lines` compute, per program, the median and p90 of calls and of minutes between the first passing check and the end of the run, with n. Runs given the note ("with note") are shown apart from runs not given it ("without note"). `compute()` adds the result as `termination_lag`, and `text()` prints a "Termination lag" block.
- **tests/test_stopnote.py** is new, with 9 tests. It covers every behaviour the task asked for:
  - A pass at call 20 in a run of 50 calls gives one note right after call 20 and a lag of 30 calls. This is tested on a single `CheckWatch` and end to end, through `run_task` with a fake Claude Code that reads its stdin.
  - An edit followed by another pass gives a second note, never a third.
  - With stop_note off there is no note, but the result is still produced.
  - A Codex log is measured.
  - The node's beat leads the hub to log `check_passed_in_run` exactly once, and refuses malformed input.
  - `ham metrics` prints "claude, with note: calls median 8 … n=1".

## How it was checked

All runs went through the cluster:
- `ham compute run --heavy --timeout 900 -- python3 tests/run.py -j 16 test_stopnote test_refocus test_metrics test_stream test_drive` ran 94 tests in 8 s: OK.
- `ham compute run --heavy --timeout 900 -- python3 tests/run.py -j 16 test_node test_board test_board_more test_team test_agents test_security test_progress test_census test_seed test_node_update test_handoffs` ran 300 tests in 315 s: OK.

I did not run the whole `tests` check; the hub runs it.

## Worth knowing

- **Scope: one change in hub.py.** The task's scope is node.py, drive.py, metrics.py and the test file, but only the hub writes the event log. Every node-side count reaches the log through `on_beat` (`agent_measure`, `refocus`). Logging `check_passed_in_run` therefore needed a small validated addition to hub.py; it is 26 lines and easy to revert.
- **"Before and after by code commit".** Nodes on code from before this change log no `check_passed_in_run` events. Splitting by commit would therefore leave the "before" side empty for good. The block instead splits runs into "without note" (`[drive] stop_note = false`, or a program that reads nothing mid-run) and "with note". "Without note" is the measurable stand-in for "before". Each event also carries the node's code `commit`, so a later analysis can still split by commit.
- **Only a whole-check pass counts.** A run that edited nothing has no qualifying pass; this avoids a note when the check passes on the code as it was given. Only the check run in full counts. On this run, agents are told to run test subsets and leave the full `tests` check to the hub. So for `tests`-checked tasks the note will seldom fire, and termination lag will mostly be measured on tasks whose agents run their whole check.
- **No config setting added.** `stop_note` is read as `ws.cfg["drive"].get("stop_note", True)`. I added nothing to the config template, which is outside the scope; refocus works the same way.

## Anchors
DID drive.CheckWatch reads the stream for full passes of the task's check after the last edit, gives at most 2 stop notes through the stdin feed, and the hub logs check_passed_in_run from the final beat
WHERE hamstercule/drive.py:1033-1240 stop_note, runs_check, CheckWatch
WHERE hamstercule/node.py:2059-2090 Node.watcher
WHERE hamstercule/hub.py:101-120 check_passed
VERIFY ham compute run --heavy --timeout 900 -- python3 tests/run.py -j 16 test_stopnote test_refocus test_metrics
