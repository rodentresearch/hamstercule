# T220: a change that weakens tests that already existed is marked, and a run can refuse it

## What changed

- **Marking (hamstercule/board.py, `weakens`, called at the end of `touches`)**: when a `do` change is handed in,
  `weakened_tests(ws, base, sub)` diffs the test files (`[board] tests`, default
  `["tests/**", "**/test_*.py", "**/*_test.py", "**/*.test.*", "**/*.spec.*"]`) that existed on its base
  (git status M, D or R with `-M`; a file the change adds is its own and never counted). `test_counts` uses net
  line-based counts per file:
  - asserts removed: `assert`, `self.assert*`, `self.fail*`, `expect(`, `.should`, `t.Error/Fatal`
  - tests removed: `def test_*`, `func Test*`, `it("`/`test("`, `@Test`, `#[test]`
  - tests newly skipped: `@skip*`, `skipIf/Unless`, `pytest.mark.skip*/xfail`, `pytest.skip(`, `self.skipTest(`,
    `it.skip(`, `xit(`, `@Disabled`, `t.Skip*`, `#[ignore]`

  Comment lines are ignored. A skip is put down to a test the same diff adds before an existing one.
  If anything was taken away, the item gets `weakened: [{file, asserts, tests, skipped}]` (like `guarded`), plus
  `weakened_ok` when the report lists each file under `## Tests changed`. A hub note `weakened` names the files and
  counts, and the event `task_weakened` (node, attempt, files, listed, refused) is logged.
- **Refusing (`refused_weakening`, checked at the top of `merge`)**: with `[board] weakened = "refuse"`, a marked
  change whose report does not list the files under `## Tests changed` comes back from `merge` with
  `why = "weakened"`. Both the one-at-a-time path (`judge`) and the merge queue (`batch.chain`) call `merge`, so the
  change is sent back with the reason before any check runs, and batching is unchanged. `record` treats `weakened`
  like `scan`/`nothing`: a hub pitfall ("weakened existing tests") and a bounce. With `"note"` (the default), it is
  checked and lands as today.
- **Visible**: the board line and `ham task show` flags say `weakens tests: tests/x.py (1 assert removed)`, kept
  after landing. `rows()` carries `weakened`. `task_completed` carries `weakened: <files>` for a change that
  landed weakened.
- **ham metrics (hamstercule/metrics.py)**: a new block `weakened_tests(ev)` / `weakened_lines`: landed changes
  that weakened tests, and per program the hand-ins marked, listed, sent back and landed. A task's program is the
  last measured agent run of that node on it; `unknown` without one. `sent_back_why` gains the class
  `weakened_tests`.
- **Config**: both keys are documented in hamstercule/templates/config.toml beside `guarded`, and added to
  `ws.DEFAULTS` (see Worth knowing).

What checks run, batching and guarded handling are unchanged. Adding tests, or editing a test file the change
itself created, is not marked.

## How it was checked

- New test `tests/test_board.py` `Repairs.test_a_change_that_weakens_existing_tests_is_marked_and_refused_unless_its_report_lists_it`.
  It sets up 4 real git changes on a code-only ham/main that has `tests/test_calc.py`:
  - `weak` deletes an assert: it is marked `{asserts: 1}`, gets a note naming `tests/test_calc.py (1 assert
    removed)`, and shows on the board line. With `refuse` it is sent back (bounce 1, reason names
    `## Tests changed`).
  - `listed` makes the same deletion but its report lists it under `## Tests changed`: it lands.
  - `adds` adds a test to the existing file and creates `tests/test_new.py`: it is not marked and lands.
  - `noted` makes the same deletion under the default `note`: it lands.

  `metrics.weakened_tests` then counts 3 marked, 2 landed and 1 refused.
- `ham compute run --heavy -- python3 tests/run.py -j 16 test_board test_board_more test_fix_f test_metrics
  test_gate_review test_stopnote test_team test_handoffs test_rounds`: **244 tests, OK** (`files/tests.log`).
  `test_fix_f.Template` checks that the template's new keys match `ws.DEFAULTS`.
- **Real history**: `files/history.py` ran `weakened_tests` over the last 134 first-parent commits of ham/main
  (from a git bundle shipped with the job, then deleted) (`files/history.log`).
  - The first version marked 8 of the 134. 7 of those were `skipIf`/`skipTest` lines inside tests added in the
    same commit (for example T139's `self.skipTest("no .git…")` in its new `test_landing_commits_are_stamped`).
  - That led to the rule that a skip is put down to a test the same diff adds. After it, **1 of 134** is marked:
    T037, which removed a 25-assert test from tests/test_board.py.
  - Compare the task's "34 of 134 remove lines from tests/": nearly all of those are rewrites, not removals.

## Worth knowing

- **hamstercule/ws.py is outside the declared scope**: one line adds `"tests"` and `"weakened": "note"` to
  `DEFAULTS["board"]`. Without it, `test_fix_f.Template.test_every_setting_named_exists_with_the_default_the_code_uses`
  fails, because every key the template names must be in `ws.DEFAULTS`. board.py still falls back to its own
  `TESTS` list if the key is missing.
- The counts are line-based and net per file. An assert moved from one existing test file to another shows as
  removed from the first. That's fine under `note`, and under `refuse` the agent lists it under `## Tests changed`.
  A whole test file renamed (git `-M`) is compared with what it was.
- "The task's own text or behaviours say a test is to be removed" is established only through the report's
  `## Tests changed` section, which must name each marked file (path or basename). The hub does not read the task
  text for it.
- `weakened` is recomputed at every hand-in, so a rework that restores the tests clears the mark.

## Anchors

DID mark changes that weaken existing test files (board.tests) at hand-in, and refuse them in merge() when board.weakened = refuse unless the report has ## Tests changed
WHERE hamstercule/board.py:1748-1866 TESTS, test_counts, weakened_tests, tests_changed, weakens, refused_weakening
WHERE hamstercule/board.py:2316-2318 merge (refusal before merge-tree; serves judge and batch)
WHERE hamstercule/metrics.py:1181-1216 weakened_tests, weakened_lines
VERIFY ham compute run --heavy -- python3 tests/run.py -j 16 test_board test_fix_f test_metrics
