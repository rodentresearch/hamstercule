# T054: a candidate replaces the champion only when its gain is more than noise

With `eval.noise_gate = true` (off by default, for modes max and min), a candidate with a better mean is promoted only
if `gates.evaluate_gates` also passes on the single scores of both sides. With the setting off, a run leaves the same
states, events and files as commit 9b17114.

## What changed

**The settings** (`ws.py`, `templates/config.toml`), all in `[eval]`:

| Setting | Default | What it sets |
|---|---|---|
| `noise_gate` | `false` | turns the comparison on |
| `noise_confidence` | `0.95` | the confidence of the interval, 0.5 to 0.999 |
| `noise_samples` | `5` | the least number of scores a side, 2 or more |

A config that turns it on with `confirm` below `noise_samples` is refused when it is loaded, because no candidate could
ever pass. The template says how many scores to use and what they cost.

**The comparison** (`engine.py`)

- Once the drafts have their scores, those that beat the champion's score go to `weigh_in`. It runs outside the
  workspace lock, and a `NoVerdict` is retried as in `run_gates`.
- This happens before any verifier is asked. A candidate that falls short keeps its score with the status `scored`. It
  has no objection, makes no dead end and is not verified.
- `champion_scores` starts from the scores the champion already has, if the present evaluator gave them to the same
  artifact, and scores it again for the ones missing. Each score is saved in `.hamstercule/local/champion-scores.json`
  as it comes in. Another champion or another evaluator starts a new list.
- The runs of the two sides are treated as unpaired.

**The other ways to become champion**

- At the run's end the champion stays first, whatever the other finalists score there. Another verified attempt takes
  its place only if the champion fails that evaluation. When the champion is a baseline set later, none does.
- What `[ablation]` leaves of a winner has to pass the same comparison, on `confirm` scores of its own. If it does not,
  the winner is promoted whole.
- When `ham baseline` sets another champion during a round, the drafts are compared with that one before the round
  closes.

**What is reported** (`render.py`): record.md, the round summary, the planner's digest and the provers' list of earlier
attempts all give the gain, its interval, the number of scores and the gate that failed:

> Not promoted, since it may be noise: its gain over the champion (baseline) is 0.2, with a 95% interval of -0.2 to 0.65
> (5 scores against 5, not paired); failed: bootstrap_ci. This is no failed evaluation and no dead end.

**`tests/test_promotion_gate.py`**: new, 12 tests with a noisy evaluator that really runs.

## How it was checked

Everything ran on the hub's cluster. The outputs are in `files/checks.log`.

- **The behaviours asked for** are in the 12 new tests, which pass. In modes max and min, a gain of 0.2 inside the noise
  is not promoted and record.md gives the interval, and a gain of 1 is promoted. With the setting off both are promoted.
- **The tests notice mistakes.** `files/mutate.py` breaks one rule at a time, and all 32 broken versions fail a test.
- **A real hub and node over HTTP** (`files/hub_check.py`): the hub answers while the champion is scored again. After a
  `NoVerdict` it waits 60 s and repeats no finished run. No verifier is asked about the candidate inside the noise, and
  nothing in `local/` is published.
- **With the setting off**, seven scripted runs give the same events, states and files on commit 9b17114 and on this
  change (T045's `parity.py`, which leaves out the comments in config.toml).
- **Other tests:** the six modules of the `quick` check and 58 more pass, except for one timing test on its first run.
  `test_parallel_queue`'s `test_four_slots_are_much_faster_than_one` measured 1.45 times faster instead of 1.5, while
  other jobs of mine ran on the same cluster. Alone it passed 3 of 3 times on the old commit and 3 of 3 on this change.
- After some of these runs I reworded five comment lines of the config template. The log says which runs came before.
- **Not run:** the whole `tests` check, which the hub runs, and this setting with evaluations on GitHub Actions or on
  the hub's cluster.

## Worth knowing

**How many scores to use.** I simulated 2,000 candidates a cell with normal noise (`files/noise_rates.py`). These are the
shares promoted:

| Scores a side | Candidate no better | Better by twice the noise's standard deviation |
|---|---|---|
| 2 | 15% | 77% |
| 3 | 8% | 80% |
| 5 | 5% | 85% |
| 10 | 4% | 92% |
| by the means alone | 39% | 91% |

**Limits**

- A candidate still has to beat the champion's recorded score first. For a baseline that is one score, which may have
  been lucky, and nothing corrects it.
- The champion is scored one run after another, while up to four candidates are scored at once. An evaluator that
  measures time can see a different load on the two sides.
- If the champion fails when it is scored again, the candidate is not promoted and the record says why. The next
  candidate that beats its score tries it again.
- `ham baseline` still replaces the champion on a single score, since a person decides that.
- The kept scores also go when `eval.confirm`, `eval.timeout` or the place the evaluator runs changes: all are part of
  `replay.evaluator_digest`.
- A run with its checks on GitHub scores its champion there once more after this update, also with the setting off.
  `actions.champion_differs` keys its answer on the whole `[eval]` table, which has three new defaults. I read this in
  the code and did not run it.

**Left for others, outside this scope**

- INFO.md does not mention the setting. At line 1566 it could say: "With `eval.noise_gate = true` the gain also has to be
  more than noise: its interval, from at least `eval.noise_samples` single scores a side, has to lie above 0." At line
  1581: "With `eval.noise_gate` on, the champion stays first unless it fails that evaluation."
- `hub.log_line` has no text for the new event `weighed`, so it is only in events.jsonl.

## Anchors

DID With eval.noise_gate on, a candidate replaces the champion only when gates.evaluate_gates passes on both sides' single scores
WHERE hamstercule/engine.py:737-746 beats
WHERE hamstercule/engine.py:1211-1233 champion_scores
WHERE hamstercule/engine.py:1254-1268 weigh_in
VERIFY python3 tests/run.py -j 4 test_promotion_gate
