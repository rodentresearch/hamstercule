"""T205: absolute relevance variants and thresholds, scored by T204's replay on this node's landed do tasks."""
import glob, importlib.util, json, math, re, statistics, sys
sys.path.insert(0, ".")
from hamstercule import context as C, seed
from hamstercule.ws import Workspace

F = ".hamstercule/board/T205/files"
spec = importlib.util.spec_from_file_location("hamstercule.context_before", f"{F}/context_before.py")
B = importlib.util.module_from_spec(spec); spec.loader.exec_module(B)

ws = Workspace(f"{F}/in/ws")
st = ws.read_json(ws.p("board", "state.json")) or {}
events = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict)]
tasks, skipped = [], []
for log in sorted(glob.glob(f"{F}/in/streams/T*.do.1.json")):
    tid = re.match(r"T\d+", log.split("/")[-1]).group(0)
    r, why = C.replay_task(ws, st, events, tid, log)
    (tasks.append(r) if r else skipped.append((tid, why)))
print("n", len(tasks), "tasks", " ".join(r["task"] for r in tasks))
print("skipped", skipped)
print("cands", sum(len(r["cands"]) for r in tasks), "used", sum(len(r["used"]) for r in tasks),
      {s: sum(x == s for r in tasks for x, _ in r["used"]) for s in C.SOURCES})

cand_rel = C.relevance

def qshare(texts, query):
    bags = [set(seed.words(x)) for x in texts]; n = len(bags)
    if n < 2:
        return [1.0 if b else 0.0 for b in bags]
    df = {}
    for b in bags:
        for w in b: df[w] = df.get(w, 0) + 1
    idf = {w: math.log(n / k) / math.log(n) for w, k in df.items()}
    q = {w for w in seed.words(query) if w in idf}
    tot = sum(idf[w] for w in q)
    return [sum(idf[w] for w in b & q) / tot if tot else 0.0 for b in bags]

def geo(texts, query):
    return [math.sqrt(a * b) for a, b in zip(cand_rel(texts, query), qshare(texts, query))]

VARIANTS = {"cand": cand_rel, "qshare": qshare, "geo": geo}

def measure(sel):
    out = {s: dict.fromkeys(("picked", "chars", "used", "used_chars", "wanted"), 0) for s in (*C.SOURCES, "all")}
    empty, per = 0, {}
    for r in tasks:
        for s, _ in r["used"]:
            out[s]["wanted"] += 1; out["all"]["wanted"] += 1
        got = sel(r)
        per[r["task"]] = [c["id"] for c in got]
        empty += not got
        for c in got:
            n, u = len(c["line"]) + 1, (c["source"], c["id"]) in r["used"]
            for k in (c["source"], "all"):
                x = out[k]; x["picked"] += 1; x["chars"] += n; x["used"] += u; x["used_chars"] += n * u
    for x in out.values():
        x["precision"] = x["used"] / x["picked"] if x["picked"] else None
        x["ucs"] = x["used_chars"] / x["chars"] if x["chars"] else None
        x["recall"] = x["used"] / x["wanted"] if x["wanted"] else None
    return out, empty, per

f = lambda v: "   -" if v is None else f"{v:.2f}"
N = len(tasks)
def row(name, m, empty):
    a = m["all"]
    return (f"{name:<34} items/task {a['picked']/N:4.1f} chars/task {a['chars']/N:5.0f} empty {empty:2d} | all "
            f"P {f(a['precision'])} UCS {f(a['ucs'])} R {f(a['recall'])} (used {a['used']}/{a['wanted']}) | "
            + " ".join(f"{s} {f(m[s]['precision'])}/{f(m[s]['recall'])} n{m[s]['picked']}" for s in C.SOURCES))

results = {}
for name, kw in (("before 6000/3/0/add (T184)", dict(budget=6000, per_source=3, floor=0.0, weighting="add")),
                 ("before 5000/3/0.5/cap (ham/main)", {})):
    m, e, per = measure(lambda r: B.select(r["cands"], r["query"], r["files"], r["at"], None, **kw))
    results[name] = (m, e, per); print(row(name, m, e))
    for t in ("T200", "T202", "T204"):
        print("   ", t, per.get(t))

# where used and unused candidates fall on each scale
for vn, fn in VARIANTS.items():
    C.relevance = fn
    us, un = {}, {}
    for r in tasks:
        sel = C.select(r["cands"], r["query"], r["files"], r["at"], None, budget=10**9, per_source=10**6, floor=-1,
                       rel_min={"library": -1, "lesson": -1, "team": -1})
        for c in sel:
            (us if (c["source"], c["id"]) in r["used"] else un).setdefault(c["source"], []).append(c["rel"])
    for s in C.SOURCES:
        q = lambda xs: [round(v, 2) for v in statistics.quantiles(xs, n=10)] if len(xs) > 2 else xs
        print(f"rel {vn} {s}: used n={len(us.get(s, []))} deciles {q(us.get(s, []))}")
        print(f"rel {vn} {s}: unused n={len(un.get(s, []))} deciles {q(un.get(s, []))}")

for vn, fn in VARIANTS.items():
    C.relevance = fn
    for rm in (0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.5):
        for fl in (0.0, 0.2, 0.3, 0.4, 0.5, 0.6):
            for tm in sorted({rm, 0.3}):
                kw = dict(floor=fl, rel_min={"library": rm, "lesson": rm, "team": tm})
                m, e, per = measure(lambda r: C.select(r["cands"], r["query"], r["files"], r["at"], None, **kw))
                name = f"{vn} min={rm:g} team={tm:g} floor={fl:g}"
                results[name] = (m, e, per); print(row(name, m, e))

