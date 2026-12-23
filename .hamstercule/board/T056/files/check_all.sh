#!/bin/sh
# The checks of T056 but the whole suite, from the repository root: three jobs, sent at the same time.
#   mkdir -p compute-out && git archive -o compute-out/base.tar 4131faa7 hamstercule tests
#   I="--include compute-out/base.tar --include .hamstercule/board/T045/files/parity.py"
#   for g in tests1 tests2 compare; do
#     ham compute run --heavy $I -- "sh .hamstercule/board/T056/files/check_all.sh $g" & done; wait
F=.hamstercule/board/T056/files; L=/tmp/logs; S=$(date +%s)
mkdir -p $L
run() { n=$1; shift; { sh -c "$*" > $L/$n 2>&1; echo "exit $? after $(($(date +%s) - S)) s" >> $L/$n; } & }
case $1 in
tests1)     # this change's tests, those of what it touches most, the check `quick`
  run new       "python3 tests/run.py -j 3 test_island_rounds"
  run rounds    "python3 tests/run.py -j 3 test_rounds test_next_blind test_blind_prompt test_newcomer_planners test_islands"
  run gates     "python3 tests/run.py -j 3 test_ablation_engine test_promotion_gate test_novelty_gate test_final_budget"
  run quick     "python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py" ;;
tests2)     # tests of what reads slots, the record, the prompts and the configuration
  run flow      "python3 tests/run.py -j 4 test_research_flow test_next_integrated test_handoffs test_orchestration_integration"
  run prompts   "python3 tests/run.py -j 4 test_prompts test_context test_fences test_metrics test_lineage test_mcp_lineage"
  run config    "python3 tests/run.py -j 4 test_ablation_config test_fix_f test_fix_d test_independent_dead_ends test_seed test_codemap" ;;
compare)    # against 4131faa7 with the setting off, under other seeds, what the niche does, one rule broken at a time
  mkdir -p /tmp/base && tar -xf compute-out/base.tar -C /tmp/base
  run new       "python3 tests/run.py -j 3 test_island_rounds"
  run parity    "python3 .hamstercule/board/T045/files/parity.py /tmp/base ."
  run salt      "python3 $F/salt.py 12 4"
  run shares    "python3 $F/shares.py 4 12"
  run cost      "python3 $F/cost.py"
  run mutate    "python3 $F/mutate.py" ;;
esac
wait
for f in $L/*; do echo "== $(basename $f): $(tail -n 1 $f)"; grep -hE "^(Ran|[0-9]+ tests in|OK|FAILED|salted|cost)|SURVIVED|NOT APPLIED|of [0-9]+ noticed|DIFFER" $f | cut -c1-160; done
for f in $L/*; do tail -n 1 $f | grep -q "exit 0" || { echo "######## $(basename $f)"; tail -c 5000 $f; }; done
for n in parity shares mutate; do [ -f $L/$n ] && { echo "-------- $n"; cut -c1-420 $L/$n; }; done
exit 0
