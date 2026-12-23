# part.sh N OF: with T019's test fixes applied to a copy (a job's own files are read-only), run every OF-th test module from the N-th.
set -e
P=$PWD/.hamstercule/board/T010/files/t019.patch
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
cp -r . "$W/repo"; chmod -R u+w "$W/repo"; cd "$W/repo"
git apply "$P"
mods=$(cd tests; ls test_*.py | sed 's/\.py$//' | awk -v n="$1" -v of="$2" 'NR % of == n % of')
echo "part $1 of $2:" $mods
set +e
python3 tests/run.py -j 6 $mods; echo "PART $1 exit=$?"
