"""The defects of probe.py again, on the rewritten module, next to attempt 2's (old_islands.py)."""
import copy, json, random, sys
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
from collections import Counter
from hamstercule import gate, islands as N
import old_islands as O

rng, bad, old = random.Random(1), 0, 0
for _ in range(100000):
    inc = round(rng.uniform(-5, 5), 2); d = rng.choice([0.01, 0.05, 0.1, 0.5]); s = round(inc + rng.choice([-1, 1]) * d, 2)
    for m in ("max", "min"):
        want = gate.better(s, inc, m, d)
        bad += want != (N.normalized_gain(s, inc, m, d) > 0); old += want != (O.normalized_improvement(s, inc, m, min_delta=d) > 0)
print("P1 disagreements with gate.better in 200000: old", old, "new", bad)

a = N.IslandArchive(["a"], min_delta=0.1, max_history=1)
for cid, s, d in (("c1", 1.0, (0,)), ("c2", 1.05, (1,)), ("c3", 1.11, (1,)), ("c4", 0.5, (2,))): a.add("a", cid, s, d)
print("P2 best", a.best("a").candidate_id, "elites", [c.candidate_id for c in a.elites("a")])

for how in ("ucb1", "thompson_beta", "thompson_normal"):
    out = []
    for lib in (O, N):
        b = lib.ImprovementBandit(["a", "b", "c", "d"], seed=0); picks = Counter()
        for t in range(400):
            x = b.select(how); picks[x] += 1; b.update(x, 0.5 if x == "b" and picks["b"] == 1 else 0.0)
        out.append(picks["b"])
    print(f"P3 {how}: slots of 400 to an arm lucky once: old {out[0]} new {out[1]}")

a = N.IslandArchive(["a", "b", "c"], min_delta=0.1)
got = [(cid, a.add(i, cid, s, (0,)).global_best, a.best().candidate_id) for i, cid, s in (("a", "a1", 1.0), ("b", "b1", 1.09), ("c", "c1", 1.18))]
print("P6 (candidate, is it the best of all, best now)", got)
b = N.ImprovementBandit(["a", "b"]); a = N.IslandArchive(["a", "b"])
for i in range(6): a.add("a", f"p{i}", float(i), (i,))
b.update("a", 1.0); b.update("b", 0.0)
print("P8 distinct default plans in 30 calls:", len({N.select_slot_plan(a, b) for _ in range(30)}))

def crossings(lib):     # stalled islands, 5 of them, default interval 5: who gets the migrants?
    names = list("vwxyz"); got = Counter()
    if lib is O:
        a = O.IslandArchive(names); b = O.ImprovementBandit(names)
        for i, n in enumerate(names * 2): a.add(n, f"{n}{i}", 1.0, (i,))
        for t in range(200):
            p = O.select_slot_plan(a, b, slot_index=t, seed=t); b.update(p.island, 0.0); got[p.island] += p.is_migration
    else:
        a = N.IslandArchive(names); b = N.ImprovementBandit(names)
        for i, n in enumerate(names * 2): a.add(n, f"{n}{i}", 1.0, (i,))
        for t in range(200):
            p = N.select_slot_plan(a, b); b.update(p.island, 0.0); got[p.island] += p.is_migration
    return dict(got)
print("P11 crossovers by island in 200 stalled slots: old", crossings(O), "new", crossings(N))
