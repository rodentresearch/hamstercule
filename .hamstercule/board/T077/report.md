# T077 — Report tests that pass only on a retry

## What changed

- **`hamstercule/board.py`**
  - Added `FLAKY_MAX_TESTS = 10`, `FLAKY_MAX_NAME = 120`, `_FLAKY_LINE = re.compile(r"^FLAKY \(([1-9]\d*)\): (.+)$", re.M)`, and `flaky_names(output)` to parse distinct test names from `FLAKY (n): ...` summary lines (ignoring zero counts, normalizing `\r\n`/`\r`, collapsing whitespace, escaping control/bidi chars via `messages.terminal`, capping count at 10 and length at 120).
  - Added `note_flaky(hub, name, commit, tasks, res)` and called it from `run_once` when `not base` and the check passed (`ok is True` and not `interrupted`). It reads `res.get("log") or res.get("tail")` before `keep_result` drops `log`, stores the capped list in `res["flaky"]` (without keeping `log` in `_PASSED`), emits a `check_flaky` event (`tasks`, `name`, `commit`, `tests`, plus `task` for a single task or `batch=True` with no `task` key for a batch), and appends a `check-flaky` note under `ws.lock()` on the task thread(s). For a batch, every task's note names the batch and states it is not blamed on any single change. Reused results hit `known_result` in `checked` and never invoke `run_once`, so they are not counted twice. The change still lands.
- **`hamstercule/metrics.py`**
  - Imported `messages` and added `flaky_tests(ev)` and `flaky_lines(f)` (re-applying caps and `messages.terminal`).
  - Wired `out["flaky_tests"] = flaky_tests(ev)` into `compute(ws)` and `flaky_lines(m.get("flaky_tests"))` into `text(m)`, ranking flaky tests most-frequent first (tie-broken by test name) with associated check names and last timestamp.
- **`hamstercule/httpd.py`**
  - Imported `metrics`, exposed `status_json(hub)["flaky"]` (top 20 with `last_minutes`), and rendered a `Flaky tests` card (`id=flaky`) in `status_html(hub)` only when non-empty. All names, checks, counts, and timestamps pass through `esc(...)`.
- **`hamstercule/templates/config.toml`**
  - Documented the `FLAKY (n): name1, name2` summary line interface and hub reporting behavior under `[board.checks]`.
- **`tests/test_flaky_report.py`**
  - Added focused tests covering parsing/capping/escaping (including the T065 `FLAKY (1): ...` line), reading `log` before `keep_result` drops it, preserving `res["flaky"]` while dropping `log` from `_PASSED`, not recounting reused results, ignoring failing checks with `FLAKY` lines, batch reporting without blaming one change, `metrics.compute`/`metrics.text` ranking and escaping, `messages.render` fence defusing, and `httpd.status_json`/`httpd.status_html` rendering and escaping.

## How it was checked

- Cluster job `Je5751ad64f63` (`python3 tests/run.py -j 8 test_flaky_report test_board.Board.test_the_merge_queue_halves_a_failing_batch_instead_of_rerunning_it test_board.Board.test_a_check_whose_machinery_failed_is_rerun_and_twice_waits_in_checking test_http test_hostile_outputs test_metrics`): 61 real tests passed (including all of `test_flaky_report`, `test_http`, `test_hostile_outputs`, and `test_metrics`). The 2 reported errors were wrong class names in the command (`test_board.Board.*` instead of `test_board.Repairs.*`).
- Cluster job `J13ed7ec45b5b` attempted `python3 -m py_compile` before `tests/run.py` and stopped on read-only `hamstercule/__pycache__` (Permission denied).
- Cluster job `J4813661dca26` (`python3 tests/run.py -j 8 test_board.Repairs.test_the_merge_queue_halves_a_failing_batch_instead_of_rerunning_it test_board.Repairs.test_a_check_whose_machinery_failed_is_rerun_and_twice_waits_in_checking test_base_fails test_parallel_queue`): 24 tests in 7s, `OK`.
- Full `tests` suite (`python3 tests/run.py -j 16`) was not run here; the hub runs it at hand-in.

## Anchors

DID Parse passing checks' `FLAKY (n): ...` lines in `run_once` before `keep_result` drops `log`, emit `check_flaky` + `check-flaky` note (batch-attributed when >1 task), and expose most-flaky rankings in `ham metrics` and the status page.
WHERE hamstercule/board.py:2780-2838 flaky_names/note_flaky/run_once
WHERE hamstercule/metrics.py:1184-1223 flaky_tests/flaky_lines
WHERE hamstercule/httpd.py:463-469 status_html
VERIFY python3 tests/run.py -j 8 test_flaky_report test_http test_hostile_outputs test_metrics test_base_fails test_parallel_queue
