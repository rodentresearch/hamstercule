# T012: candidate lineage graph and bounded trace reader

## What changed

Two new files, byte-identical to the earlier submission (`ham/try/T012.2`, `a7b41d7`), now on main with T019 (`76fbf97`). Nothing was redesigned and no other file is touched.

- `hamstercule/lineage.py` (stdlib only, imports nothing from the package, wired to nothing yet, as asked):
  - `LineageGraph.from_records` / `from_jsonl`: a frozen graph over read-only mappings. A later row for an attempt replaces the earlier one. Damaged rows are counted in `skipped`; a missing file is an empty graph.
  - `ancestors`, `descendants`, `siblings`, `top_k` and `failures_of` return tuples of keys; `get(key)` gives the attempt; `summary_table(keys)` gives Markdown. Walks end on cyclic records.
  - `read_trace`: modes `head`, `tail`, `literal`, `regex`; returns `path`, `truncated`, `total_bytes`, `text`. A path leading outside the root raises `TraceRefused` (a `ValueError`).
- `tests/test_lineage.py`: 18 tests.

## How it was checked

On the cluster with `ham compute run`; logs are in `files/`.

- Full suite on `76fbf97` plus this change: **all 1258 tests pass**. It ran as four disjoint parts split by test id, 315 + 315 + 314 + 314 (`part0.log` to `part3.log`, script `part.sh`), with 6 workers each. It was not run as the single `-j 16` command the hub uses.
- `quick`: 109 tests pass. `test_lineage`: 18 pass (`quick-and-lineage.log`).
- `76fbf97` without this change, as the single `python3 tests/run.py -j 16`: all 1240 pass (`main-without-change.log`). This run was meant to include the change, but the files were not in place yet, so it is only a baseline; the "can't open test_lineage.py" line in it is from that.
- Main has moved since, so I also ran the suite on `55950d7` plus this change: 1393 of 1394 pass, in two halves (`merged0.log`, `merged1.log`). The one failure, `test_metrics.Arms.test_landing_commits_are_stamped`, came from my setup: I had put the copy in a fresh `git init`, and that test compares `git log` with recorded commit ids. On the same tree without a `.git` the test skips itself, and `test_metrics` and `test_lineage` give 58 tests OK (`merged-recheck.log`). Commits that landed on main after `55950d7` are not covered.

The 8 failures that sent this back before (`test_install_reuse`, `test_join_choice`, `test_team.ServedCode`) are gone with T019 landed.

## Worth knowing

Choices the task left open:
- Lineage follows `parent` and also `also` (what a combination was built on or an attempt was given).
- The score is `gate_score`, never `claimed_score`. `base`, `score` and `key` are accepted where `parent`, `gate_score` and `round`/`slot` are missing.
- Failed means status `rejected`, `no_draft` or `abandoned`, or `gate_ok` false; `top_k` leaves those out. A child that merely scored worse is not in `failures_of`.
- `max_bytes` caps the returned text, and what head and tail read. A pattern read may scan the whole file, holding one line (at most 1 MiB) at a time; a match across a 1 MiB piece boundary of a longer line is missed.

For the CLI/MCP follow-up:
- `read_trace` reads anything under `ws_root`, so the caller must keep private directories such as `.hamstercule/local/` from agents.
- A regex has no time limit, so a hostile pattern can hang the process. Offer agents `literal`, or run regexes in a process that can be killed.

## Anchors

DID add the lineage graph and the bounded, confined trace reader as one pure module
WHERE hamstercule/lineage.py:89 LineageGraph
WHERE hamstercule/lineage.py:259 read_trace
VERIFY python3 tests/run.py test_lineage
