# T017: a node's own limit on worker copies

## What changed

This is attempt 1's change (commit 6c7ad55), applied unchanged to the current integration base. It applied cleanly.

- **Setting it.** `ham agent --copies N`, else `HAM_COPIES`, else `"copies": N` in `.ham-node/node.json`, else the run's `board.copies` (2 as shipped). `drive.own_copies` holds this order. A member's value must be a whole number from 0 to 32; anything else is refused with a message naming the setting. `board.copies` itself is clamped to 0..32.
- **Using it.** `Node.ready` settles the limit when the agent starts, and `Node.headless` passes it to `run_task` and `WorkerCopies`. It is not sent to the hub or written to the run's config, so other members keep `board.copies`. A changed value takes effect when the agent restarts.
- **Zero** turns `ham copy` off, and a worker that tries it is told so.
- **Note to the worker.** With a limit above 2 on a medium or hard task, the prompt ends with how many `ham copy` subagents may run at once on this machine. This also applies when the number comes from `board.copies`.
- **Background.** `ham agent --background --copies N` writes N to node.json. Starting the service rewrites `agent.env`, so a `HAM_COPIES` in the shell or the old `agent.env` is also moved to node.json, with a line printed saying so. Joining again keeps the value.
- New tests: `tests/test_local_copies.py`.

## Why attempt 1 was sent back

Its `tests` run failed 8 tests: 6 in `test_install_reuse` (no curl on the machine), 1 in `test_join_choice` and 1 in `test_team.ServedCode` (both expected the old clone folder). None concern this change. T019 has since fixed them on the integration branch, and all 8 pass here with this change applied.

## How it was checked

All on the cluster with `ham compute run`, on this worktree; logs are in `files/`.

- `near.log`: `test_local_copies`, the three files that failed before (`test_install_reuse`, `test_join_choice`, `test_team`), `test_join_summary`, `test_join_dir`, `test_drive`, `test_node`, `test_agents`, `test_egress`, `test_macos_sandbox`, `test_service_health`, `test_fences`: 232 tests, OK.
- `near2.log`: `test_stream`, `test_refocus`, `test_stopnote`, `test_progress`: 68 tests, OK.
- `near3.log`: `test_rounds`, `test_node_update`, `test_fix_f`, `test_task_scope`: 109 tests, OK.
- `quick.log`: the `quick` check's command: 109 tests, OK.
- `cli.log`: the real `ham agent --copies=` with -1, 33 and x: each refused with exit 2; `--help` shows the option.
- Not run: the whole `tests` check, as the task instructs. No real agent program or systemd service was started for the copies setting: its tests use a stand-in agent and a stubbed `service.start`.

## Worth knowing

- A task with no difficulty set gets no note, though the limit still applies to it.
- The limit is per task: `--parallel 2 --copies 8` allows up to 16 copies on the machine.
- `ham agent --stop` deletes `agent.env`, so a `HAM_COPIES` kept only there is lost; one in node.json stays.
- `INFO.md` was outside the scope and does not mention the setting; `ham agent --help` does.
- The git index is read-only here, so the earlier commit was applied with `git apply`, not `git cherry-pick`.
- `files/attempt1/` holds the first attempt's logs.

## Anchors

DID added a per-node limit on `ham copy`, from the flag, environment or node.json
WHERE hamstercule/drive.py:1940 own_copies
WHERE hamstercule/node.py:2342 Node.ready
WHERE hamstercule/cli.py:2658 _keep_copies
VERIFY ham compute run --heavy -- python3 tests/run.py -j 8 test_local_copies
