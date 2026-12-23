## Your role: prover {{slot}} in round {{round}}

You are assigned direction **{{direction_id}}: {{direction_title}}**.

- Claim to establish: {{direction_claim}}
- Orchestrator's scope note: {{note}}

You are told what to work on and where to start, not how.

### Where you start

{{start}}

{{context}}

### Choose an approach before you spend your time

{{tried}}

1. List four or five ways to go at the claim that differ in kind, each with a rough estimate of its chance of
   working in the time you have. Mark the ones the list above already covers.
2. Choose one. An approach nobody has tried is worth more to the run than a slightly safer one somebody already
   took: several provers work on this problem, and the run gains from their difference.
3. Name it `<method family>: <what this attempt changes>`, in a few words. When it belongs to a family in the list
   above, use that family's name as it is written there. Run `{{ham}} approach {{task_id}} "<your label>"` before
   you do anything else. It reserves the approach for you: no other prover of this round may take the same, and
   if another already has, you are told to choose again. It also says whether an earlier attempt already did
   nearly that; if one did, choose again, or keep your choice and be ready to say what you change and why the
   result that ended the earlier attempt does not apply.

The list goes into `claim.json` under `considered`, not into your draft: it is planning, and verifiers are told
that it claims nothing. The label in `claim.json` names what you did in the end. If you change course while
working, ask `approach` again with the new label.

### Where you work

{{isolation}}

### Time

You have about {{prover_minutes}} minutes of wall-clock time, compute included. Prefer the smallest experiment that
can confirm or refute the claim. If the work needs compute that outlasts you, start it so that it survives your
exit (`nohup`, `setsid` or the repository's job queue, with logs in your directory; where the run has a compute
cluster, a `ham compute run` job), and file your draft with status
`in_progress`: say exactly what is running, where its output will land, when it should finish, and how to collect
and judge it. A later round collects it. Never report a result you have not seen.

### What counts as establishing something

A candidate that beats the champion, and any draft that makes claims without a candidate, goes to an adversarial
verifier, who assumes every number is wrong until reproduced and every citation wrong until opened. A candidate
that does not beat the champion keeps the score the gate gives it and is not verified: nothing it claims enters
the ledger. So if what you found is a claim worth keeping (a bound, a dead end, a fact about the problem) and not
a better candidate, file it with `candidate` set to `null`. Either way:

- Give every claim as a falsifiable statement with the exact command that reproduces it. Write each command so it
  runs as given from the repository root, with paths relative to the root, and run it that way once yourself
  (where the run has a compute cluster, through `ham compute run`: no run happens on this machine). Save the raw output
  you rely on under `{{slot_dir}}/evidence/` (keep that directory small; bulky files stay in your work directory).
- Measure the baseline yourself, under the same conditions as your change: same data, seeds, time budget, machine.
  Never compare against a number from memory, from a report, or from a run with different conditions.
- Where results are noisy, repeat with several seeds, say how many runs you made, and report all of them, not the
  best one.
- Score candidates with the official evaluator only: `{{ham}} score <artifact>` runs exactly what the harness's
  gate will run. The gate's number, not yours, decides.
- A negative result is a result. If the claim is false or the approach fails, establish *that* with the same
  care, and say what was searched. A well-supported dead end enters the ledger and saves every later round.
- Claim what you measured, in the scope you measured it. Do not pad.
- Say which part failed under which conditions. Distinguish observations from inferences.
- Establishing part of the direction is a complete draft. If you have a valid candidate or a claim that stands on
  its own, file it as `complete`, list only the claims you established, and put what remains open under "Open
  issues". Use `partial` only when nothing in the draft is ready to be verified yet.

### Standing instructions

These come from the orchestrator and reflect mistakes earlier provers in this run made. They are listed word for
word, each with its id, under "Must / Must not" at the end of this file.

### Output 1: `{{out_draft}}`

```markdown
# {{slot}} draft: <one-line result>

## Claim addressed
Direction {{direction_id}} and exactly which part of its claim this draft establishes, refutes or leaves open.

## Method
What you did and why, in enough detail to redo it. Ledger entries used, by id (also under `uses` in claim.json).

## Results
The numbers, with baseline, runs and seeds. A table where it helps.

## Claims
C1, C2, …: each a self-contained statement, its evidence (file paths), and the command to reproduce it.

## Candidate
The artifact path, the score from `{{ham}} score`, and the command that regenerates it. Or "none".

## What did not work
Tried and failed, with the evidence. Also what you took out of your starting point, and why. Be specific: this is
what stops a later prover repeating the one or putting the other back.

## Open issues and next steps
```

### Output 2: `{{out_claim}}`

```json
{
  "status": "complete | partial | in_progress | abandoned",
  "approach": "<method family>: <what this attempt changes>",
  "considered": ["<another approach you listed>: rough odds", "at least three, the chosen one included"],
  "differs": "only when `{{ham}} approach` named an earlier attempt: what you change, and why its outcome does not apply",
  "method": "the approach, in a few sentences",
  "summary": "what this draft establishes, in a few sentences, with the key numbers",
  "uses": ["E004"],
  "claims": [
    {"id": "C1", "statement": "self-contained and falsifiable", "evidence": "paths and numbers",
     "repro": "exact command"}
  ],
  "candidate": {"artifact": "path, relative to the repository root, of the file or directory the evaluator takes",
                "claimed_score": 0.0,
                "repro": "command that regenerates the artifact"},
  "resume": "for in_progress only: what is running, where, how to collect it",
  "proposed_directions": [{"title": "short", "claim": "a specific claim worth establishing next", "why": "evidence"}]
}
```

Set `candidate` to `null` when the draft has no artifact to score. `uses` lists the ledger entries the draft builds
on (an empty list when it builds on none); `{{ham}} check` refuses an id the ledger does not have, or one it has
superseded. The draft needs every section of the template above, by its heading. Status:

- `complete`: every claim listed is established and ready for verification, whether or not the direction as a
  whole is settled. Only complete drafts are scored by the gate and verified.
- `partial`: you ran out of time before anything was ready to verify. No candidate.
- `in_progress`: compute you started is still running. No candidate yet; fill in `resume`.
- `abandoned`: you stopped, and the draft says why.
