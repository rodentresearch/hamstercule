#!/bin/sh
# This worktree alone, at the same time: Linux's answers before and after the change, and whether the new tests notice faults.
mkdir /tmp/w && cp -r . /tmp/w && cd /tmp/w || exit 9
python3 .hamstercule/board/T001/files/same_on_linux.py > /tmp/same.log 2>&1 &
same=$!
python3 .hamstercule/board/T001/files/mutants.py > /tmp/mutants.log 2>&1
echo "== faults put into drive.py: exit $?"; cut -c1-150 /tmp/mutants.log
wait $same; echo "== the same on Linux: exit $?"; tail -2 /tmp/same.log | cut -c1-600
python3 -m unittest tests/test_macos_sandbox.py 2>&1 | tail -4
