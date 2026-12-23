# T002: background service startup health

## What changed

`hamstercule/service.py`
- `start()` with systemd or launchd now watches the service for up to 5 seconds (`STARTUP_WAIT`). If it exits with a
  nonzero code or a signal, it raises an error with the exit status and where the logs are (on launchd also the last
  lines the agent wrote), and takes the plist or unit away again so it does not loop.
- It says "working in the background" only when the service was seen running. An exit with code 0 is reported as
  finished, and a service never seen running as "not seen running".
- `start(sandbox=True)` tries the sandbox first and refuses before it stops, writes or registers anything. A clone that
  joined with `--no-sandbox` (`"sandbox": false` in node.json) is not refused.
- `status()` on launchd reads the pid and last exit from `launchctl print` (or `launchctl list`): a loaded plist with no
  running agent and a nonzero last exit is `active: False`, "crash-looping, last exit code 2".
- `status()` on systemd had the same fault: a unit waiting to restart after a crash is `activating`, which counted as
  active. It is now crash-looping too, and "failed" once systemd has given up.

`tests/test_service_health.py` (new): 10 tests of the above, with the service managers' answers faked.

## How it was checked

- `python3 -m unittest tests/test_service_health.py tests/test_fix_f.py`: 33 tests, OK. `tests/test_join_summary.py`
  passed too, before a last edit that only dropped an unused property from the `systemctl show` call.
- One run of `start()` against a stand-in `launchctl` that really runs the plist's program, here the real `ham agent` in
  a folder that is not properly joined, then again with the sandbox probe set to fail: `files/stub-run.log`.
- **Not checked on a real launchd or systemd**: this machine is Linux and was not booted with systemd. The formats of
  `launchctl print`, `launchctl list` and `systemctl show` are from knowledge of those tools, not from output seen here.
- The whole `quick` check was not run (the hub runs it); it does not include the new test file.

## Worth knowing

- Try it once on a Mac before relying on it: `ham agent --background`, then the same with an agent that fails.
- A healthy start now takes 5 seconds longer. An agent that fails later than that is not caught by `start()`, only by
  `status()`, and only while it is down: between restarts it can be seen running and is then called active.
- A plist left looping by an older version is not removed when a new start is refused for want of a sandbox;
  `ham agent --stop` removes it.
- `tests/test_fix_f.py` `test_switching_to_a_service_stops_the_process_started_before` now needs a working sandbox on the
  machine that runs it, since it starts a systemd service with the sandbox on. It is outside the scope, so left as is.
- The plain background process (no systemd or launchd) is unchanged: it does not restart, so it cannot loop.

## Anchors

DID startup watch, sandbox refusal and truthful status for launchd and systemd services
WHERE hamstercule/service.py:130-170 _systemd_health, _launchd_health
WHERE hamstercule/service.py:229 start
WHERE hamstercule/service.py:384 _state
VERIFY python3 -m unittest tests/test_service_health.py
