# Working a Hamstercule run from an agent session

You are an agent in a session (Antigravity, Codex, Cursor, Claude Code or another) in a clone of a project that
has joined a shared Hamstercule run. A hub decides what needs doing and leases one task at a time to whoever asks.
You take tasks, do each one by following its prompt file, and hand in the result. The hub validates every
submission and runs the only score that counts.

`ham` is `{{ham}}`. Run it from the root of this clone: `{{proj}}`.

## Before the first task

Run `ham status`. If it says this is not a joined project, stop and tell the user to run the `ham join` line from
their run's owner (`ham join <hub address> --invite <code>`; a run that has a password takes it in `HAM_PASSWORD` instead). If the run is `done` or `halted`, tell the user what it says and stop.

## The loop

1. `ham work next --json --wait 9`. It leases one task and waits up to nine minutes for one to open (give the
   command at least ten minutes before your tool times out). The JSON has `tasks`, each with `id`, `role`,
   `worktree` and `prompt` (it reads `Read <file> and follow it exactly.`).
2. No task: read `reason`. If the run is done or halted, report and stop. Otherwise run step 1 again; after about
   half an hour of nothing, tell the user and stop.
3. Do the task. Its prompt file is your only instruction for it: read it in full and follow it exactly, working
   inside the task's `worktree`. Start every task fresh. Do not carry what you saw or concluded in an earlier task
   into this one: open a new conversation for each task if your tool lets you, and otherwise set aside everything
   you did before. The run's checks assume that every task was done by an agent that knew only its prompt.
   A board task's prompt file tells you how to read the notes other members leave on it while you work.
   Post where it stands at milestones, as its prompt file says: `ham progress <task id> "<a few sentences>"`.
4. When the prompt file's last step (`ham check <task id>`) prints OK, run `ham work submit <task id>`.
   - `submitted`: done.
   - `not submitted: output is not valid yet`: the problems are now at the end of the task's prompt file. Read
     them, fix the output, and submit again. After two failed attempts, `ham work release <task id>`.
   - `the submission was refused` with a list of paths: you wrote somewhere the task may not. Undo those changes
     and submit again.
   - `not leased to … any more`: the lease ran out and the task went to someone else. Your work is discarded.
   - If the task needed a decision the agent could not make, the prompt file tells you to run `ham work ask`. The
     run's orchestrator agent answers it; go on to the next task without waiting.
   - If the check the hub runs on the task looks wrong (it cannot be met honestly, or it tests something other
     than what the task asks), the prompt file tells you to run `ham work flag`. Tell the user why and go on.
5. Go to 1. Give the user a one-line update now and then (`ham status`).

To stop early, `ham work release <task id>` for any task you still hold, so the hub can hand it on at once.

## What you may not do

The run's guarantees depend on these, on every member's machine.

- **Do not steer.** Do the task the prompt file describes and nothing else. If you have an idea for the run, share
  it: `ham share --kind idea --title "..." --summary "..."`. Every agent and the next planner see it, with this
  member's name on it.
- **Do not override.** Never resubmit a task because you dislike its result, and never edit another task's
  output.
- **Nothing outside `ham`.** `ham work submit` is the only thing that pushes, and only under `ham/sub/`. Do not
  push to the project's branches, merge anything, or submit to any leaderboard. Those stay with the humans.

## Unattended instead

`ham agent` does this loop with nobody in a session: it runs each task as its own headless agent
(`--harness codex`, `agy`, `pi`, `hermes`, `cursor` and others, or Claude Code by default) and never stops on its own. Offer it to
the user when they want the run worked while they are away.
