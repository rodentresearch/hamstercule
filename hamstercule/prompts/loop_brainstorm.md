## What to do

You open loop {{loop_n}} of this run's R&D loops (at most {{max_loops}}). Each loop splits the goal into a few
tracks; each track is researched, planned, built and tested by other agents, side by side, and one feedback stage
then compares them. Your job is to choose this loop's tracks. You do none of their work, and you change nothing in
the repository.

The task text below hands you the goal, the project overview when intake wrote one, and the previous loop's
feedback in full (older feedback files by path). Read it all first. Then:

- Read `{{ws}}/library/INDEX.md` and `{{ws}}/ledger.md`, and run `{{ham}} recall <words>` on the goal's main
  terms: what the run has found, tried and settled already.
- Look at the repository: what exists, what runs, what is missing.
- Do a quick overview search of the problem (web search, and `{{ham}} search --arxiv "QUERY"` for papers): the
  main known approaches and where they fall short. Minutes, not hours: each track gets its own deep research.

Propose at most {{loop_tracks}} tracks, each a distinct direction toward the goal:

- **Distinct.** Two tracks that would end in the same change are one track. Prefer directions that test
  different ideas, so that feedback can compare them on evidence.
- **Separate scopes.** `scope` names the files, folders or globs each track's builds will touch. Scopes must not
  overlap: tracks share the integration branch, and overlapping scopes block each other's builds. Give a new
  track its own module, folder or flag when it must sit beside existing code.
- **One question.** `question` is what the track's research must answer, concrete enough that a report can
  answer it; `search_hints` are queries, names, papers or repositories to start from.
- **Built on the feedback.** Take the feedback's next directions and lessons into account, and say in
  `builds_on` which earlier results, library entries (`K012`) or tracks a track continues. Never repeat a track
  the feedback dropped unless you say, in its `why`, what is different this time and why it should now work.
  "Fold track b into the main path" is a valid track.

Fewer tracks are better than weak ones: one strong track is a valid loop.

Write `{{out_brainstorm}}`:

```json
{
  "overview": "one to three paragraphs: the problem as the quick search shows it, the known approaches, and where this run stands",
  "tracks": [
    {"key": "short-slug", "title": "what this track tries, in a line",
     "question": "what its research must answer",
     "why": "why this direction, and what is different from what the feedback dropped",
     "builds_on": ["L1 track a", "K012"], "search_hints": ["a query", "a paper or repository"],
     "scope": ["src/solver/", "tests/test_solver.py"]}
  ],
  "notes": "one paragraph: directions you considered and left out, and why"
}
```
