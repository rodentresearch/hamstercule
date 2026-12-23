# T007: the board shows what is being checked and what is queued

## What changed

- While a check runs, the board's state (`board/state.json`, published to members) has an entry under a new top-level key `checks`: check name, the tasks it is run for, where it runs, since when, its time limit. `board.under_way` adds and removes it around every run, including the infra rerun, the comparison run on the branch without the change, and the trial of a loop's proposed checks.
- `board.progress` turns that into words. `rows` has two new keys, `stage` (`running`, `overdue`, `queued`) and `progress`; `state` and the stored state names are unchanged. The order and rules of checking and landing are not touched.
- `ham status` and `ham task list` show it in the brackets, for example:

      T001 [checking: running `tests` since 22:10, 13 min of at most 15 min]
      T003 [checking: queued behind T001]
      T006 [waiting on T003: T003 is with the hub: queued behind T001]

- `ham task show` and the status page show the words with the task's flags; the page's state pill says `checking: running`, `checking: queued` or `checking: overdue`.
- Batches name every change in them; checks side by side are all counted. A cluster job "waits for a machine" until the executor starts it, and only then does its time limit count.
- A check past its limit says `overdue`. A hub that starts, stops, or begins a landing pass forgets what an earlier one left as running.

## How it was checked

- New test in `tests/test_board.py`: a check held open in a real hub, with `ham status`, `ham task list` and `ham task show` run both in the hub's folder and in a member's clone, plus the status page, overdue, cluster wait, and the state after the check. It passes.
- `files/states_demo.py` prints the board (`files/states.txt`) for parallel prefixes, cluster, GitHub, overdue, comparison run, trial, and a hub process killed with SIGKILL and then started again. The cluster and GitHub cases are made by editing the entry: no real cluster or GitHub run was used.
- All of `tests/test_board.py` passes (54 tests, before a last wording change to the comparison run's text), and so do 18 of 19 related suites.
- The one failure is in `tests/test_team.py`, `test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone` (StopIteration at line 1349). It also fails on this worktree's base commit without the change.
- The `quick` and full `tests` checks were not run here; the hub runs them.

## Worth knowing

- That `test_team.py` failure may make the full `tests` check (the hot check) fail whatever this change does. It looks for the clone in the home folder, so T003's new clone location is a likely cause; I did not confirm that.
- `tests/test_team.py` alone took 344 s here, with six other suites running beside it, so the 900 s limit is a real risk.
- A hub killed outright and not started again still shows its last check as running, then as overdue, until a hub starts.
- On GitHub the hub is not told when a machine is found, so the time shown includes that wait, and `overdue` appears only past the limit plus the hour the hub allows for it.
- The queue is a forecast from `board.batch`: the hub may take more at once, or fewer after a failure. Changes that would go in one batch are not shown as behind each other.
- Members see the state as last published, and minutes are counted on the clock of the machine that prints them.

## Anchors

DID record running checks in the board state under `checks` and show running, overdue and queued changes
WHERE hamstercule/board.py:2612 under_way
WHERE hamstercule/board.py:3412 progress
WHERE hamstercule/httpd.py:335 pill
VERIFY python3 -m unittest tests.test_board.Board.test_the_board_says_what_is_being_checked_and_what_is_queued_behind_it
