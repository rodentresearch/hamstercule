# T197: Library adoptions record when they happened

## What changed

- `hamstercule/library.py` `mark()` (line 217): every `adopted_by` record it appends is now `{"t": int(time.time()), **more}`. If a caller passes its own `t`, that value is kept. No caller was changed. The `t` goes only into the adoption record, so the entry's own `t` and its other fields stay as they were. `e.update(more)` still copies only what the caller passed. Added `import time`.
- `weights()` is unchanged: it already uses a record's `t` and falls back to the entry's `t` for older records. The replay in `context.py` reads records the same way, so it now dates adoptions correctly too.
- `tests/test_recall.py`: added `test_an_adoption_is_dated_when_it_happened_and_an_old_one_at_its_entry`. It checks that:
  - `mark()` writes an int `t` later than the entries' times.
  - The entry's `t` stays 1.
  - An adoption made after a link to another entry has weight exactly ALPHA, with no decay.
  - Rewriting the record without `t` makes the weight ALPHA·GAMMA, because the adoption is then timed at the entry's `t=1`, before the link.
- `tests/test_agents.py:735` (`Memory.test_an_entry_two_tasks_take_up_keeps_both`): this is why attempt 1 was sent back. The test compared `adopted_by` exactly, so the new `t` broke it. The scope was widened on the task thread (T197#3) to cover only this assertion. It now compares the records with `t` removed against the same `[{"task":"T004"},{"direction":"D7"}]` and checks that each record has an int `t`. The rest of the test is untouched.

## How it was checked

- `ham compute run -- python3 -m unittest tests.test_recall tests.test_agents.Memory`: Ran 6 tests, OK.
- Job J99e94819dfae ran test_recall, test_agents, test_provenance, test_handoffs, test_context and test_board, which cover every test file that calls `mark` plus the context replay: Ran 144 tests, OK (files/wide.txt).
- `grep -rn adopted_by tests/ hamstercule/`: the only other reader is `context.py:295`, which uses the same `a.get("t") or t` fallback, and no other test compares records exactly.

## Anchors
DID mark() stamps each adopted_by record with int time.time() t; weights() fallback to entry t kept
WHERE hamstercule/library.py:209-224 mark
WHERE tests/test_recall.py:55-70 test_an_adoption_is_dated_when_it_happened_and_an_old_one_at_its_entry
VERIFY python3 -m unittest tests.test_recall tests.test_agents.Memory
