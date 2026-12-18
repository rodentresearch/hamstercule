# T215: a conflict send-back starts its next attempt with its earlier change applied

## What changed

**Hub (hamstercule/board.py)**
- `unmerged` sends a change back for a merge conflict as before. When git names the conflicting files, it now also returns `rebase = {commit, files}`. `commit` is the change without the workspace, the same commit kept as `ham/try/<id>.<attempt>`. A new helper, `conflicted`, gets the file list with the same `git merge-tree --merge-base` call that `merge` uses. `merge` itself is unchanged.
- `record` stores this as `item["rebase"]` (with the attempt it came from) whenever an item is sent back. Any other outcome removes it. `reopen` clears it too. The `item["conflicts"]` counting, `bounce` and non-conflict send-backs are unchanged.
- `issue` copies it into the do task's lease record as `rec["rebase"]`, but only for the attempt right after the one that conflicted.
- `prompt` fills `{{rework}}` with `rebase_text` for a rebase attempt. That text says the earlier change is already in the worktree on top of the new ham/main. It names the conflicting files and says they hold conflict markers. It asks the agent to resolve them while keeping the earlier intent, leave no marker, rerun the check, update the report, and not redo work that is already there. In that case the old "`git cherry-pick -n` it if you like" hint is left out. If the node could not apply the change (`failed`), the prompt says why and that this is a plain rework, followed by the old hint.

**Node (hamstercule/node.py)**
- `prepare`: when a fresh worktree is made for a lease whose record has `rebase`, `Node.rebase` runs `git cherry-pick --no-commit <commit>` on the new base. Hooks are off and the conflict style is set to `merge`. Then it runs `cherry-pick --quit`, which keeps the index and working tree and leaves no operation for `--abort` to undo. Parts that merge cleanly are applied, the conflicting files keep git's markers, and `git status` lists them as unmerged.
- Fallback: the commit may not be a valid sha, may be missing from the remote, or the cherry-pick may fail without leaving any conflicts. In each case the worktree is made again from the base and the prompt is rendered on the node with `rebase.failed` (a plain rework that says why). The node also posts a note to the task's thread: "the earlier attempt's change could not be applied on the new ham/main (…); this attempt is a plain rework."
- `submit` refuses a rebase attempt while any of its conflicting files holds more `<<<<<<< `/`>>>>>>> ` lines than the base version of that file. The agent's prompt is rewritten to say so, as for any other output problem.

**Tests (tests/test_board.py)**
- `collided` fixture: two changes to calc.py run at the same time, and each also adds a file of its own. One lands and the other is sent back for the conflict.
- The rebase test checks that the new attempt's worktree already has the earlier change's own file. It checks that conflict markers appear only in calc.py, and that the prompt names `calc.py` and says the change is already there. Submitting with the markers still in is refused. After calc.py is resolved, the change lands with the file it added earlier, which the new attempt never rewrote.
- The missing-commit test deletes the try ref on the hub and the remote. It checks that the worktree is clean ham/main, that the prompt says "plain rework", and that the task thread carries the node's note.
- `test_two_changes_that_collide…` used to expect the `git cherry-pick -n` hint in the second attempt's prompt. It now expects the rebase wording, since that attempt is now a rebase.

## How it was checked

- `ham compute run -- python3 -m unittest -v` on the three tests above: all 3 pass (6s).
- `ham compute run -- python3 tests/run.py -j 16 test_board test_board_more test_prompts test_fix_e test_team test_task_scope test_census test_handoffs`: 170 tests pass in 315s. The log is in `files/related-tests.log`.
- I did not run the whole `tests` check here, because the hub runs it.

## Worth knowing

- A node on older code ignores `rec["rebase"]`, but it still uses the hub's prompt, which says the change is already there when it is not. Nodes need the update (and a restart, per K047) before the hub sends rebase attempts to them.
- The submission is still built from base + working tree (`Node.stage`), so the cherry-pick's unmerged index has no effect on what is handed in.

## Anchors

DID conflict send-backs keep the change as item/rec["rebase"]; the node cherry-picks it onto the new base, or falls back to a plain rework with a thread note
WHERE hamstercule/board.py:2202-2242 unmerged, conflicted, rebase_text
WHERE hamstercule/node.py:1030-1046 prepare (rebase/fallback); hamstercule/node.py:1074-1108 Node.rebase, Node.markers
WHERE tests/test_board.py:202-263 collided and its two tests
VERIFY ham compute run -- python3 -m unittest tests.test_board.Board.test_a_change_sent_back_for_a_conflict_is_taken_again_with_it_applied_and_only_the_conflict_left tests.test_board.Board.test_a_change_sent_back_for_a_conflict_whose_commit_is_gone_is_a_plain_rework_and_its_thread_says_why
