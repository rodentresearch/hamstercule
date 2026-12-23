---
name: adopt
description: Add Hamstercule to the project in the current repository and start it working - checks found and tried, the task board filled from the project itself, agents taking the work. Use when the user wants to start using Hamstercule (or "add hamstercule", "put agents on this project", "set up a job board") on a project that has no .hamstercule/ yet and is not a score to climb. For a score to optimise, use the hamstercule:setup skill instead.
argument-hint: "[--agents N] [--harness PROGRAM]"
---

# Hamstercule: adopt this project

`ham` is the Hamstercule command: `ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder (in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`). Run everything from the repository's root.

## 1. Before

- It must be a git repository with at least one commit. If it is not, say so and ask before you run
  `git init && git add -A && git commit -m start` for the user.
- If `git status` shows uncommitted work, tell the user that agents start from the last commit and will not see it.
  Do not commit it for them unless they ask.

## 2. Set it up

Run `ham adopt --no-start` (add `--check NAME=COMMAND` for a check the user names, `--link PATH` for an untracked
directory every task needs, such as data). It finds the project's test, lint and typecheck commands, runs each once
the way the hub will (on a clean checkout of the last commit), keeps those that
pass, and turns on the intake: the run's first task is an agent reading the project and putting its overview,
known problems and first tasks on the board.

Show the user what it printed: the checks kept, the ones left out and why, the linked directories. A check left out
fails on the project as it is; tell the user that changes then land with nothing checking them until a check is
added.

## 3. Start it

Ask the user how they want it worked, then do that:

- **On this machine, unattended**: `ham up --agents 2` (add `--harness codex` or another program if that
  is what they use) as a background command, or in a terminal if your program cannot run one in the background. It serves the run on 127.0.0.1 and keeps running, taking each new
  task as it opens, until stopped (`--until-done` stops it once the board is quiet). `ham task list`, `ham library` and `ham status` follow it.
- **From this session**: the `hamstercule:run` skill, which serves it and has each task done by a fresh agent here.
- **With other people**: the `hamstercule:share` skill (`ham hub init`, `ham hub serve`, `ham hub invite`), and
  `ham hub discord <webhook>` if they follow it on Discord.

Tell the user the first thing they will see is the intake task, and then its tasks on the board.
