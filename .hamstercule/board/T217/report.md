# T217: a node run from its joined clone can opt in to following the hub's code

## What changed

- `hamstercule/selfupdate.py` `Keep`: new `follow_clone` argument (default False). The joined-clone check now
  lives in `Keep.why_clone_stays(want)`:
  - without the opt-in it gives the old message, unchanged ("… is the joined project clone itself");
  - with the opt-in, the clone counts as movable only when it has no uncommitted tracked changes (the existing
    `unmovable()`), `HEAD` is `refs/heads/ham/main` (otherwise "… has <branch|a detached HEAD> checked out, not
    ham/main"), and the hub's commit follows the clone's HEAD (otherwise "… has commits the hub's <sha> does not
    …: it is not moved").
  - `wants(want)` remembers `want`, so `report()` (the `unmovable` sent to the hub) and the "cannot follow: …" log
    line name the local-commit reason too. When the hub's commit is not in the clone yet, `take()` checks it after
    the fetch and reports the same reason. It also checks branch and cleanliness again just before `switch()`.
  - The move itself goes through the existing path unchanged: drain / `Active`, `clone_lock`, `trial()`,
    ff-only `switch()`, restart, and `back()` on a failed first cycle. Task worktrees are not touched.
- `hamstercule/cli.py` `_agent_nodes`: `Keep` gets `follow_clone` when the node whose clone is HERE has
  `"follow_clone": true` in node.json (`is True` only), or when `ham agent --follow-clone` is passed. The flag
  applies to that process only and is not written to node.json, so only a person turns it on. It survives a
  self-update restart because `exec_again` reuses the same argv. The flag is listed in `ham agent --help`.
- `INFO.md` (the standing-agent bullet in "The task board"): explains how a node's code follows the hub's, and
  how the joined-clone opt-in works and what it requires.
- `tests/test_node_update.py` section 3: new test
  `test_with_follow_clone_a_clean_joined_clone_on_ham_main_moves_and_any_other_stays_and_says_why`.

## How it was checked

- `ham compute run -- python3 -m unittest tests.test_node_update`: Ran 41 tests, OK. This includes the new test
  and the two unchanged must-not-change tests (`test_the_joined_project_clone_or_a_dirty_one_is_never_moved`,
  `test_a_dirty_or_project_clone_stays_and_says_why_in_its_want`). The new test covers:
  - clean clone on ham/main with follow_clone: an idle `serve` fast-forwards it to c2, the marker says
    switching c1→c2, the branch stays ham/main, and `exec_again` (restart) is called;
  - dirty, on branch `feature`, or with a local commit: HEAD does not move, the want's `unmovable` and the log
    say which, and the node does not drain;
  - without the opt-in, the same clean clone is refused with the old message.
- `ham compute run -- python3 -m unittest tests.test_codemap tests.test_context tests.test_census tests.test_node`:
  43 tests OK. These are the tests that read INFO.md, plus the node tests.
- `ham compute run -- python3 -m hamstercule agent --help` shows `--follow-clone`.
- The full `tests` check was not run here; the hub runs it.

## Worth knowing

- With the opt-in, a clean clone on ham/main is no longer reported as `unmovable`. The hub's stale gating
  (hub.py ~1718) will therefore treat it like any clean node that is behind: it updates before taking work.
- A move that is refused for a local commit is recorded as `failed` for that hub commit, as for any executor. The
  next landed commit is tried afresh.

## Anchors
DID add follow_clone opt-in to selfupdate.Keep (clean, on ham/main, ff-only) and wire it from node.json / --follow-clone
WHERE hamstercule/selfupdate.py:831-857 Keep.why_unmovable / why_clone_stays / off_line
WHERE hamstercule/cli.py:2226-2230 _agent_nodes
VERIFY ham compute run -- python3 -m unittest tests.test_node_update
