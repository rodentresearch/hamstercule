# T008: Hide library/INDEX.md and ham recall hints from blind control prover prompts

**The full `tests` check cannot pass on the current integration branch (`d0baa48`) until T019 lands** (T019 was still `checking` when this attempt was handed in).

## What changed

Reapplied attempt 4's change (`128d642`, unchanged from attempt 3 `a2869ae`) cleanly onto `d0baa48`, touching only the 3 declared scope files:
- `hamstercule/prompts/_frame.md`: replaced the hardcoded `library/INDEX.md` / `ham recall` / `ham read` bullet with `{{sources}}` directly before `- {{metric}}`, leaving no blank line or dangling bullet when empty.
- `hamstercule/render.py`: added `LIBRARY_HINT` with the exact original bullet text and populated `sources` in `prompt()` as `""` when `alone` is `True` (blind control prover) and `fill(LIBRARY_HINT, values)` otherwise.
- `tests/test_blind_prompt.py` (new): verifies that blind control provers (both a blind pair and a blind revisit) receive no mention of `library/INDEX.md`, `ham recall`, or `ham read` and no blank/empty bullet, while the planner, non-blind prover, and all verifiers keep the exact original bullet.

## How it was checked

- Focused tests via `ham compute run` (job `J9681fc2e9817`, image `localhost/ham-test:py313`):
  `python3 -m unittest -v tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py` -> **19 tests in 32.356s, OK**.
- Full `tests` check (`python3 tests/run.py -j 16`): not re-run because T019 is still `checking` and `HEAD` is still `d0baa48`. On `d0baa48`, the hub and attempt 4 (`files/tests.log`, `files/baseline-failures.log`) already confirmed the same 8 baseline failures unrelated to T008:
  - `tests/test_install_reuse.py` (6 tests): `install.sh: joining needs curl` (no `curl` in the cluster image).
  - `tests/test_team.py` (`ServedCode.test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone`): missing `curl` / post-T003 clone location.
  - `tests/test_join_choice.py` (`JoinChoice.test_default_folder_is_not_here_and_uses_project_harness_when_taken`): expects pre-T003 clone location.
- Not checked: T008 merged on top of T019.

## Worth knowing

- The placeholder in `hamstercule/prompts/_frame.md` is named `{{sources}}` (rather than `{{library_hint}}`) because `tests/test_fences.py` only allows known placeholder names and is outside this task's scope.

## Anchors

- DID hide the library, ham recall and ham read bullet from blind control prover prompts
- WHERE hamstercule/prompts/_frame.md:63 {{sources}}
- WHERE hamstercule/render.py:139-182 LIBRARY_HINT, prompt
- WHERE tests/test_blind_prompt.py:24-58 LibraryHint
- VERIFY python3 -m unittest tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py
