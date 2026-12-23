# T056: an opt-in setting lets islands decide where each slot of a round starts

`round.islands = N` gives a run N islands (0, the default: off). `select_slot_plan` then places the slots that `stage`,
`round.spread` and `round.explore` would place. K002's premise held: at 4131faa7 `starts` still used those fixed rules.

## What changed

**An island is a line of attack that the harness assigns, "1" to "N". It is not a method family.** A slot gets its
island when the round is planned, and `island` is kept in slots.json and in the record. The slot builds on one of its
island's results, or starts afresh where there is none. The method family was the other candidate, but it is a label that
the prover picks after the slot is placed. A prover could leave its island by renaming its method, and the bandit, which
picks the island first, could only ever pick a family that is known already, never a new one.

An attempt that no island placed (a `from` slot, a combination, a blind slot, a round from before the setting) counts for
the island of its parent, else that of its method family, else the island tried least. So the setting can be turned on
during a run (then `ham freeze` and a restart of the hub, as for every `[round]` setting).

**A niche is a method family and a direction.** An island never sends its best result to another, so it needs two niches
before it has anything to send. Where provers that refine a result keep its method family, the family alone leaves an
island with a single niche. In scripted runs of 36 slots with such provers, 4 slots got a parent from another island with
this niche, and none did with the family alone or with one niche an island (`files/shares.py`). A child that takes over the
method of a result from elsewhere also gets a niche of its own, so it does not push out the line it came from.

How it works:

- `engine.island_state` makes the archive and the bandit from the record each time. Nothing else is saved, so a restart
  changes nothing. An attempt without a score, or with a fatal objection, counts with a gain of 0. The run's baseline is
  passed in, and the round's earlier plans go in as `pending`.
- `engine.starts` alone decides. The planner's prompt and `check_plan` ask it for the round's first slots, so they cannot
  say something else than slots.json. The prompt lists them ("island 1, from R001/P1 with R002/P2 of another island").
  `check_plan` refuses a plan only when two slots that start afresh share a direction.
- The prover is shown the second parent beside its starting point, which stays the first.
- summary.md, from a scripted run:

      - R003/P3 **scored**, gate -2.375 on D2, island 1: good attempt
        - It also had a parent from island 2: R002/P2

- What has its own rule keeps it: `from`, control rounds, blind pairs, revisits, the combination after a stall. A stuck
  base is no start for an island either, and an island with nothing else to build on starts afresh.
- After a `ham baseline` during the run, the island that led builds on the new champion, which no attempt made.

## How it was checked

All on the cluster, on the code as handed in, with `files/check_all.sh`. The logs are beside it.

| Behaviour asked for | What was seen |
|---|---|
| The island that improves gets more slots, the other still some | 12 scripted rounds of 3 slots, 3 islands. Island 1 improves, 2 gets worse, 3 gives no score: 30, 3 and 3 slots, and 16, 1 and 1 in the second half |
| summary.md names islands and a parent from another | A test compares the lines of every attempt in 5 rounds with slots.json |
| Off: slots.json as before | 7 scripted runs on 4131faa7 and on this change (T045's `parity.py`): all events, states and files are the same, comments in config.toml aside |

- `tests/test_island_rounds.py`: 11 tests pass. They also cover the restart (two other processes with other hash seeds),
  the planner's list against slots.json, `check_plan`, and each rule that keeps its own way.
- Turned on after three rounds without it, a scripted run went on with islands, and the earlier attempts had theirs
  (`files/switch.log`).
- Under 12 other seeds for every random draw, 120 test runs, none failed (`files/salt.py`). The first version of two tests
  failed under some seeds, and was corrected.
- With one rule broken at a time, the test about it fails: 33 of 33 (`files/mutate.py`). In the first round 4 of 30 went
  unnoticed, and the tests now cover those.
- The check `quick` passes (109 tests), and so do 452 existing tests of the modules that read slots, the record, the
  prompts or the configuration (`files/tests1.log`, `files/tests2.log`).
- Placing a round took at most 10 ms after 100 attempts, 0.17 s after 1000 and 0.9 s after 2900, on a shared machine (off:
  at most 0.06 s). The record is replayed each time, so this grows faster than the record.

Not run: the whole `tests` check, which is the hub's, and any run with real agents. So nothing here shows that islands
lead to better results, only that slots go where the task asks.

## Worth knowing

- With islands on, a run has no spreading, deepening or finishing stage, also after a stall. The literature request and
  the combining slot after a stall stay.
- A gain has to beat the baseline, the island's best and the slot's parents. When two slots of a round reach the same
  score on one island, only the first counts as a gain.
- A slot with `from` takes no island's turn in its own round. Its result counts afterwards.
- `INFO.md` describes these rules under "Spreading out before building on the best" and does not know the setting: it is
  outside this task's scope. Proposed sentence: "With `round.islands = N` the run has no such stages: N islands, each a
  line of attack that builds on its own results, share the slots, and those that still improve get more."
- Two commands ran on this machine against the rule that nothing does: `python3 --version` and an empty `python3 -`, both
  by mistake. Neither touched the project. No graphify graph was built, since that would have been a run here too.

## Anchors

- DID `round.islands` lets `select_slot_plan` place a round's slots, from an archive and a bandit made again from the record
- WHERE hamstercule/engine.py:598-629 island_state
- WHERE hamstercule/engine.py:665-680 starts
- WHERE hamstercule/render.py:655-666 _planner
- VERIFY python3 tests/run.py -j 4 test_island_rounds test_rounds test_next_blind
