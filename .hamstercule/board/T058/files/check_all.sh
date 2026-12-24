#!/bin/sh
# The checks of T058 but the whole suite, from the repository root: jobs that need nothing of each other, sent at once.
#   mkdir -p compute-out && git archive -o compute-out/base.tar HEAD hamstercule tests
#   I="--include compute-out/base.tar --include .hamstercule/board/T045/files/parity.py"
#   for g in new tests1 tests2 tests3 tests4 parity "hubparity 0 2" "hubparity 1 2" "salt 12" "salt 60 improves" "mutate 0 2" "mutate 1 2"; do
#     ham compute run --heavy $I -- "sh .hamstercule/board/T058/files/check_all.sh $g" & done; wait
F=.hamstercule/board/T058/files; L=/tmp/logs; S=$(date +%s)
mkdir -p $L /tmp/base
[ -f compute-out/base.tar ] && tar -xf compute-out/base.tar -C /tmp/base
run() { n=$1; shift; { sh -c "$*" > $L/$n 2>&1; echo "exit $? after $(($(date +%s) - S)) s" >> $L/$n; } & }
case $1 in
new)
  run new       "python3 tests/run.py -j 8 test_family_rounds" ;;
tests1)     # rounds, islands, blind slots; the check `quick`
  run rounds    "python3 tests/run.py -j 6 test_island_rounds test_islands test_rounds test_blind_prompt test_newcomer_planners"
  run quick     "python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py" ;;
tests2)     # who is given which task
  run hub       "python3 tests/run.py -j 8 test_team test_dispatch test_orchestration_integration test_standing test_routing test_scope_busy test_topology" ;;
tests4)     # the board, whose tasks go through the same order of offers and the same waits
  run board     "python3 tests/run.py -j 8 test_board test_board_more test_multi_harness test_parallel_queue test_node_update" ;;
tests3)     # what reads slots, the record, the prompts and the configuration
  run flow      "python3 tests/run.py -j 4 test_research_flow test_next_integrated test_handoffs test_independent_dead_ends test_seed"
  run prompts   "python3 tests/run.py -j 4 test_prompts test_context test_fences test_metrics test_lineage test_mcp_lineage test_ablation_config" ;;
parity)     # rounds without a hub, against the base commit with the setting off; the draws in simulated runs
  run parity    "python3 .hamstercule/board/T045/files/parity.py /tmp/base ."
  run strategy  "python3 $F/strategy.py 100 0 1 2 3 4 5" ;;
hubparity)  # the same with a hub and nodes of several families
  run hubparity "python3 $F/hub_parity.py /tmp/base . $2 $3" ;;
salt)       # the new tests under other seeds
  run salt      "python3 $F/salt.py ${2:-12} $3" ;;
mutate)     # one rule broken at a time
  run mutate    "python3 $F/mutate.py $2 $3" ;;
esac
wait
for f in $L/*; do echo "== $(basename $f): $(tail -n 1 $f)"; grep -hE "^(Ran|[0-9]+ tests in|OK|FAILED|salted)|SURVIVED|NOT APPLIED|of [0-9]+ noticed|DIFFER" $f | cut -c1-200; done
for f in $L/*; do tail -n 1 $f | grep -q "exit 0" || { echo "######## $(basename $f)"; tail -c 6000 $f; }; done
for n in parity hubparity strategy mutate; do [ -f $L/$n ] && { echo "-------- $n"; cut -c1-300 $L/$n; }; done
exit 0
