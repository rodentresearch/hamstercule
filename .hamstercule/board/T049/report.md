# T049: a finished compute job's upload stops counting against its owner's quota

When a job ends (done, failed or canceled), its input tar stops counting against the owner's quota at once. The tar is
deleted 5 minutes later. One owner can now send any number of jobs a day, as long as the files of the jobs still
queued or running fit in `team.blob_quota_mb`.

## What changed

**`hamstercule/compute.py`**

- `Broker.referenced()` counts the tars of queued, placed and running jobs only. Outputs count as before.
- `Broker.save()`, which every job state change goes through, calls `library.release` with the tars of ended jobs that no
  live job uses.
- `Broker.submit()` calls `library.claim`: the upload now has its job.

**`hamstercule/library.py`**

- `release` takes the owners off an ended job's tar, so it no longer counts, and marks it `spent`. `collect` deletes a
  spent tar after `SPENT_GRACE` (300 s). It runs from the next save after that (any executor's beat), or hourly.
- `put_blob` counts each upload in `local/blobs.json` as `waiting`, and `claim` takes one off when a job is sent. While
  an upload is waiting, the end of another job with the same content does not touch it. This matters because
  `git archive` gives identical bytes for one commit, so the hub's checks and MCP jobs do share tars. The file is also
  now moved into place under the workspace lock.
- `charge` renews the upload time when the same owner uploads the same content again, and a refused upload no longer
  deletes a blob that another upload is waiting to use. The refusal now says that a compute job's files stop counting
  when the job ends, and that uploads no entry or job uses are removed after a day.

**`tests/test_job_uploads.py`**: six tests, for the four behaviours in the task, the upload/submit gap and the refused upload.

Nothing reads `job["tar"]` after a job has ended. The readers are `submit` (to find the container) and the executor when
it starts the job; `ham compute wait`, `fetch` and the hub's own checks use only the log and the outputs.

The 5 minutes are there because a caller may send a second job with a tar it uploaded once.
`test_a_job_whose_lease_ends_or_that_the_hub_forgot_is_killed_on_its_executor` does so right after the first job ends.

## How it was checked

On the cluster, with `files/check.sh` (its header has the command; output in `files/run3.log`):

| What | Result |
|---|---|
| `test_job_uploads` | 6 tests, OK |
| 11 neighbouring test files (security, compute cluster, team, HTTP, MCP and others) | 193 tests, OK |
| The check `quick` | OK |
| `test_job_uploads` on the old `compute.py` and `library.py` | 5 of 6 fail, as they should |

- The one that passes on the old code covers what must not change: attachments and the one-day grace.
- One of the five fails there only because `SPENT_GRACE` does not exist, so it does not show that the old code had that
  race. The quota test stops at the old refusal text, before it reaches the second job.
- The whole `tests` check was not run, as the task's rules ask. The change was not tried on the live hub.

## Worth knowing

- The hub has to run this code before the quota frees up. At its first save after that, the tars of the finished jobs
  already in compute.json stop counting too.
- An upload whose job the hub refused to accept still counts for a day, like any upload with no job.
- Job outputs are charged to the executor's owner for as long as the job is kept (the last 500), as before.
- `hamstercule/templates/config.toml:166` still says only that an upload no entry uses is removed after a day. The task
  leaves that file alone.
- K029's claim that waiting does not free the quota is out of date once this lands.

## Anchors

DID an ended job's tar is uncharged at once and deleted after SPENT_GRACE; `waiting` protects uploads not submitted yet
WHERE hamstercule/library.py:427-455 claim, release
WHERE hamstercule/library.py:458 collect
WHERE hamstercule/compute.py:725-741 Broker.save
VERIFY python3 tests/run.py -j 3 test_job_uploads
