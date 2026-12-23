# T038: Expose candidate lineage graph and bounded raw-trace reader as MCP tools

## What changed

- **`hamstercule/mcp.py`**:
  - Added two read-only MCP tools to `TOOLS` (strict `additionalProperties: false` schemas; `MUTATING`, `MODERN`/`LEGACY`, and all existing tools unchanged):
    - `lineage_query`: loads `lineage.LineageGraph.from_jsonl(hub.ws.p("record.jsonl"))` and supports `action` in `summary`, `ancestors`, `descendants`, `best`, `siblings`, `failures`, `by_direction`, and `search`, with optional `id`, `direction`, `mode` (`max`/`min`), `limit`, and `query`. All returned strings are defused via `_theirs` (`messages.defuse`), accompanied by an untrusted-content reminder, and strictly bounded so the serialized JSON output never exceeds `CHARS`.
    - `trace_read`: wraps `lineage.read_trace` (with bounded byte-offset support when `offset > 0`) for reading published workspace traces under `.hamstercule/` in `tail`, `head`, `grep` (literal substring), `literal`, or `regex` modes, with `lines`, `offset`, and `max_bytes` capped to `CHARS`.
  - Enforced strict unpublished confinement in `trace_read`: refuses absolute paths, `..`, NUL bytes, backslashes, paths outside `.hamstercule/`, `.git` internals (case-folded via `hub.folded`), `*.tmp`, all `hub.UNPUBLISHED` directories (`local`, `wt`, `logs`, `sub`, `.lock`, `library/blobs`), `standing.private(...)` withheld/held paths, and symlink escapes (re-checked before and after `os.path.realpath` and `lineage._open_inside`'s `O_NOFOLLOW` open).
  - Fenced `trace_read` output with `render.fenced("file", ..., path=...)` (defusing hostile closing tags via `messages.defuse`) and bounded the serialized JSON reply strictly to `<= CHARS`.
  - Enforced blind-prover isolation (`_blind_prover_tasks`): members holding a leased blind control prover task (`rec["blind"]`, `render.blind(slot)`, or control-round `slot["mode"] == "control"`) are refused `lineage_query` and any `trace_read` outside their own slot directory (including symlink hops to peer slots).
- **`tests/test_mcp_lineage.py`**:
  - Added unit tests covering `tools/list` schema discovery and read-only invariants, all `lineage_query` actions and `CHARS` bounds, `trace_read` head/tail/grep/regex/offset/byte-cap behavior, path-traversal/symlink/`.git`/`UNPUBLISHED` rejection, hostile tag fencing/defusing, and blind-pair + control-round prover isolation.
- **`tests/test_fences.py`**:
  - Added `mcp lineage_query` and `mcp trace_read` to `story()` and the fence/reminder checks so the repository's global fencing invariant verifies both new MCP tools.

## Worth knowing

- `tests/test_fences.py` was modified outside the 2-path declared scope because `test_fences.py:collected()` inspects `mcp.TOOLS` and fails the `tests` check unless every new MCP tool is covered in its fencing story.

## How it was checked

- Ran targeted unit tests plus the `quick` check suite on the compute cluster via:
  `ham compute run -- python3 -m unittest tests/test_mcp_lineage.py tests/test_mcp.py tests/test_fences.py tests/test_lineage.py tests/test_prompts.py tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py`
  Result: `Ran 146 tests in 41.374s — OK` (job `J0ae73ba8bebe` on `pve2-gpu`, exit 0).

## Anchors

DID expose read-only lineage_query and trace_read MCP tools with unpublished confinement, fencing, and blind-prover isolation
WHERE hamstercule/mcp.py:628 _blind_prover_tasks
WHERE hamstercule/mcp.py:714 tool_lineage_query
WHERE hamstercule/mcp.py:829 tool_trace_read
VERIFY python3 -m unittest tests/test_mcp_lineage.py tests/test_mcp.py tests/test_fences.py
