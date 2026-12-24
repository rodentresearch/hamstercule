# T071: A failed check no longer leaves a lesson that says nothing

## What changed

- **`hamstercule/board.py`** (`record`, `learned`): When a change is sent back because a check failed (`if chk:`), `record` now calls `learned(ws, item_id, item, descriptor(ws, item_id) or {"title": item_id}, now, False)` with no `reason`. The failure reason stays on the task's thread (`sent-back` messages), and help/harm tallying (`library.shown` / `library.tally`) for the lessons the attempt was given stays unchanged, but no empty hub pitfall is added. Send-backs with a reason in words (`nothing`, `scan`, `weakened`, reviewer rejection) and agent-written lessons continue as before. Updated the `learned` docstring and inline comment to match.
- **`hamstercule/library.py`** (`EMPTY_CHECK_LESSON`, `empty_check_lesson`, `pick`): Added a predicate matching only hub-written (`origin.hub`), `pitfall`-tagged lessons whose summary matches the boilerplate check-failure sentence (`The check \`<name>\` failed (exit …|timed out after …) on the change merged onto the integration branch.`). `library.pick` excludes those entries from selection and widens its `recall` fetch by `len(skip)` so they take no place from other lessons. Existing entries are never deleted, and agent-written lessons or hub pitfalls with a reason in words are untouched.
- **`tests/test_empty_lessons.py`**: Added unit tests covering (1) a failed check leaving no lesson while keeping the `sent-back` thread note and `hurt` tally, (2) a `nothing` send-back still leaving a pitfall lesson, and (3) `library.pick` skipping existing hub-written exit and timeout check-failure lessons while keeping agent-written lessons, non-empty hub pitfalls, and all entries intact in the library.
- **`tests/test_handoffs.py`** (outside declared scope; see Worth knowing): Updated `Lessons.test_a_board_task_leaves_lessons_when_it_lands_and_a_pitfall_when_it_is_sent_back` so the first attempt of `a` makes no change (`merge == "nothing"`) instead of failing `tests`, since that test asserted the old hub-written `failed its check \`tests\`` pitfall.
- **`tests/test_newcomer_stream.py`** (outside declared scope; see Worth knowing): Updated `Entries.test_a_pitfall_with_the_title_of_a_newcomers_task` so Alice hands in a no-change submission (`{i: {}}`) instead of `{"write": {"BROKEN": "x\n"}}`, keeping the test focused on withholding a hub-written pitfall created from a newcomer's task.

## Worth knowing

- Two existing tests outside the declared 3-path scope (`tests/test_handoffs.py:254` and `tests/test_newcomer_stream.py:195`) asserted that a failed `tests` check creates a hub-written pitfall lesson. They were minimally updated to trigger a `changed nothing` send-back instead so the `tests` check passes honestly while preserving what each test checks.
- The existing `library.EMPTY_CHECK_LESSON` filter intentionally leaves `origin.hub` empty check-failure lessons in the library untouched (not deleted, not rewritten) and skips them in `library.pick` (used by both `board.py` and `engine.py`).

## How it was checked

Ran the targeted unittest suite via `ham compute run` (job `Jb027bcce3447`, container `localhost/ham-test:py313`):

```sh
python3 -m unittest tests.test_empty_lessons tests.test_handoffs.Lessons tests.test_newcomer_stream.Entries.test_a_pitfall_with_the_title_of_a_newcomers_task tests.test_fix_e.Library.test_an_agent_neither_supersedes_nor_closes_a_lesson_nor_rewrites_the_hubs_pitfall
```

Result: `Ran 8 tests in 3.556s`, `OK`.

The full `tests` check (`python3 tests/run.py -j 16`) was left to the hub as instructed.

## Anchors

DID Stopped failed checks from adding hub pitfall lessons and excluded existing boilerplate check-failure pitfalls from `library.pick`.
WHERE hamstercule/board.py:3062-3064 record
WHERE hamstercule/library.py:938-961 EMPTY_CHECK_LESSON, empty_check_lesson, pick
WHERE tests/test_empty_lessons.py:18-108 EmptyLessons
VERIFY python3 -m unittest tests.test_empty_lessons tests.test_handoffs.Lessons tests.test_newcomer_stream.Entries.test_a_pitfall_with_the_title_of_a_newcomers_task
