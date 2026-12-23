## What changed

On Darwin the default headless sandbox now probes /usr/bin/sandbox-exec with a Seatbelt profile and /usr/bin/true. A failed probe refuses launch with macOS guidance. The existing Linux bubblewrap probe and command remain in place.

Both startup checks and agent runs use the new prefix. The profile restricts file writes to the worktree, node-supplied writable paths, harness state, the task cache and temporary files, with exceptions for /dev/null and /dev/tty. It protects pins, guarded settings and scripts. It denies reads under ~/.ssh, ~/.aws, ~/.gnupg and ~/.kube while allowing explicitly selected paths there. Granting a parent directory does not reopen those directories.

## How it was checked

On Linux the command under Anchors ran 13 tests. Twelve passed, including mocked Darwin probing, profile generation, errors, closed-network refusal and existing Linux sandbox tests. The real Seatbelt smoke test skipped because it requires macOS. The local Linux probe returned full. git diff --check passed. The hub runs the full checks.

## Worth knowing

I used a task-local TMPDIR under the cache, falling back to the worktree without a cache. Seatbelt does not supply bubblewrap's private mounts. Other home files remain readable, and settings and helpers that would use private bind mounts on Linux stay read-only. Programs that require writes to those files may fail their startup check. Closed egress refuses to run on macOS because the relay depends on a Linux network namespace. The successful probe display in hamstercule/cli.py still hardcodes bubblewrap and lies outside the two allowed paths. No native macOS launch was verified here.

## Anchors

DID Added the macOS sandbox backend and platform-specific failure guidance.
WHERE hamstercule/drive.py:408 probe_sandbox
WHERE hamstercule/drive.py:579 seatbelt
WHERE hamstercule/drive.py:898 agent_env
VERIFY env -u HAM_ROOT PYTHONPATH=tests python3 -m unittest test_macos_sandbox test_agents.SandboxedAgents test_egress.Member.test_no_namespace_refuses_closed_and_not_log
