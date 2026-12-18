# T203: Claude Code's current usage-limit output pauses the node

## What changed
- `hamstercule/drive.py` `usage_limit`: a failed run (exit code ≠ 0, or last event `is_error` etc., unchanged rule) is
  limited when any event carries `api_error == "usage_limit_reached"`, `error == "rate_limit"` with
  `api_error_status` 429, or a `rate_limit_info` (top level or under `api_error_params`) with `status: "rejected"`
  (new helpers `_limit_marked`, `_rate_limit_infos`), or when the text test matches as before.
- `LIMIT` widened: `usage[ _]limit` (catches `usage_limit_reached`) and `hit your ([\w-]+ ){0,2}limit` ("hit your
  5-hour limit", "hit your weekly limit", still "hit your usage limit").
- Reset time: the last `rate_limit_info.resetsAt` (seconds or ms) first, then the old `limit…|<unix time>` form;
  LIMIT_WAIT cap and 30-minute default unchanged. What the node does with a limit, login detection and other
  programs' detection are untouched.
- `tests/test_agents.py`: `test_claude_codes_structured_usage_limit_is_a_limit_until_its_reset` beside the existing
  usage-limit test: the three events (exit 1 and exit 0 with `is_error: true`) give `until` 1797569400; the result
  event alone gives the 30-min default; ms `resetsAt`; the old `usage limit reached|<time>` form; a successful run
  whose result mentions rate_limit / usage_limit_reached / "hit your weekly limit" is not limited.

## How it was checked
- `ham compute run -- python3 -m unittest tests.test_agents`: Ran 66 tests, OK (includes the existing
  `test_an_account_out_of_usage_is_told_apart_from_a_task_about_rate_limits`).
- On the real logs `T191.do.1.13.json` and `T190.do.1.2.json` (node logs, 9 events, 0 calls), with
  `files/real.py` (PYTHONPATH=.): `usage_limit(events(raw), "", 1, now=1797560000)` → `until` 1797569400; with the
  real clock (past the reset) → now + 1800. Before the change the same call returned None (as the task reported;
  my first job, which accidentally imported a non-worktree copy, also printed None).

## Worth knowing
- A script run as `python3 path/to/script.py` on `ham compute` does not import the worktree's `hamstercule`
  (sys.path[0] is the script's folder); use `PYTHONPATH=.`.

## Anchors
DID recognise Claude Code's structured usage-limit events and take the reset from rate_limit_info.resetsAt
WHERE hamstercule/drive.py:1406-1435 usage_limit
WHERE hamstercule/drive.py:1438-1455 _rate_limit_infos, _limit_marked
WHERE tests/test_agents.py:454 test_claude_codes_structured_usage_limit_is_a_limit_until_its_reset
VERIFY ham compute run -- python3 -m unittest tests.test_agents
