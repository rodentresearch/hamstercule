# T058: an opt-in setting gives more of a round's drafts to the model family that still improves the score

`round.family_bandit = true` (false by default) means each draft for one model family, and a node of another family leaves
it to a free node of that family for a moment. The task's premise held at 7d9d63d8: `Hub.on_want` gave a draft to whoever
asked first, whatever each family had gained.

## What changed

**The choice is made once, when the round is planned** (`engine.prefer_families`, called by `exit_plan`). It is kept as
`prefer_family` in slots.json, in the lease and in the record.

- To choose from: the families of the qualified nodes with the `prove` role.
- What counts: the gain that islands count (`island_state` hands it on; without `round.islands` the run is one island),
  credited to the family that wrote the draft. All of it is made again from the record, so a restart changes nothing.
- A family that none of the last three slots per family (six with two families) were meant for or written by gets the
  next slot. Otherwise a Thompson draw decides, with the fading the islands' bandit has. The draw's seed is the run and
  the round.
- Blind pairs and revisits get no family, since `avoid_family` and the pair rule decide there. Control runs and runs with
  one family are left as they were. Slots with `from` and the combination after a stall do get one.

**The hub leaves such a draft, for at most `team.spread_seconds`, to a node of its family that is free** (`Hub.on_want`):
one that asked for work in the last two minutes, has places left and may have the task. With no such node, any node gets
it at once. A node is offered the drafts of its own family first.

**The older waits had to be narrowed for these drafts.** The rules for twins and for idle nodes would have made a claude
node with one draft leave the next claude draft to a gemini node, which would have left it to the claude node: nobody
would have taken it for 15 seconds. Now a node leaves a draft of its own family only to free nodes of that family.

summary.md, from a run with a hub in which claude's node was away for round 8 (`files/show.log`):

    - R007/P1 **accepted**, gate -0.0023193359375 ★champion on D1, meant for claude, taken by claude: good attempt
    - R008/P1 **scored**, gate -0.005218505859375 on D1, meant for claude, taken by gemini: regress attempt

config.toml describes the setting, and INFO.md has it under Rounds together with `round.islands`.

Two choices of mine:

- `select_slot_plan` can pick the family too (`model_bandit`). I did not use that: its draw comes before the draw of the
  parents, so a node that joins after the planner's prompt was written would move the starting points the planner was told.
- The planner is not told of families. Nothing it decides depends on them.

## How it was checked

All on the cluster with `files/check_all.sh`. The output is in `files/checks.log`.

| Behaviour asked for | What was seen |
|---|---|
| The family that improves gets more of the later slots, the other still some | A test plays 12 scripted rounds, with and without islands: claude gets more than twice as many of the last 18 drafts, gemini at least one. With a hub and 8 rounds: 8 and 1 of the 9 drafts in rounds 5 to 7 |
| No free node of the family: another gets the draft after the short wait | A test asks the hub node by node. While claude's node is free, gemini's is refused, and gets the draft after `spread_seconds`. It gets it at once when claude's node is busy, has not asked, or may not have the task |
| Setting left out: slots.json, events and leases as before | 16 scripted runs on 7d9d63d8 and on this change are the same: 7 without a hub (T045's `parity.py`), 9 with one (`files/hub_parity.py`: islands, blind pairs, revisits, a vanished node, board tasks with dispatch on) |

- `tests/test_family_rounds.py`: 9 tests pass. In the hub comparison, a run with one family and a control run also stay the
  same with the setting on; the other 7 scenes differ then, so the comparison does see a difference.
- With one rule broken at a time, the tests about it fail: 29 of 29 (`files/mutate.py`). In the first round the test of the
  shares did not notice when gains were ignored; it now asks for more than twice as many.
- Under other seeds none failed: 96 test runs under 12 seeds, and the test of the shares under 60 (`files/salt.py`).
- The check `quick` passes (109 tests). So do 634 of 635 tests of the modules around the change (rounds, islands, hub,
  board, dispatch, prompts). `test_four_slots_are_much_faster_than_one` failed once: it compares wall times, and eight
  tests ran beside it. Alone it passed 3 of 3 times on both machines, on the base commit and on this change.
- Not run: the whole check `tests` (the hub runs it), and anything with real models.

The rule was chosen in simulated runs, 100 of each kind (`files/strategy.log`). With one of two families improving:

| Rule | Share of the later drafts, 6 / 12 rounds | Runs in which the other family got none of them |
|---|---|---|
| Thompson alone | 97% / 98% | 74% / 60% |
| As built | 84% / 86% | 0% / 0% |

With `ucb1` for islands and families both, only 3 of 9 pairs of an island and a family were ever tried (K014). As built, 7.

## Worth knowing

- With three or more families a short run can still miss one: with three families and 6 rounds, one of the two that did not
  improve got none of the later drafts in 11% of the simulated runs.
- When the better family changes half way, the shares follow slowly: over the second half of 12 rounds the one that had
  been better still got 55%.
- A refused node asks again when something changes, or after 25 seconds at most. So the wait can last somewhat longer than
  `spread_seconds`, as with every such rule of the hub.
- Which nodes are free is kept in memory. After a hub restarts, drafts go to whoever asks first until the nodes have asked.
- I built no graphify graph: that would have been a run on this machine.

## Anchors

- DID add `round.family_bandit`: a family for each draft, chosen from the gains in the record, and a short wait for its nodes
- WHERE hamstercule/engine.py:743-773 prefer_families
- WHERE hamstercule/hub.py:1388-1397 Hub.on_want
- WHERE tests/test_family_rounds.py:215 test_a_draft_waits_a_moment_for_a_free_node_of_the_family_it_is_meant_for
- VERIFY python3 tests/run.py -j 8 test_family_rounds
