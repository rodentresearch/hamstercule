# T008: Hide library/INDEX.md and ham recall hints from blind control prover prompts

## What changed

- Replaced the hardcoded `library/INDEX.md` / `ham recall` / `ham read` bullet in `hamstercule/prompts/_frame.md` with `{{sources}}` directly before `- {{metric}}` so no blank line or dangling bullet remains when empty.
- Defined `LIBRARY_HINT` in `hamstercule/render.py` containing the exact previous bullet text and populated `sources` in `render.prompt()` with `""` when `alone` is `True` (`t.role == "prover" and blind(slot)`) and `fill(LIBRARY_HINT, values)` otherwise.
- Added `tests/test_blind_prompt.py` verifying that blind control provers (including blind pair slots and blind revisit slots) omit `library/INDEX.md`, `ham recall`, and `ham read` with no dangling bullet, while non-blind provers, orchestrators, and verifiers retain the exact existing bullet.

## How it was checked

- Ran `ham compute run -- python3 -m unittest -v tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py` (job `J9e7ad1ce0af9` on `pve1-gpu`): 19 tests ran in 32.272s, `OK`.

## Worth knowing

- Reused the existing `{{sources}}` placeholder name in `hamstercule/prompts/_frame.md` because `tests/test_fences.py` rejects unregistered prompt placeholders and `tests/test_fences.py` is outside T008's declared 3-file scope. `body` is rendered before `_frame.md` using `values` without mutation, so role prompts that define `values["sources"]` are unaffected.
- Prior attempts of T008 were sent back only because `tests/test_join_choice.py` failed on the base integration branch `d0baa48d5653` (unrelated to T008; tracked by `T019`).

## Anchors

- DID hide library/INDEX.md, ham recall, and ham read hints from blind control prover prompts
- WHERE hamstercule/prompts/_frame.md:63 {{sources}}
- WHERE hamstercule/render.py:139-183 LIBRARY_HINT, prompt
- WHERE tests/test_blind_prompt.py:24-58 LibraryHint
- VERIFY python3 -m unittest -v tests/test_blind_prompt.py tests/test_prompts.py tests/test_fences.py tests/test_next_blind.py
