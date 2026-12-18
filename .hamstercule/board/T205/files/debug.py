"""T205: why library entries and lessons still pass for some tasks (rel, hit, score of each pick)."""
import glob, re, sys
sys.path.insert(0, ".")
from hamstercule import context as C
from hamstercule.ws import Workspace
F = ".hamstercule/board/T205/files"
ws = Workspace(f"{F}/in/ws")
st = ws.read_json(ws.p("board", "state.json")) or {}
events = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict)]
hitpass = relpass = 0; usedhit = usedrel = 0
for log in sorted(glob.glob(f"{F}/in/streams/T*.do.1.json")):
    tid = re.match(r"T\d+", log.split("/")[-1]).group(0)
    r, why = C.replay_task(ws, st, events, tid, log)
    if not r:
        continue
    got = C.select(r["cands"], r["query"], r["files"], r["at"], None, floor=0.3,
                   rel_min={"library": 0.4, "lesson": 0.4, "team": 0.4})
    for c in got:
        u = (c["source"], c["id"]) in r["used"]
        if c["source"] in ("library", "lesson"):
            if c["rel"] >= 0.4: relpass += 1; usedrel += u
            else: hitpass += 1; usedhit += u
    if tid in ("T200", "T202", "T204", "T183", "T210"):
        print(tid, "files", r["files"], "query words", len(r["query"]))
        for c in got:
            print(f"  {c['source']:<7} {c['id']:<8} rel {c['rel']:.2f} hit {c['hit']:.2f} files {sorted(c['files'])} "
                  f"score {c['score']:.2f} used {(c['source'], c['id']) in r['used']} | {c['text'][:90]}")
print("library+lesson picks passing by rel>=0.4:", relpass, "used", usedrel, "; by hit only:", hitpass, "used", usedhit)
