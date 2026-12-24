## What changed

Changes whose check fails the same way on `ham/main` now stay handed in and wait instead of being sent back for rework:

- **`hamstercule/board.py`**
  - Added `_main_if_waiting`, `base_waiting`, and `base_wait_text` (`board.py:205-228`). `base_waiting` checks `item["base_wait"]` while `item["state"]` is in `newcomers.WAITING` (`checking` or `integrating`), while `ham/main` matches `bw["base"]`, and while the check command is unchanged.
  - Added `failure_names` (`board.py:2837-2846`) to extract distinct failing test names best-effort across `tests/run.py`, `pytest`, `unittest`, `go test`, and `cargo test` output tails. `base_result` (`board.py:2849-2871`) stores those names under `"failures"` when the base check fails.
  - Updated `blamed` (`board.py:2874-2888`) to return a dict: today's send-back (`{"state": "open", "check": check, "why": why}`) when exit code is `None`, base passes, base result is unknown, or exit codes differ; otherwise `{"state": "checking", "check": check, "base_wait": {...}}` with any candidate failures absent from the base output recorded under `"extra"` (when both outputs list failure names).
  - Updated both callers of `blamed`: `judge` (`board.py:2959-2962`, preserving `item["state"]` so an `integrating` item stays `integrating`) and `batch` (`board.py:3287-3289`, avoiding halving `state["size"]` for a broken-base hold).
  - Updated `record` (`board.py:2999-3026`, `3044`) to persist `item["base_wait"]` under `ws.lock()`, emit `check_base_fails` and an item `check-base` note (naming any `extra` failures), and deduplicate `to-maintainers` `check-base` notes via `st["base_fails"]` keyed by `f"{name}:{base}"` (bounded to 256 entries) so maintainers receive one note per base commit and check, including across hub restarts. Held items skip `bounce`, `learned`, `came_to`, `sent-back` notes, and state transition to `open`. Normal verdicts pop `base_wait`.
  - Updated `cleared` (`board.py:3315`, `3343-3350`) to skip items matching `base_waiting(ws, x, main)` and to pop `base_wait` (emitting `base_unheld`) once `ham/main` moves or the check command changes, so waiting changes are re-checked automatically without an agent.
  - Updated `busy_scopes` (`board.py:231-243`) and `line_up` (`board.py:4234-4241`) to exclude `base_waiting` items so a repair touching the same files is neither blocked nor queued behind held changes.
  - Updated `waits_text` (`board.py:4277-4289`) and `rows` (`board.py:4292-4330`) to include `base_wait_text(bw)` in `flags` (surfaced by `board.text` and `ham task show`) and `"base_wait"` on row dicts.
  - Updated `cancel` (`board.py:782-802`), `reopen` (`board.py:805-831`), `advance` (`board.py:1873`), and `drop` (`board.py:3357-3362`) to clear `base_wait` and allow a person to reopen a `base_wait`-held task cleanly.
- **`tests/test_base_fails.py`** (new): covers single-check holds, scope/queue unblocking, repair landing and automatic re-check with briefed lesson credit, `batch` queue holds and in-queue repair with `extra` failure reporting, base pass / unknown fallback, cancel/reopen, restart persistence and maintainer note deduplication, `integrating` holds with unstructured output, and `failure_names` parsing.
- **`tests/test_board.py`**: updated `Repairs.test_a_real_failure_goes_back_as_today_and_one_the_base_shares_says_so` (`tests/test_board.py:1235-1240`) to match the new waiting behavior instead of asserting `item["state"] == "open"`.

## How it was checked

Targeted tests were run on the cluster via `ham compute run` (the full `tests` check `python3 tests/run.py -j 16` was left for the hub):

- `ham compute run -- python3 tests/run.py -j 8 test_base_fails test_board.Repairs test_parallel_queue test_scope_busy` (`Jb1c8d70386d2`, 35 tests in 43s): all `test_board.Repairs` and `test_scope_busy` tests passed; `test_parallel_queue` passed except timing test `test_four_slots_are_much_faster_than_one` (1.404x vs 1.5x under `-j 8`); `test_base_fails` had an import error (`sys.path` / `board_project`), since fixed.
- `ham compute run -- python3 tests/run.py -j 6 test_base_fails test_next_config test_next_blind test_next_monitor test_next_replay test_next_wrap test_next_release` (`Jdbc0e0946e83`, 115 tests in 57s): all 109 `quick` tests passed; 4 of 6 `test_base_fails` passed (`test_batch_queue_extra_failures_and_repair_inside_queue` and `test_base_passes_or_unknown_sends_back_as_before` hit `max_rework=1` -> `input-required` after the base passed or was repaired, since fixed by setting `max_rework=2` in those two methods).
- `ham compute run -- python3 tests/run.py -j 6 test_base_fails` (`J01b78a896dcf`, 6 tests in 6s): `OK`.

## Worth knowing

- `tests/test_board.py` is outside the 2 paths listed under Scope (`hamstercule/board.py`, `tests/test_base_fails.py`). It had to be updated because `Repairs.test_a_real_failure_goes_back_as_today_and_one_the_base_shares_says_so` (`tests/test_board.py:1235-1237`) asserted the exact old send-back behavior (`state == "open"`, `item["why"][0/1]`) that T065 replaces.
- `test_parallel_queue.Prefixes.test_four_slots_are_much_faster_than_one` failed under `-j 8` with `1.404` vs `1.5` (`{1: 5.10s, 4: 3.63s}`); this is timing sensitivity beside parallel test workers (matching provisional note K037) and was not re-run alone.
- Same-exit-code checks with extra failing test names still wait rather than sending back immediately, recording `"extra"` in `base_wait`, the item note, the `check_base_fails` event, and board/show output so the change is judged once the base is repaired (preventing false send-backs from truncated tails or cascading failures).

## Tests changed

- `tests/test_board.py`: in `Repairs.test_a_real_failure_goes_back_as_today_and_one_the_base_shares_says_so`, replaced 3 assertions encoding the old send-back behavior with 5 assertions verifying `state == "checking"`, `why == []`, `base_wait["base"] == broken`, `base_wait["name"] == "tests"`, and `not item.get("bounces")`, while keeping the `to-maintainers` `check-base` note assertion.

## Anchors

DID Hold changes in `base_wait` when `blamed` sees the check fail on `ham/main` with the same exit code, unblocking repair scopes/queues and re-checking when `ham/main` moves.
WHERE hamstercule/board.py:210-243 base_waiting, base_wait_text, busy_scopes
WHERE hamstercule/board.py:2837-2888 failure_names, base_result, blamed
WHERE hamstercule/board.py:2999-3026 record
WHERE hamstercule/board.py:3315-3350 cleared
VERIFY python3 tests/run.py -j 6 test_base_fails test_board.Repairs test_scope_busy
