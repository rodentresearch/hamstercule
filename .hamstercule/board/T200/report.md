# T200: a starting executor kills the jobs a previous executor process left running

## What changed

`hamstercule/executor.py`:
- Each executor takes a lock of its own in its work folder for its whole life (`owners/<pid>-<random>.lock`, `flock` on an fd closed only when the Executor or its process ends; `Executor.own`). Another executor finds a free lock, so a dead owner (`Executor.alive`). Lock fds are non-inheritable, so a job left running cannot keep its dead executor looking alive.
- While a job runs, its record `jobs/<job>.json` stores its owner token, its process-group leaders and the start time of each (from `/proc/<pid>/stat`, or `ps -o lstart=`), and its container name. The record is written when the process starts, written again once the job leaves the queue and its kids are known, and removed when the job ends (`record` / `unrecord`).
- Job containers now carry the labels `ham.job`, `ham.owner=<token>` and `ham.dir=<hash of the work folder>`.
- `Executor.reap()` runs at the start of `serve()`, before any job is taken. For each record whose owner is dead, it SIGKILLs every recorded process group and removes the recorded container. A group is skipped if its leader's pid now belongs to a process with a different start time (the pid was reused). It then removes every container labelled with this work folder and with a dead owner (`reap_containers`), and deletes the lock files of dead owners. Each kill is reported in the executor's output, e.g. `J…d1: killed process group 3108752, left running by an executor here that has died`. Records and containers of a live executor (lock held) are left alone. So are processes and containers that no record or label names.
- The container-removal code inside `kill` was moved into `unbox(name)`, unchanged, so `reap` can use it too. Cancel and timeout behaviour is otherwise untouched. The hub and its three-beat rule (compute.py) are not changed.

`tests/test_compute_cluster.py`: `Cluster.test_a_starting_executor_kills_the_jobs_a_dead_one_left_and_leaves_a_live_ones_alone`. It starts a real Executor in a subprocess running a job (a shell plus a backgrounded `sleep`), SIGKILLs that executor, and checks the job still runs. It then starts a second live subprocess executor with its own job and starts a new executor on the same work folder. The dead executor's job processes are gone and the kill is reported. The live executor's job processes and its record remain.

## How it was checked

Through `ham compute run` on pve1-cpu: `python3 -m unittest tests.test_compute_cluster` ran 20 tests, OK. The new test also passes with `-W error::ResourceWarning`. The first run caught a wrong assertion in my test: the group leader is the outer `sh` of the wrap, not the job's `$$`. I fixed the assertion and moved the lock to a raw fd, which removed the ResourceWarnings. I did not run the full `tests` check (the hub runs it).

## Worth knowing

- The container path (labels, `reap_containers`) was not run against a real podman or docker. The cluster test runs under `wrap`, so there is no runtime.
- An executor upgraded to this code finds no records from older code, so jobs orphaned before the upgrade are not reaped.
- Two leftover `compute-out/` folders from an earlier holder of this worktree (not my jobs) were moved to `files/earlier-compute-out/` (K040).

## Anchors
DID executor start (serve) reaps job process groups/containers recorded or labelled by a dead executor of the same work folder
WHERE hamstercule/executor.py:212-336 Executor.own/alive/born/record/reap/reap_containers
WHERE hamstercule/executor.py:436 Executor.serve (self.reap())
VERIFY python3 -m unittest tests.test_compute_cluster.Cluster.test_a_starting_executor_kills_the_jobs_a_dead_one_left_and_leaves_a_live_ones_alone
