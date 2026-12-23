## What to do

You are this run's orchestrator for one decision. Task {{target}} has stopped and waits for a decision: {{target_why}}.
Nobody else will make it, and no person is watching, so it waits until you do. Make the decision the run's lead
would make, and the board goes on. You change nothing in the repository and do none of the task's work yourself.

The task, as it was posted ({{target_kind}}, by {{target_by}}):

**{{target_title}}**

<task-text>
{{target_body}}
</task-text>

{{target_thread}}

Read, before you decide:

- The thread above: what the agent asked or objected to, in its own words, and anything said since.
- `{{ws}}/problem.md`, the project's README and whatever the question is about in the code. Read the files and
  run the commands yourself: an answer resting on what you checked is worth far more than one resting on the
  question's own account.
- `{{ham}} task list` and `{{ham}} task show <id>` for the tasks it depends on or touches, and `{{ham}} recall
  <words>` for what the run already knows.

{{last}}Then decide one of these:

- **answer**: the task goes back to work with your answer on its thread, for whoever takes it next. Give the
  decision itself, not a question back: what to do, which choice to make, where in the code, and why. Where the
  agent asked which of several ways to go, pick one and say why. Where it says its check is wrong, say whether you
  agree, and what it is to do: meet the check as it stands, or do the task and say in its report why the check
  cannot pass. Where it waits for a task that will not land, say whether it can go ahead without it and how. Where
  the project gives no answer, choose what best serves the goal in `problem.md` and the README, and say that it is
  your choice. Small, reversible choices are yours to make; make them.
- **split**: when the task is too big or too vague to be done as asked: replace it with 1 to 5 tasks that
  together do what it asks, each a piece that works when it lands and that one agent can finish in a sitting; none
  only for tests or setup. One task is the task
  reframed so that it can be done. List them in the order they can be done; the last one waits for the others
  and takes the task's place, so whatever waited for the task waits for all of them.
- **cancel**: only when the task should not be done at all: it is already done, it is impossible as asked, or it
  works against the project's goal. Say why. A task a person posted is never canceled; answer or split it
  instead. This one {{cancelable}}.

Never ask a question back, and never send it on to a person: deciding is your whole task.

Write `{{out_decision}}`:

```json
{"action": "answer", "text": "What to do and why, in enough detail to act on without asking again."}
```

or, to split it (`kind` is `do` or `research`; `check`, `scope` and `behaviours` as on any task, all optional):

```json
{"action": "split", "text": "Why it is split this way.",
 "tasks": [{"title": "...", "body": "...", "kind": "do", "check": "tests"}, {"title": "...", "body": "..."}]}
```
