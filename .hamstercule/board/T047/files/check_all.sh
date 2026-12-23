#!/bin/sh
# Every check of T047 but the whole suite, in one job (one upload), from the repository root:
#   git diff > .hamstercule/board/T047/files/change.patch      # taken back there to get the tree as it was before
#   ham compute run --heavy -- sh .hamstercule/board/T047/files/check_all.sh
# A job cannot write in its own folder (K017), so everything runs in copies under /tmp. The parts do not depend on each
# other and run side by side, but for the one that measures time.
F=.hamstercule/board/T047/files; L=/tmp/logs; N=/tmp/new; B=/tmp/base
mkdir -p $L $N $B && cp -r . $N && cp -r . $B
(cd $B && git apply -R --exclude='.hamstercule/*' $F/change.patch) || { echo "cannot make the tree of before"; exit 1; }
cp -r $B $B.new && cp $N/tests/test_board_airlock.py $B.new/tests/
run() { n=$1; shift; { s=$(date +%s); sh -c "$*" > $L/$n 2>&1; echo "exit $? in $(($(date +%s) - s))s" >> $L/$n; } & }
(cd $N && python3 $F/scale.py 1000 200) > $L/scale 2>&1; echo "exit $?" >> $L/scale
run new      "cd $N && python3 tests/run.py -j 4 test_board_airlock"
run onbase   "cd $B.new && python3 tests/run.py -j 2 test_board_airlock.Shared"
run today    "cd $B && python3 $F/today.py"
run with     "cd $N && python3 $F/today.py '{\"airlock\": true}'"
run quick    "cd $N && python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py"
run parity   "cd $N && python3 $F/parity.py $B $N"
run parity2  "cd $N && python3 $F/parity.py $B $N 'airlock = false'"
run board    "cd $N && python3 tests/run.py -j 4 test_board"
run others   "cd $N && python3 tests/run.py -j 4 test_fix_e test_fix_f test_airlock test_metrics test_feed"
wait
for f in $L/*; do echo "== $(basename $f): $(tail -n 1 $f)"; done
for f in $L/*; do echo "-------- $(basename $f)"; tail -c ${TAIL:-7000} $f; done
