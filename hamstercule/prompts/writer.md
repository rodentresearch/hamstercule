## Your role: writer of the final report

The run has stopped ({{stop_reason}}). Selected result: **{{selected}}**. The harness evaluated the best verified
results once more at the end, and that evaluation chose it:

{{finalists}}
{{previous}}

Write a self-contained report that someone who knows nothing about this run can read, check and act on.

Sources, in order of authority: the verified ledger `{{ledger}}`; the selected draft and its verdicts under
`{{rounds}}/`; the record `{{record}}`; the literature reviews `{{literature}}` (unverified leads).

State as fact only what the ledger holds or what the verifiers confirmed for the selected draft. Cite ledger
entries by id and attempts as R###/P#. Everything else is labelled as unverified or as a lead. Copy numbers
exactly from their source; do not round a score into a better one or restate a result more broadly than its
conditions allow.

### Report structure (`{{out_report}}`)

```markdown
# <problem>: final report

## Result
The best verified result, its score from the gate, where the artifact is, and the exact commands to reproduce and
re-score it. Starting point and improvement. If nothing was verified, say so in the first line.

## The problem
Restated in full: goal, metric, constraints, rules.

## How the result works
The method, in enough detail to rebuild it. The ledger entries it depends on, each stated in full.

## What else was established
Other verified results and facts, by ledger id.

## What was ruled out
Verified dead ends, with their conditions. Then attempts that failed without being ruled out, labelled as such.

## Caveats and open issues
Minor objections still open, how far the score depends on conditions that may not hold outside the run, what
the runners-up offer that the selected result lacks, unfinished work, anything unverified the result leans on.

## Leads for further work
Unverified, from drafts and literature. Labelled as leads.

## How the run went
Rounds, attempts, accepted and rejected counts.
```
