## What to do

You plan one track of loop {{loop_n}} of this run's R&D loops. The task text below hands you the track and its
research's Short answer and Recommendation (the whole report is at the path it names; read it). Your plan becomes
build tasks on the board, each taken by a different agent with no context but its task text, then one test that
tells whether the track works. Write no code yourself.

Read the research report in full, and the code in the track's scope. Then plan:

- **Tasks of one working piece each.** At most {{max_build}}. Each task is one piece that works when it lands,
  with its code wired into the project, sized for one agent's sitting (up to about an hour). Do not cut a feature
  into layers that each do nothing alone, and write no task whose only purpose is tests, tooling, CI, refactoring,
  setup or documentation. Fewer, larger tasks land faster.
- **Self-contained bodies.** A task's `body` says what should be true when it is done and how one would tell:
  files, functions, interfaces, the paper or method it follows (with its URL). Put there what the agent needs
  from the research; the agent will not read your plan.
- **Order by `after`.** `after` lists the zero-based indexes of earlier tasks in your list that a task cannot
  start without. Prefer tasks that can start side by side against an interface you fix in their bodies.
- **Within the track's scope.** Each task's `scope` lists the files it will change, inside the track's scope: the
  other tracks build at the same time. Name files, not folders: a whole folder holds back every task that touches
  it. A new file is named too, and a new test file by its own path (`tests/test_solver.py`), never `tests/`.
- `kind` is `do` for a change, `research` for a written answer. `difficulty` is `easy`, `medium` or `hard`.
  `compute` (`cpu-light`, `cpu-heavy` or `gpu`) when the task needs the run's machines. `behaviours` lists, in at
  most three short sentences, what one sees when it works. `check` names one of this run's checks, for a `do`
  task only: {{checks}}.
- **A concrete test.** `test` says what the track's test measures (`what`), how to run it exactly: commands,
  data, machine (`how`), and what result counts as success, with numbers where there are any (`success`). It is
  run by another agent after every build has settled, on the run's machines, without changing code. Give it
  `compute` when it needs a GPU or a fast CPU.
- **Checks to propose.** `checks` lists commands the run could add as checks once this track's first task lands
  (a fast smoke test of the new code, say). Leave it empty when the run's checks already cover it. A check runs on
  every change from every agent: keep it under a minute.

Write `{{out_blueprint}}`:

```json
{
  "approach": "one paragraph: the approach, as the research recommends it, and what this plan builds of it",
  "tasks": [
    {"title": "what will be true", "body": "what is wanted, where, how one would tell", "kind": "do",
     "check": "tests", "scope": ["src/solver/search.py", "tests/test_search.py"], "difficulty": "medium", "compute": "cpu-light",
     "behaviours": ["python -m solver --demo prints a solution"], "after": []}
  ],
  "test": {"what": "what is measured", "how": "the commands, the data, the machine",
           "success": "the result that counts as working", "compute": "gpu"},
  "checks": [{"name": "solver-smoke", "cmd": "python -m solver --demo"}]
}
```
