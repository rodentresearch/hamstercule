#!/bin/sh
# T180 check: census unit tests, then the context census on this node's landed do-task logs.
F=.hamstercule/board/T180/files
I=$F/in
python3 tests/run.py -j 4 test_census 2>&1 | tail -8
run() { python3 -m hamstercule.census context $I/streams/*.json --prompts $I/prompts --repo $I/repo.bundle --state $I/state.json --events $I/events.jsonl "$@"; }
run; echo "table exit $?"
run --json > $F/context.jsonl; echo "json exit $?"
python3 -m hamstercule.census context $I/streams/*.json --prompts $I/prompts; echo "no-repo exit $?"
python3 - <<'PY'
import json
F = ".hamstercule/board/T180/files/context.jsonl"
for l in open(F):
    r = json.loads(l)
    if "parts" in r:
        print(r["task"], (r["base"] or "")[:8], r["agents_source"], {k: (v["chars"], v["items"], v["used"]) for k, v in r["parts"].items()})
PY
git worktree list | wc -l; ls /tmp | grep -c census- || true
