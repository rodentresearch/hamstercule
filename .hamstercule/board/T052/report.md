# T052: a folder candidate reaches the cluster

## What changed

- `hamstercule/hub.py`, `Hub.offload_eval`: a candidate that is a folder is listed with `actions._artifact_files` (the
  rule GitHub scoring uses) and sent with all its files and subfolders, empty ones too, at the same paths.
- A folder that holds or lies under a link, holds a special file, cannot be read, or changes while it is packed raises
  `gate.NoVerdict`. The hub logs why (`score_infra`), writes no `gate.json`, and tries again later.
- For a folder, a job that ends with no exit code and no time-out is `NoVerdict` too. Before, an executor
  with no disk space for the files counted as a failed candidate. A time-out is still a result.
- `hamstercule/compute.py`, `tar_files`: new optional `whole`, paths that go in or raise. Without it, it works as before,
  so one-file candidates and `ham compute run` are sent as they were.
- `tests/test_compute_cluster.py`: two tests, one for each behaviour listed in the task.

## How it was checked

- Before the fix, both new tests failed (`files/before.log`): the evaluator scored 0 on the cluster and 342 on the hub, and
  the folder with a link was sent to be scored.
- After it, 141 tests passed: test_compute_cluster, test_gate_review, test_ablation_engine, test_next_isolation,
  test_next_integrated, test_next_replay (`files/after.log`). The first new test uses a real executor process. The link
  test goes through `Hub.score` with the job itself mocked.
- After a last docstring rewrap: `files/final-cluster.log` and `files/final-quick.log` (the `quick` check).
- Not run: the whole `tests` check, which the hub runs; and an ablation trial of a folder on an executor. Trials call the
  same `gate.run_eval`, by reading.

## Worth knowing

- A candidate that is itself a link, even to one file, now gets no verdict on the cluster. It was silently left out before.
- A folder that can never be sent stays unscored and is retried with growing waits, as with GitHub scoring, so its round
  waits until someone fixes it.
- The hub sets no size limit on its own evaluation jobs, and I added none.
- By reading only: `HAM_ARTIFACT` is set for the evaluator on the hub and on GitHub, but `offload_eval` does not set it on the
  cluster. An evaluator that uses it instead of `{artifact}` would not find its candidate there, file or folder.

## Anchors

DID a folder candidate is sent whole to the cluster, or gets NoVerdict
WHERE hamstercule/hub.py:2939 Hub.offload_eval
WHERE hamstercule/compute.py:1116 tar_files
WHERE tests/test_compute_cluster.py:445-498 test_a_folder_candidate_*
VERIFY python3 tests/run.py -j 4 test_compute_cluster test_gate_review
