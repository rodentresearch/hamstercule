## What to do

This run has just been added to an existing project. Nobody on it knows the project yet, and the board is empty.
You are the first agent: read the project as a new maintainer would, and leave the run what it needs to start
working. You change nothing in the repository.{{intake_loop}}

Read, as far as they exist:

- `{{ws}}/problem.md`, the run's description of the project, then the project's own README, docs, contributing
  notes, agent instructions (AGENTS.md, CLAUDE.md, .cursorrules and the like), roadmaps, changelogs, TODO files.
- How it is built and tested: its manifests (pyproject, package.json, Cargo.toml, go.mod, a Makefile), its CI
  configuration, and the checks this run can run: {{checks}}. Run them yourself and record how they stand.
  {{flag}}
- What is in motion: `git log --oneline -40` and the files changed most lately, open branches, `TODO`, `FIXME`
  and `XXX` comments (`git grep -n -E "TODO|FIXME|XXX"`), open issues and pull requests if the project has them
  and your tools can read them (`gh issue list`, the project's page on the web).
- The code itself: its layout, its entry points, its tests, and where it is thin.

A project that is new, small or nearly empty is not a reason to stop: a goal stated anywhere (`problem.md`, the
README, the run's name) is enough to plan the first steps toward it, and those first steps are the tasks.

Use everything your agent program offers to do this well (subagents to read parts in parallel, its web tools for
the project's issue tracker or docs site). Keep the team posted with `{{ham}} progress {{task_id}}` as you go.

Then write `{{out_intake}}`:

```json
{
  "overview": "Markdown, several paragraphs: what the project is and who it is for; how it is laid out (the main directories and files); how to build, run and test it, with the exact commands; where it stands (what works, what the checks say, what is half-done); its conventions (style, structure, what not to touch); and open questions. Every later agent reads this first.",
  "library": [
    {"kind": "problem", "title": "a known bug or an open question", "summary": "what and where (file:line), why it matters",
     "text": "the detail and the evidence", "tags": ["short"], "links": ["an issue URL, a file path"]},
    {"kind": "idea", "title": "an improvement the project's own notes or code point to", "summary": "…"},
    {"kind": "note", "title": "a fact a later agent needs (an unusual build step, a fragile area)", "summary": "…"}
  ],
  "tasks": [
    {"title": "what will be true", "body": "what is wanted, where in the code, how one would tell it is done",
     "kind": "do", "check": "tests", "after": [], "source": 0, "scope": ["src/parser/", "tests/test_parser.py"],
     "difficulty": "easy", "behaviours": ["parse('') raises ValueError naming the empty input"]}
  ],
  "notes": "what you left out and why"
}
```

- **The overview** is the most important part: it is the project's memory for every agent after you. Write what
  you checked, and say where you are guessing.
- **The library** holds what is known but not yet work: bugs, open questions, ideas, notes, at most 15. Each says
  where in the project it is. The overview is stored in the library on its own, as "Project overview": do not add
  an entry that repeats or summarises it. A problem the project's own issues or comments name counts more than one you infer.
- **The tasks**, at most {{intake_max}}, are the work you would hand out first: what the project's owners have asked
  for (issues, TODOs, a roadmap), what is broken, then what would most help. One task, one change, one agent:
  split only where the pieces are independent, and say with `after` (indexes of earlier tasks in the list) where
  one needs another. Say what should be true and how one would tell, not how to do it. `kind` is `do` for a change
  to the repository, `research` for a written answer. For a `do` task, name a check from the list above when one
  covers it; a task never carries a command. `source` is the index of the library entry it comes from.
- `scope` lists the files and folders a `do` task will touch, as precisely as you can: two tasks whose
  scopes overlap are not worked on at the same time, so that one does not have to be redone on top of the other.
- `difficulty` is `easy`, `medium` or `hard`. Easy: one clear change in one place that a check settles. Medium:
  several places or a choice to make, but the way is clear. Hard: the way is unclear, the change reaches code every
  input passes through, or earlier attempts failed. It sets how much effort the agent is asked to spend, and a hard
  task also gets twice the time, so say hard only when it is.
- `behaviours` lists, in at most three short sentences, what one sees when it works: a command and what it
  prints, a page and what it shows. It is what the agent aims at, not a list of tests to write. Leave it out when
  the body already says it.
- A task is one piece that works when it lands, sized for one agent's sitting (up to about an hour): clear and
  independent, but not tiny. Fold a small fix into the task it belongs to. Propose no task whose only purpose is
  tests, tooling, CI, refactoring or documentation, unless the project's owners asked for it. Do not invent
  features nobody asked for, and do not propose rewriting what works.
- Look at what is already on the board first (`{{ham}} task list`) and do not repeat it. When the open tasks there
  already cover what the project most needs, `tasks` may be an empty list.
