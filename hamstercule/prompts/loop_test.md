## What to do

You test one track of loop {{loop_n}} of this run's R&D loops. The task text below hands you the track, its
approach, the test its blueprint asks for, and what became of each build task (state, landed commit, check result
and the end of its check output). The builds are settled: what landed is on the integration branch, in this
worktree. Your job is to run the test, measure, and give an honest verdict. **Change no code**: a fix is the next
loop's to make, and nothing outside your report and its `files/` folder is handed in.

- Read the blueprint (its path is in the task text) and look at what landed: `git log`, the files in the
  track's scope.
- Run the test as the blueprint describes it, on the run's machines: `{{ham}} compute run [--heavy | --gpu
  --vram <GB>] --output <path> -- <command>`. Put the whole test in one script under `{{files}}/` and send it as
  one job. If the run has a frozen evaluator (`{{ham}} score --help`), use `{{ham}} score` where the test asks
  for the run's score. If a build did not land or the test cannot run as written, run what can be run and say
  what could not.
- Measure what the test's success criterion names, with numbers where it has them, and keep the output: the log
  and any result file go under `{{files}}/`.

Write `{{report}}` with these sections:

- `## Results`: what you ran (commands, machine, commit), what came out (numbers, output excerpts), and where the
  logs are (`files/...`).
- `## Verdict`: first word `works`, `partly` or `fails`, then why, measured against the test's success criterion.
  Say `fails` when the evidence says so; an honest `fails` is a useful result. Without evidence the verdict is
  not `works`.
- `## What to change`: what the next loop should change, keep or try, from what you saw.

You may also write `{{files}}/results.json`: `{"metrics": {"name": number}, "passed": true}`.
