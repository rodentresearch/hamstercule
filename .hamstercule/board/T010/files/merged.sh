# The change on top of the integration branch: a copy of this tree with main.patch applied, then the islands tests and `quick`, side by side.
# First: git diff --binary HEAD refs/remotes/ham/ham/main > .hamstercule/board/T010/files/main.patch
set -e
here=$PWD; t=$(mktemp -d); tar cf - --exclude=.git --exclude=.hamstercule . | tar xf - -C "$t"; cd "$t"
git init -q . ; git apply --whitespace=nowarn "$here/.hamstercule/board/T010/files/main.patch"; ls hamstercule/meta_pareto.py hamstercule/islands.py
python3 -m unittest tests/test_islands.py > a.log 2>&1 & a=$!
python3 -m unittest tests/test_next_config.py tests/test_next_blind.py tests/test_next_monitor.py tests/test_next_replay.py tests/test_next_wrap.py tests/test_next_release.py > b.log 2>&1 & b=$!
code=0; wait $a || code=1; wait $b || code=1; tail -n 4 a.log b.log; exit $code
