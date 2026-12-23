# T047: a reverted task holds what was built on it

**No test, lint or script has run on this change.** The hub refused every upload of a compute job, and the task allows no
run on this machine. The code and its tests are checked by reading only, by me and by a second agent. The hub's own
`tests` check will be the first run.

## What changed

There is a new setting, `[board] airlock`, off by default. With it on, the board acts when a commit it landed for a task
is reverted on `ham/main` with `git revert`:

- **One plan per revert.** The board gives `ProvenanceGraph.from_board_state` its tasks and the history of `ham/main` with
  files and parents, calls `plan_quarantine` once, and acts on the result. The plan is not kept. The board state has only
  the reverted commits and, for each held task, which of them hold it.
- **Held tasks** are not handed out and do not land. Each has a note that names the reverted task and says why it is
  affected. An agent already at work is told at once and may finish; its change then waits in `checking`. A held change
  blocks no other task's files, or the reverted task could not be done again.
- **Landed tasks built on it, and tasks that only may be affected,** get a note and are not held. Others see nothing.
- **Going on.** When the work is on `ham/main` again (the revert is reverted, or the task lands anew),
  `resolve_quarantine` says which tasks may go on, and they do so by themselves. A person can let one go on earlier with
  `ham task answer T2 --text ...`.

Four things the task did not ask for, needed to make this work:

- `ham task reopen T1` also takes a landed task whose commit was reverted. Before, no command had it done again.
- If the reverted task is then canceled or fails, the board asks about each task held for it, as it already does for a
  task whose dependency is given up. A change that was handed in meanwhile is kept.
- A task posted or reopened after the revert that waits for the reverted task is held too, without a new plan.
- If the reverted task itself waits for a task that is being done again, that one is not held, nor is what is affected
  only through it. Otherwise each would wait for the other.

`tests/test_board_airlock.py` has 17 tests. The first one plays both behaviours the task names, with a real hub and two
nodes.

## How it was checked

- **Not run:** the new tests, the `quick` and `tests` checks, lint, the comparison with the setting off, the timing on a
  large board. From 09:12 to 10:35 the hub answered all 19 tries of `ham compute run` with: `the hub did not take the
  upload: ... attachments would take more than team.blob_quota_mb (500 MB) on the hub`. No job was started. I did not
  change the quota or remove anything.
- **Reviewed:** a second agent read the change and ran nothing. The first time it reported ten problems, among them a
  test that would have failed and two tasks that waited for each other for ever. Nine are fixed. The tenth is minor: if
  git itself keeps failing, nothing lands until it works again. The second time it reported six rarer ones, for example
  work lost when the reverted commit comes back while its task is being done again. All six are fixed. The third time it
  found no test line that should fail, one rare case that I left open (see Worth knowing), and two small faults, which are
  fixed too: a finished change that was canceled while the board asked about it could be held again, and the question
  about a finished written answer did not say that an answer accepts it as it is. It has not seen these last two edits.
- **Traced:** I followed each of the 17 tests through the code by hand and found none that should fail. I compared the git
  output the code reads with what git prints in this repository.
- **To run it all in one job:** `ham compute run --heavy --timeout 1500 -- sh
  .hamstercule/board/T047/files/check_all.sh`. It runs the new tests, shows what the board does after a revert before and
  after this change, compares old and new code with the setting off, times a board of 1,000 landed tasks, and runs `quick`
  and the nearest existing tests.
- What I say about the board of today comes from reading too: `board.reverted()` only counts, the task stays `completed`,
  and what waits for it is handed out and lands as if the work were there.

## Worth knowing

- Only the line `git revert` writes is recognised ("This reverts commit ..."), for the landed commit or for a merge that
  brought it in. A revert made another way, or of a squashed commit, is not seen.
- Reverts from before the setting was turned on count too: the first step after that acts on them.
- One rare case is told but not held: a task that waits for one that is not held for the last reason in the list of four
  above, and that is also affected through a longer chain of other tasks. A plan names only the shortest chain, so the
  board does not see the longer one.
- `INFO.md` does not describe the setting, because it is outside this task's files. `templates/config.toml` does.
- The upload problem may not clear up by itself (K029 says the same). The quota counts the files of the last 500 finished
  jobs, so an account that sends most of the jobs stays at the limit until someone raises `team.blob_quota_mb`.

## Anchors

DID With `[board] airlock = true`, a revert of a landed task on ham/main holds the unfinished tasks built on it until it is back
WHERE hamstercule/board.py:3442-3464 contain
WHERE hamstercule/board.py:3484-3537 quarantine
WHERE hamstercule/hub.py:950-951 Hub.eligible
VERIFY python3 tests/run.py -j 4 test_board_airlock
