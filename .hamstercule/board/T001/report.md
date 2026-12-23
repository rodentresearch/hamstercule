# T001: agents on a Mac run in macOS's own sandbox, and the messages fit the system

On macOS, `ham join --background` and `ham agent` no longer stop with "bubblewrap sandboxes run on Linux only": agents run inside Seatbelt (`/usr/bin/sandbox-exec`) by default. **No Mac was available, so Seatbelt itself has not run these rules yet.** A test reads the rules as Seatbelt does, and every form in them was taken from a published profile. One more test runs them for real, on a Mac only.

## What changed

`hamstercule/drive.py`:

- **`probe_sandbox()`** on macOS runs `true` under the same kind of rules an agent gets and returns `Probe("Seatbelt")`, or says why it cannot (inside another sandbox, program missing, timed out).
- **`sandbox()`** on macOS returns `sandbox-exec -p <rules>`, made by the new `seatbelt()`:
  - **Writes:** the task's worktree, the node's `var/`, the program's own directory, the task's cache, and `/tmp` with the member's own temporary directory. Inside those, git's pins, the program's settings, hooks, plugins and scripts, other projects' transcripts, and every memory stay read-only, as on Linux; so does what the member's own tools would run from the temporary directory (the compile caches of `tsc`, Jest and others).
  - **Reads:** everything but `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.config/gh` and `~/.config/hamstercule`. A `read` path inside one opens only that path. The memory and environment of other processes, where the node's keys are, are closed too.
  - **Acting outside:** `open`, Apple events, launchd, login items, the clipboard, signals, other terminals, Docker's, tmux's, editors' and SSH agents' sockets, and git's keychain helper are refused.
- **Ending an agent** on macOS also ends commands that started a session of their own, as Codex's do.
- **Messages:** `HOW_TO_SANDBOX` and `need_sandbox()` give macOS its own guidance; the Linux text is unchanged. When a program's own sandbox cannot start inside this one, the start-up check says so.
- **Network limits:** `--egress closed` and `--egress log` are refused on macOS, with the reason. The default (`off`) works.

`tests/test_macos_sandbox.py` (new): 18 tests of the probe, the messages, and what the rules let an agent write, read, move, copy and connect to. One runs a whole task through a stand-in `sandbox-exec`.

## How it was checked

All on the cluster; logs and scripts are in `files/`.

| What | Result |
|---|---|
| Linux before and after: every message, and the whole bubblewrap command for each agent program (`same_on_linux.py`) | 72 of 72 answers identical |
| New tests | 17 pass, 1 skipped (needs a Mac) |
| 62 faults put into `drive.py` one at a time (`mutants.py`) | new tests notice all 62 |
| Merged onto the integration branch (`3c9a5f3`, `merged.sh`): the 26 tests that failed the second attempt | all pass |
| Same merge: the new tests and the modules this touches | 185 pass |
| Same merge: the `quick` check | 109 pass |

