# T043: agy max effort and the effort fallback

## What changed
- `hamstercule/drive.py`: the K025 patch, unmodified. `codex` and `agy` share `TO_XHIGH`, so agy gets `xhigh` for `max`. `claude` and the `TO_HIGH` programs are as they were.
- `unsupported_effort(out, err, requested)` reads an invalid-effort error (JSON or plain) and returns the highest named effort below `requested`, or None.
- `run_task()` runs once more with that effort when a run failed in under 30 s with no tool call, no usage limit and no login failure. The second run goes through `run_task` again, so sandbox, egress and streaming are set up the same way, within the time left of the first run's limit. There is no third run.
- `tests/test_effort_fallback.py`: new, from the same patch.
- `tests/test_agents.py:1820`: `(None, "max")` is now `(None, "xhigh")`; nothing else in that file changed.

## How it was checked
- Full `tests` check on the cluster (`python3 tests/run.py -j 16`): 1719 tests, OK, 270 s (`files/full.log`).
- `quick` on the cluster: 109 tests, OK (`files/quick.log`).
- I read the whole diff before running it.
- Not tried with a real agy: the retry tests use a fake one that prints the error from the task.

## Worth knowing
- `ham read K025` failed here: it saves attachments to `.ham-node/library`, which is read-only in the agent's sandbox. I rebuilt the patch from the edits in this node's readable T036 log. Its sha256 (`9d2d5c6e...5fbb`) and size (21863 bytes) equal those K025 records for its attachment.
- That `ham read` failure will likely hit any sandboxed agent told to use an attachment. It is outside this task's scope, so it is not fixed.

## Anchors
DID agy max effort is xhigh; one retry with a lower effort when the model refuses the one asked
WHERE hamstercule/drive.py:2477 unsupported_effort
WHERE hamstercule/drive.py:1924-1927 run_task
VERIFY ham compute run --heavy -- python3 tests/run.py -j 8 test_effort_fallback test_agents
