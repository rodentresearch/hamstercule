# T049: a finished compute job's upload stops counting against its owner's quota

When a job ends (done, failed or canceled), its input tar stops counting against the owner's quota at once, and is
deleted about 5 minutes later. The code is the same as in attempt 1 (affff9251). **I could not run anything in this
attempt:** the hub refused every upload because this owner's blob quota is full, which is the fault this task fixes.

## What changed

**`hamstercule/compute.py`**

- `Broker.referenced()` counts the tars of queued, placed and running jobs only. Outputs count as before.
- `Broker.save()`, which every job state change goes through, calls `library.release` with the tars of ended jobs that no
  live job uses.
- `Broker.submit()` calls `library.claim`: the upload now has its job.

**`hamstercule/library.py`**

- `release` takes the owners off an ended job's tar, so it no longer counts, and marks it `spent`. `collect` deletes a
  spent tar after `SPENT_GRACE` (300 s), at the next save after that (any executor's beat) or in the hub's own sweep.
- `put_blob` counts each upload as `waiting` in `local/blobs.json`, and `claim` takes one off when a job is sent. While an
  upload waits, the end of another job with the same content does not touch it. That closes the gap between upload and
  submit.
- `charge` renews the upload time when an owner uploads the same content again. A refused upload no longer deletes a blob
  that another upload is waiting to use. The refusal now says that a compute job's files stop counting when the job
  ends, and that uploads no entry or job uses are removed after a day.

**`tests/test_job_uploads.py`**: six tests, for the four behaviours in the task, the upload/submit gap and the refused upload.

Nothing reads `job["tar"]` after a job has ended: the readers are `submit` and the executor when it starts a job.

## How it was checked

**This attempt:** reading only. Uploads were refused each time; the times are in `files/refusals.log`.

**Attempt 1, on the same code** (`files/run3.log`): the six new tests, 193 tests in 11 neighbouring files, and the check
`quick` all passed. On the old code 5 of the 6 new tests fail; one of those fails only because `SPENT_GRACE` does not
exist there.

**The failure that sent attempt 1 back:** `test_four_slots_are_much_faster_than_one` needs a wall-clock speed-up above 1.5
and got 1.489, the only failure of 1771 tests.

- From the source, that test does not reach the changed functions. Its stand-in hub replaces `check_runner` and has no
  `compute`, and the only place `board.py` uploads or submits is the real check runner.
- So I think it was load on pve1-gpu. That is not proven: the same-machine comparison of base and change that the
  poster suggested has not run. It is ready in `files/check2.sh`, with the command in its header.

## Worth knowing

- The `tests` check can fail on that timing test again, with or without this change. I did not touch the test: it is
  outside the scope, and the poster has told the maintainers.
- The hub has to run this code before the quota frees up. At its first save after that, the tars of the finished jobs
  already in compute.json stop counting too.
- An upload whose job the hub refused still counts for a day, like any upload with no job.
- Job outputs stay charged to the executor's owner for as long as the job is kept (the last 500), as before.
- `hamstercule/templates/config.toml:166` still says only that an unused upload is removed after a day. The task leaves
  that file alone.

## Anchors

DID an ended job's tar is uncharged at once and deleted after SPENT_GRACE; `waiting` protects uploads not submitted yet
WHERE hamstercule/library.py:427-455 claim, release
WHERE hamstercule/library.py:458 collect
WHERE hamstercule/compute.py:725-741 Broker.save
VERIFY python3 tests/run.py -j 3 test_job_uploads
