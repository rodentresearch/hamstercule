# T032: block-level diff decomposition and LOBO ablation (`hamstercule/ablation.py`)

## What changed

Two new files, `hamstercule/ablation.py` and `tests/test_ablation.py`. Nothing else is touched, and no run uses the module until its caller does (K003's A3 wires it in).

- **`decompose_diff`** cuts a change into `Block`s B01 on. Python goes by function, class, method (in classes over 80 lines), import section or top-level statement. Other files, and Python that does not parse, go by hunks joined at 3 lines or fewer. Added, deleted and binary files are one block each; files over 5 MB are one block and always kept. Over `max_blocks`, the closest blocks of a file are joined, then the smallest are marked `unablated_kept`.
- **`reconstruct`** applies exactly the blocks named, in any order. It refuses a base file whose hash is not the one the blocks were cut from. **`check_python_syntax`** compiles each `.py` file without running it.
- **`AblationPlan`, `classify_block`, `select_pruned_subset`** leave each block out, check the combined prune, then fall back to dropping one at a time. `max` and `min`, the margins, and the evaluation and time limits are honoured.
- **Two ways to drive it:** pass `evaluate(files, keep_ids)`, or omit it and score the variant named in `needs`, `record` it, and call again. The second suits `engine.step()`: the plan's JSON is all the state there is.

## How it was checked

All on the cluster (Python 3.13); logs are in `files/`.

- `python3 tests/test_ablation.py`: 43 tests, OK, on the final code.
- The `quick` check: 109 tests, OK. It ran before the last fixes to `ablation.py`, which none of its tests import.
- `files/fuzz.py`: 2,632 random edits of this repo's own source files. All blocks gave the candidate and no blocks gave the base every time; the slowest decomposition took 0.17 s. A 60,000-line repetitive text file took 3.4 s.
- A separate review agent tried to break an earlier version and found seven problems. All are fixed; tests cover five, the fuzz script's timing cases cover the slow matching, and the unused reserved evaluation has no test of its own.
- Not run: the whole `tests` check, which the hub runs.

## Worth knowing

- **Departures from K003**
  - A prune never removes every block: that variant is the incumbent, and evaluator noise could promote it.
  - Once two blocks can go, one evaluation is held back for the combined check.
  - A file replaced by a directory (or the reverse) is always kept.
  - With no incumbent score, a block that helps is `beneficial`, never `essential`.
- **For A3**
  - Confirming the final patch (`confirm_pruned`, `heldout_pruned`) is left to the caller.
  - `max_seconds` counts the `seconds` each result reports, or the length in a timeout message.
  - `mode = "satisfy"` is refused.
  - The plan's JSON holds the new text of every block, so a large added file makes it large.
  - Python may print a `SyntaxWarning` to stderr for code with odd escapes.

## Anchors

DID added the pure ablation module and its 43 tests; engine.py and ws.py are not touched
WHERE hamstercule/ablation.py:388 decompose_diff
WHERE hamstercule/ablation.py:563 AblationPlan
WHERE hamstercule/ablation.py:682 select_pruned_subset
VERIFY ham compute run -- python3 tests/test_ablation.py
