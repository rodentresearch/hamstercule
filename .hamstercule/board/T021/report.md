# T021: autoscaler module

## What changed

- New `hamstercule/autoscale.py` (standard library only, imported by nothing yet):
  - `HarnessBudget`, `HostResources` and `probe_resources()` (also under the name `host_resources`). With no `MemAvailable` to read, it uses half the machine's RAM, or 4096 MB if that is unknown too, and marks the figure as not measured.
  - `Autoscaler.decide(queue_by_difficulty, active_by_harness, resources, now, budgets, copies_by_harness=None)` returns a `ScalePlan` with `target_workers`, `can_start`, `recommended_copies(harness, difficulty)`, `explain()`, `to_dict()` and `from_dict()`.
  - **Workers:** unlimited harnesses fill first and share evenly; metered ones take what is left, up to `max_workers`. There are never more wanted workers than tasks, apart from `min_workers`. The caps win over `min_workers`.
  - **Copies:** none for an easy task, all of `max_copies` for a hard one, half for medium; a metered harness gives half of each. They are cut to what fits beside the workers.
  - **Cooldown:** the harness goes to 0 at once and returns when the cooldown ends.
  - **Hysteresis:** a target falls only after `hold_seconds` (default 120) without need for it. Free RAM counts as the lowest reading of that window. So a RAM dip lowers a target at once, and it rises again only when the RAM stays free.
- New `tests/test_autoscale.py`: 31 tests, including 300 random runs of 8 decisions each, checked against every cap.

Beyond the task's text: `can_start`, the optional `copies_by_harness` argument, `from_dict`, `explain` and the `workers_per_cpu` setting (default 1).

## How it was checked

All on the cluster with `ham compute run`, on the final code; logs in `files/`:

- `autoscale.log`: `test_autoscale`, 31 tests, OK.
- `quick1.log`, `quick2.log`: the `quick` check's six modules in two jobs, 45 and 64 tests, OK.
- A separate agent reviewed the first version by reading it. It found that running copies were not counted, that copy budgets jumped on a queue dip, that a clock set back ended the hold, and that a `None` harness name was accepted. All four are fixed and tested.
- The whole `tests` check was not run, as the task instructs. `probe_resources` was run on Linux only; the other platforms' fallbacks were tested with stand-ins.

## Worth knowing

For the integration (T022):

- Start workers by `can_start`, not by target minus active: workers on a cooling harness and running copies still hold their room.
- `active_by_harness` counts workers holding a task, not idle slots. A target below it means "take no new task", never "stop one".
- Pass `copies_by_harness` whenever copies can run, and ask the newest plan when a copy is requested. A copy budget fixed at launch can be too high once more workers start.
- **Limit:** free RAM is what the kernel reports. A worker still using less than its `ram_mb_per_worker` after `hold_seconds`, which grows later, can overcommit RAM. Raise `ram_mb_per_worker` or the reserve for such workers.
- CPU headroom is the number of CPUs less the reserve; the load average is not read. On a deep queue workers use up the room first, so copies can be 0.

## Anchors

DID added a pure autoscaler for workers and copies per harness, not yet called by the node
WHERE hamstercule/autoscale.py:201 Autoscaler.decide
WHERE hamstercule/autoscale.py:115 ScalePlan
WHERE hamstercule/autoscale.py:87 probe_resources
VERIFY ham compute run -- python3 tests/run.py -j 4 test_autoscale
