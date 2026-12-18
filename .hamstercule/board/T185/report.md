# T185: the slot-refill test fails on a node deadlock, not on executor load

## Finding: (b), the node really refilled late, but not for the reason guessed

It is not timing alone. A lock-order inversion in `hamstercule/node.py` froze the whole node for `LOCK_WAIT` (60 s):

- `Node.edit()` (and `_send` → every `want`, `beat` and `release`) takes `self.mu`, then the node's file lock (`locked()`).
- `Node.localized()` took the file lock **without** `self.mu`, then called `self.leases()`, which takes `self.mu`.
- In the test, the first task's agent returns at once, so its work thread runs `submit` → `reprompt` → `localized()`. If that happens while the serve loop is in `edit()` (a beat or `want`), each thread holds what the other waits for. The serve thread spins on the file lock until `LOCK_WAIT` = 60 s, then raises. Until then nothing reaches the hub, so the freed slot is not refilled. The failing runs on the hub match this exactly: 3 starts, "Ran 1 test in 60.98 s" (20 s deadline + 40 s `join` on a node thread still stuck).

My failing reproduction (`files/before.log`, run 16) shows it: T001 starts twice at 0.74 s, then the node makes no hub call at all until 60.75 s.

Plain CPU load does not trigger it: 9/9 runs passed with 32–48 busy processes on a 24-CPU executor. It only showed up beside the full suite (`tests/run.py -j 16`) on pve1-gpu, which is the hub's `tests` check setup. It is a race between two threads; load only changes how often their timing overlaps.

## What changed

- `hamstercule/node.py`: `localized()`, `sessions()` and `cursor()` now take `self.mu` before `self.locked()`, the same order as `edit()`. `self.mu` is an RLock, so callers that already hold it are not affected. Only `localized()` actually reached `self.mu` while holding the file lock. The other two were changed so that every in-process user of the file lock takes the locks in one order.
- `tests/test_board.py`:
  - `test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works` now waits on a `threading.Event` that the fake agent sets on the 4th start, instead of polling a list. It also asserts what the name says: when the 4th start happens, the second task's agent is still blocked (`beside == [True]`). The 20 s bound is unchanged (not raised).
  - New `test_the_nodes_locks_are_taken_in_one_order_by_every_thread`: a deterministic regression test. One thread holds `n.mu` and then enters `edit()` while the main thread is in `localized()` with an entry in `hub_paths.json`. With `LOCK_WAIT = 2`, the old order makes `edit()` raise; the new order does not.

## How it was checked

All runs went through `ham compute run`; logs and scripts are in `files/`.

- **Before** (`files/before.log`), unchanged code, 20 runs of the test beside the full suite on pve1-gpu plus 8 busy processes: **19/20 pass**. The one failure was exactly the hub's: `3 not greater than or equal to 4`, 60.8 s. A second 40-run batch on unchanged code (`files/stall.log`) passed 40/40. Overall the old code failed 1 time in 60 runs under suite load, which is about how often the hub saw it.
- **After** (`files/after.log`), changed code, same setup, 40 runs: **40/40 pass** (the first 20: 20/20), about 3.6–4.3 s each.
- Because the race is rare, the pass counts alone cannot prove the fix. `files/verify.py` (`files/verify.log`) checks it deterministically:
  - Both tests pass on the changed code: rc=0, 4.5 s.
  - The new lock test **fails on the old `node.py`**: rc=1.
  - The slot test **fails when a freed slot is never refilled**: `Pool.give` patched to a no-op gives rc=1 after its 20 s wait. So it still fails when the node does not refill a slot while the other agent works.
- I did not run the whole `tests` check; the hub runs it.

## Worth knowing

- Every other `locked()` user in node.py already took `self.mu` first. A future `with self.locked():` that calls `leases()`, `load()` or `edit()` inside would bring the 60 s freeze back.
- Separately, the serve loop rechecks a full pool only every 2 s (`stop.wait(2)`), so a freed slot is refilled about 2.1–2.3 s later (measured idle and under load). This is fixed, does not grow, and is not the cause here. I left it unchanged.
- `files/probe.py RUNS LOADPROCS trace` reruns the scenario with a timeline of every hub call. If a run stalls longer than 12 s, it prints the node's thread stacks.
