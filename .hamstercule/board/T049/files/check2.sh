#!/bin/sh
# Attempt 2. The change's own tests, its neighbours and `quick`; then the timing test that failed on the hub, on the base
# commit and on this change in turn, on one machine. From the repository root:
#   mkdir -p compute-out/base && for f in compute library; do git show 23486e9:hamstercule/$f.py > compute-out/base/$f.py; done
#   ham compute run --heavy --host pve2-gpu --include compute-out/base/compute.py --include compute-out/base/library.py -- "sh .hamstercule/board/T049/files/check2.sh"
L=/tmp/logs; mkdir -p $L /tmp/old && cp -r hamstercule tests bin /tmp/old/ && cp compute-out/base/*.py /tmp/old/hamstercule/
new=$(pwd); me=$new/.hamstercule/board/T049/files/timing.py
echo "cpus $(nproc) load $(cut -d' ' -f1-3 /proc/loadavg)"
run() { n=$1; shift; { sh -c "$*" > $L/$n 2>&1; echo "exit $?" >> $L/$n; } & }
run new   "python3 tests/run.py -j 3 test_job_uploads"
run near  "python3 tests/run.py -j 12 test_security test_fix_e test_newcomer_ways test_next_budget test_next_wrap test_next_isolation test_progress test_compute_cluster test_mcp test_team test_http test_parallel_queue"
run quick "python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py"
wait
for n in near quick new; do echo "== $n"; tail -n 3 $L/$n; grep -q "^exit 0" $L/$n || tail -c 5000 $L/$n; done
pair() { for i in 1 2 3 4 5; do python3 $me /tmp/old 1 "$1 base  "; python3 $me $new 1 "$1 change"; done; }
echo "== timing, nothing of ours beside it, base and change in turn"; pair idle
