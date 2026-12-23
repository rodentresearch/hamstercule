# T010: island MAP-Elites archive and improvement-signal bandit

## What changed

Two new files, no existing file touched: `hamstercule/islands.py` (523 lines, standard library only; nothing imports it yet, as the
task asks) and `tests/test_islands.py` (51 tests).

- **`IslandArchive`**: named islands, each with a map from niche (a tuple of whole numbers and strings) to its best candidate, plus
  a best and a history. `min` mirrors `max`. Taking any place needs more than `min_delta`, the rule of `gate.better`. `migrate`
  copies a candidate to another island, but never an island's best.
- **`ImprovementBandit`**: use one for the islands and one for the model families. An arm's velocity is a moving average of its
  normalized gains per attempt. `ucb1` is deterministic and tries new arms first; `thompson_beta` and `thompson_normal` are seeded.
- **`select_slot_plan`** returns `(island, parent_ids, model_family, is_migration)`. Every fifth slot of an island is a crossover:
  it gets one more parent, from another island, but still works on its own island from its own parent.
- **`to_dict` / `from_dict`** on both classes: plain JSON and lossless. Loading refuses NaN, inf, booleans, missing or unknown keys,
  and counts, steps or bests that do not go together.

This rewrites attempt 2 (1,489 lines) and keeps its three public names. Attempts 1 and 2 were sent back because `tests` failed on
the integration branch itself; T019 has since fixed those tests and landed. Attempt 2 also had defects of its own, for example:

| | Attempt 2 | Now |
|---|---|---|
| Slots out of 400 that `ucb1` gives an arm that gained once and never again | 373 | 114 |
| Crossovers in 200 slots when nobody gains, 5 islands | 39 for one island, 0 for the rest | 8 for each |
| Disagreements with `gate.better` about what is noise, in 200,000 pairs | 26,621 | 0 |
| Simulated gain over an even split, 400 slots: `ucb1` / `thompson_beta` / `thompson_normal` | 1.32 / 1.07 / 1.41 | 1.38 / 1.40 / 1.39 |

## How it was checked

On the cluster with `ham compute run`; logs are in `files/logs/`, scripts in `files/`.

| Check | Result |
|---|---|
| `tests/test_islands.py` in this worktree | 51 pass |
| `tests/test_islands.py` and `quick`, with this change on top of `ham/main` at `3c9a5f3` | 51 and 109 pass |
| Archive against a second writing of its rules in exact fractions (`prop2.py`) | the same over 165,363 random steps |
| Bandit against a second writing (`bandit2.py`) | the same over 12,800 updates; 18,656 odd saves that load all work |
| Damaged saves (`review_a/fuzz.py`) | of 118,452, 133 inconsistent ones load (see below); no good save is refused |
| Rounds with late, failed and lost results and reloads in between (`review_c/c2b_integrator.py`) | 192,620 plans, none wrong |
| The module changed in one place at a time (`mutate.py`) | tests notice 440 of 446; 5 of the rest have no effect, 1 is the default seed |
| The tests with all random seeds changed (`salt.py`) | no failure in 60 rounds |

Three fresh agents reviewed it, two of them an earlier version. What they confirmed is fixed, or stated here or in the docstrings.

Not run: the full `tests` check, which the hub runs, and Python 3.11, the oldest version `install.sh` accepts (the cluster has 3.13).

By mistake, `python3` was started on this machine six times, five times with nothing to run and once for its version.

## Worth knowing

**To use it**
- Record every attempt in the bandits, a failed one with gain 0.0: the crossover schedule counts recorded attempts. When planning
  several slots at once, pass the plans made so far as `pending`.
- Pass `baseline` (the score the run started from), or an island's first candidate earns no gain.
- A candidate id names one candidate in the whole archive. If you set `max_history`, make it several times the slots of a round.

**Limits**
- Niches slow a far better island down; they do not always stop it. In the worst case I tried (all islands share their
  descriptors, nobody improves, children only copy a migrant that scores five times higher), 14 of 40 islands lost their own line
  within 200 slots. It was 2 of 40 when islands still improved and half the children copied, and 0 of 40 when the descriptor named
  the island. Do that, or raise `migration_interval`, if every line must survive.
- An archive with one niche per island never migrates, because an island's best stays home.
- Equally good models get uneven shares: the most used of 2 or 3 took 59-73% of 300 slots on average.
- The 133 saves that load although `add` cannot have led to them are ones where the best is within `min_delta` of, or level with,
  an earlier candidate. Catching them would mean replaying the whole history on every load.

**Choices of mine, from simulation and not from the papers**
- `decay` 0.9 and `exploration` 0.7.
- Models are chosen by `thompson_beta`, not `ucb1`. Two `ucb1` bandits that are told the same gains keep in step: with 3 islands
  and 3 models, each island only ever got one model.

`dispatch.FamilyBandit` (T027) answers another question: which family's work passes the hub's check, not which still improves the
score.

## Anchors

DID add pure island MAP-Elites archive, fading improvement bandit and slot planner with crossover between islands
WHERE hamstercule/islands.py:207 IslandArchive
WHERE hamstercule/islands.py:369 ImprovementBandit
WHERE hamstercule/islands.py:492 select_slot_plan
VERIFY python3 -m unittest tests/test_islands.py
