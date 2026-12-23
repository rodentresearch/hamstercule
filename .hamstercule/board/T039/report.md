# T039: Airlock provenance-DAG blast-radius containment

## What changed

- New `hamstercule/airlock.py`, standard library only, importing nothing else from the package. No other source file is touched; nothing calls it yet, as the task asks.
  - `ProvenanceGraph`: `record_task`, `record_land`, `record_citation`, `add_edge`, `edges`, `from_board_state(tasks, commits, citations)`, `to_dict`/`from_dict`. Records may come in any order; a refused one changes nothing. `overlaps_scope` edges are worked out from scopes, landed files and git ancestry, so they are not written to the JSON; ones added by hand are.
  - `compute_blast_radius` (paths per task, whatever its state) and `plan_quarantine` (each task in exactly one of `quarantine`, `recheck`, `warn`, `unaffected`, `faulted`, `excluded`), with `policy` per edge kind and `max_depth`.
  - `resolve_quarantine(plan, resolved)`: releases a task only when all of its roots are resolved, and says which roots still hold the others.
- New `tests/test_airlock.py`, 25 tests.

## How it was checked

- `python3 -m unittest tests/test_airlock.py` on the cluster, on the files as handed in: 25 tests, OK (`files/final-run.txt`).
- An earlier run, before only comments and test lines were re-wrapped, also built the graph from this run's own board (40 tasks, 390 commits), round-tripped it through JSON and planned a fault for six landed tasks (`files/real.py`, `files/real-board-run.txt`). A fault in T001 quarantined T022, rechecked T017 and T026, warned on 3 and left 30 unaffected.
- Same run, 1000 made-up landed tasks sharing 20 files: one plan took 1.22 s.
- Not run here: the full `tests` check and `quick`, which the hub runs.

## Worth knowing

- Choices the task left open:
  - A shared file quarantines only if the task was built on the bad commit. If the recorded ancestry cannot say (an open task with no base yet, a gap in the history), it is a `warn`.
  - A task past `max_depth` is a `warn`, not `unaffected`: it is still tainted.
  - Edge kinds take a policy (`quarantine`, `warn`, `ignore`); there are no numeric weights.
  - Reasons are the shortest paths, one per root and last edge, so both sides of an even diamond are told and longer detours are not.
- For the integration:
  - Give `from_board_state` the history with files and parents. T003's landed commit is not in this branch's history, so its overlaps came out as `warn`.
  - A task with no scope and no recorded files overlaps nothing, so it can be listed as unaffected.
  - The graph does not know about revert commits. A plan made again later, for tasks started after the revert, would still count them as built on the bad commit: keep the first plan and use `resolve_quarantine`.
  - Plans carry full paths, so they can be large: 6.4 MB in the 1000-task case, where 733 tasks were tainted.

## Anchors

DID added the pure airlock module and its tests; nothing calls it yet
WHERE hamstercule/airlock.py:121 ProvenanceGraph
WHERE hamstercule/airlock.py:533 plan_quarantine
WHERE hamstercule/airlock.py:577 resolve_quarantine
VERIFY python3 -m unittest tests/test_airlock.py
