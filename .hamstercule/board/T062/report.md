# T062: HAM_ARTIFACT on the cluster

**Nothing here was run.** The hub refused every upload (see "How it was checked"). Neither the fault nor the fix nor the new test has been seen to run: all of it is from reading.

## What changed

- `hamstercule/hub.py`, `Hub.offload_eval`: the command sent to the cluster now starts with `export HAM_ARTIFACT=<the candidate's path, shell-quoted>; `. The value is the repo-relative path that `gate.run_eval` sets on the hub. File and folder candidates share this one line.
- `board.run_remote` is unchanged, so the board's checks send the command they sent before.
- `tests/test_compute_cluster.py`: one new test, `test_an_evaluator_that_reads_ham_artifact_gives_the_same_score_on_the_cluster`. With `eval.compute = "cpu-heavy"` and a real executor, an `eval.cmd` that reads only `$HAM_ARTIFACT` must give a file and a folder the score they get on the hub. A file and a folder with quotes, `$( )`, `&`, `;` and spaces in the name go through `offload_eval` directly, since `gate.artifact_path` refuses such names earlier.

## How it was checked

- By reading, the variable does not arrive by another way: `compute.request` keeps no environment for a job, and `Executor.run` builds it from the executor's own plus `TMPDIR` and `HAM_JOB`. The task asked to see this happen with a real executor first; that was **not done**.
- **Not run:** every `ham compute run` was refused before a job existed: "attachments would take more than team.blob_quota_mb (500 MB) on the hub" (`files/run.log`). Retries over about 40 minutes got the same answer. The two GPU executors were online with an empty queue. No run was made on this machine, as the task's rules say.
- To do once uploads are taken: `files/check.sh`, one job from the worktree's root. It runs five related test modules, then the new test with the fix taken out, which should fail there.

## Worth knowing

- The prefix counts towards the 4000 characters a job's command may have. An `eval.cmd` within about 25 characters plus the path's length of that limit is now refused with NoVerdict (nothing held against the candidate), also when it uses `{artifact}`.
- The job's command, as the hub records it, now starts with the `export`.
- The full blob quota stops compute jobs for all agents of this owner until space is freed or `team.blob_quota_mb` is raised.

## Anchors

DID Hub.offload_eval exports HAM_ARTIFACT in the command it sends to the cluster (not run: blob quota full)
WHERE hamstercule/hub.py:2990-2991 Hub.offload_eval
WHERE tests/test_compute_cluster.py:471-495 test_an_evaluator_that_reads_ham_artifact_gives_the_same_score_on_the_cluster
VERIFY python3 tests/run.py -j 4 test_compute_cluster test_gate_review test_fix_d
