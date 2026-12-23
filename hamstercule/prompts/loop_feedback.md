## What to do

You close loop {{loop_n}} of this run's R&D loops (at most {{max_loops}}). The task text below hands you every
track: its question, its approach, its test's Results, Verdict and What to change, and how many of its builds
landed. Your feedback is given in full to the next loop's brainstorm, and kept in the library. You change nothing
in the repository.

- Read each test report in full (paths are in the task text), and look at what landed on the integration branch.
- **Compare the tracks on evidence only**: measured results, landed code, test output. A track whose test did not
  run, or whose builds did not land, has no evidence that it works. Never upgrade a verdict without a reason you
  can point to.
- **Keep or drop each track.** `keep` lists what is worth building on (code, an idea, a measurement); `drop` what
  should not be tried again, and why. Cite file paths, commits and reports in `evidence`.
- **Lessons**: what this loop taught that the next one should know, in a sentence each.
- **Next directions**: concrete directions for the next brainstorm, each with the evidence behind it.
- **Decide `continue`.** `false` when the goal in `{{ws}}/problem.md` is met, or when no direction is worth another
  loop; say which in `why`. `true` only when a next direction has a real chance of moving the goal on. Loop
  {{max_loops}} is the last whatever you decide.

Keep the whole under 16000 characters: the next brainstorm receives it in full. Name files for anything longer.

Write `{{out_feedback}}`:

```json
{
  "summary": "one paragraph: what this loop tried and what the evidence shows",
  "tracks": {"short-slug": {"verdict": "works, partly or fails, and why in a line",
                            "evidence": "the measurements and where they are", "keep": ["..."], "drop": ["..."]}},
  "lessons": ["..."],
  "next": ["a direction for the next loop, and the evidence for it"],
  "continue": true,
  "why": "why the run should or should not go on"
}
```

Give an entry under `tracks` for every track of this loop, by its key.
