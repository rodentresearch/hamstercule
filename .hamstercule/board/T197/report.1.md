# T197: library adoptions record when they happened

## What changed
- `hamstercule/library.py` `mark()`: an `adopted_by` record now has `t` (int seconds since the epoch, from `time.time()`). If the caller passes its own `t`, that value is kept (`{"t": now, **more}`). The `t` goes into the record only. The entry's own `t`, which says when it was shared, stays the same. The callers (board.py, engine.py), the weight constants, `weights()` and recall ranking are unchanged. `weights()` already uses a record's `t` and falls back to the entry's `t` when the record has none.
- `tests/test_recall.py`: added `test_adoption_is_dated_when_it_happened_and_old_records_at_the_entry`, which checks:
  - the record written by `mark()` has a `t` later than the entry's `t`, and the entry's `t` is unchanged;
  - an adoption made now is the latest event, so its weight is exactly ALPHA with no decay;
  - after the record is rewritten without `t` (an old record), the adoption is weighted at the entry's `t` (t=1), so the later "cites b" event decays it once, to ALPHA*GAMMA.

## How it was checked
`ham compute run` job J1c69fa366419 on pve1-cpu: `python3 -m unittest tests.test_recall -v` ran 4 tests, all OK. Following K083, the same tests were then run against the previous library.py (HEAD 4da6c002). The new test fails there with `KeyError: 't'`, so it really tells the old behaviour from the new one. The full `tests` check is left to the hub.

## Anchors
DID mark() stamps each adopted_by record with t=int(time.time()) unless the caller gives one; the entry's own t is untouched
WHERE hamstercule/library.py:209-226 mark
WHERE tests/test_recall.py:55-68 Recall.test_adoption_is_dated_when_it_happened_and_old_records_at_the_entry
VERIFY python3 -m unittest tests.test_recall -v
