# Hamstercule: autonomous runs, a plan.md-first loop, hardening and cluster compute

This is the working plan for the next stage of Hamstercule. Agents on a Hamstercule run can read it as their
task list: each milestone lists tasks with an id, a kind, the files in scope, the check that decides them, and
the behaviour that shows they are done. A task marked `[x]` has landed; the commit is named.

Status on 2026-12-01: milestone 1 has landed (`3441900`, `fdeb219`, `c3ae64a`, `36a2831`). Milestones 2 to 5 have landed but for M5.4, the live test on the real cluster, which a person runs; M4 and M5 are tested against a mocked cluster only. `56bd294` (2026-12-01) removed the bwrap sandbox that M1 built: every agent is trusted and runs as its member's user with no permission prompts, and checks, the evaluator and executor jobs run as they are, or inside a `[runner] wrap` someone sets. `1667ea0` (T119, later that day) brought a bwrap sandbox back for members' agents only, on by default (`--no-sandbox` turns it off); checks, the evaluator and executor jobs still run as they are. INFO.md's "The agents' sandbox" says what it does now. The first decision retired M1.10 (the macOS sandbox) and done criteria 2 and 3 as written; the notes on M1's tasks say what of each is gone.

## Goal & Non-Goals

**Goals**

1. **No person in the loop by default.** A run starts from a prompt of two to four sentences and works to its
   done criteria with no approvals, no terminal prompts, no task that waits forever for a person, and no agent
   that asks a person a question. A person can still step in at any time (`ham task answer`, `ham stop`).
2. **plan.md first.** Before any application code is written, a `plan.md` in the shape of this file (and a
   machine-readable `.hamstercule/plan.json`) is on `ham/main`: written by a planning agent from the prompt, or
   read from the repository when one is already there. It is kept up to date as milestones land.
3. **Hardening.** No member's agent program ever stops to ask its user for permission, and the hub limits what
   members send it (M1.15 to M1.19). (Changed by `56bd294`: this goal also said that code written by members'
   agents (checks, evaluators, agents in the sandbox) cannot reach the hub's secrets or the member's credentials
   and cannot plant something a later session loads. The sandbox that did that was removed: every agent is trusted. `1667ea0` runs members' agents in a new one by
   default; what the hub and the executors run is still not in any.)
4. **Cluster compute.** A hub on an always-on machine sends GPU training, GPU evaluations and heavy CPU work to
   machines that have the hardware, without overloading two guests that share one physical host.

**Non-goals**

- Splitting `cli.py`, `board.py` or `hub.py` into smaller modules (decided against on 2026-11-30).
- Free chat between working agents. Agents exchange state changes, task notes and library entries.
- New dependencies. The hub, the broker and the executor stay Python standard library only.
- Running anything for a member that the member has not agreed to: see the open decision under M2.4.

## Architecture & Key Decisions

**Machines.** One physical host runs the hub guest and one GPU guest; a second runs a fast CPU guest and a
second GPU guest. Members' laptops join over Tailscale.

| Guest | Physical host | Hardware | Role |
|---|---|---|---|
| `pve1-cpu` (VM) | pve1 | shares a 12-core / 24-thread CPU, 32 GB RAM | always-on hub (`ham-hub@*`), `ham-index`, compute broker; light checks only |
| `pve1-gpu` (LXC) | pve1 | RTX 3080 10 GB, sm_86, 22.2 TFLOPS fp32 | GPU executor; small GPU jobs and evaluations |
| `pve2-cpu` (VM) | pve2 | 20 cores, about 1.8x pve1's memory bandwidth | heavy CPU executor; headless worker agents |
| `pve2-gpu` (LXC) | pve2 | RTX 5070 12 GB, sm_120, 26.3 TFLOPS fp32 | GPU executor; large-VRAM and long training jobs |

Both physical hosts have about 31 GB of usable RAM: the guests on one host together stay under 26 GB, and the
hub keeps 4 GB and 4 cores to itself.

