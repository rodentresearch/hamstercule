# T008: blind provers are no longer pointed at the shared library

## What changed

- `hamstercule/prompts/_frame.md`: the hardcoded library bullet is now the placeholder `{{sources}}`.
- `hamstercule/render.py`: `LIBRARY_HINT` holds the same bullet, word for word. `prompt()` fills the placeholder with
  it, or with nothing (no blank line, no empty bullet) when `alone` is true.
- `tests/test_blind_prompt.py` (new): blind-pair and revisit provers get no `library/INDEX.md`, `ham recall` or
  `ham read`; the planner, a non-blind prover and all three verifiers (two of them of blind slots) keep the exact bullet.

This is the earlier attempt's change (93a15764), with one comment reworded.

The placeholder is `{{sources}}`, not the suggested `{{library_hint}}`. I tried `{{library_hint}}`, and
`test_fences` failed: every new placeholder name must be registered in `tests/test_fences.py`, which is out of scope.
`{{sources}}` is already registered there as "the harness's own words", which is true of this bullet too.

## How it was checked

All runs were on the cluster, on this worktree (base d0baa48d).

- `python3 tests/run.py -j 8 test_blind_prompt test_next_blind test_prompts test_fences test_rounds test_codemap`:
  71 tests, OK (`files/tests-focused.log`).
- The same plus the join and install test modules: 89 tests, 7 failed, all in the join and install modules
  (`files/tests.log`).
- I did not run the whole `tests` or `quick` check.

## Worth knowing

**`tests` will probably still fail until T019 lands.** The hub recorded that it fails the same way on d0baa48d without
this change. The 7 failures I saw are not in code this change touches:

- 6 in `test_install_reuse`: `install.sh: joining needs curl` (the test image has no curl).
- 1 in `test_join_choice`: it expects the clone location used before T003.

T019 ("Tests for ham join match its new clone location ..., and pass without curl") is on the board for these and was
in checking when I looked. Fixing them here would be out of scope. If this is sent back for them again, re-run the
check after T019 lands; the change itself needs no rework for them.

A prover in a full control round (`mode: control`, neither a blind pair nor a revisit) is not `alone` in
`render.prompt`, so it still gets the bullet. The task covers only `alone`, so I left that as it is.

## Anchors

DID blind provers' prompts omit the library/recall/read bullet; every other round prompt keeps it verbatim
WHERE hamstercule/render.py:139 LIBRARY_HINT
WHERE hamstercule/render.py:182 prompt
WHERE hamstercule/prompts/_frame.md:63 {{sources}}
VERIFY python3 tests/run.py -j 8 test_blind_prompt test_next_blind test_prompts test_fences
