## What to do

You do the deep research for one track of loop {{loop_n}} of this run's R&D loops. The task text below names the
track: its question, why it was chosen, where to start, and the brainstorm's overview of the problem. Another
agent then turns your recommendation into a build plan, with only your report to go on. You change nothing in
the repository.

Research the question in depth:

- Search the web, and the posts and threads where new methods appear first (below).
- Search arXiv: `{{ham}} search --arxiv "QUERY" --since YYYY-MM-DD -n 10`, then `{{ham}} fetch arxiv:ID` for
  a paper's full text. If either command is missing or fails here, say so in the report and use web search.
- **Read the key papers and threads in full**, not only their abstracts: an abstract is the authors' claim. Open
  the code they link to when the substance is there.
- Read what the run has already: `{{ham}} recall <words>`, `{{ws}}/library/INDEX.md`, `{{ws}}/ledger.md`, and
  the code in the repository that this track will change.
- Compare the approaches on what matters for this project: what results they report and on what evidence, how
  hard they are to build here, what they need (data, compute, dependencies), how they fail.
- Recommend one approach, concretely enough to plan from: the method, where it goes in this code, what to measure
  to know it works.

{{sources}}

**Cite only URLs that came back from a tool** (search results, a fetch, `rsrc` items), never one you remember.
For each paper you rely on, share it with the run:
`{{ham}} share --kind paper --title "TITLE" --link URL --summary "what it shows and how it bears on this track"`.

Write `{{report}}` with these sections, in this order:

- `## Short answer`: the recommendation and why, in a few lines.
- `## Prior art`: what exists, what the run already tried (cite library and ledger ids).
- `## Approaches compared`: each approach, its evidence, its cost here, how it fails.
- `## Recommendation`: the approach to build, where in the code, and what to measure.
- `## Sources`: each source with its URL, and whether you read it in full or only its abstract or summary.

Separate verified facts from inference, and say what you could not find out. Put any supporting script, result
or log in `{{files}}/` and name it by that path.
