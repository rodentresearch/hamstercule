#!/bin/sh
# The new tests, the tests near the change, the check `quick`, and the new tests on the code before the change
# (they must fail there), side by side in one job. From the repository root:
#   mkdir -p compute-out/base && for f in compute library; do git show 23486e9:hamstercule/$f.py > compute-out/base/$f.py; done
#   ham compute run --heavy --include compute-out/base/compute.py --include compute-out/base/library.py -- "sh .hamstercule/board/T049/files/check.sh"
L=/tmp/logs; mkdir -p $L /tmp/old && cp -r hamstercule tests bin /tmp/old/ && cp compute-out/base/*.py /tmp/old/hamstercule/
run() { n=$1; shift; { sh -c "$*" > $L/$n 2>&1; echo "exit $?" >> $L/$n; } & }
run new   "python3 tests/run.py -j 3 test_job_uploads"
run old   "cd /tmp/old && python3 tests/run.py -j 3 test_job_uploads"
run near  "python3 tests/run.py -j 12 test_security test_fix_e test_newcomer_ways test_next_budget test_next_wrap test_next_isolation test_progress test_compute_cluster test_mcp test_team test_http"
run quick "python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py"
wait
for n in near quick new; do echo "== $n"; tail -n 3 $L/$n; grep -q "^exit 0" $L/$n || tail -c 5000 $L/$n; done
echo "== old (must fail)"; grep -E "^(FAIL|ERROR|[A-Za-z.]*Error|Ran|[0-9]+ tests|exit)" $L/old
