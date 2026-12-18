"""T205 sweep 2: absolute relevance (context.relevance), a relevance minimum without and with a seed-file hit, and
the floor; scored by T204's replay rule, against ham/main's selector (files/context_before.py)."""
import glob, importlib.util, json, re, sys
sys.path.insert(0, ".")
from hamstercule import context as C
from hamstercule.ws import Workspace
F = ".hamstercule/board/T205/files"
spec = importlib.util.spec_from_file_location("hamstercule.context_before", f"{F}/context_before.py")
B = importlib.util.module_from_spec(spec); spec.loader.exec_module(B)
ws = Workspace(f"{F}/in/ws")
st = ws.read_json(ws.p("board", "state.json")) or {}
events = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict)]
tasks = []
for log in sorted(glob.glob(f"{F}/in/streams/T*.do.1.json")):
    r, _ = C.replay_task(ws, st, events, re.match(r"T\d+", log.split("/")[-1]).group(0), log)
    if r: tasks.append(r)
N = len(tasks)
def measure(sel):
    out = {s: dict.fromkeys(("picked", "chars", "used", "used_chars", "wanted"), 0) for s in (*C.SOURCES, "all")}
    empty, got_used = 0, set()
    for r in tasks:
        for s, _ in r["used"]:
            out[s]["wanted"] += 1; out["all"]["wanted"] += 1
        got = sel(r); empty += not got
        for c in got:
            n, u = len(c["line"]) + 1, (c["source"], c["id"]) in r["used"]
            if u: got_used.add((r["task"], c["source"], c["id"]))
            for k in (c["source"], "all"):
                x = out[k]; x["picked"] += 1; x["chars"] += n; x["used"] += u; x["used_chars"] += n * u
    for x in out.values():
        x["precision"] = x["used"] / x["picked"] if x["picked"] else None
        x["ucs"] = x["used_chars"] / x["chars"] if x["chars"] else None
        x["recall"] = x["used"] / x["wanted"] if x["wanted"] else None
    return out, empty, got_used
f = lambda v: "   -" if v is None else f"{v:.2f}"
def row(name, m, empty, lost=""):
    a = m["all"]
    return (f"{name:<40} items/task {a['picked']/N:4.1f} chars/task {a['chars']/N:5.0f} empty {empty:2d} | all "
            f"P {f(a['precision'])} UCS {f(a['ucs'])} R {f(a['recall'])} ({a['used']}/{a['picked']} of {a['wanted']}) | "
            + " ".join(f"{s} {f(m[s]['precision'])}/{f(m[s]['ucs'])}/{f(m[s]['recall'])} {m[s]['used']}/{m[s]['picked']}"
                       for s in C.SOURCES) + lost)
print("n", N, "landed do tasks;", sum(len(r["cands"]) for r in tasks), "candidates;", sum(len(r["used"]) for r in tasks), "used")
bm, be, bu = measure(lambda r: B.select(r["cands"], r["query"], r["files"], r["at"], None))
print(row("BEFORE ham/main 5000/3/0.5/cap", bm, be))
res = {}
for rm in (0.3, 0.4, 0.5, 0.6, 2.0):
    for fr in (0.0, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4):
        for tm in (0.2, 0.25, 0.3):
            for fl in (0.3, 0.4, 0.5, 0.6, 0.7):
                kw = dict(floor=fl, rel_min={"library": rm, "lesson": rm, "team": tm}, file_rel=fr)
                m, e, u = measure(lambda r: C.select(r["cands"], r["query"], r["files"], r["at"], None, **kw))
                name = f"min={rm:g} file={fr:g} team={tm:g} floor={fl:g}"
                res[name] = m
                print(row(name, m, e, " lost " + ",".join(f"{t}:{i}" for t, s, i in sorted(bu - u)) if bu - u else ""))

