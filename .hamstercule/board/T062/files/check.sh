# In a throwaway copy: the changed tests, then the new test alone with the fix taken out of hub.py.
d=$(mktemp -d); cp -r . "$d/t"; cd "$d/t" || exit 1
python3 tests/run.py -j 4 test_compute_cluster test_gate_review test_fix_d test_next_replay test_next_integrated 2>&1 | tail -40
echo "=== WITHOUT THE FIX"
sed -i 's/f"export HAM_ARTIFACT={shlex.quote(artifact)}; {cmd}"/cmd/' hamstercule/hub.py
grep -n 'run_remote(self, spec, tar, cmd, "eval")' hamstercule/hub.py
cd tests && python3 -m unittest test_compute_cluster.Cluster.test_an_evaluator_that_reads_ham_artifact_gives_the_same_score_on_the_cluster 2>&1 | tail -30
