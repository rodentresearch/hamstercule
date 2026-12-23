# part.sh A|B|C: with T019's test fixes applied, run one disjoint part of the suite.
set -e
P=$PWD/.hamstercule/board/T010/files/t019.patch
W=$(mktemp -d); cp -r . "$W/repo"; chmod -R u+w "$W/repo"; cd "$W/repo"   # the job's own files are read-only
git apply "$P"
C="test_islands test_install_reuse test_join_choice test_join_summary test_join_dir"
A="test_team"
case $1 in
  A) mods=$A;;
  C) mods=$C;;
  B) mods=$(cd tests; for f in test_*.py; do m=${f%.py}; case " $A $C " in *" $m "*) ;; *) echo $m;; esac; done);;
esac
echo "part $1: $(echo $mods | wc -w) modules"
set +e
python3 tests/run.py -j 8 $mods; echo "PART $1 exit=$?"
