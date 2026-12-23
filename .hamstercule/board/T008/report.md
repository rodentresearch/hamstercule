# T008: Hide library/INDEX.md and ham recall hints from blind control prover prompts

**The only known blocker is the base branch: `tests` fails on `d0baa48` without this change, and T019, which fixes that, had still not completed when this was handed in.**

## What changed

The change of attempt 6 (`c9428f2`), applied unedited to `d0baa48`; only the 3 declared files:
- `hamstercule/prompts/_frame.md`: the hardcoded library / recall / read bullet is now the placeholder `{{sources}}`.
- `hamstercule/render.py`: `prompt()` fills it with nothing for a blind prover (`alone`), and with the exact former bullet (`LIBRARY_HINT`) for every other task. No blank or empty bullet is left.
- `tests/test_blind_prompt.py` (new): blind provers (a blind pair and a blind revisit) see none of the three hints; the planner, the non-blind prover and all verifiers keep the exact bullet.

## How it was checked

- Focused tests, `ham compute run` job J0ccf36228d0c: `python3 -m unittest tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py`: 19 tests, OK.
- Full suite with this change on `d0baa48`, `ham compute run --heavy -- python3 tests/run.py -j 16` (job J6a637ca7a172, `files/tests-full.log`): **exit 1, 8 tests failed**. All 8 are the join failures the notes describe as failing on the base branch, and are T019's work:
  - 6 in `tests/test_install_reuse.py`: `install.sh: joining needs curl` (the image has no curl).
  - `test_team.ServedCode.test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone`.
  - `test_join_choice.JoinChoice.test_default_folder_is_not_here_and_uses_project_harness_when_taken` (expects the old clone location).
- Waited for T019 for about an hour (last look 00:34 EST, 2026-12-23): still `checking`.
- Not checked: this change together with T019's; its diff was not in this clone.

## Worth knowing

- The placeholder is `{{sources}}`, not the task's example name `{{library_hint}}`; the owner's answer on the task accepts that name.

## Anchors

- DID hide the library, ham recall and ham read bullet from blind control prover prompts
- WHERE hamstercule/prompts/_frame.md:63 {{sources}}
- WHERE hamstercule/render.py:139-182 LIBRARY_HINT, prompt
- WHERE tests/test_blind_prompt.py:24 LibraryHint
- VERIFY python3 -m unittest tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py
