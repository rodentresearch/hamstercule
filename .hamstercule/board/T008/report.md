# T008: hide the library and recall hints from blind control provers

## What changed

- `hamstercule/prompts/_frame.md`: the hardcoded library bullet is now the placeholder `{{sources}}`, placed directly before `- {{metric}}`.
- `hamstercule/render.py`: the bullet's text moved unchanged to `LIBRARY_HINT`. `prompt` fills the placeholder with it, or with nothing when `alone` is true, so no blank line or empty bullet is left.
- `tests/test_blind_prompt.py` (new): two tests. One runs a round with a blind pair: the blind provers' prompts have none of `library/INDEX.md`, `ham recall`, `ham read`; the planner, the ordinary prover and all three verifiers (two of them on blind slots) have the exact bullet. The other covers a blind revisit slot.

## How it was checked

- `python3 tests/run.py -j 4 test_blind_prompt test_next_blind test_fences test_rounds test_prompts test_fix_e.Placeholders`: 65 tests, OK.
- Putting `LIBRARY_HINT` back into the new `_frame.md` gives the old file exactly, so the frame is unchanged for every other role.
- With the `alone` condition temporarily removed, both new tests fail.
- The full `tests` check and the `quick` check were not run here.

## Worth knowing

- The placeholder is `{{sources}}`, not the suggested `{{library_hint}}`. `tests/test_fences.py` fails on any placeholder name missing from its `PLAIN` list, and that file is outside the declared scope. `{{sources}}` is already listed there as "the harness's own words", which is true of this bullet. The value is set for the frame only; the `{{sources}}` in role prompts is filled separately, before it. Renaming it later takes one entry in `PLAIN`.
- Provers of a whole control round (`round.control`) that are not a blind pair or revisit still get the bullet: `alone` does not cover them, and the task limits the change to `alone`.

## Anchors

DID leave the library/recall bullet out of blind provers' prompts
WHERE hamstercule/render.py:139-144 LIBRARY_HINT
WHERE hamstercule/render.py:181-182 prompt
WHERE hamstercule/prompts/_frame.md:63 {{sources}}
VERIFY python3 tests/run.py test_blind_prompt test_fences
