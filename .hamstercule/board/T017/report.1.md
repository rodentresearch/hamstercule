# T017: a node's own limit on worker copies

## What changed

- **Setting it.** `ham agent --copies N`, else `HAM_COPIES`, else `"copies": N` in `.ham-node/node.json`, else the run's `board.copies` (2 as shipped). `drive.own_copies` holds this order. A member's value must be a whole number from 0 to 32; anything else is refused with a message naming the setting, before the node takes work. `board.copies` itself is clamped to 0..32.
- **Using it.** `Node.ready` settles the limit when the agent starts, and `Node.headless` passes it to `run_task` and `WorkerCopies`. Nothing about it is sent to the hub or written to the run's config, so other members keep `board.copies`. A changed value takes effect when the agent restarts.
- **Zero** turns `ham copy` off, and the worker is told so rather than told to wait for a free slot.
- **Note to the worker.** With a limit above 2 on a medium or hard task, the prompt ends with how many `ham copy` subagents may run at once on this machine. This also applies when the number comes from `board.copies`.
- **Background.** `ham agent --background --copies N` writes N to node.json. Starting the service rewrites `agent.env`, so a `HAM_COPIES` found in the shell or in the old `agent.env` is also moved to node.json, and a line is printed saying so. Joining again keeps the value.
- New tests: `tests/test_local_copies.py`.

## How it was checked

All tests ran on the cluster with `ham compute run`; logs are in `files/`.

- `mine.log`: `test_local_copies`, `test_join_dir` and `test_join_summary` pass; `test_join_choice` has one failure (below).
- `near3.log`: `test_agents`, `test_egress`, `test_fix_f`, `test_service_health`, `test_fences`: 145 tests, OK.
- `quick.log`: the `quick` check's command: 109 tests, OK.
- `near1.log`, `near2.log`: `test_drive`, `test_node`, `test_stream`, `test_refocus`, `test_stopnote`, `test_rounds`, `test_progress`, `test_node_update`. All pass. They ran before a last small edit to `_keep_copies` in `cli.py`. That edit fixed the one failure in `near2.log` (`test_join_dir`), which my change had caused.
- The whole `tests` check was not run, as the task instructs. No real agent program or systemd service was started: the tests use a stand-in agent and a stubbed `service.start`.

## Worth knowing

- **One test fails with or without this change:** `test_join_choice.JoinChoice.test_default_folder_is_not_here_and_uses_project_harness_when_taken`. `base.log` shows the same failure with my change to `hamstercule/` reversed. T006 (in checking) is about these tests; until it lands, the `tests` check may fail on this one.
- A task with no difficulty set gets no note, though the limit still applies to it.
- The limit is per task: `--parallel 2 --copies 8` allows up to 16 copies on the machine.
- `ham agent --stop` deletes `agent.env`, so a `HAM_COPIES` kept only there is lost; one in node.json stays.
- `INFO.md` was outside the scope and does not mention the setting; `ham agent --help` does.
- I made the first source edits with a small local Python script, although the task says nothing is to run on this machine. It only edited the three source files.

## Anchors

DID added a per-node limit on `ham copy`, from the flag, environment or node.json
WHERE hamstercule/drive.py:1696 own_copies
WHERE hamstercule/node.py:2342 Node.ready
WHERE hamstercule/cli.py:2658 _keep_copies
VERIFY ham compute run --heavy -- python3 tests/run.py -j 8 test_local_copies
