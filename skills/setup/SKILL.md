---
name: setup
description: Set up the Hamstercule harness in the current repository - write the problem statement, choose and freeze the evaluator, score the baseline, seed the ledger. Use when the user wants to start using Hamstercule on a project, competition or long technical task that has no .hamstercule/ workspace yet.
argument-hint: "[what to optimise or achieve]"
---

# Hamstercule: set up a repository

Hamstercule runs rounds of independent provers and adversarial verifiers and keeps what survives in a verified
ledger. Its guarantees rest on three things you fix now: a complete problem statement, an evaluator no agent can
change, and a baseline scored by that evaluator. Take care here; every later agent trusts this setup blindly.

`ham` is the Hamstercule command: `ham` if it is on your PATH, otherwise `bin/ham` in the Hamstercule folder (in Claude Code, `${CLAUDE_PLUGIN_ROOT}/bin/ham`). Two worked examples are in `examples/` of the Hamstercule folder: a toy
problem with an exact score, and a noisy cross-validated metric.

What the user asked for: the request that brought you to this skill (in Claude Code it is also here: `$ARGUMENTS`).

## 1. Learn the problem

Read the repository's own instructions first (README, INSTRUCTIONS, CLAUDE.md, work boards, status reports).
Establish: the goal, the metric and its direction, what a candidate artifact is, what makes one invalid, the rules,
the resources, the current best result and where it lives, and what has already been tried and closed.

## 2. Choose the mode and the evaluator

- `max` / `min`: hill-climb a score. `satisfy`: a pass/fail task that ends when a candidate passes (for example a
  test suite; the artifact is then the directory the tests run in).
- The evaluator is one command that takes a candidate's path, exits non-zero when the candidate is invalid, and
  otherwise prints the score. It must be deterministic, quick (seconds to a few minutes), and must depend on
  nothing an agent may write. Reuse the repository's validator if it has one. If you have to write a wrapper, keep
  it small, put it with the repository's tools, and show it to the user.
- Check what the evaluator cannot see. A score computed from a predictions file says nothing about leakage in how
  the predictions were made. Write each such gap into the problem statement as something verifiers must check, and
  consider `solo_verifiers = 2` with a lens aimed at it.
- If the score is noisy, measure the noise (score the same thing produced twice) and set `eval.min_delta` to it.

## 3. Create and fill the workspace

1. `ham init --mode <max|min|satisfy> --eval '<command with {artifact}>'`
2. Write `.hamstercule/problem.md`, every section. Agents know nothing else about the problem. Copy rules verbatim
   from the repository's own documents. Always include: never submit, never push, and which files are
   production files that must not be edited in place.
3. Edit `.hamstercule/config.toml`:
   - `eval.protected`: the evaluator, the data it reads, anything that defines the rules.
   - `round.provers`, `budget.rounds`, `budget.calls` (a three-prover round costs 4 to 7 agent calls).
   - `limits`: how long one prover should work, compute included. Longer jobs are started in the background and
     collected by a later round.
   - `round.link`: untracked paths every task needs (data directories, a virtual environment). Each task runs in
     its own git worktree, and these are symlinked into it. Everything else a task needs must be committed.
4. `ham doctor`, fix what it reports, then `ham freeze`.
5. `ham baseline <artifact>` on the current best artifact. Check that the score matches what the repository
   believes its score to be. A mismatch means the evaluator or the baseline is not what you think: stop and resolve
   it before going on.

## 4. Seed the ledger, with the user's say-so

Experiments the repository has already closed should not be repeated. List them for the user with the document and
numbers behind each, and add the ones the user confirms:

`ham ledger add --kind dead_end --statement '<self-contained statement>' --conditions '<scope>' --evidence '<path>'`

These entries are recorded as vouched for by the human, so add only what the user confirmed, and only what a
document in the repository backs with a measurement. Verified facts about the problem go in as `--kind fact`.

## 5. Hand over

Tell the user what you set up: the mode, the evaluator command, the baseline score, the protected files, the
budget and roughly how many agent calls it allows, and anything the evaluator cannot see. The project must be a git repository with
its code committed, because work travels as commits; commit `.hamstercule/` too (its `.gitignore` already leaves
out scratch work). Then start the run with the `hamstercule:run` skill
if the user asked for that, or tell them how. If other people's agents are to work on it too, the next step is the
`hamstercule:share` skill instead: a shared run needs the evaluator and its data to be obtainable by every member,
and the candidate artifact to be a file a prover can place in its own slot directory.
