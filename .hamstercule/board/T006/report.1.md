# T006: join tests match the new clone location and no-sandbox behaviour

## What changed

Tests only; `hamstercule/cli.py` is untouched.
- `tests/test_team.py` (`ServedCode` join test): both joins, alice's and bob's through `install.sh`, run with HOME set to
  their own temporary home, and the clone is expected in `hamstercule-runs` there. As in T003's patch.
- `tests/test_join_summary.py`: `drive.probe_sandbox` is replaced with one that finds a sandbox, so the result does not
  depend on the machine. As in T003's patch.
- `tests/test_join_choice.py` (default folder): **differs from T003's patch**, which replaced `_short_lived` with "no",
  so the test would have skipped the new location and kept the real HOME. Here HOME is a temporary folder for the
  joins, the install and the taken names are in its `hamstercule-runs`, and the real `_join_base` picks the folder.
  The same names are expected as before (`-agy-3`, `-agy-4`, and the existing clone reused).

## How it was checked

On Linux, where bubblewrap works (`probe: level='full'`), in this worktree (3e304b4, which has T003). T003's patch
applied cleanly. The full suite was not run; the hub does that.
- Before, with a throwaway HOME: the default-folder test and the `ServedCode` join test failed, and left 3 clones in
  that HOME's `hamstercule-runs`. `test_join_summary` passed, as there is a sandbox here (`files/before.log`).
- After, with a throwaway HOME: all pass, and that HOME is still empty.
- After, with the real HOME: all pass; `~/hamstercule-runs` did not exist before and does not now.
- After, with a `bwrap` that always fails first on PATH (no sandbox can be made): `test_join_choice` and
  `test_join_summary` pass. The old `test_join_summary` fails there (`1 != 0`), so the change is what fixes it.
- Not run on macOS.

Output of the runs after the change (`files/after.log`):

```
## throwaway HOME
probe: Probe(level='full', drop=(), error='')
...../usr/lib/python3.13/subprocess.py:1140: ResourceWarning: subprocess 1570 is still running
  _warn("subprocess %s is still running" % self.pid,
ResourceWarning: Enable tracemalloc to get the object allocation traceback
.
----------------------------------------------------------------------
Ran 6 tests in 0.777s

OK
exit 0
test_completed_answers_and_landed_retries_retire_but_keep_local_evidence (tests.test_team.ServedCode.test_completed_answers_and_landed_retries_retire_but_keep_local_evidence) ... ok
test_completed_task_branches_retire_only_after_their_landing_reaches_upstream (tests.test_team.ServedCode.test_completed_task_branches_retire_only_after_their_landing_reaches_upstream) ... ok
test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone (tests.test_team.ServedCode.test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone) ... ok

----------------------------------------------------------------------
Ran 3 tests in 14.703s

OK
exit 0
HOME after:
/tmp/tmp.VFNDMxqpeY
## real HOME
probe: Probe(level='full', drop=(), error='')
...../usr/lib/python3.13/subprocess.py:1140: ResourceWarning: subprocess 5149 is still running
  _warn("subprocess %s is still running" % self.pid,
ResourceWarning: Enable tracemalloc to get the object allocation traceback
.
----------------------------------------------------------------------
Ran 6 tests in 0.811s

OK
exit 0
...
----------------------------------------------------------------------
Ran 3 tests in 15.252s

OK
exit 0
ls: cannot access '/home/swiftie/hamstercule-runs': No such file or directory
## bwrap that fails, first on PATH
probe: Probe(level='', drop=(), error='bubblewrap is installed but cannot make a sandbox here: no sandbox here')
...../usr/lib/python3.13/subprocess.py:1140: ResourceWarning: subprocess 8718 is still running
  _warn("subprocess %s is still running" % self.pid,
ResourceWarning: Enable tracemalloc to get the object allocation traceback
.
----------------------------------------------------------------------
Ran 6 tests in 0.799s

OK
exit 0
## same, test_join_summary as before the change
F
======================================================================
FAIL: test_join_prints_summary_block_from_hub_and_service_without_secrets (tests.zz_old_summary.JoinSummary.test_join_prints_summary_block_from_hub_and_service_without_secrets)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/home/swiftie/test/hamstercule-dev/.ham-node/wt/T006.do/tests/zz_old_summary.py", line 86, in test_join_prints_summary_block_from_hub_and_service_without_secrets
    self.assertEqual(rc, 0)
    ~~~~~~~~~~~~~~~~^^^^^^^
AssertionError: 1 != 0

----------------------------------------------------------------------
Ran 1 test in 0.798s

FAILED (failures=1)
```

## Anchors
DID made the three join tests expect ~/hamstercule-runs under a temporary HOME, and not need a sandbox
WHERE tests/test_join_choice.py:90 test_default_folder_is_not_here_and_uses_project_harness_when_taken
WHERE tests/test_join_summary.py:77 probe_sandbox replaced
WHERE tests/test_team.py:1349 clone found in hamstercule-runs
VERIFY python3 -m unittest tests/test_join_choice.py tests/test_join_summary.py tests.test_team.ServedCode
