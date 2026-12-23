# T028: AdaptOrch task topology classifier and cross-family adversarial review policy

## What changed

- Added pure, stdlib-only [hamstercule/topology.py](hamstercule/topology.py) implementing Layer 1 & Layer 3 of K013:
  - `Topology` (`StrEnum`) and module constants `SINGLE_AGENT` (`"single_agent"`), `LEAD_SUBAGENTS` (`"lead_subagents"`), `CROSS_FAMILY_REVIEW` (`"cross_family_review"`), plus opt-in default config tables `DEFAULT_TOPOLOGY_CONFIG` and `DEFAULT_REVIEW_GATE_CONFIG` (both `enabled: False`).
  - `classify_topology(task, hot_paths=(), policy=None) -> TopologyPlan(topology, recommended_subagents, require_cross_review, reasons)`:
    - Preserves easy, small-scope, and explicitly `sequential`/`linear` tasks as `single_agent` (`recommended_subagents=0`, `total_agents=1`) to avoid sequential multi-agent coordination overhead (arXiv:2512.08296).
    - Assigns hard, multi-file (3+ paths), multi-module, wide-scope, or decomposable tasks to `lead_subagents` with a monotonic subagent budget bounded by `[min_subagents, max_subagents]`.
    - Flags tasks touching hot, guarded (test/CI runner config), security-sensitive, or high-risk paths/flags as `cross_family_review`, combining with `lead_subagents` (`implementation_topology`) when the task is also hard or multi-module.
    - Uses a linear-time NFA glob matcher (`path_matches`, `matching_paths`) and strict input validation on task fields, paths, and policy options.
  - `review_gate_plan(task, author_family, online_families, policy=None, *, now=None, hot_paths=()) -> ReviewGateDecision`:
    - Normalizes model-family aliases (`codex`/`openai` -> `gpt`, `agy`/`antigravity`/`google` -> `gemini`, `anthropic` -> `claude`) so same-family aliases cannot self-review.
    - Emits a structured read-only `ReviewSpec` (`read_only=True`, `avoid_family=author_family`, ranked `preferred_family` and `candidate_families`, trigger-tailored `focus`, and bounded `wait_alternate_seconds`) when enabled and triggered.
    - Accepts `online_families` as either a family iterable or `{family: last_seen_timestamp}` mapping filtered by `online_window_seconds`, and degrades cleanly (`should_review=False`, `degraded=True`, `status="degraded_skip"`, no deadlock) when no alternate family is online or when disabled.
    - Accepts `ReviewGatePolicy` or a config mapping compatible with T029's `board.review_gate` schema (`enabled`, `on_hot`, `on_hard`, `wait_alternate_seconds`).
- Added comprehensive unit test suite in [tests/test_topology.py](tests/test_topology.py) covering constants/enum, AST stdlib-only check, glob/path matching, all three topologies, linear/easy preservation, subagent scaling, hot/guarded/security/high-risk triggers, combined `cross_family_review` + `lead_subagents`, alternate-family selection and alias normalization, graceful single-family/stale-window degradation, opt-in config mappings, and strict input validation.

## How it was checked

- Ran `tests/test_topology.py` and the `quick` check on the compute cluster (`pve1-gpu`, `localhost/ham-test:py313`) via `ham compute run`:
  - Job `J6582685be919`: `python3 -m unittest -v tests/test_topology.py` (20 tests, OK) and `quick` (`python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py` — 109 tests in 22.583s, OK).
  - Job `Jc54e75cfabc2` (after adding AST stdlib verification and extra edge-case assertions): `python3 -m unittest -v tests/test_topology.py` — 21 tests in 0.065s, OK.
- Verified scope, notes, and hand-in checks with `git status`, `ham notes T028.do`, and `ham check T028.do`.

## Anchors

DID added pure stdlib AdaptOrch topology classifier and cross-family adversarial review gate policy module with unit tests
WHERE hamstercule/topology.py:25-32 Topology
WHERE hamstercule/topology.py:929-983 classify_topology
WHERE hamstercule/topology.py:1062-1185 review_gate_plan
VERIFY python3 -m unittest -v tests/test_topology.py
