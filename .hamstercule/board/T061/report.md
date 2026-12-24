# T061: Record each finished task under the model family that ran it

## What changed

- **`hamstercule/node.py`** (`Fleet` docstring, `Node.__init__`, `Node._MADE`, `Node.submit`, `Node.serve`, `Node.headless`):
  - Tracked `self.ran_family` (added to `_MADE` for `Node.__new__` test doubles) and cleared it alongside `self.ran_with` in `headless` and `work`'s `finally`.
  - In `Node.serve`'s `work`, when `self.fleet is not None`, recorded `self.fleet.families().get(prog)` where `prog` is `(self.ran_with.get(tid) or {}).get("program") or self.called(t)` (which respects `HAM_FAMILY` for the first program only).
  - In `Node.submit`, sent top-level `"family"` (independent of `ran` and `ran_model`, so runs reporting no model still send it) when `self.ran_family` has one or when `self.fleet is not None` and `self.ran_with[tid]["program"]` maps through `self.fleet.families()`. Single-program nodes (`self.fleet is None`) send no `"family"` field, and `Node.submit`'s signature is unchanged so `lambda tid: ...` stubs still work.
  - Updated the `Fleet` docstring to match.
- **`hamstercule/hub.py`** (`submitted_family`, `Hub.on_want`, `Hub.on_submit`):
  - Added `submitted_family(x)`: requires `isinstance(x, str)` and `RAN_WORD.fullmatch(x)` (rejecting whitespace, control chars, HTML, non-strings, and strings over 40 chars), then canonicalizes via `board.family_name(x)` (e.g. `codex` -> `gpt`, `agy` -> `gemini`).
  - In `Hub.on_submit`, validated `body.get("family")` via `submitted_family`. Stored `rec["family"] = fam` on any submitted task (clearing any stale `rec["family"]` when absent or invalid). Kept prover fallback to the registered member family when absent/invalid (preserving `isprintable` and `0 < len <= 100`). For board items (except `board_reviewer`), stored `came["family"] = fam or board.family_name(member.get("family"))` and updated `came["before"]` whenever `fam` is present or `dispatch`/`review_gate` is enabled.
  - In `Hub.on_want`, built `wrote` from `turn.tasks[j].get("family") or family(turn.tasks[j].get("node"))` and normalized comparisons against `wrote` with `board.family_name`, while keeping task offers to nodes on each node's registered family.
- **`hamstercule/engine.py`** (`who`, `hold`):
  - `who` prefers `rec.get("family")` over `m.get("family")`.
  - `hold` compares `made`, `families`, and roster `others` using `family_name(f) or f` so aliases such as `codex`/`openai` match `gpt` while keeping raw family names in status messages (preserving existing `"(openai) accepted it"` / `"(other) accepted it"` output).
- **`hamstercule/board.py`** (`family_of`, `reviewed`):
  - Updated `family_of`'s docstring (`came["family"]` already takes precedence over the member's registered family when `came["sub"] == item["sub"]`, feeding `came_to`/bandit and `await_review`).
  - In `reviewed`, preferred `family_name(rec.get("family"))` over `family_name(member.get("family"))`, so a reviewer on a multi-harness node that ran the author's family is caught by the same-family check (`unreviewed`), and rejected reviews record the actual family.
- **`tests/test_multi_harness.py`** (`Families`):
  - Added 3 tests covering: a `codex` prover draft recorded as `gpt`, `Hub.on_want`'s `wrote` holding back a `gpt` verifier while `gemini` is around, a `codex`-only large gain held back on a `claude`-registered node while another family is on the run (plus `codex`/`openai` alias rejection and `claude` acceptance); board `item["brought"]["family"]`, `board.family_of`, `[board.dispatch]` bandit counts, and `board.reviewed` accept/reject handling; and single-program omission, `HAM_FAMILY` scoping on a `Fleet`, alias canonicalization, and invalid-family fallback.

## How it was checked

All tests ran on the compute cluster (`pve2-gpu`, `localhost/ham-test:py313`).

- Job `Jac579c621c8c`: `python3 tests/run.py -j 8 test_multi_harness test_node_models test_gate_review test_family_rounds test_team test_board test_board_more test_orchestration_integration` -> 231 passed, 3 failed (the 3 new `Families` tests errored on `self.tmp / "subdir"` not existing yet). All existing tests across all 8 suites passed (including `test_gate_review`, `test_node_models`, `test_family_rounds`, `test_team`, `test_board`, `test_board_more`, `test_orchestration_integration`, and all 49 existing tests in `test_multi_harness`).
- Job `J04f85cc33336`: fixed `self.tmp` directory setup and hub advancement in `Families`; `test_board_tasks_and_reviews_record_the_program_family_and_validate_it` passed, 2 test-harness assertions remained (`st["tasks"]` cleared after round close, `T002.do` popped after `submit`).
- Job `Jcbe7ffdad0af`: `python3 tests/run.py -j 8 test_multi_harness && python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py` -> `test_multi_harness`: 52 tests in 14s, OK; `quick`: 109 tests in 17.151s, OK.
- Not run: the full `tests` check (`python3 tests/run.py -j 16`), which the hub runs on merge.

## Worth knowing

- `hamstercule/library.py:origin` is outside this task's scope and still reads the member's registered `family` when recording lesson provenance.
- `Node.submit` sends `"family"` as a top-level field (not inside `ran`) and keeps its existing signature, so `node_models.json` stays unchanged and `lambda tid: ...` stubs in tests continue to work.
- `board.review` still reads the node's registered family in `alternates` and `eligible`, matching the task requirement that offering tasks may keep using the registered family; `board.reviewed` enforces the actual submitted family when the review comes back.

## Anchors

DID send each fleet task's program family on submit, validate it on the hub, and judge finished work by it
WHERE hamstercule/node.py:1828 Node.submit
WHERE hamstercule/hub.py:263 submitted_family
WHERE hamstercule/hub.py:1674 Hub.on_submit
VERIFY ham compute run --heavy -- python3 tests/run.py -j 8 test_multi_harness
