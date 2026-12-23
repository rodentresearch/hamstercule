# T027: capability-matched dispatch

## What changed

New `hamstercule/dispatch.py` (pure, standard library only) and `tests/test_dispatch.py`. Nothing imports the module yet: the task's scope is these two files, and T029 wires it into the hub. Existing runs behave as before.

- `DispatchPolicy`: preferred families per task (`research` gemini, `do` claude, a review any family but its author's) and the seconds a fresh task is kept for them (default 60). Both can be set per `kind`, `kind/difficulty` or `kind/hot`; a task's `prefer_family` comes first.
- `FamilyBandit`: passed and sent-back counts per (kind, difficulty, family), scored by UCB1 on a Beta mean, with no randomness. With the default settings an untried family outscores every tried one in its bucket. `to_dict()`/`from_dict()` go through JSON; unreadable parts of a damaged state are left out.
- `pick_task_for_node(...)` returns `(task id or None, reason)`. It drops tasks held for a better node, then ranks the rest: 1 for an affinity match, less than 1 from the bandit, and 1 per 600s waited. A task that has waited 1200s longer than another therefore always comes first. `held_for` and `score` are public too.

## How it was checked

All on the cluster, log in `files/tests.log`:

- `python3 tests/run.py -j 4 test_dispatch`: 19 tests, OK.
- The six modules of the `quick` check: 109 tests, OK.

The tests cover the edges of the grace window; fallback when preferred nodes are offline, unhealthy, busy or cooling down; an eight-slot claude puller beside a slow gemini node; the bandit settling on the best family and leaving it when it starts to fail; and the JSON round trip.

The full `tests` check was not run here; the hub runs it.

## Worth knowing

- `avoid_family` has no time limit: the avoided family is refused for as long as a node of another known family is free to take the task. If all of those are busy or cooling down, the avoided family may take it at once. I read "zero starvation" that way; the cost is that a review can go to its author's family while the others are busy.
- The guarantee depends on what the caller passes. T029 should list only nodes heard from recently, and set `busy`, `cooldown_until` and `tasks` (the ids a node may take) on each. A node wrongly shown as free holds an avoided task until that is corrected.
- The bandit only ranks tasks for the node that asks. It does not change which family a task is kept for.
- A task without a usable `opened` time is never kept for its preferred family, since that wait might not end.
- `codex` and `agy` are read as `gpt` and `gemini`, the family names those nodes register.

## Anchors

DID add a pure dispatch module (policy, bandit, picker) that nothing calls yet
WHERE hamstercule/dispatch.py:227 pick_task_for_node
WHERE hamstercule/dispatch.py:188 held_for
WHERE hamstercule/dispatch.py:89 FamilyBandit
VERIFY python3 tests/run.py -j 4 test_dispatch
