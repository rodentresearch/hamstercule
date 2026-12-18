#!/bin/sh
# T205: T204's replay before (ham/main's context.py) and after (this change) on the same landed do tasks, the picks
# for the three tasks named in the task, and the tests near the change.
F=.hamstercule/board/T205/files
I=$F/in
rm -rf /tmp/t205old; mkdir -p /tmp/t205old; cp -r hamstercule /tmp/t205old/; cp $F/context_before.py /tmp/t205old/hamstercule/context.py
H=$PWD; (cd /tmp/t205old && python3 -m hamstercule.context replay $H/$I/streams/*.json --root $H/$I/ws) > $F/replay_before.txt; echo "before exit $?"
python3 -m hamstercule.context replay $I/streams/*.json --root $I/ws > $F/replay_after.txt; echo "after exit $?"
python3 - <<'PY' > $F/picks.txt
import glob, importlib.util, re, sys
sys.path.insert(0, ".")
from hamstercule import context as C
from hamstercule.ws import Workspace
F = ".hamstercule/board/T205/files"
spec = importlib.util.spec_from_file_location("hamstercule.context_before", f"{F}/context_before.py")
B = importlib.util.module_from_spec(spec); spec.loader.exec_module(B)
ws = Workspace(f"{F}/in/ws")
st = ws.read_json(ws.p("board", "state.json")); ev = ws.read_jsonl(ws.p("events.jsonl"))
for t in ("T200", "T202", "T204"):
    r, _ = C.replay_task(ws, st, ev, t, f"{F}/in/streams/{t}.do.1.json")
    for name, m in (("before", B), ("after", C)):
        got = m.select(r["cands"], r["query"], r["files"], r["at"], None)
        print(t, name, len(got), "items", sum(len(c["line"]) + 1 for c in got), "chars:",
              " ".join(f"{c['id']}{'*' if (c['source'], c['id']) in r['used'] else ''}(rel {c['rel']:.2f})" for c in got))
PY
echo "picks exit $?"; cat $F/picks.txt
python3 tests/run.py -j 8 test_context test_recall test_prompts test_board test_census test_board_more 2>&1 | tail -4
