# Demo: bin packing

A problem small enough to run a whole round in a few minutes: pack 60 items into as few bins of capacity 100 as
possible. The baseline uses 32 bins and the volume lower bound is 25.

```sh
cp -r examples/binpack /tmp/binpack && cd /tmp/binpack && git init -q
ham init --name binpack --mode min --eval 'python3 tools/score.py {artifact}'
cp problem.md .hamstercule/problem.md
# in .hamstercule/config.toml set:  protected = ["tools/score.py", "data/items.json"]
#                                provers = 2, rounds = 2, survey = [], prover_minutes = 5, verifier_minutes = 3
git add -A && git commit -qm init
ham doctor && ham freeze && ham baseline baseline.json      # baseline score 32.0
```

Then `ham up` works it unattended (`--harness codex`, `agy`, ... for another agent program), or ask
your agent in that directory to use its Hamstercule run skill (`/hamstercule:run` in Claude Code).
One round of two provers costs 3 to 5 agent calls.
