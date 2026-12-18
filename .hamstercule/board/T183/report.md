# T183: recall returns at most k entries, ranked by relevance plus citation weight, without superseded ones

## What changed

`hamstercule/library.py`
- **Citation weight.** `weights(ws)` gives each library entry a weight in [0, 1). It uses the ScaleMAS update: each time something cites entry m, `s_m <- s_m + ALPHA*(1 - s_m)`, and every weight decays by `GAMMA` once per citing event. The decay is applied lazily, so the cost is O(events + entries), not O(events × entries).
  - The constants are `ALPHA = 0.3, GAMMA = 0.98`. One citation is worth 0.3 and three about 0.66. A citation loses half its weight after about 34 later citing events anywhere in the run.
  - Four things count as citing events, taken in time order:
    - a later entry's `links` that are K-ids;
    - a later entry's `supersedes`;
    - each `adopted_by` record (task or direction), at the record's `t` or else the entry's;
    - a member's note on any `messages/*.jsonl` thread that names a K-id. The hub's own notes do not count, because they say where something was kept, not that anyone built on it. Note threads are re-read only when their file changes, as `bag()` already does for bodies.
  - An entry citing itself does not count.
- **`recall(..., n=5, every=False)`.**
  - Relevance is the existing term weighting, divided by the best match's score so it lies in [0, 1]. The final score is `relevance + weight`, and weight applies to library entries only.
  - Only hits with relevance above 0 are returned, so an entry with no query word never appears, however often it is cited. At most `n` are returned (the default is now 5, down from 10).
  - Each hit now also carries `relevance` and `weight`.
- **Superseded entries.** A superseded hit is replaced by its newest successor, found by following the `superseded_by` chain. The successor takes the higher of the two relevances and lists the old ids under `replaces`.
  - Retired lessons are left out.
  - With `every=True` both kinds are returned as they are, and a superseded entry shows `superseded_by`.
  - Word rarity is computed over the entries that can be returned.
- `documents()` gained `every=` (default off, so `bag`/`index` and other callers are unchanged), and `_doc()` was factored out.

`hamstercule/cli.py` (`ham recall`)
- `-n` now defaults to 5.
- New `--all` flag. The line now shows `replaces K…` or `superseded by K…`.
- The confirmed/provisional label is unchanged: it stays in the `<shared-entry … trust=…>` fence. An existing test (test_provenance) pins the line format, so I did not repeat the label in the line.
- `--all` works where the library is local (the hub machine). From a joined node it stops with a message saying so. Passing it over HTTP would need `node.py` and `httpd.py`, which are outside this task's scope. A node still sees the successor, with `replaces` naming the old entry, which it can `ham read`.

`tests/test_recall.py` (new, 3 tests)
- Of two equally relevant entries, the one later entries and a note cite ranks first. An unrelated entry cited three times never appears. `n` bounds the result.
- The weight follows the update and decay exactly (`ALPHA*GAMMA` vs `ALPHA`), and an adoption raises it.
- A superseded entry is replaced by its successor (with `replaces`), and with `every=True` the old one is returned with `superseded_by`.

## How it was checked

- Job J7368ee234fef (pve1-cpu): `python3 tests/run.py -j 16 test_recall test_agents test_board test_provenance test_mcp test_team` ran 169 tests, OK. These suites cover every existing `recall` caller (CLI, node, MCP, `pick`).
  - An earlier run (J39103aa43f35) failed one test_provenance test, because I had added the trust tier to the line. I removed that addition and did not touch the test.
- Job for `files/cli_check.sh` (output in `files/cli_check.log`): a temp workspace in which K002 supersedes K001 ("gear ratio estimate"), plus 8 "gear" notes.
  - `ham recall gear ratio` shows `K002 [library: finding, open, replaces K001]` first, and K001 is absent.
  - `ham recall --all gear ratio` shows `K001 [… superseded, superseded by K002]`.
  - `ham recall gear` prints 5 entries, and `-n 2 --json` returns 2, each with `relevance` and `weight`.
- The whole `tests` check was not run here; the hub runs it.

## Baseline (from T180)

T180's census (`.hamstercule/board/T180/report.md`, `## Baseline`) covers n = 8 landed do tasks (T057 T060 T061 T074 T075 T077 T081 T153), base commits c5798a09..97b71aff. For library use it reports:
- `prompt_lessons`: handed in 8/8 tasks, median 1904 chars, used share 0.12 (1/8), 27 items with 1 used, so 15,624 chars per used item. Only T153 ran `ham read`/`recall` on a given id.
- `agents_library`: unknown (0/0); the AGENTS.md copies were not in the logs.

Per T180, n is small and the shares are indicative only. This change does not alter what goes into prompts, only what `ham recall` returns, so it cannot move these numbers by itself. A later census could count recall calls and how many hits were then read.

## Worth knowing

- The weight is not capped relative to relevance. As in ScaleMAS, a heavily cited entry with relevance 0.4 can outrank an uncited one at 1.0, because 0.4 + 0.66 > 1.0. It never brings in an entry with relevance 0.
- `adopted_by` records carry no time today (`mark` is given none), so an adoption is timed at the entry's own `t`.
- Lessons that `learn()` merged into an existing one (`seen` + a task link) count through `links` only when the link is a K-id. Task ids in `links` are not citations of an entry.
