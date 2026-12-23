# T053: the log, the status page and lineage_query say what ablation and the repeat check did

## What changed

- **`hamstercule/hub.py`**, `log_line`: a line for each of the five events. None was left silent: every trial is an
  evaluator run, which the task says should not pass in silence.
  - `ablated`: the attempt, how many blocks were kept and dropped (the first 8 dropped ids), the score before and after,
    and the reason. A winner that stays whole has its own wording.
  - `ablation_trial`: which blocks were left out (or "the whole change", "the old champion"), the score and the time.
    A trial that failed says so without a reason, because the event carries none.
  - `ablation_skipped`, `ablation_undone`: the attempt and the reason.
  - `repeat`: the draft, the candidate it repeats and the similarity.
  - Reasons are cut to 300 characters, as in the lines around them. The journal, page and Discord clean them as before.
- **`hamstercule/httpd.py`**: for a reduced attempt, `gate_score` in the attempt list is the score the run stands on
  (`render.stands`). The row has `"reduced": true`, and the page shows a "reduced" label. Other rows have the same keys
  and values as before.
- **`hamstercule/lineage.py`**: `score` and `artifact` of a reduced attempt come from `render.stands`, so `best` ranks by
  them. `Attempt.reduced` is new, and the summary table says "(reduced)" after the status. A damaged `ablation` field
  falls back to what was handed in.
- One new test each in `tests/test_http.py` and `tests/test_lineage.py`.

## How it was checked

All with `ham compute run`, on the code as handed in unless noted:

- `test_lineage test_http test_mcp_lineage test_hostile_outputs`: 43 tests OK (`files/a.log`).
- The check `quick`: 109 tests OK (`files/quick.log`).
- Real rounds with ablation, then with `skip_repeats` (`files/e2e.py`, output in `files/e2e.log`). The log names the
  reduced winner with 1 block kept and 1 dropped, and names the repeat and what it repeats. Lineage gives the champion's
  score and artifact.
- Before two last small edits (the label's brackets in `httpd.py`, three decimals for the similarity):
  `test_ablation_engine test_novelty_gate test_hostile_outputs` (44 tests, `files/b.log`) and
  `test_mcp test_fix_a test_team` (74 tests, `files/c.log`), all OK.
- The new http test first failed: the label was missing on a champion. That is what the brackets fix.
- The whole `tests` check was not run here; the hub runs it.

## Worth knowing

- **Discord still does not post these events.** It posts only the kinds in `WATCHED` (`hamstercule/discord.py:27`),
  which is outside the scope. The words are there once a kind is added.
- `lineage_query` tells of the reduction in its table and through the artifact path. Its JSON rows have no `reduced`
  field, because `_attempt_dict` (`hamstercule/mcp.py:675`) lists its fields by name and is outside the scope.
- Slip: one empty `python3` command was started on this workstation, against the rules. It ran no code.
- The graphify graph was not updated, since scripts do not run on this machine.

## Anchors

DID log_line words the ablation and repeat events; the attempt list and LineageGraph use render.stands for reduced attempts
WHERE hamstercule/hub.py:317-327 log_line
WHERE hamstercule/lineage.py:67-85 _attempt
WHERE hamstercule/httpd.py:228-231 status_json
VERIFY python3 tests/run.py -j 4 test_lineage test_http test_mcp_lineage
