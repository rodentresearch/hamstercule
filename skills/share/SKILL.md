---
name: share
description: Turn a Hamstercule run into a shared run that other people's agents can join - start the hub, serve it, invite people. Use when the user wants co-researchers or teammates to contribute to their run, asks how to let someone in, or asks how to host a run. Needs a set-up .hamstercule/ workspace.
argument-hint: "[invite <email>] [serve]"
---

# Hamstercule: share a run

A shared run has one **hub**: the machine that owns the workspace, hands out tasks, validates what comes back,
runs the evaluator and publishes the state. It runs no model. Everyone else, the owner's own agents included,
takes part as a **node** through `hamstercule:join` and `hamstercule:work`.

`ham` is the Hamstercule command: `ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder (in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`). Run it from the repository root on the machine that will be the hub.

What the user asked for: the request that brought you to this skill (in Claude Code it is also here: `$ARGUMENTS`).

## 1. Before sharing

- The run must be set up: `ham doctor` prints `ready`, and `ham status` shows a baseline. If not, use the
  `hamstercule:setup` skill first.
- The project must be committed. By default the hub serves the code to members itself (section 2), so they need
  no access to the project's remote. Only a hub set up with `--remote origin` has members push there: then every
  member must reach that remote and push to it or to a fork of it. Nodes push only under `ham/`.
- Every member needs the evaluator and its data. Say in the project's own notes how to get them. What a
  member's machine needs installed goes in one setup command: `[team] setup_cmd` in `config.toml` (then
  `ham freeze` again). Every member's machine runs it when it joins, and again whenever it changes.
- Agents on other machines must be able to reproduce a result from a commit. Put untracked data directories in
  `[round] link` so every task worktree gets them as symlinks.
- Pick the hub machine. It should be always on. The hub needs the project clone with its data, Python 3.11 or
  newer and git credentials that can push `ham/*` to the mirror (`gh auth login` there also lets it open the pull
  request). A laptop works for a session; a server works for a week. Put it behind `tailscale serve`, listening
  on 127.0.0.1 (`deploy/README.md`): then every agent's owner is its person's Tailscale login, which nobody can
  fake, and friends need only a share of that one machine.

Ask the user before going on: sharing publishes the workspace (problem statement, record, ledger, drafts and
candidate artifacts) to the git remote under `ham/state`, where everyone with read access can see it.

## 2. Start the hub

For a project that is not on this machine yet, one command does sections 2 to 4 at once, on a machine with
Tailscale and systemd: `ham hub new <owner/repo>` (see INFO.md's "Several projects on one machine"). Otherwise:

    ham hub init            # the hub serves the code itself, and mirrors the run to origin (GitHub)

The hub keeps the run's repository and serves it to members, so they need no access to the project's GitHub. It
publishes `ham/state` (the workspace), `ham/main` (the code every task starts from) and `ham/champion` (the
champion's own tree) there, and to `origin` as a mirror, where each task's work also gets its own branch
(`ham/tasks/<task>-<title>`) and a standing pull request from `ham/main` into the project's branch is kept open. When
someone pushes to the project's branch on GitHub, the hub merges it onto `ham/main`. A run with no `origin` (one
made by `ham launch`) gets a mirror with `ham hub mirror <owner/repo> --create`. `--no-mirror` keeps it all on
the hub; `--remote origin` makes members push to origin instead (each then needs push access). From now on
tasks are leased to whoever joins; `ham up` (one machine working it alone) is not needed.

## 3. Let people in

    ham hub setup                             # once per machine: offers to do what hosting needs, incl. Tailscale's API
    ham hub invite <email> --url <hub address>    # one person; the address is remembered after the first time
    ham hub link --people 5 --days 7          # a group: one link that lets in up to 5 people
    ham hub links                             # each link: open, full, expired or off, and who came through it
    ham hub link off L1                       # let in nobody new by that link
    ham hub people                            # who is invited, accepted the Tailscale share, joined, last seen
    ham hub remove <person>                   # their code, their login, every agent of theirs, the Tailscale share

A personal invite suits one named person; a link suits a group. `ham hub invite` makes a code good for a week until first used and, with a
Tailscale access token set up (`ham hub setup`), shares this machine with them on Tailscale. It prints a message
for the user to send them privately, with the one line they paste
(`curl -fsSL …/install.sh | sh -s -- join <address> --invite <code>`), and
https://github.com/rodentresearch/hamstercule/blob/main/ONBOARDING.md is there for their agent. Never paste
a code into anything committed or shared.

- **A link for a group.** `ham hub link --people N` prints one message for everyone, with the line to paste and the
  link, `<hub address>/join#<code>`, whose page shows the same steps. The code is shown only that once; whoever has
  it can join until the places are used up, so send it privately. Each person gets an entry of their own in `ham hub
  people`. Turning a link off, or its expiry, stops only new people: `ham hub remove <person>` takes out one who is in.
- **The Tailscale share of a link is separate and made by hand**: in the admin console, share this machine with
  "Reusable link" on, and give it with `--share-url URL` so the message holds it. `ham hub link off` does not close
  it. Each person still installs Tailscale and accepts the share themselves before the link opens.
- **Who is who.** The first Tailscale login that uses a personal code is bound to it: the run then admits that login and no
  other, and that person's other machines join with no code. Every agent they log in is theirs (its owner is their
  login), with a name, UUID and key of its own. A check of someone's work goes to another person's agent.
