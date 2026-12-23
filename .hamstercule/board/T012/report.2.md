# T012: candidate lineage graph and bounded trace reader

## What changed

Two new files, the same as attempt 1's (`b9fc21c8`). I read them again against the task and found nothing to fix.

- `hamstercule/lineage.py` (stdlib only, imports nothing from the package, wired to nothing yet, as asked):
  - `LineageGraph.from_records` / `from_jsonl`: a frozen graph over read-only mappings. A later row for an attempt replaces the earlier one, as in `Workspace.record()`. Damaged rows are counted in `skipped`; a missing file is an empty graph.
  - `ancestors`, `descendants`, `siblings`, `top_k` and `failures_of` return tuples of keys; `get(key)` gives the attempt; `summary_table(keys)` gives Markdown. Walks end on cyclic records.
  - `read_trace`: modes `head`, `tail`, `literal`, `regex`; returns `path`, `truncated`, `total_bytes`, `text`. A path leading outside the root raises `TraceRefused` (a `ValueError`).
- `tests/test_lineage.py`: 18 tests.

## How it was checked

On the cluster with `ham compute run`; logs are in `files/`.

- `test_lineage`: 18 tests pass. They cover cyclic, corrupt and partial records, max and min queries, slicing and the byte cap, a 64 MiB sparse log read with under 16 MiB of traced memory, and refusal of `..`, absolute, symlink and FIFO paths.
- `quick`: 109 tests pass (`quick.log`).
- Full `tests` on this worktree as handed in: **fails, 8 of 1258** (`without-t019.log`). The 8 are 6 in `test_install_reuse`, 1 in `test_join_choice` and `test_team.ServedCode`; none is a `test_lineage` test. The hub's note says the check also fails on `d0baa48d` without this change.
- The same worktree plus T019's test fixes (`.hamstercule/board/T010/files/t019.patch`): all 1258 pass, run as four disjoint parts, 352 + 254 + 296 + 356 (`part1.log` to `part4.log`; script `part.sh`).

## Worth knowing

- **`tests` cannot pass until T019 lands.** T019 was still in checking when I looked. Its fixes are outside this task's scope and are not in this change. If this comes back with those same 8 tests, another attempt here will not help.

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
