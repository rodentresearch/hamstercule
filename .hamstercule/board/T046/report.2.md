# `ham meta` takes a proposed harness patch through safety, replay and holdout, and keeps an archive

The command works and shows the three behaviours the task lists. The code is the finished patch from library entry K033,
as the orchestrator decided. I read it against the merged modules and changed two things, listed below.

## What changed

`ham meta run FOLDER` takes a folder with `proposal.json` and `patch.diff`, and stops at the first step that refuses it:

1. **Safety gate.** `meta_safety.check_patch_safety` runs before anything else looks at the patch.
2. **Replay on the validation split.** Tier A scores four settings of the context selector (`BUDGET`, `PER_SOURCE`,
   `FLOOR`, `WEIGHTING`), read from the text of the patched file. No patched code is imported or run in the hub's
   process. A patch that changes anything the replay cannot score is refused. Tier B then runs the patched harness and
   its security and fence tests inside `runner.wrap`, and refuses without one.
3. **Archive.** `.hamstercule/meta/archive.json`, with each patch beside it as `<id>.diff`.
4. **Holdout.** One use of its budget. The same change never gets a second use, however it is written.
5. **Promotion.** `archive_only` ends here. `board_pr` posts one task that carries the patch and waits for
   `ham task approve`. Nothing is written to `ham/main`.

`ham meta status` says whether it is on, how the splits stand and how many holdout uses are left. `ham meta archive`
lists the variants kept. All three work on the hub machine, or in a run that is not shared, and are refused in a joined
clone. `run` exits with 0 for a pass, 1 for a refusal, and 2 when it could not judge the patch, for example because
`[meta]` is off.

`[meta]` is off by default. `ws.py` checks every setting and refuses unknown names, and the config template describes
them all. `ham status` and `ham task show` say that `ham meta` posted such a task, instead of calling it a newcomer's.

What differs from K033:

- **`tests/test_fences.py`, line 134, now names `cmd_meta`.** This file is outside the declared scope. Its test fails until
  every new command is named there, and the orchestrator allowed the edit.
- **The evidence check now finds a cited task however its id is written.** K033 looked for `T902` only. A proposal citing
  `t902` or `T-902` passed every step, spent a holdout use, and its text went into the published archive. The check now
  uses the safety gate's own id matcher (`meta_safety._ids`), and the test covers both forms.

## How it was checked

Everything ran on the cluster, on the code as handed in unless the table says otherwise. Logs are in `files/`.

| What ran | Result |
|---|---|
| `demo.py`: the three behaviours through `bin/ham`, with the real security tests in Tier B (`demo.log`) | all three shown |
| `test_meta_loop` (18 tests) and the tests of the three modules it calls (`meta.log`) | 73 passed |
| the `quick` check's command (`quick.log`) | 109 passed |
| `test_fences`, prompts, security, newcomers, config and context tests (`near_a.log`) | 93 passed |
| board, standing, egress and other neighbouring tests (`near_b.log`) | 245 passed |
| the extended test against K033's id pattern, in a copy (`old_pattern.log`) | fails, as it should |
| the whole `tests` check | not run |

I left the whole `tests` check to the hub: the orchestrator's note asked for it, but the task file says not to run it.

What the demo showed:

- **`[meta]` left out:** the command says it is off and exits with 2. All 601 files of the run and its repository were
  unchanged.
- **A patch to `hamstercule/gate.py`:** "refused by the safety gate", no replay ran, and 3 of 3 holdout uses were left.
- **A better patch with `board_pr`:** it passed every step, and `T001` was still `proposed` after two hub cycles.
  2 of 3 uses were left and `ham/main` had not moved.

**Not tried:** a real sandbox and a run's real history. The demo's wrap was `sh -c {cmd}`, its split tasks were made up,
and its copy of the repository had `FLOOR` set to 0.0 so that a patch had something to improve.

## Worth knowing

- The evidence check finds ids, not other wordings. "task 902", `t-902` or a task's title gets through, and is published as
  the proposer wrote it. The task that adds the proposing agent should keep holdout tasks out of what it reads.
- A promoted patch waits for a person twice: `ham task approve` for the task, then `ham task release` for the change an
  agent makes of it (not if `board.hold_newcomers` is off).
- `board_pr` is refused while `board.approval` and `board.hold_newcomers` are both off, because the hub would let the
  task in by itself. That is only checked while `[meta]` is on: turning all three off lets in a task that still waits.
- Only the four selector settings can show a gain. Prompts may change along with them, but a patch that changes prompts
  alone is refused.
- The validation split and the holdout each need `min_val_tasks` landed tasks with their agents' logs on the hub
  machine. The first proposal past the safety gate freezes the splits, so copy in the logs of members' machines before.
- `HARD_DENYLIST` in `meta_safety.py` does not name `meta_analyst.py` or `meta_pareto.py`. If `allow_paths` is opened to
  them, a patch to them passes the safety gate and is then refused by the replay, which cannot score it.
- Two defaults differ from K003: `promote` is `archive_only`, and `allow_paths` names only what the replay can score.
- `INFO.md` does not describe the command yet; it was not in the scope. K033 can be retired once this lands.
- An empty `python3 -` was started on this machine by mistake. It ran nothing.

## Anchors

DID add `ham meta run | status | archive`: a harness patch goes through safety gate, replay, archive, holdout, promotion
WHERE hamstercule/meta_analyst.py:102 run
WHERE hamstercule/cli.py:337 cmd_meta
WHERE hamstercule/ws.py:280 _check_meta
VERIFY ham compute run -- python3 tests/run.py -j 4 test_meta_loop test_meta_safety test_meta_replay test_meta_pareto