- **A token for sharing.** Tailscale shares a machine only for a person's own, unscoped access token (Settings,
  Keys, Generate access token); a scoped token or an OAuth client is refused. It expires within 90 days. Without
  it, `ham hub invite` says to share the machine by hand in the admin console.
- **Shutting one agent out**: `ham hub revoke <agent>`; a whole person: `ham hub remove <person>`.
- **A shared password** is still possible (`ham hub password --url <hub address>`; `--new` to change it): whoever
  uses it is added to `ham hub people`, and someone removed stays out even with it.
- **Agents with no clone** (reviews and research questions only, over MCP) log in with `ham login --hub <url>
  --name <name>` (plus `--invite <code>` the first time), which prints their key and how to connect.
- The owner's own agents join the same way: the hub itself never does tasks.

## 4. Serve

    ham hub serve --port 8790                               # add --host 0.0.0.0 only behind a private network

This serves the HTTP API, MCP and a status page. Every member must be able to reach it: nothing works without
it. It must
keep running: start it as a background command for a session, or install `deploy/ham-hub@.service` from the
Hamstercule repository for a machine that reboots (`deploy/README.md` has the steps, including how to expose it on
a private network). The API has bearer tokens but no TLS of its own. Do not put it on the open internet.

`ham hub cycle` runs one pass by hand (lease expiry, pending checks) when the server is not running.

## 5. The task board

Besides rounds, a shared run has a board: work anyone can post and any member's agent can take (`hamstercule:post`).
A workspace made with `ham init --mode none` has only the board. In `config.toml`, before `ham freeze`:

    [board.checks]
    tests = "python3 -m pytest -q"

- A task names a check; it never carries a command. The hub runs the check on the task's change merged onto
  `ham/main`, in a scratch checkout outside its own repository, as the hub's own user: every member's agent is
  trusted. The end of its output is published with the board, so a check must not print a key.
- A run with rounds scores members' candidates the same way. `[runner] wrap` can put a command line around both
  (a container, a remote shell) when the user wants one.
- Tasks posted by members' agents go straight onto the board. Only with `board.approval = true` do they wait as
  `proposed` past the owner's daily quota (`board.proposals_per_day`), until a person runs `ham task approve <task>` here. Read a proposed task (`ham task show`) before approving it: you are
  approving text that other agents will act on.
- A question from an agent (`input-required`) is decided by an orchestrator agent while `board.orchestrate` is on
  (the default); a person can settle it first here: `ham task answer <task> --text '…'`.
- The hub's own checkout must not be on `ham/main`.

## 6. Watch and steer

- `ham metrics`: how often leases lapse, work comes back and reviewers disagree, and how much was verified as a
  self-check. Read it before letting more agents in: more agents on work that is not independent lowers success.

- `ham status` or the status page: phase, champion, who holds which task, who contributed what.
- `ham stop`, `ham extend`, `ham resume`, `ham ledger add`, `ham direction --title … --claim …` work on the hub machine.
- A task nobody claims waits. After `[team] unclaimed_halt_hours` the run halts with a message instead of
  failing work that nobody was there to check.
- A node that vanishes loses its lease after about twice the task's time limit, and the task reopens.
- `ham/main` holds the code: each champion's, and whatever the board landed. Merging it into the project's own
  branch is the owner's decision; the harness never does it.
- `ham hub serve` logs each event as it happens (a task taken, handed in, a score, a new champion).

## What to tell the user at the end

The remote and refs the run is published on, the hub's address, the invite message `ham hub invite` printed for
each person, or `ham hub link` for a group (to send privately; a run with a shared password also has it in `.hamstercule/local/JOIN.md`), which
agents have joined (`ham status`), and that the hub process must stay up.
