# T019: join tests pass without curl, in the new clone location, with or without a sandbox

## What changed

Tests only; `install.sh` and `hamstercule/cli.py` are untouched, and no test is skipped.
- T006's three test changes, applied unchanged from `ham/try/T006.1` (`test_join_choice`, `test_join_summary`, `test_team`).
- `tests/test_install_reuse.py` and the `ServedCode` join test in `tests/test_team.py`: a stub `curl` (`exit 1`) in a
  temporary directory is always put first on the PATH given to `install.sh`.

## How it was checked

All on the cluster with `ham compute run`; full logs are in `files/`.
- The four targets: 16 tests pass with no curl in the image. `~/hamstercule-runs` was absent before and after, and the
  listing of the home folder did not change (`targeted.log`). In the job, HOME is `/tmp`.
- `test_join_choice` and `test_join_summary` also pass with a `bwrap` that always fails (`bwrap-fails.log`) and with
  none on PATH (`bwrap-missing.log`).
- Full suite, `--heavy -- python3 tests/run.py -j 16`: 1240 tests, OK (`full.log`).
- Not run: the tests as they were before the stub, and macOS.

Targeted run:

```
J8ad9a19cd7d8: queued, next to start
J8ad9a19cd7d8: placed on pve1-gpu
[ham] runs in localhost/ham-test:py313, sha256:13fc895c99bc8b324fc7c085748157493f25292bc688edf9e69a40e2d853da3f
curl: none  bwrap: /usr/bin/bwrap  HOME=/tmp
Probe(level='no own /proc', drop=('--proc',), error='')
ls: cannot access '/tmp/hamstercule-runs': No such file or directory
test_an_invite_link_is_the_address_and_the_code (tests.test_join_choice.JoinChoice.test_an_invite_link_is_the_address_and_the_code) ... ok
test_default_folder_is_not_here_and_uses_project_harness_when_taken (tests.test_join_choice.JoinChoice.test_default_folder_is_not_here_and_uses_project_harness_when_taken) ... ok
test_harness_found_from_environment_variable (tests.test_join_choice.JoinChoice.test_harness_found_from_environment_variable) ... ok
test_harness_found_from_parent_process_name (tests.test_join_choice.JoinChoice.test_harness_found_from_parent_process_name) ... ok
test_mismatched_harness_flag_is_overridden_with_line_printed (tests.test_join_choice.JoinChoice.test_mismatched_harness_flag_is_overridden_with_line_printed) ... ok
test_join_prints_summary_block_from_hub_and_service_without_secrets (tests.test_join_summary.JoinSummary.test_join_prints_summary_block_from_hub_and_service_without_secrets) ... /usr/local/lib/python3.13/subprocess.py:1141: ResourceWarning: subprocess 233 is still running
  _warn("subprocess %s is still running" % self.pid,
ResourceWarning: Enable tracemalloc to get the object allocation traceback
ok
test_a_ham_that_does_not_work_is_replaced (tests.test_install_reuse.InstallReuse.test_a_ham_that_does_not_work_is_replaced) ... ok
test_a_working_linked_clone_is_reused (tests.test_install_reuse.InstallReuse.test_a_working_linked_clone_is_reused) ... ok
test_a_working_wrapper_file_is_reused (tests.test_install_reuse.InstallReuse.test_a_working_wrapper_file_is_reused) ... ok
test_ham_home_set_clones_there (tests.test_install_reuse.InstallReuse.test_ham_home_set_clones_there) ... ok
test_nothing_installed_clones (tests.test_install_reuse.InstallReuse.test_nothing_installed_clones) ... ok
test_the_default_clone_is_still_updated (tests.test_install_reuse.InstallReuse.test_the_default_clone_is_still_updated) ... ok
test_without_join_it_installs_as_before (tests.test_install_reuse.InstallReuse.test_without_join_it_installs_as_before) ... ok
test_completed_answers_and_landed_retries_retire_but_keep_local_evidence (tests.test_team.ServedCode.test_completed_answers_and_landed_retries_retire_but_keep_local_evidence) ... ok
test_completed_task_branches_retire_only_after_their_landing_reaches_upstream (tests.test_team.ServedCode.test_completed_task_branches_retire_only_after_their_landing_reaches_upstream) ... ok
test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone (tests.test_team.ServedCode.test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone) ...
J8ad9a19cd7d8: running on pve1-gpu
ok

----------------------------------------------------------------------
Ran 16 tests in 37.198s

OK
tests exit 0
ls: cannot access '/tmp/hamstercule-runs': No such file or directory
home listing unchanged
```

End of the full suite:

```
1240 tests in 187s on 16 workers; slowest: test_from_the_password_to_a_finished_run 67s, test_joining_with_an_address_and_a_password_and_wo 49s, test_one_command_serves_a_run_and_works_it_with_lo 37s, test_an_existing_project_is_adopted_and_its_first_ 35s, test_any_agent_program_that_takes_a_prompt_can_wor 33s
OK
```

## Worth knowing

The task says the image has no bwrap. The image on pve1 now has `/usr/bin/bwrap` (probe: `no own /proc`), so the
no-sandbox case had to be made on purpose, as above.

## Anchors
DID put a stub curl first on PATH for install.sh in both test files, on top of T006's test changes
WHERE tests/test_install_reuse.py:27-30 setUp stubs
WHERE tests/test_team.py:1340-1343 ServedCode join test stubs
WHERE tests/test_join_summary.py:77 probe_sandbox replaced
VERIFY ham compute run -- python3 -m unittest tests/test_join_choice.py tests/test_join_summary.py tests/test_install_reuse.py tests.test_team.ServedCode
