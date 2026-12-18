# T199: an executor whose image storage disk is full gets no new job

## What changed
- `hamstercule/executor.py`: `Executor.image_disk()` asks the runtime once where it keeps images (`podman info --format '{{.Store.GraphRoot}}'`; docker: `{{.DockerRootDir}}`), and reports that filesystem (`compute.disk_here`) only when its `st_dev` differs from the work folder's. With no runtime, a failed call, or the same filesystem, it reports nothing. The beat gains `image_disk` only when there is something to report.
- `hamstercule/compute.py`: `low_disk` runs the existing check on `disk` (ENOSPC `nospace` first, wording unchanged), then runs the same `min_free_gb` / `full_pct` check on `image_disk` (shared helper `_too_full`). Its reason starts with `image storage: ` (e.g. `image storage: 2 GB free at /var/lib/containers/storage, under 5 GB (98% full)`). `Broker.beat` now stores `image_disk` along with `disk`. Placement and `ham cluster doctor` already call `low_disk`, so both act on the new field with no further change. The thresholds, the ENOSPC handling and placement when both disks have room are unchanged. A beat without `image_disk` is judged exactly as before.
- `tests/test_compute_cluster.py`: `test_a_full_image_store_gets_no_job_and_a_beat_without_one_is_judged_as_before`, next to the T158 disk test.

## How it was checked
`ham compute run -- python3 -m unittest -v tests.test_compute_cluster` ran 18 tests, all OK (log in `files/unittest.log`). The new test covers:
- an image store under `min_free_gb`: the reason names `image storage`.
- an image store at `full_pct`: the reason names `image storage`.
- a roomy image store: no reason.
- a beat without the field: `""`, and the work disk is still judged as before.
- the broker keeps the job off the executor with the full image store and starts it on the other one.
- `doctor` gives a WARN naming image storage.
- on the executor, `image_disk` returns None with no runtime, on the same filesystem, and when the call fails, and is reported on another filesystem.

The T158 test still passes unchanged. I did not run the full `tests` check (the hub runs it), and I did not run against a real podman.

## Worth knowing
The image-store path is asked for once per executor process and then cached. If that one `podman info` call fails, nothing is reported for the image store until the executor restarts.

## Anchors
DID beat field `image_disk` (runtime image store, only on another filesystem) judged by low_disk with the same thresholds
WHERE hamstercule/compute.py:311-345 low_disk/_too_full
WHERE hamstercule/executor.py:264-284 Executor.image_disk
VERIFY ham compute run -- python3 -m unittest -v tests.test_compute_cluster
