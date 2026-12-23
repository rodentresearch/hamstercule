## What changed

- New `hamstercule/novelty.py` (standard library only, pure, called by nothing yet). `check_novelty(candidate, archive, threshold=0.95, weights=None)` returns a frozen `NoveltyVerdict` (`novel`, `similarity`, `nearest_id`, `method_scores`, `reason`, `to_dict()`).
- `tokens`: weighted Jaccard over 5-token shingles without comments or whitespace. When both sides are Python, the tokens come from the scope-renamed source, so a renamed copy scores 1.0 on both methods.
- `ast`: weighted Jaccard over each node with its children, plus the whole tree, after renaming variables and arguments by scope and dropping docstrings. It is `None` when either side is not parseable Python; the tokens then decide.
- Unified diffs are compared by added and removed lines; line numbers, context and index lines do not count. `fingerprint(text)` gives a digest of the normalized form, for code or diffs.
- Ties go to the lowest id (numbers before text). A similarity equal to the threshold is a near duplicate.
- New `tests/test_novelty.py`, 25 tests.

## How it was checked

- `python3 tests/run.py -j 4 test_novelty`: 25 tests, OK, on Python 3.13.5. Python 3.11 is not on this machine, so the project's minimum version was not tried. The whole `tests` check was left to the hub.
- This repository's 49 modules against each other: all parsed, highest similarity 0.236. Its last 60 non-merge commits as diffs: highest 0.142, and each scored 1.0 against itself.
- Time: 3.0 s to profile the 49 modules, then 1.2 s for all 49 checks against the other 48.

## Worth knowing

- A tuned constant in a long file is a near duplicate at the default threshold: one number changed in `engine.py` scored 0.9995. An integration that tunes hyperparameters should raise the threshold (1.0 rejects only cosmetic copies) or compare diffs.
- Parsing is most of the cost. An integration should keep `profile(text)` per archive entry; `check_novelty` accepts profiles in place of text.
- Names of module-level functions and classes, attributes, imports and call keywords are kept, so renaming those lowers the score a little.
- In a diff, a rename is seen through only if every changed fragment parses alone; a lone `else:` makes the whole diff compare as written.
- Do not compare stored fingerprints of Python code across Python versions: they depend on `ast.unparse`.

## Anchors

DID added a pure pre-eval novelty module and its tests; not wired into engine.py or ws.py, as the task asked
WHERE hamstercule/novelty.py:440 check_novelty
WHERE hamstercule/novelty.py:330 profile
WHERE hamstercule/novelty.py:111 _Normalize
VERIFY python3 tests/run.py -j 4 test_novelty
