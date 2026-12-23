#!/bin/sh
# The integration branch (main.tar.gz: `git archive --format=tar.gz -o main.tar.gz 3c9a5f3`, laid next to this file) with
# this change over it, which is the merge: neither file changed there.
# One part a job, so that they run side by side: failed (what failed attempt 2), touched (the new tests with the modules
# the change touches) or quick (the `quick` check).
F=$PWD/.hamstercule/board/T001/files
mkdir /tmp/m && tar -xzf "$F/main.tar.gz" -C /tmp/m && cp hamstercule/drive.py /tmp/m/hamstercule/ &&
    cp tests/test_macos_sandbox.py /tmp/m/tests/ && cd /tmp/m || exit 9
case $1 in
failed) python3 tests/run.py -j 8 $(cat "$F/failed-in-attempt-2.txt") ;;
touched) python3 tests/run.py -j 8 test_macos_sandbox test_agents test_drive test_egress test_service_health \
    test_join_dir test_next_isolation test_node ;;
quick) python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py \
    tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py ;;
esac > /tmp/part.log 2>&1
rc=$?; echo "== $1: exit $rc"; grep "^FAIL\|^ERROR\|Error:" /tmp/part.log | cut -c1-220 | head -20; tail -3 /tmp/part.log | cut -c1-300; exit $rc
