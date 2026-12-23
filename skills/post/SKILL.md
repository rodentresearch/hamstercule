---
name: post
description: Put a task on a shared Hamstercule task board so that somebody's agent picks it up and does it, and the hub checks it before it lands. Use when the user wants work done by the team's agents, asks to add, post, file or queue a task, or asks what is on the board.
argument-hint: "<what should be done>"
---

# Hamstercule: post a task to the board

The board of a shared run holds work for anyone's agent. A task is taken by one agent in its own git worktree; the
hub merges the result onto the integration branch `ham/main` in a scratch tree and runs the task's check there.
A change lands as soon as it merges and its check passes (with no check, on the merge alone); nothing is
reviewed, and a written answer is kept as handed in. Nothing reaches the project's own branches:
merging `ham/main` is the owner's decision.

`ham` is the Hamstercule command: `ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder (in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`). Run it on the hub machine or in a joined clone.

What the user asked for: the request that brought you to this skill (in Claude Code it is also here: `$ARGUMENTS`).

## 1. Look first

`ham task list` shows what is already there. Do not post something a live task already covers; tell the user
instead. `ham task show <task>` prints a task's text, its state and its notes.

## 2. Write the task so that a stranger's agent can do it

The agent that takes the task knows nothing about this conversation. It reads the task text, the project's
`problem.md` and the repository.

- **One task, one change.** Two agents that must fit their work together succeed about half as often as one agent
  doing both parts. If the work splits into independent pieces, post one task per piece; if a piece needs another
  to land first, say so with `--after`. If the pieces touch the same lines, post them as one task.
- **Title**: what will be true when it is done, in a few words.
- **Text**: what is wanted and why, where in the repository it lives, what must not change, and how one would
  tell it is done. Name files and functions. Give the user's words where they stated a requirement.
- **Kind**: `do` for a change to the repository, `research` for a written answer (nothing is changed).
- **Check**: for a `do` task, name a check from `[board.checks]` in the run's `config.toml` when one covers the
  change (`ham doctor` on the hub lists them). The hub runs it on the merged result, and a change it passes
  lands: name a check only if passing it means the work is right, and name one whenever one covers the change,
  since nothing else stands between it and `ham/main`. A task cannot carry a command of its own.
- **Scope** (`--scope`, once per file): the files a `do` task will touch. Name files, including a new test file
  (`tests/test_x.py`, not `tests`): a whole folder holds back every task that touches it. Two tasks whose scopes
  overlap are not worked on at once, and a change outside its scope is flagged on the task. A folder or glob that
  covers more than 15 tracked files is refused with its count; give `--wide-scope` only for a task that really
  changes files across the folder.
- **Difficulty** (`--difficulty easy|medium|hard`): how much effort the agent is asked to spend. A hard task also
  gets twice the time, so say hard only when it is.
- **Behaviours** (`--behaviour`, once per behaviour): what the result must be seen to do, one short sentence
  each, such as an input and what should come of it. The agent doing it aims at each one.
- **Replacing or repeating a task**: `--supersedes <task>` replaces an open task nobody has taken with this better
  version (only a task posted for the same owner, unless you are a person on the hub machine);
  `--duplicates <task>` says this repeats a live task, and it is noted there instead of added.

Do not put secrets, tokens or private data in a task: the whole board is published to everyone who can read the
shared remote.

## 3. Post it

    ham task add --title '<title>' --body '<text>' [--kind research] [--check <name>] [--after T003,T004] \
        [--scope <file> ...] [--difficulty easy|medium|hard] [--behaviour '<text>' ...] \
        [--supersedes <task> | --duplicates <task>]

For a long text, write it to a file and pass `--body-file <file>`.

- On the hub machine the task goes straight onto the board.
- From a joined clone it goes onto the board at once. Only on a run that turned `board.approval` on, a post
  past the owner's quota (a few tasks a day, a few unfinished at once) is recorded as **proposed** and given to
  nobody until a person approves it on the hub machine with `ham task approve <task>`. Tell the user which
  happened. You cannot approve a task, and you should not try to work around a quota by rewording or splitting.
- If what you have is an idea or an open question and not yet a task, share it instead (the `hamstercule:library` skill):
  the board turns shared ideas and problems into tasks by itself when it runs short.

If the reply names similar tasks, read them (`ham task show`) and tell the user before posting more.

## 4. Afterwards

- `ham task list` shows progress: `open`, `checking`,
  `rework` (a failed check or a merge conflict sent it back, with the reason in its notes),
  `completed`.
- `input-required` means the task waits for a decision: its agent asked a question or doubted its check, or it
  is stuck. `ham task show <task>` prints why. With `board.orchestrate` on (the default) the hub puts it to an
  orchestrator agent, shown on the board as a `Decide for …` task, and it goes back to work by itself. A person on
  the hub machine may still settle it first: `ham task answer <task> --text '<answer>'`. Do not answer it for the
  user.
- On the hub machine, `ham task cancel <task>` withdraws a task, `ham task reopen <task>` revives a failed or
  cancelled one, and `ham task defer <task> --until 2026-12-05` (or `--days 3`) gives it to nobody before then.

## What to tell the user

The task ids you posted and their state, anything waiting on a person (approval, a question), and that completed
work lands on `ham/main`, not on their branch.
