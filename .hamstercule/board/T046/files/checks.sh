# T046's checks in one job (one upload), in the root of the tree: sh .hamstercule/board/T046/files/checks.sh
# The steps run side by side, 14 tests at once in all; the repeated test runs after them, so that it slows none down.
# Each step's output goes to logs46/<step>.log; what is printed is its end and its exit status.
F=.hamstercule/board/T046/files
mkdir -p logs46
rm -f logs46/*.rc

step() {
    name=$1; shift
    t=$(date +%s)
    "$@" > "logs46/$name.log" 2>&1
    rc=$?
    echo "$rc" > "logs46/$name.rc"
    {
        echo "== $name: exit $rc, $(($(date +%s) - t))s"
        tail -n 3 "logs46/$name.log" | cut -c1-300
        [ $rc = 0 ] || { echo "-- where it failed:"; grep -nE "^(FAIL|ERROR|==== FAILED)|Error|assert" "logs46/$name.log" | head -15 | cut -c1-300; }
    } > "logs46/$name.said"
    cat "logs46/$name.said"
}

# The three behaviours through bin/ham, with the real security and fence tests in Tier B.
step demo python3 $F/demo.py &
# The new tests, those of the three modules the command calls, and the fence list.
step meta python3 tests/run.py -j 5 test_meta_loop test_meta_safety test_meta_replay test_meta_pareto test_fences &
# The command of the check `quick`, as .hamstercule/config.toml gives it.
step quick python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py \
    tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py &
# The tests of what this change edits or leans on: config, CLI, board, standing, prompts, status page, publishing.
step near_a python3 tests/run.py -j 4 test_newcomer_tasks test_newcomer_record test_newcomer_influence \
    test_newcomer_stream test_standing test_prompts test_security test_hostile_outputs test_http test_private_state \
    test_ablation_config test_final_budget test_promotion_gate test_research_config &
step near_b python3 tests/run.py -j 4 test_board test_board_more test_context test_egress test_seed test_census \
    test_stat_gates test_next_integrated &
wait
# The test that sent attempt 2 back, 160 times. Neither it nor drive.py is touched by this change.
step flaky python3 tests/run.py -j 12 --slowest 1 \
    $(yes test_agents.WorkerCopies.test_cap_and_task_end_stop_running_copies | head -160)
grep -Lx 0 logs46/*.rc | grep -v flaky.rc | grep -q . && exit 1
exit 0
