# T008: Hide library/INDEX.md and ham recall hints from blind control prover prompts

**The full `tests` check still fails: 8 tests, none caused by this change. It cannot pass until T019 lands** (T019 was
still `checking` when this was handed in).

## What changed

This is attempt 3's change (a2869ae), reapplied unmodified as the answer on this task asked.
- `hamstercule/prompts/_frame.md`: the hardcoded library / recall / read bullet is now `{{sources}}`, placed directly before
  `- {{metric}}`, so nothing is left behind when it is empty.
- `hamstercule/render.py`: `LIBRARY_HINT` holds the bullet's exact text. `prompt()` fills `sources` with it, or with
  nothing when `alone` is true.
- `tests/test_blind_prompt.py` (new): a blind pair and a blind revisit get no mention of the library, `ham recall` or
  `ham read`, and no empty bullet; the planner, a non-blind prover and all verifiers get the exact bullet.

## How it was checked

All through `ham compute run`, on this worktree (d0baa48 plus this change).
- Focused: `python3 -m unittest tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py`:
  19 tests, OK.
- The `quick` check's command: 109 tests, OK (`files/quick.log`).
- The `tests` check's command: 1242 tests, 8 failed (`files/tests.log`). They are the same 8 the hub recorded on attempts 1-3:
  - `test_install_reuse`, 6 tests: `install.sh: joining needs curl` (the cluster image has no curl).
  - `test_team.ServedCode.test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone`: `StopIteration`,
    no project folder found in the test's home. T019's text puts this down to the missing curl and T003's new clone location.
  - `test_join_choice...test_default_folder_is_not_here_and_uses_project_harness_when_taken`: expects the clone location
    from before T003.
- Baseline: I ran those three groups with this change reversed in a copy inside the job. The same 8 tests fail with
  the same errors (`files/baseline-failures.log`).

Not checked: this change together with T019's.

## Worth knowing

- The placeholder is `{{sources}}`, not the task's example `{{library_hint}}`: `tests/test_fences.py` rejects placeholder names
  it does not know, and it is outside this task's scope.

## Anchors

- DID hide the library, ham recall and ham read bullet from blind control prover prompts
- WHERE hamstercule/prompts/_frame.md:63 {{sources}}
- WHERE hamstercule/render.py:139-182 LIBRARY_HINT, prompt
- WHERE tests/test_blind_prompt.py:24-58 LibraryHint
- VERIFY python3 -m unittest tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py
