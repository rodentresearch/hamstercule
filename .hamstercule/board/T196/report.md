# T196: the A/B splits run on every Hamstercule do task, loop or not

## What changed
- `hamstercule/board.py` `_ab_on` (:1396): an A/B key left unset in config.toml is now on whenever the workspace is Hamstercule itself (every path in `selfupdate.MARKERS` exists under `ws.root`). The `loop.live(st)` condition is gone. A key set true is still on everywhere, a key set false (`ws.explicit_key`) is still off, and a tree without the markers still gets no split. `st` stays in the signature so callers don't change. The docstring now states this rule.
- `hamstercule/board.py` :1479–1480: the comment at the context selector in `issue()` now reads "by default on Hamstercule's own tree, loop or not".
- `tests/test_seed.py`: I renamed the unit test to `test_ab_on_by_itself_on_the_hamstercule_tree_loop_or_not_and_an_explicit_false_wins`. Its two no-loop asserts (`{}` and `{"loop": {"phase": "done"}}`) now expect True. Its asserts for a non-Hamstercule tree (False) and an explicit false (False) are unchanged.
- `tests/test_seed.py`: I added `ABSplit.test_a_do_task_on_the_hamstercule_tree_with_no_loop_records_all_four_arms`. It puts the two marker files in a BoardTeam's roots, leaves config unset and starts no loop, then issues T001–T008. It checks that:
  - every `task_open` has exactly the arm keys seed, map, skill and context;
  - each arm follows its bit (0 seed, 1 map, 2 skill, 3 context);
  - T008 has no `context` record and no context section in its prompt, while T001 has one.

Nothing else changed: the bit layout, what each arm hands an agent, `[board] context` and the off arm's prompt are all as before.

## How it was checked
`ham compute run -- sh -c 'cd tests && python3 -m unittest test_seed test_context test_prompts test_board'` ran as job J614dead0079a on pve1-cpu. Result: **Ran 85 tests, OK** (log in `files/run.txt`). I did not run the full `tests` check here; the hub runs it.

The new end-to-end test cannot pass on the old `_ab_on`. With no loop, the old function returns False, so no `context` key is recorded, and the arm-key set check fails. I reasoned this from the code; I did not run the test against the old version.

## Worth knowing
- Test or tool code that issues do tasks on a real Hamstercule checkout (one with `hamstercule/hub.py` and `bin/ham`) now gets all four splits by default. Set the key false in config.toml to opt out.

## Anchors
DID unset A/B keys split every do task on the Hamstercule tree, R&D loop or not
WHERE hamstercule/board.py:1396-1405 _ab_on
WHERE tests/test_seed.py:374-398 ABSplit.test_a_do_task_on_the_hamstercule_tree_with_no_loop_records_all_four_arms
VERIFY cd tests && python3 -m unittest test_seed.ABSplit test_context
