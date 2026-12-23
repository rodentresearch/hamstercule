#!/bin/sh
# Every check of T045 but the whole suite, in one job (one upload), from the repository root:
#   mkdir -p compute-out && git archive -o compute-out/base.tar 9f23371 hamstercule tests
#   ham compute run --heavy --include compute-out/base.tar -- "sh .hamstercule/board/T045/files/check_all.sh"
F=.hamstercule/board/T045/files; L=/tmp/logs; T=test_ablation_engine
mkdir -p $L /tmp/base && tar -xf compute-out/base.tar -C /tmp/base && cp tests/$T.py /tmp/base/tests/
run() { n=$1; shift; { sh -c "$*" > $L/$n 2>&1; echo "exit $?" >> $L/$n; } & }
# the tests: this change's, its neighbours', the check `quick`
run new       "python3 tests/run.py -j 4 $T"
run rounds    "python3 tests/run.py -j 2 test_rounds test_gate_review"
run flow      "python3 tests/run.py -j 2 test_research_flow test_next_integrated test_ablation"
run platform  "python3 tests/run.py -j 2 test_platform test_fences"
run prompts   "python3 tests/run.py -j 2 test_prompts test_next_signals test_context"
run metrics   "python3 tests/run.py -j 2 test_metrics test_next_replay"
run quick     "python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py"
run config    "python3 -m unittest tests/test_ablation_config.py"
wait
# against 9f23371, in a shared run, and with one safeguard broken at a time
run parity    "python3 $F/parity.py /tmp/base ."
run parityoff "python3 $F/parity.py /tmp/base . 'enabled = false'"
run offbase   "cd /tmp/base && python3 tests/run.py -j 1 $T.Ablation.test_off_a_round_leaves_the_events_and_files_it_always_did"
run hub       "python3 $F/hub_check.py"
run mutate0   "python3 $F/mutate.py 0 2"
run mutate1   "python3 $F/mutate.py 1 2"
wait
for f in $L/*; do echo "== $(basename $f): $(tail -n 1 $f)"; grep -hE "^(Ran|[0-9]+ tests in|OK|FAILED|parity)|SURVIVED|NOT APPLIED|of [0-9]+ noticed" $f | cut -c1-110; done
for f in $L/*; do tail -n 1 $f | grep -q "exit 0" || { echo "######## $(basename $f)"; tail -c 6000 $f; }; done
for n in parity parityoff hub mutate0 mutate1; do echo "-------- $n"; cut -c1-300 $L/$n; done
