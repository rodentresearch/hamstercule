# T015: small /tmp and the compute cluster tests; a disk-backed TMPDIR for pve-hub units

## What changed

- `tests/test_compute_cluster.py`: all four `CLUSTER` executors set `min_free_gb = 0`. So do the two in `ONE_HOST`,
  which the task did not name: `SeveralRuns` runs real executors from it and failed on a small `/tmp` for the same reason.
- The two broker tests of a full disk or image store used `CLUSTER` and relied on the 5 GB default. They now use
  `LOW_DISK`, the same inventory with an explicit `min_free_gb = 5`. Their assertions are unchanged.
- `deploy/pve-hub.sh`: `install` (which runs as the hub's user, not root) makes `$home/tmp` with mode 0700. The unit
  has `Environment=TMPDIR=$home/tmp` and a second `ReadWritePaths=` line for it. `PrivateTmp=true` stays.

## How it was checked

- In bwrap with a 900 MB tmpfs on `/tmp`, all of `tests/test_compute_cluster.py`: 21 tests OK in 28 s.
- The code before the change, in the same sandbox: both `SeveralRuns` tests failed, and
  `test_two_light_jobs_overlap_and_status_shows_slots` failed after 15.6 s (`0 != 2`), as the task describes.
- `tests/test_next_deploy.py`: 7 tests OK. The `install` step run twice in a scratch home: `tmp` is `drwx------`, owned by
  the installing user, both times.
- `systemd-analyze verify` on the printed unit: its only complaint was that `/home/hamhub/current/bin/ham` is not on
  this machine.
- Not checked: `prepare` as root and the live service on a Debian 13 VM; the whole `tests` check (left to the hub).

## Worth knowing

- A hub set up with the old script: `prepare` stops with "is there and differs" because the unit text changed. Move
  the unit file away and run it again. This is the script's existing rule for any unit change.
- systemd does not empty `$home/tmp` when the service stops, as it does the private `/tmp`, so directories left by a
  killed check stay there.
- `deploy/pve-hub.md` (outside the scope, not changed) still says the service can write only to its run's folder and
  its own `/tmp`; it should also name `~/tmp`.

## Anchors

DID set min_free_gb = 0 for real test executors, and gave the pve-hub unit a disk-backed TMPDIR
WHERE tests/test_compute_cluster.py:26-70 CLUSTER, LOW_DISK
WHERE tests/test_compute_cluster.py:651 ONE_HOST
WHERE deploy/pve-hub.sh:30-46 unit; 141-142 install
VERIFY bwrap --dev-bind / / --size 943718400 --tmpfs /tmp --setenv TMPDIR /tmp python3 tests/test_compute_cluster.py
