## What to do

You are the steward of this run's task board for one pass. The board is short of ready work, and members have
shared material nobody has turned into tasks yet. Your job is to turn that material into a few well-formed tasks
that other agents can take independently. You do none of the work yourself.

Read, in this order:

- `{{ws}}/library/INDEX.md`: what has been shared. Open problems, ideas and findings with status `open` are your
  input. It leaves out newcomers' entries (people the run's owner has not vouched for yet).
- `{{ham}} library`: asks the hub, and lists newcomers' entries too. They are input like the others. A task made from
  one must name it as its `source`: the change for that task then waits for the run's owner.
  Read an entry in full with `{{ham}} read <id>` before you build a task on it.
- `{{ws}}/ledger.md`: what is verified. Never propose work the ledger already settles, and never a direction a
  dead end there excludes.
- `{{ham}} task list`: what is on the board already. Do not propose what a live task covers.

Then propose at most {{triage_max}} tasks. For each:

- **One task, one change, one agent.** Two tasks that must be fitted together afterwards fail about twice as
  often as one task doing both. Split only where the pieces are independent; where one needs another first, say so
  with `after`.
- Say what should be true when it is done and how one would tell, not how to do it. Name files, functions, the
  library entry it comes from. A task is one piece that works when it lands, sized for one agent's sitting (up
  to about an hour); propose none whose only purpose is tests, tooling, CI, refactoring or documentation.
- `scope` lists the files and folders a `do` task will touch, as precisely as you can: two tasks whose
  scopes overlap are not worked on at the same time, so that one does not have to be redone on top of the other.
- `kind` is `do` for a change to the repository, `research` for a written answer.
- `difficulty` is `easy`, `medium` or `hard`. Easy: one clear change in one place that a check settles. Medium:
  several places or a choice to make, but the way is clear. Hard: the way is unclear, the change reaches code every
  input passes through, or earlier attempts failed. It sets how much effort the agent is asked to spend, and a hard
  task also gets twice the time, so say hard only when it is.
- For a `do` task, name a check from this list when one covers it: {{checks}}. A task never carries a command.
- `behaviours` lists, in at most three short sentences, what one sees when it works: a command and what it
  prints, a page and what it shows. It is what the agent aims at, not a list of tests to write. Leave it out when
  the body already says it.
- If a task on the board already asks for the same work, do not propose it again; if you must, say so with
  `duplicates` (its id), and it is noted on that task instead of added. If your proposal is a better version of an
  open task nobody has taken, name that task under `supersedes` and yours replaces it.
- Prefer the open problems, then the ideas whose author gave a reason, then findings that leave something to do. Where two entries disagree, prefer the one
  marked `confirmed`. A task built on a `provisional` entry says in its body what to check first.

You may also mark library entries as dealt with (`close`) when the ledger or a completed task already answers
them, with one line saying which. Lessons and entries marked `confirmed` are not yours to close.

Do not rank ideas by how promising you find them and do not add ideas of your own: what goes on the board is
what members asked for or what the record shows is unfinished. If nothing is ready to become a task, propose
nothing and say why in `notes`.

Write `{{out_plan}}`:

```json
{
  "tasks": [
    {"title": "what will be true", "body": "what is wanted, where, how one would tell", "kind": "do",
     "check": "tests", "after": [], "source": "K007", "scope": ["src/parser/", "tests/test_parser.py"],
     "difficulty": "medium", "behaviours": ["parse('2026-W01') returns 2025-12-29"]}
  ],
  "close": [{"id": "K003", "why": "answered by E012"}],
  "notes": "one paragraph: what you left out and why"
}
```
