# T063: Two tests no longer fail because the machine is busy

## What changed

1. [`tests/test_parallel_queue.py`](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T063.do/tests/test_parallel_queue.py#L248-L276) (`Prefixes.test_four_slots_are_much_faster_than_one`):
   - Replaced wall-clock timing (`time.monotonic()`, `seconds=.3`, ratio `> 1.5`) with deterministic round and concurrency assertions.
   - Wrapped `board.at_once` to record each round's size and set a `threading.Barrier(len(calls))` so `hub.peak` is only reached when every check in the round runs concurrently.
   - Asserts `got[1][1] == 1` (single slot peaks at 1), `got[1][0] > got[4][0]` (fewer rounds with 4 slots than 1), `got[4][1] == 4` (4 concurrent checks), and `got[4][0] == 3` (3 rounds).

2. [`tests/test_agents.py`](file:///Users/andrew/Rodent%20Research/hamstercule-dev/.ham-node/wt/T063.do/tests/test_agents.py#L72-L125) (`WorkerCopies.test_worker_exit_cleans_up_its_unfinished_copy` and `WorkerCopies.test_cap_and_task_end_stop_running_copies`):
   - Changed both fake agents to write the PID atomically via `pathlib.Path('pid.tmp').write_text(str(os.getpid()))` followed by `os.replace('pid.tmp', 'pid')`.
   - Updated both wait loops to check that `pid` exists and has non-empty stripped text before exiting the loop and parsing `int(...)`.
   - Raised the child-startup wait deadline from `5` to `20` seconds in both tests (and `task_timeout` from `10` to `30` in `test_worker_exit_cleans_up_its_unfinished_copy`) after the first 24-CPU saturation run (`J9f62ff45136c`) showed nested Python startup taking over 5s and causing `FileNotFoundError` for `pid`.

3. Checked both files for other occurrences of the same patterns (`write_text`/`open(..., 'w')` with `pid`, `time.monotonic()`/`time.time()` ratios, and polling loops):
   - No other tests in `tests/test_parallel_queue.py` compare wall-clock times (`measure()` is a CLI helper).
   - `test_an_agent_is_done_when_it_exits_whatever_it_left_running` in `tests/test_agents.py` reads `pid` only after `drive.run_task` waits for the fake agent to exit, so there is no concurrent-read race there.
   - `test_a_node_out_of_usage_hands_its_task_back_and_takes_no_more_until_the_reset` checks a deadline (`asked[1] >= until - 0.1`), which still passes when delayed.

## How it was checked

- Initial run under 24 busy-CPU workers (`J9f62ff45136c`): iter 1 passed (3/3), iter 2 failed in `test_worker_exit_cleans_up_its_unfinished_copy` with `FileNotFoundError` because spawning the nested copy agent took >5s under full CPU saturation. Fixed by raising the startup wait deadline to 20s and `task_timeout` to 30s.
- Compute job `J12143eab2fb8` on `pve1-gpu`:
  - **10/10 iterations under 24 busy-CPU workers**: `Prefixes.test_four_slots_are_much_faster_than_one`, `WorkerCopies.test_worker_exit_cleans_up_its_unfinished_copy`, and `WorkerCopies.test_cap_and_task_end_stop_running_copies` passed 10/10 times (11.6s–18.8s per iteration).
  - **Full `test_parallel_queue`**: 16/16 passed in 43.861s.
  - **Full `test_agents`**: 67/67 passed in 76.621s.
  - **Negative check 1 (`board.slots` patched to return `1`)**: `test_four_slots_are_much_faster_than_one` failed with `AssertionError: 9 not greater than 9 : {1: (9, 1, []), 4: (9, 1, [])}`.
- Compute job `J69786567bf6b` on `pve1-gpu`:
  - **Negative check 2 (`os.killpg` no-op and `WorkerCopies.close` skipping shutdown/join to leave the copy running)**: `test_cap_and_task_end_stop_running_copies` failed in 5.315s with `AssertionError: True is not false` on `self.assertFalse(worker.is_alive())`.

## Anchors

DID Replaced wall-clock timing with round/peak assertions in `test_parallel_queue.py` and made PID writes/reads atomic in `test_agents.py`.
WHERE tests/test_parallel_queue.py:248-276 Prefixes.test_four_slots_are_much_faster_than_one
WHERE tests/test_agents.py:72-125 WorkerCopies
VERIFY python3 -m unittest tests.test_parallel_queue.Prefixes.test_four_slots_are_much_faster_than_one tests.test_agents.WorkerCopies