**Key decisions**

- **The hub is the only scheduler.** Tasks, leases, checks and the merge queue stay in the hub. The compute
  broker places jobs on executors; it never decides what work exists.
- **Every agent is trusted** (`56bd294`, 2026-12-01), and members' agents run in a sandbox all the same, unless
  told `--no-sandbox` (`1667ea0`, the same day). Each agent runs as its member's user with its program's
  own flag for no permission prompts (Claude Code and Antigravity `--dangerously-skip-permissions`, Codex
  `--dangerously-bypass-approvals-and-sandbox`, ...). Checks, the evaluator and executor jobs run as they are,
  or inside a `[runner] wrap` someone sets (a container, a remote shell). This replaced two decisions, kept here
  struck as the record of what M1 built:
  - ~~**One sandbox line for every piece of members' code the hub runs.** Checks and the evaluator both run in
    `[runner] wrap` with `{tmp}/home` as their only writable scratch, `{hide}` (the run's `local/` directory
    shown empty, the checkout's `.git` read-only) and no network. A hub with no wrap runs no check and scores no
    candidate. Executors run the same line, adapted to the host (see M1.9).~~ Removed by `56bd294`.
  - ~~**Agents get what their program needs, nothing else.** Inside the sandbox an agent sees its task's worktree,
    its program's own directory (with everything a later session loads made read-only), and the environment
    variables its program reads. A member's cloud credentials pass only when the program is configured to reach
    its model through that cloud.~~ Removed by `56bd294`; `1667ea0` does much the same again (INFO.md, "The agents' sandbox").
- **plan.json is what the hub reads; plan.md is what people and agents read.** The hub never parses prose to
  create tasks.
- **Autonomy has guardrails.** With no person in the loop, flood limits (`board.proposals_per_day`,
  `board.max_open`) stay on, and an orchestrator agent decides what used to wait for a person
  (`board.orchestrate`, already on `main` since `b304872`).

**The loop**

```mermaid
flowchart LR
    P["Prompt, or a repository<br/>with plan.md"] --> B{"plan.md<br/>on ham/main?"}
    B -- "No" --> A["plan_architect task<br/>writes plan.md + plan.json<br/>(no application code)"]
    B -- "Yes" --> I["plan_ingest task<br/>reads milestones and tasks"]
    A --> L["plan.md lands on ham/main;<br/>bootstrap checks registered"]
    L --> Q["Board seeded from plan.json"]
    I --> Q
    Q --> W["Trusted workers, no prompts<br/>(+ compute broker for GPU/CPU jobs)"]
    W --> C["Check (in [runner] wrap if set)<br/>+ review where no check vouches"]
    C -- "pass" --> M["Lands on ham/main"]
    C -- "fail / stuck" --> O["Orchestrator: answer,<br/>split or cancel the task"]
    O --> W
    M --> S["plan_sync task: tick off plan.md,<br/>post the next milestone's tasks"]
    S -- "milestones left" --> W
    S -- "done criteria met" --> D["final_verify task,<br/>then idle"]
```

## Compute & Verification Strategy

- **Checks.** `tests = "python3 tests/run.py"` runs the whole suite (about 460 tests, under two minutes on eight
  workers). Every task below names the test file that proves it; a task adds its tests to that file.
- **Live runs.** A change to a harness's flags or to `drive.agent_env` is also run live once, with one real
  agent program, before it is called done (the unit tests cannot show that a program still logs in and writes
  its transcripts). (The sandbox tests, which needed a working `bwrap`, were removed with the sandbox in `56bd294`.)
- **Compute tags.** A task or check may say `compute = "cpu-light" | "cpu-heavy" | "gpu"` and `vram_gb = N`.
  Until M4 lands every task is `cpu-light` and runs where it is taken.
- **Cluster tests** (M4) run against a mocked inventory of the four guests; M5 adds one live smoke test on the
  real cluster, run by a person on the hub machine.

## Milestones

Each task is one line: `- [ ] **id** what · kind · scope · check · behaviours`. `kind` is `do` (a change) or
`research` (an answer). `deps` names tasks that must land first.

### M1: Hardening and agents that never ask for permission

Critical and high findings first; these landed in `3441900`, with tests in `tests/test_security.py`,
`tests/test_progress.py` and `tests/test_agents.py`. `56bd294` later removed the sandbox these tasks built; the
"removed by `56bd294`" notes below say what of each is gone. The rest stands.

- [x] **M1.1** A board check's output is read from the file the hub opened, and the sandbox line gives the
  check only `{tmp}/home` · do · `board.py`, `adopt.py` · tests · a check that swaps its output for a link to a
  secret publishes only what it printed (removed by `56bd294`: the sandbox line; a check's output is still read from the file the hub opened) · `3441900`
- [x] **M1.2** `{hide}` in `[runner] wrap`: `local/` empty and `.git` read-only for checks and evaluators; held-out
  and final evaluators still read the person's data in `local/` · do · `gate.py`, `board.py`, `adopt.py` · tests
  · an evaluator in the sandbox reads no secret and writes no hook (removed by `56bd294`: `{hide}` is gone) · `3441900`
- [x] **M1.3** A hub scores no candidate without a wrap; `ham doctor` prints the sandbox line · do · `gate.py`,
  `hub.py`, `cli.py` · tests (removed by `56bd294`: with no wrap a hub runs and scores as it is, and `ham doctor` prints no sandbox line) · `3441900`
- [x] **M1.4** Sandboxed agents get cloud credentials only when their program uses that cloud, and never the
  run's join secrets (`HAM_PASSWORD`, `HAM_INVITE`, `HAM_KEY`) · do · `drive.py` · tests (removed by `56bd294`: an agent gets the node's environment) · `3441900`
- [x] **M1.5** Claude Code's `rules/` guarded; `projects/` read-only but for the task's own transcript folder,
  whose `memory/` stays read-only; Antigravity's `trustedFolders.json` and `~/.gemini/antigravity` guarded · do
  · `drive.py` · tests, plus one live `claude -p` in the sandbox (done; removed by `56bd294` with the sandbox) · `3441900`
- [x] **M1.6** An agent refused calls it needed, on any task, is handed back with the hub's backoff and counts
  toward `max_expiries` · do · `node.py`, `hub.py` · tests · `3441900`
- [x] **M1.7** Already on `main` before this plan: the Tailscale login header is believed only with
  `--trust-tailscale-headers` or `team.trust_tailscale_headers`; secrets can come from `HAM_PASSWORD`,
  `HAM_INVITE`, `HAM_KEY` instead of the command line; `drive.hold` never creates an ambiguous name like
  `config`; `ham adopt` sandboxes checks by default (that last part removed by `56bd294`).
- [x] **M1.8** Sandbox probe: replace each `shutil.which("bwrap")` with `drive.probe_sandbox()`, which tries the
  full line, then a line without `--proc /proc` and without `--unshare-pid` for unprivileged LXC guests
  (LXCFS), and reports which one this machine gets · do · `drive.py`, `service.py`, `adopt.py`, `cli.py` ·
  tests · `ham doctor` names the level; an LXC guest runs agents in the reduced line instead of none (removed by `56bd294`: no sandbox, no probe) · `fdeb219`
- [x] **M1.9** GPU devices for the sandbox: `--dev-bind` the `/dev/nvidia*` devices only for a task or job
  tagged `compute = "gpu"` · do · `drive.py`, `adopt.py` · deps M1.8 · tests · `nvidia-smi` works inside, and a
  CPU task sees no GPU device (removed by `56bd294` with the sandbox) · `fdeb219`
- ~~**M1.10** macOS sandbox: `sandbox_macos.py` writes a per-task Seatbelt profile for `sandbox-exec` that
  allows writes only to the worktree, the task's var directory and `/tmp`, and denies reads of `~/.ssh`,
  `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.config/gh`, `~/.config/hamstercule` and the keychains · do ·
  `sandbox_macos.py` (new), `drive.py` · tests (profile text; live run on a Mac by a person)~~ Retired, never
  built: `56bd294` decided Hamstercule has no sandbox on any platform.
- [x] **M1.11** Refuse `claude --permission-mode bypassPermissions` as root with an error that says to run as a
  non-root user · do · `drive.py`, `node.py` · tests · `fdeb219`
- [x] **M1.12** Per-task caches: a task's agent writes to its own cache directory, over a read-only shared one,
  so one task cannot leave something in a cache another task runs · do · `drive.py` · tests (as built: each task has caches of its own, reused by its later attempts and removed after three unused days; no shared layer, since nothing trusted fills one; removed by `56bd294` with the sandbox) · `fdeb219`
- [x] **M1.13** Verify each harness's unattended flags against the program's current docs and fix what is
  wrong (start with copilot's `--sandbox` handling in `strip` and hermes's `always_runs`) · research, then do ·
  `drive.py` · tests · one finding per program in the library (as built: findings are recorded beside each program in `drive.HARNESSES`, not in a run's library) · `c3ae64a`
- [x] **M1.14** Refusal parsing for the programs that have none yet (`drive.denials`, `stream.on_agy`) · do ·
  `drive.py`, `stream.py` · tests · `c3ae64a`
- [x] **M1.15** Untrusted text stays fenced: task titles, rework objections, a check's tail, MCP file reads and
  `ham fetch` output reach agents inside markers, and a poster's "must" sentences stay in the task text instead
  of the hub's own Must / Must-not block · do · `render.py`, `board.py`, `mcp.py`, `prompts/` · tests · `36a2831`
- [x] **M1.16** Hub request limits: a per-owner byte quota and garbage collection for blobs, a maximum push size,
  and a per-member limit on concurrent requests · do · `httpd.py`, `hub.py` · tests · `36a2831`
- [x] **M1.17** Logins: verify `team.token_days` on every path that issues a token, add a token refresh for
  standing nodes, make invite codes single-use, and match people case-insensitively in `remove_person` · do ·
  `hub.py`, `httpd.py`, `cli.py` · tests (as built: an invite used with a Tailscale login stays bound to that login; one used without a login is spent) · `fdeb219`
- [x] **M1.18** Submission paths: compare `.git` and `.hamstercule` case-insensitively in `Hub.scan` (a hub on a
  case-insensitive filesystem) · do · `hub.py` · tests · `fdeb219`
- [x] **M1.19** Loopback trust: with `trust_tailscale_headers` on, any program on the hub machine can claim to be
  any member. Add a shared secret between the proxy and the hub (or a Unix socket), and have `ham doctor` warn
  when agents run on the hub machine with header trust on · do · `httpd.py`, `hubs.py`, `cli.py`,
  `deploy/ham-hub@.service` · tests (as built: on Linux the hub believes the header only from a connection whose socket belongs to tailscaled's user, read from /proc/net/tcp; `tailscale serve` to a Unix socket needs root) · `c3ae64a`

### M2: No person in the loop

- [x] **M2.1** `[autonomy]` section: `mode = "full" | "supervised"` (default `full`), with the settings below ·
  do · `ws.py`, `templates/config.toml` · tests (`tests/test_autonomy.py`) (tests went into existing files, not a new `tests/test_autonomy.py`: see the commit) · `e8fb37b`
- [x] **M2.2** Past `board.steer_max` the orchestrator splits the task into smaller ones, reframes it, or cancels
  it with a library note, instead of leaving it in input-required · do · `board.py`,
  `prompts/board_steer.md` · deps M2.1 · tests · no item stays in input-required in `full` mode (as built: the last decision is `split`, 1 to 5 tasks, one being the task reframed, or `cancel`; a task still stuck after it is canceled by the hub and kept in the library as an open problem) · `e8fb37b`
- [x] **M2.3** Strict review falls back: a reviewer must be online (seen in the last
  `review_online_window_seconds`, 180), not merely hold an unexpired token; with no other owner online for
  `review_fallback_minutes` (15), a fresh-context review is allowed, preferring another model family, and
  recorded as `self_check` · do · `hub.py` · deps M2.1 · tests (as built: the 15-minute wait applies only when other owners hold keys but none is online; with no other owner at all the review goes at once, as before. The family preference is the existing wait for another family) · `e8fb37b`
- [x] **M2.4** No terminal prompts in headless flows: `HAM_NO_ASK=1` / `--non-interactive` for `ham join
  --background` and `ham up`. **Open decision for the owner:** today `ham join` asks y/N before running
  `team.setup_cmd` (decided 2026-11-30). Running it automatically inside the sandbox (since removed) is proposed; until the
  owner decides, a headless join skips it and says so · do · `node.py`, `cli.py` · tests (decided 2026-11-30: a join that asks nothing skips `team.setup_cmd` and says how to run it. `ham join --non-interactive`; `--background` implies it. `ham up` asks nothing already and gets no flag) · `e8fb37b`
- [x] **M2.5** Rounds never halt for a person in `full` mode: an unclaimed round task is logged and announced; a
  planner that writes an invalid plan gets the schema error back and two more tries before the round closes;
  a held-back candidate gets a research task, preferring another model family · do · `engine.py`, `hub.py` ·
  deps M2.1 · tests · `e8fb37b`
- [x] **M2.6** Library trust tier `verified`: a finding that passed review by another model family, or a lesson
  with `helped >= 3` and `hurt == 0`, reaches `AGENTS.md` beside `confirmed` entries, fenced with where it came
  from · do · `library.py`, `instructions.py` · tests (not tied to `autonomy.mode`) · `e8fb37b`
- [x] **M2.7** Prompts and skills never tell an agent to ask or wait for a person; `skills/work` and
  `skills/run` hand tasks to the sandboxed `ham agent` runner · do · `prompts/`, `skills/` · tests
  (`tests/test_prompts.py`; the runner is no longer sandboxed since `56bd294`) · `e8fb37b`

### M3: plan.md first

- [x] **M3.1** `hamstercule/plan.py`: read and validate a plan.md with these five sections and its task lines;
  write and read `.hamstercule/plan.json` · do · `plan.py` (new) · tests (`tests/test_plan_loop.py`) · this file
  validates (as built: the plan tasks write plan.md only, and the hub derives plan.json from its task lines, so the two never disagree; the test went into `tests/test_board.py`) · `a2ffb82`
- [x] **M3.2** Prompts `plan_architect.md` (from a prompt, grounded in the repository; no application code),
  `plan_ingest.md` (from an existing plan.md) and `plan_sync.md` (tick off what landed, record changes of
  design, expand the next milestone) · do · `prompts/` · deps M3.1 · tests (as built: also `plan_final.md`, the final audit) · `a2ffb82`
- [x] **M3.3** `ham launch [PATH] --prompt "..."`: an empty directory gets `git init` and a first commit; a
  repository with no plan.md gets a `plan_architect` task; one with plan.md gets `plan_ingest` · do · `cli.py`,
  `adopt.py`, `hubs.py` · deps M3.2 · tests (as built: in `cli.py` and `adopt.py`; `hubs.py` needed no change) · `a2ffb82`
- [x] **M3.4** Board phases `planning → active → verifying → completed`: while planning, only plan tasks are
  handed out; no `do` task starts before plan.md is on `ham/main` · do · `board.py`, `hub.py` · deps M3.1 · tests · `a2ffb82`
- [x] **M3.5** Bootstrap: a new project's first milestone sets up its skeleton and tests; once that lands, the hub
  tries the new check in its sandbox (since `56bd294`, as it is or in its wrap) and registers it in `[board.checks]` · do · `adopt.py`, `board.py` · deps
  M3.4 · tests (as built: the checks are the `- check: name = command` lines of the plan's Compute & Verification Strategy, tried in the hub's slow work after the first milestone) · `a2ffb82`
- [x] **M3.6** `plan_sync` runs when a milestone's tasks are all done, when ready tasks fall below
  `board.min_ready`, or when a round closes; when every milestone and done criterion is ticked, a
  `final_verify` task audits the run against plan.md and the board moves to `completed` · do · `board.py`,
  `hub.py` · deps M3.2, M3.4 · tests (as built: a sync runs when the milestone's tasks are all settled; a milestone a sync leaves open is closed so the plan moves on. The `board.min_ready` and round-close triggers were left out: neither says a milestone is over) · `a2ffb82`

### M4: Cluster compute

- [x] **M4.1** `hamstercule/compute.py`: the inventory (`cluster.toml` on the hub machine), live telemetry from
  each executor every 15 s (free VRAM, GPU use and temperature, load, free RAM, running jobs), and placement ·
  do · `compute.py` (new) · tests (`tests/test_compute_cluster.py`) (as built: executors pull: they beat every 15 s with their telemetry and are answered with jobs to start and stop; the inventory is `local/cluster.toml`, or `~/.config/hamstercule/cluster.toml`) · `6e33d5f`
- [x] **M4.2** Placement rules: a GPU job needs enough VRAM, the right CUDA arch if named, a GPU below its
  temperature limit and a free slot; small GPU jobs (≤ 8 GB, not heavy) prefer the 10 GB card to keep the 12 GB
  card free; heavy or > 10 GB or sm_120 jobs prefer the 12 GB card; heavy CPU jobs prefer `pve2-cpu` and never
  the hub's guest; priority is merge-queue checks and evaluations, then verification, then training, then
  speculative work · do · `compute.py` · deps M4.1 · tests · `6e33d5f`
- [x] **M4.3** Host guard: the guests on one physical host never reserve more than its usable RAM together, and
  with `mutual_exclude_heavy` a GPU job and a heavy CPU job never run on the same host at once · do ·
  `compute.py` · deps M4.1 · tests (also each guest's own RAM; as built: a heavy CPU job always has its host to
  itself, and the setting is not read) · `6e33d5f`
- [x] **M4.4** `hamstercule/executor.py` (`ham executor serve`): fetches the commit from the hub, makes a scratch
  worktree with the run's linked data, runs the command in the sandbox line for its host (M1.8, M1.9; since `56bd294`, as it is) with no
  network unless the job allows it (as built: a job always has the network), kills the process group on timeout or cancel, streams the log and uploads
  declared outputs as blobs · do · `executor.py` (new) · deps M1.8, M1.9 · tests (as built: a job's files reach the executor as a tar the hub keeps as a blob, not a git fetch; outputs come back as blobs of at most `team.max_file_mb` each) · `6e33d5f`
- [x] **M4.5** Hub API: `POST /v1/compute/jobs` (a member holding a lease), `GET /v1/compute/jobs/<id>` and
  `/logs`, `POST /v1/compute/jobs/<id>/cancel` (also when the lease ends), `GET /v1/compute/status` · do ·
  `httpd.py`, `hub.py` · deps M4.1 · tests (as built: also `POST /v1/compute/beat` and `/v1/compute/jobs/<id>/log` for executors; a job whose lease ended is stopped at the next beat, within 15 s) · `6e33d5f`
- [x] **M4.6** `ham compute run --gpu [--vram N] [--heavy] [--timeout S] [--out DIR] -- <cmd>` pushes the
  worktree to a job branch, waits, streams the log and brings `--out` back; MCP `compute_run`; `ham compute
  status` · do · `cli.py`, `mcp.py`, `node.py` · deps M4.5 · tests (as built: no job branch: an agent in the sandbox (removed by `56bd294`) could not commit, so the worktree goes up as a tar; MCP `compute_run` runs on the task's own commit, and `compute_job` follows it) · `6e33d5f`
- [x] **M4.7** Structured checks and evaluator offload: `[board.checks] name = { cmd = "...", compute = "gpu",
  vram_gb = 6, timeout = 600 }` and `[eval] compute = "gpu"` go to the broker; plain string checks run as today
  · do · `board.py`, `gate.py`, `ws.py` · deps M4.5 · tests (held-out and final evaluators, which read `local/`, always run on the hub) · `6e33d5f`
- [x] **M4.8** Nodes report their hardware on register and their load on heartbeat; tasks tagged `gpu` prefer a
  node with a matching local GPU while one is free and fall back to remote compute after
  `team.spread_seconds`; `cpu-heavy` prefers the fastest CPU node · do · `hub.py`, `node.py` · deps M4.1 · tests (as built: the fallback is the task's agent running `ham compute run`, which its prompt then explains) · `6e33d5f`

### M5: Deployment and visibility

- [x] **M5.1** `deploy/ham-broker.service` (hub machine, loopback only) and `deploy/ham-executor.service` (the
  three executors, as a non-root `ham` user with access to the GPU devices) · do · `deploy/` · deps M4.4 (as built: no `ham-broker.service`: the hub places jobs itself, so only `deploy/ham-executor.service`, a system service under the user `ham` in the `video` and `render` groups) · `173ae4f`
- [x] **M5.2** `deploy/proxmox-cluster-setup.sh`: idempotent; makes the `ham` user, checks the NVIDIA driver,
  CUDA and the sandbox probe (dropped by `56bd294`) on each GPU guest, makes the executors' tokens, writes `cluster.toml`, enables the
  services, ends with `ham cluster doctor` · do · `deploy/` · deps M5.1 (as built: `hub`, `executor` and `doctor` steps; keys come from `ham cluster keys`, which writes each executor's agent id into cluster.toml; it checks rather than installs the NVIDIA driver) · `173ae4f`
- [x] **M5.3** A cluster panel on the hub's status page and the index (each guest's VRAM, temperature, load and
  jobs) and plan.md progress; milestone notices to Discord · do · `web.py`, `hubs.py`, `discord.py` · deps M4.1,
  M3.6 (as built: the plan's phase and milestones and a cluster table on the status page, the plan's phase and executors online on the index; plan and milestone events, a split task and a registered check go to Discord) · `173ae4f`
- [ ] **M5.4** Live smoke test, run by a person: `ham cluster doctor` from the hub machine, then one CUDA job
  from a laptop through the hub to each GPU guest · research · deps M5.2 (the steps are in `deploy/README.md`, "A first live test")

## Done Criteria

- [ ] `python3 tests/run.py` passes on `main`, including `tests/test_security.py` and `tests/test_compute_cluster.py`.
- ~~A check or evaluator in the hub's sandbox cannot read anything in the run's `local/` directory or any home
  directory, cannot write to `.git`, and cannot change what the hub publishes as its output.~~ Retired by
  `56bd294`: checks and the evaluator run as they are, or in a `[runner] wrap` someone sets.
- [ ] An agent of each tested program (Claude Code, Codex, Antigravity) works a board task with no permission
  prompt. (Changed by `56bd294`: this criterion also asked for a sandboxed agent that cannot write anything a
  later session of its program, or of the member's own sessions, loads; with no sandbox that part is retired.)
- [ ] From an empty directory and a three-sentence prompt, `ham launch` lands a plan.md, builds the first
  milestone with no person acting, and ticks it off in plan.md.
- [ ] From a repository that already has plan.md, `ham launch` starts the first milestone's tasks without a
  planning task.
- [ ] In `autonomy.mode = "full"`, no task stays in input-required and no round halts for a person.
- [ ] On the cluster, a GPU check runs on a GPU guest and its result lands on the board; a GPU job and a heavy
  CPU job are never placed on the same physical host at once.
