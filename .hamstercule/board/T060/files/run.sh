#!/bin/bash
# In one job, side by side: the new test on this change, the same test on the old node.py (it must fail), the
# neighbouring test files, and the check `quick`. Each part has its own copy of the tree's code only where it differs.
W=/tmp/w; O=/tmp/o; rm -rf $W $W.old $O; mkdir $O; cp -r . $W; cp -r . $W.old
(cd $W.old && patch -s -R -p1 < .hamstercule/board/T060/files/node.patch) || exit 9
export GIT_CONFIG_GLOBAL=/tmp/gc; git config --global user.name t; git config --global user.email t@t; git config --global init.defaultBranch main
part() { local n=$1 d=$2; shift 2; (cd $d && timeout 600 "$@" > $O/$n 2>&1; echo "exit $?" >> $O/$n) & }
part 0.new $W python3 -m unittest tests.test_security.Submodules
part 1.new-on-old-node $W.old python3 -m unittest tests.test_security.Submodules
part 2.quick $W python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py
for m in test_security test_node test_board test_compute_cluster; do part 3.$m $W python3 tests/$m.py; done
wait; for f in $O/*; do echo "== ${f#$O/}"; tail -n 14 $f; done
