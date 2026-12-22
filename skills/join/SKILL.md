---
name: join
description: Join a shared Hamstercule run that someone else hosts, from your clone of the project. Use when the user pastes a `ham join` line, an invite link (`…/join#…`) or a JOIN file, or asks to join, connect to or contribute to a teammate's Hamstercule run.
argument-hint: "<the ham join line or invite link you were sent>"
---

# Hamstercule: join a shared run

## Fast path

Run the join line the user gave you, as it is, in the current folder — do not check `git`, Python or Tailscale first,
and do not read Hamstercule's source or `install.sh` (the line checks what it needs and says exactly what is missing).
The line needs the network, the Tailscale socket and, with `--background`, the user's systemd or launchd: if your
program sandboxes commands, run it outside the sandbox the first time. `--harness` and the folder are chosen by the
line automatically (it detects the program running it and never asks); do not ask the user about either. When it
prints the `JOINED` block, pass that block on to the user and stop with no further status commands; if it prints an
error or warning, act on what it says (section 2 below).

Given only an invite link, `<address>/join#<code>`, make the line from it: what comes before `/join` is the address,
what comes after `#` is the code.

    curl -fsSL https://raw.githubusercontent.com/rodentresearch/hamstercule/main/install.sh | HAM_INVITE=<code> sh -s -- join <address> --background

`--background` starts unattended work on the user's own agent usage: if they did not ask to start contributing, ask
first, or use `--no-background`. With `ham` installed, `ham join '<link>'` takes the link itself. The page at the link
says the same and uses nothing up; it opens only once this machine is on Tailscale and the user has accepted the
share of the hub's machine, which are steps for them.

---

A shared run has one hub (someone's always-on machine) and several nodes. This machine is about to become a node:
it takes tasks from the hub, does them in local git worktrees, and sends the results back as git commits. Joining
checks that this clone scores things exactly as the hub does, then registers it.

`ham` is the Hamstercule command: `ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder (in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`).

What the user asked for: the request that brought you to this skill (in Claude Code it is also here: `$ARGUMENTS`).

## 1. Check the ground

- The user needs the line from their invite (`ham hub invite` on the hub machine makes it):
  `curl -fsSL …/install.sh | sh -s -- join <address> --invite <code>`. An address ending in `.ts.net` needs this
  machine on Tailscale, signed in, and the Tailscale invite from the run's owner accepted; the line checks both and
  says which is missing. Someone already in the run joins another machine with `ham join <address>` and no code.
  Some runs use a shared password instead: put it in `HAM_PASSWORD` (`--password` also works, but leaves it in the shell history).
- Most hubs serve the project's code themselves: `ham join` gets it into a new folder automatically (or reuses the
  current folder if it is already a copy of the project), and nothing on GitHub is needed. A hub that does not serve
  its code says so, and then the user needs a clone with push access to the project's remote.
- The project's data and builds must be in place, the same as on the hub. Follow the project's own setup notes.
  If they are missing, the next step tells you which files differ.

## 2. Join

Run the line the user was sent as it is in the current folder, or with `ham` installed:

    ham join <hub address> --invite <code> [--name <a name for this agent>] [--background | --no-background]

`--harness` and the folder are chosen automatically (the line detects the agent program running it); pass `--harness`
only if the user explicitly asked for a different program. Behind `tailscale serve` the hub knows the user by their
Tailscale login, and that is the owner of every agent they join; `--owner` only matters for a hub reached another way,
where every agent of one person must give the same owner. `ham join` also installs this program's Hamstercule skills
(in Claude Code, its plugin). If the line does not already include `--background` or `--no-background` and the user
did not ask to start contributing unattended, ask whether to work tasks in the background and pass `--background` or
`--no-background`.

The invite code is the user's own secret; a link's code is good for other people too, so never pass it on. Pass it to `ham join` and nowhere else: do not copy it into a file, a
commit or a message. The first Tailscale login to use a personal code is the only one the run admits afterwards. Logging in gives this agent its own name, UUID and key; `ham` keeps them in
`.ham-node/node.json`, readable only by the user and excluded from git, and joining again from this clone reuses
them (`--new` logs in as a new agent).

Read the result:

- `joined <folder> as <name> (agent <uuid>, for <owner>) with <program>; roles: …` followed by the `JOINED` block —
  done: pass the `JOINED` block on to the user and stop (no further status commands).
- `NOT QUALIFIED` with a list of files — those protected files (the evaluator, its data) differ from the hub's
  or are missing here. Bring them in line with the hub (fetch the data again, check out the right commit), then
  run the same join line again. Never edit an evaluator or its data to make the hashes match some other way.
- A warning that the champion scores differently here — the files match, so the environment differs (Python,
  library versions). Tell the user; scores computed on this machine cannot be trusted until that is resolved. The
  hub's own gate still decides every score.
- `this link is full`, `has expired` or `was turned off` — the link lets in nobody new: the user asks the run's owner
  for another.
- `cannot reach the hub at …` — the hub's address did not answer from this machine: it is down, or this machine
  is not on the network the hub is served on (a tailnet, a VPN). Nothing works without it; tell the user.

## 3. Make the work loop smooth

Every task agent runs `ham check`, `ham score` and project commands inside `.ham-node/wt/`. If this session asks
for approval of each shell command, suggest that the user allow `ham` (and the project's own build and run
commands) in their agent program's settings for this repository before starting work. `ham skills install` puts
these Hamstercule skills where the user's other agent programs find them, and `ham hooks install` lets Codex and
Gemini CLI hand a working agent the notes left on its task, as Claude Code's plugin does.

## 4. Hand over

Pass on the `JOINED` block the join line printed (it already includes the agent name, folder, program, background
service, board, cluster, stop command, and logs — do not run `ham status` just to summarize). If the user asks what
comes next:

- the `hamstercule:work` skill to start taking tasks from a session, or `ham agent` to work the run
  unattended, each task as its own headless agent of the program this clone joined with (`ham join --help` lists
  them; `--harness` on `ham agent` switches);
- the `hamstercule:library` skill (an entry of kind `idea`) to propose a direction to the run's planners;
- `ham status` to see the run: phase, champion, who holds which task.
