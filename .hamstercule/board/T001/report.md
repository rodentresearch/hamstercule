## What changed

Headless agents on Darwin now probe /usr/bin/sandbox-exec with a Seatbelt profile and /usr/bin/true. A failed probe stops launch and gives macOS guidance. Linux keeps its bubblewrap probe and command.

The profile permits writes to the worktree, node-supplied writable paths, harness state, task cache, /dev/null and /dev/tty. It protects pins, guarded settings and scripts. Temporary files use a task-local cache directory or the worktree when there is no cache. Reads are generally allowed except for ~/.ssh, ~/.aws, ~/.gnupg and ~/.kube, including resolved symlink targets. A specific read grant can reopen a path inside one of those directories. A grant for the home directory cannot.

## How it was checked

The focused command below returned OK on Linux with 29 passes and one native macOS test skipped. The Linux probe returned full. Mocked Darwin cases exercised the probe, profile, path escaping, credential exceptions, temporary directory and refusal messages. A separate simulated Darwin import verified HOW_TO_SANDBOX contains macOS advice and no Linux package or AppArmor instructions.

The three Cluster cases at the previous failure positions (177, 178 and 180 in local discovery order) passed in separate targeted runs. Logs are in files/focused.log, files/cluster.log and files/cluster-rest.log. The earlier 900-second timeout remains unexplained. The full tests and quick integration checks are left to the hub.

## Worth knowing

Native policy enforcement still needs a macOS host. Seatbelt does not supply Linux private mounts, so harness config and helper paths that normally receive private copies stay read-only. Closed egress is refused on macOS because the relay requires a Linux network namespace. The successful-probe display in hamstercule/cli.py still labels all backends bubblewrap and is outside this task's scope.

## Anchors
DID Added Darwin Seatbelt sandboxing and platform-specific sandbox guidance
WHERE hamstercule/drive.py:409 probe_sandbox
WHERE hamstercule/drive.py:582 seatbelt
WHERE tests/test_macos_sandbox.py:16 Seatbelt
VERIFY python3 tests/run.py -j 2 test_macos_sandbox test_agents.SandboxedAgents test_drive test_service_health
