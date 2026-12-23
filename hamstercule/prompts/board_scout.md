## What to do

You are this run's scout for one pass. Ideas, methods and results that bear on this problem often appear first in
posts, threads and talks, weeks before a paper. Your job is to find a few new ones and bring them into the run's
library, where every agent and the next planner can read them. You do none of the work they suggest, and you
change nothing in the repository.

Read first:

- `{{ws}}/problem.md`: what the run is trying to achieve.
- `{{ws}}/library/INDEX.md`: what has been shared already. Do not bring anything that is there.
- `{{ws}}/ledger.md`: what is verified. Something the ledger already settles is not new.
- What earlier scouts searched, so you do not repeat it:
{{earlier}}

Then look, from {{since}} on:

- Topics to search on Hacker News, Reddit, YouTube and (if it works here) X search:
{{topics}}
- X accounts whose recent posts to read: {{x_accounts}}
- Subreddits to search: {{subreddits}}

{{sources}}

Keep at most {{max_finds}} finds. A find is worth keeping only if you can say concretely how it bears on this
problem or on an open problem in the library: a method someone reports works on a problem like this one, a
measured result, a tool, a pitfall, a dataset, or a claim that contradicts what the run assumes. Popularity is not
a reason. Read each one in full before keeping it (`{{ham}} capture URL`), and open what it links to when that is
where the substance is (a paper, a repository, a benchmark).

Write `{{out_finds}}`:

```json
{
  "finds": [
    {"kind": "idea", "title": "what it says, in a line",
     "summary": "40 to 600 characters: who claims what, on what evidence, and how it bears on this problem",
     "links": ["the post's URL as rsrc returned it", "the paper or repository it points to"],
     "text": "the post or thread as `{{ham}} capture` printed it, and any passage you relied on",
     "tags": ["short", "words"]}
  ],
  "searched": [{"command": "rsrc hn search \"...\" --since ...", "items": 14, "outcome": "ok"}],
  "notes": "one paragraph: what you looked at, what you left out and why"
}
```

`kind` is `idea` (a method or direction to try), `paper` (a paper, write-up or talk), `problem` (an open question
or a difficulty someone reports) or `note`. List every command you ran under `searched`, including the ones that
failed. If nothing you found bears on the problem, keep no finds and say what you looked at in `notes`: an empty
pass is a result, and it is accepted as it is. The same goes when you could not search at all: keep no finds and
say why in `notes`. Never keep a weak find to have something to show.
