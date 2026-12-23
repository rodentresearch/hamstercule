## What changed

- New `hamstercule/lineage.py` (stdlib only, imports nothing from the package, wired to nothing yet, as asked).
  - `LineageGraph.from_records` / `from_jsonl`: frozen graph over read-only mappings. A later row for an attempt replaces the earlier one, as in `Workspace.record()`. Damaged rows are counted in `skipped`; a missing file is an empty graph.
  - `ancestors`, `descendants`, `siblings`, `top_k`, `failures_of` return tuples of keys; `get(key)` gives the attempt; `summary_table(keys)` gives Markdown. Walks end on cyclic records.
  - `read_trace`: modes `head`, `tail`, `literal`, `regex`; returns `path`, `truncated`, `total_bytes`, `text`. Paths leading outside the root raise `TraceRefused` (a `ValueError`).
- New `tests/test_lineage.py`: 18 tests.

## How it was checked

- `python3 tests/run.py -j 4 test_lineage`: all pass. They cover cyclic, corrupt and partial records, max and min queries, slicing and the byte cap, a 64 MiB sparse log read with under 16 MiB of traced memory, and refusal of `..`, absolute, symlink and FIFO paths.
- The `quick` check's command: passes in this worktree.
- The whole `tests` check was not run here; the hub runs it.

## Worth knowing

Choices the task left open:
- Lineage follows `parent` and also `also` (what a combination was built on or an attempt was given).
- The score is `gate_score`, never `claimed_score`. `base`, `score` and `key` are accepted where `parent`, `gate_score` and `round`/`slot` are missing.
- Failed means status `rejected`, `no_draft` or `abandoned`, or `gate_ok` false. `top_k` leaves those out. This is stricter than `engine.archive`, which keeps attempts rejected without a fatal objection. A child that merely scored worse is not in `failures_of`.
- `max_bytes` caps the returned text, and what head and tail read. A pattern read may scan the whole file, holding one line (at most 1 MiB) at a time; a match across a 1 MiB piece boundary of a longer line is missed.

For the CLI/MCP follow-up:
- `read_trace` reads anything under `ws_root`, so `.hamstercule/local/` (held-out data) must be kept from agents by the caller.
- A regex has no time limit; a hostile pattern can hang the process. Offer agents `literal`, or run regexes in a process that can be killed.

## Anchors

DID add the lineage graph and the bounded, confined trace reader as one pure module
WHERE hamstercule/lineage.py:89 LineageGraph
WHERE hamstercule/lineage.py:259 read_trace
VERIFY python3 tests/run.py test_lineage
