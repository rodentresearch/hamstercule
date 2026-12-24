## What changed

Fixed both flakiness causes in `StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works` in [test_board.py](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T078.do/tests/test_board.py#L1495-L1540):

1. **Machine-speed independence (T195 wake-up timing):** Previously the test measured `time.monotonic() - ended[0]` at the 4th `agent()` call, which included the entire `beat()` completion and `ask()` path (`send("want")`, `sync()`, `archive()`, `materialise()`, `prepare()`/`worktree()`/`discard()`). Profiling on the Linux cluster (`pve2-gpu`, job `J9073d0d82482`) accounted for all 68–76 ms of that interval with zero idle waiting in `node.py`:
   - `0.0 -> 9.0 ms`: in-flight `beat()` finishing (started before `T001.do` ended, with `busy` still at length 2)
   - `9.1 -> 34.0 ms`: `ask()` -> `send("want")` (hub commit/push)
   - `34.2 -> 46.7 ms`: `sync()` (`wait_published` 0.7 ms + `git fetch`/`git show`)
   - `46.7 -> 53.6 ms`: `archive()` + `materialise(state)`
   - `53.6 -> 68.3 ms`: `prepare()` (`discard`, `git worktree add`, `materialise(wt)`)
   - (Local execution on this Mac is prohibited by the task instructions, so timing was measured on `pve2-gpu`; on macOS the same `git` subprocesses, worktree add/remove, and tar unpack account for the ~0.7–1.3 s.)

   The test now wraps `n.beat` and `n.ask` alongside `n.done_with`, and measures the idle wait between `max([ended[0]] + beat_done)` and `asked[-1]` (clamped at `0.0` if `serve()` wakes up between `freed.set()` and `done_with()`). This isolates the `nap(2)` wait in `Node.serve` and excludes `git`, tar, hub round-trips, and `beat()`:
   - With `freed.set()` (job `J88d9353fc384`): `0.0000–0.0001 s`
   - Without `freed.set()` (job `J88d9353fc384`): `2.0002 s`

2. **`still` race (`starts[1] in working`):** Two races existed:
   - `starts.append(tid)` happened before `working.add(tid)` without a lock.
   - Even with a lock (reproduced on run 2 of job `J88d9353fc384`), thread 1 can run twice (`starts[0]` and `starts[1]`) before thread 2 enters `agent()`, making `starts[1]` the first task instead of the second.

   The test now guards `starts`, `working`, and `beside` with a `threading.Lock`, adds `tid` to `working` before appending to `starts`, and makes the first task wait on `second_in` so the second task is guaranteed to be in `working` before the first can finish.

No changes were made to `hamstercule/node.py`; only `tests/test_board.py` was modified.

## How it was checked

All runs executed on the compute cluster via `ham compute run`:

- **Timing breakdown** (`J9073d0d82482` on `pve2-gpu`): 3 instrumented runs showed 67.4–76.3 ms end-to-end, all in `beat()` + `ask()` (`send`/`sync`/`archive`/`materialise`/`prepare`), with no idle wait in `node.py`.
- **Wake-up separation** (`J88d9353fc384` on `pve2-gpu`):
  - With `freed.set()`: `wait_gap` was `0.0000–0.0001 s` across 5 runs (and reproduced the `still=False` scheduling race on run 2 with lock-only protection).
  - Without `freed.set()` (in-memory patch of `Node.serve`): `wait_gap` was `2.0002 s` across 5 runs.
- **Repaired test verification** (`Jcf28b845485d` on `pve1-gpu`):
  - Passed **20/20** consecutive runs with `freed.set()`.
  - Failed **3/3** runs when `freed.set()` was replaced with `pass` in `Node.serve`:
    - `AssertionError: 2.0002089939953294 not less than 0.5`
    - `AssertionError: 2.000143242010381 not less than 0.5`
    - `AssertionError: 2.0001313899992965 not less than 0.5`

## Anchors

DID Isolate `nap(2)` wake-up wait from `beat()`/`ask()` git+tar overhead and serialize `starts`/`working` in the freed-slot test
WHERE tests/test_board.py:1495-1540 StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works
WHERE hamstercule/node.py:2436-2437 Node.serve (freed.set before done_with)
VERIFY ham compute run -- python3 -m unittest tests/test_board.py -k test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works
