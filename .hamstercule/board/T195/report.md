# T195: a node refills a freed slot as soon as an agent finishes

## What changed
- `hamstercule/node.py` `Node.serve`: a `freed` Event. Each work thread sets it in its `finally`, after it pops its task from `running` and has already returned its pool slot. The serve loop clears `freed` at the top of every pass, before it reads `busy`, so a thread that ends after that point always wakes the next wait. When the pool is full, the loop now calls `nap(2)` instead of `stop.wait(2)`. `nap` waits on `freed` for at most 2 s and checks `stop` every 0.1 s, then returns. When nothing finishes, the loop still goes round only every 2 s. The 0.3 s wait for another project freeing room in a shared pool is unchanged.
- Locks: `nap` holds no lock while it waits, and `freed.set()` is called outside `guard`/`self.mu`, so T185's lock order is untouched.
- Small choice: `stop` comes from the caller as a plain Event, and two Events cannot be waited on together. So `nap` waits on `freed` in 0.1 s slices and checks `stop` between them. Stopping still ends the wait within 0.1 s. I did not add a watcher thread to merge the two events.
- `tests/test_board.py` `test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works`: this test now also requires the refill within 0.5 s. It measures from the first task's work thread reaching `done_with` to the 4th agent start.

## How it was checked
Ran on `ham compute` (pve1-cpu). The numbers are in `files/results.log`, and the scripts are `files/measure.py` and `files/probe.py` (T185's probe). "Before" means HEAD's `node.py` (`files/node_before.py`) in a copy of the tree, run with the new test.
- Refill delay (`measure.py 10`): after, median 0.157 s (0.148–0.163 s), 10/10 pass. Before, median 2.156 s (2.151–2.214 s), and the new assertion fails 10/10.
- T185's probe `probe.py 5 8 trace` with 8 busy processes: after, 5/5 pass, each run 1.6–1.7 s. Before, 0/5 pass on the new assertion, each run 3.6–3.7 s (about 2 s longer, which is the old wait).
- `python3 -m unittest tests.test_board.StandingAgent` after the change: 4 tests OK, including the T185 lock-order test.
- I did not run the whole `tests` check; the hub runs it.
- "Wakes at most every 2 s when nothing finishes": `nap(2)` caps the wait at 2 s and only `freed` or `stop` cut it short. I checked this in the code and wrote no test for it.

## Anchors
DID wake the full-pool serve loop from a `freed` Event set by each work thread on exit (2 s cap kept)
WHERE hamstercule/node.py:1238-1247 Node.serve.nap
WHERE hamstercule/node.py:1385 Node.serve.work freed.set
WHERE tests/test_board.py:1245-1275 StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works
VERIFY python3 -m unittest tests.test_board.StandingAgent
