# T207: ask the run a targeted question, answered from one peer task's records

## What changed

- `hamstercule/askpeer.py` (new, stdlib + `seed.BM25`/`seed.words`): `passages()` builds passages from other tasks' records as they are now: `progress` events (id `T### progress <UTC time>`), members' `note`s on task threads `messages/T###.jsonl` (id `T###/#n`; the hub's and people's notes are skipped, and owner/team/maintainer threads are never read, only `T\d+` threads), and the `## ` sections of reports of landed items (`item["landed"]` set; id `T### report: <heading>`). The asker's own item is always excluded. `answer()` scores every passage against need + decision, takes the task whose best passage scores highest, and returns up to 3 of its passages with score > 0, clipped so their text is at most 1,500 characters in all, fenced in `<member-notes>` with a line saying they are others' words, not instructions. If no passage scores above 0 it returns exactly `no peer record matches`.
- `hamstercule/hub.py` `Hub.on_peer` (envelope type `peer`): checks the node holds that lease on a board item, needs non-empty `need`, allows at most `[board] ask_peer_max` asks per attempt (per lease; default 3, read with `.get`, since `ws.py` defaults are outside this task's scope) and refuses after that with the reason. Counts are kept in `local/peer_ask.json`. Each ask is logged as event `peer_ask` {task, need, decision, peer, ids, chars}. It changes no task state.
- `hamstercule/cli.py`: `ham ask-peer --need TEXT [--known TEXT] [--decision TEXT] [--task T###|T###.do]` (the task defaults to the node's only worker lease). It sends the envelope with `Node.send` and prints the answer.
- `hamstercule/mcp.py`: tool `ask_peer` (task, need, known, decision), which goes through the same envelope.
- `hamstercule/instructions.py`: `ASK_PEER`, a short `## Asking other tasks` section in the shared AGENTS.md section that names `ham ask-peer` and when to use it (one specific missing fact, not general reading). It goes into every A/B arm alike, so the context_skill, seed and map comparisons are not skewed, and it is counted against BUDGET.
- `tests/test_askpeer.py`: one test covering the four behaviours.

`ham work ask`, `ham recall`, the context selector and board prompts are unchanged. The hub makes no model call.

## How it was checked

- `ham compute run -- python3 tests/run.py -j 8 test_askpeer test_mcp test_prompts test_codemap test_seed test_fix_d test_context`: 77 tests, OK.
- `ham compute run -- python3 -m unittest -v tests.test_askpeer`: OK. With four tasks, alice holds one. Notes and progress are left on three others. Further notes go on alice's own thread and on `team`, using the question's exact words. The test then checks four things:
  - The question about the stale worktree lockfile returns peer = that task, ids like `T00x/#1`, and the fenced text with the finding. No id from the asker's own task appears.
  - An unrelated question returns `no peer record matches`, with peer None and no ids.
  - The 3rd ask succeeds and the 4th is refused, naming `ask_peer_max`.
  - `peer_ask` events carry task/need/decision/peer/ids/chars, with chars ≤ 1500.
- `python3 -m hamstercule ask-peer --help` parses on the cluster.
- The whole `tests` check was not run here; the hub runs it.

## Worth knowing

- `known` is sent and accepted but not scored: the task says to score against need + decision. It is not logged either, because the event fields were specified.
- Progress events have no ids of their own, so their id is the task plus the event's UTC time.
- The ask line is in AGENTS.md (instructions.py, in scope). `prompts/board_frame.md`, which also lists `ham` commands, is outside the declared scope and was left alone.

## Anchors

DID ham ask-peer / MCP ask_peer -> Hub.on_peer -> askpeer.answer (BM25 over other tasks' progress, thread notes, landed report sections), ≤ ask_peer_max asks a lease, event peer_ask
WHERE hamstercule/askpeer.py:46-113 passages answer
WHERE hamstercule/hub.py:1560-1590 Hub.on_peer
WHERE hamstercule/cli.py:2324-2344 cmd_ask_peer
VERIFY python3 tests/run.py -j 4 test_askpeer test_mcp test_prompts test_codemap
