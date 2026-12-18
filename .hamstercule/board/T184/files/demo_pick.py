"""Run the selector for one task on a copy of the hub workspace (no git: nothing is dropped as deleted), and print
the section with its size beside what today's pushes (notes block, lessons, seed notes) take for the same task."""
import sys, time
sys.path.insert(0, sys.argv[1])
from hamstercule import board, context, messages, render, seed
from hamstercule.ws import Workspace
ws = Workspace(sys.argv[2])
tid = sys.argv[3]
st = board.load(ws)
d = board.descriptor(ws, tid)
rec = st["tasks"].get(f"{tid}.do") or {}
picked = context.pick(ws, st, tid, d, rec.get("seed") or {}, time.time())
sec = context.section(picked)
print(sec)
print("section chars", len(sec), "budget", context.BUDGET)
print("by source", {s: sum(i["source"] == s for i in picked["items"]) for s in context.SOURCES})
today = {"notes": len(messages.render(ws, tid, context=None)),
         "lessons": len(render.lessons_text(ws, rec.get("lessons"))),
         "seed (whole)": len(seed.text(rec.get("seed"))),
         "seed (files only)": len(seed.text({**(rec.get("seed") or {}), "notes": []})) if rec.get("seed") else 0}
print("today", today)
if len(sys.argv) > 4:       # every candidate that passes the gates, best first, with its parts
    cands = []
    for get in (lambda: context.from_thread(ws, tid), lambda: context.from_team(ws, d),
                lambda: context.from_library(ws, tid), lambda: context.from_seed(rec.get("seed") or {}, st)):
        cands += get()
    files = [f["path"] for f in (rec.get("seed") or {}).get("files") or []]
    allc = context.select(cands, f"{d['title']}\n{d['body']}", files, time.time(), None, budget=10**7, per_source=10**6)
    for c in allc[:int(sys.argv[4])]:
        print(f"{c['id']:8} {c['source']:8} score {c['score']:.3f} rel {c['rel']:.3f} w {c.get('weight', 0):.3f} "
              f"hit {c["hit"]:.2f} len {len(c['line'])}")
    print("candidates passing gates", len(allc), "of", len(cands))