Three fresh agents reviewed the change; what they found is fixed or listed below. The last one found that no keychain opened inside the sandbox, so Claude Code would have had no login on most Macs. That is fixed from [Apple's source](https://raw.githubusercontent.com/apple-oss-distributions/Security/main/OSX/libsecurity_mds/lib/MDSSession.cpp) and [two](https://github.com/en-dash-consulting/n-dx/pull/1110) [projects](https://github.com/brave/bravebot/pull/1831) that measured it.

The second attempt's failures came from the check's machine (tests run as root, no curl). T019 and T015 have since fixed that on the integration branch. I did not run the whole `tests` check: the hub does.

## Worth knowing

- **First thing to do on a Mac:** run `python3 -m unittest tests/test_macos_sandbox.py` in a terminal of your own. If Claude Code then still says "Not logged in", look at `drive.py:451` first. The two projects opened the whole `mds` folder there; I open only its lock file, because Apple's code writes nothing else that it cannot do without, and the files beside it name plug-ins that other programs load.
- **It is weaker than bubblewrap.** Seatbelt cannot hide files or give an agent private copies. An agent on a Mac can read everything else its member can (tokens in `~/.npmrc` or `~/.netrc`, for example) and shares `/tmp` with other programs. A process it detached completely can outlive its task.
- **Claude Code agents can write the member's own `~/.claude.json` and login keychain.** Claude Code hangs or loses its login without that. So an agent could add an MCP server there that the member's next Claude session would start.
- **An agent can get `gh`'s GitHub token.** `gh` keeps it in the keychain through `/usr/bin/security`, the program Claude Code reads its own login with, so that one cannot be refused. `gh auth login --insecure-storage` keeps the token in `~/.config/gh` instead, in plain text, where agents cannot read it.
- **Not everything runs inside it:** hard links are refused (`git clone --local` and npm 8 need them; plain `git clone`, npm 10 and pnpm do not), and so are `ps` and `swift build`, which starts a sandbox of its own. Bazel 8 and older builds in `/var/tmp`, which is closed: it needs `--output_user_root`.
- **Programs other than Claude Code cannot save to the keychain.** Gemini CLI tries a write there first, so it will probably not find an API key typed into its own dialog (set `GEMINI_API_KEY`), and Cursor may not keep a renewed login. Opening the keychain to them would let their agents write it too.

**Left for other tasks (outside the two files; from reading the code, unless it says tried):**

- **Security, on Linux too:** where a project has a git submodule, an agent can leave a repository in its place whose settings name a program, and the node's own `git diff` then runs that program outside the sandbox (`node.py:2488` and `2490`). Tried in a throw-away repository (`submodule_probe.sh`): it ran, and with `--ignore-submodules=dirty` it did not.
- `--egress log` is accepted and even suggested by the node on a Mac, then refused for every task (`node.py:2284`).
- `ham doctor` says "bubblewrap with Seatbelt" on a Mac (`cli.py:403-405`); `INFO.md:1207` and `README.md:46` still say the sandbox is Linux only.
- Tests that stand in for bubblewrap without naming the system would fail on a Mac: `tests/test_agents.py:265` and `tests/test_egress.py:467, 549, 565, 609, 630, 765, 781`.

Rule forms were taken from [Codex](https://raw.githubusercontent.com/openai/codex/main/codex-rs/sandboxing/src/seatbelt.rs), [Anthropic's sandbox-runtime](https://raw.githubusercontent.com/anthropic-experimental/sandbox-runtime/main/src/sandbox/macos-sandbox-utils.ts), [WebKit](https://raw.githubusercontent.com/WebKit/WebKit/main/Source/WebKit/NetworkProcess/mac/com.apple.WebKit.NetworkProcess.sb.in), [CUPS](https://raw.githubusercontent.com/apple/cups/master/scheduler/process.c), [Agent Safehouse](https://github.com/eugene1g/agent-safehouse), an [operation list for macOS 15](https://bdash.net.nz/posts/sandboxing-on-macos/) and [ClickHouse's loom](https://github.com/ClickHouse/loom/pull/2793), whose tests ran the same rules about other processes on macOS 26.7. Gaps others measured: [copying a parent directory](https://github.com/barelyworkingcode/relay/issues/52), [Apple's tool cache](https://github.com/GregorMcC/loam/pull/76), [login items](https://github.com/craigbalding/safeyolo/pull/1159), [other processes' environments](https://github.com/craigcode/kranz/pull/319).

## Anchors

DID add a Seatbelt sandbox for agents on macOS and system-specific sandbox messages
WHERE hamstercule/drive.py:688-776 seatbelt
WHERE hamstercule/drive.py:438-485 SEATBELT_RULES, KEY_DIRS
WHERE hamstercule/drive.py:498-536 probe_sandbox
VERIFY python3 -m unittest tests/test_macos_sandbox.py
