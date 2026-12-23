"""Crossovers: how many each island gets, from which donors, which migrants, and by which model."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import math, random
from common import *
version()

def stalled(K, M, interval, S, slots, strategy="ucb1", seed=0):
    """K islands with 4 niches each and a full record; nobody gains. -> crossovers: (island, donor, migrant, model), and slots by island"""
    names = [f"i{k}" for k in range(K)]
    a, b, m = IslandArchive(names), ImprovementBandit(names, seed=seed), ImprovementBandit([f"m{k}" for k in range(M)])
    for k, n in enumerate(names):
        for j in range(4): a.add(n, f"{n}.{j}", 10.0 - j, (n, j))
    home, out, n, t = {f"{x}.{j}": x for x in names for j in range(4)}, [], Counter(), 0
    while t < slots:
        plans = []
        for _ in range(S): plans.append(select_slot_plan(a, b, m, migration_interval=interval, pending=plans, strategy=strategy))
        for p in plans:
            t += 1; n[p.island] += 1
            if p.is_migration: out.append((p.island, home[p.parent_ids[-1]], p.parent_ids[-1], p.model_family))
            b.update(p.island, 0.0); m.update(p.model_family, 0.0)
    return out, n

print("\n1. resonance: every K 2..6, interval 1..8, S 1..8, 240 slots of ucb1 in a stall. Islands whose crossovers are not attempts // interval:")
wrong = combos = 0
for K in range(2, 7):
    for interval in range(1, 9):
        for S in (1, 2, 3, 4, 5, 8):
            out, n = stalled(K, 2, interval, S, 240); combos += 1
            got = Counter(x[0] for x in out); wrong += any(got[i] != n[i] // interval for i in n)
print(f"   {wrong} of {combos}", flush=True)

print("\n2. donors, K=4, interval 1, 3000 slots: crossovers by (island, donor), expected all alike; and by migrant's rank at the donor")
for s in STRATEGIES:
    out, _ = stalled(4, 2, 1, 1, 3000, s); c = Counter((x[0], x[1]) for x in out); by = Counter(x[0] for x in out)
    chi = sum((c[i, j] - by[i] / 3) ** 2 / (by[i] / 3) for i in by for j in by if i != j)
    print(f"   {s:<16} min {min(c.values())} max {max(c.values())}, chi2 {chi:.1f} on {2 * len(by)} df; ranks {sorted(Counter(x[2][-1] for x in out).items())}", flush=True)

print("\n3. in a stall, islands whose crossovers are all by one and the same model (ucb1, 600 slots), out of K; '-' none")
print("   K,M:      " + "".join(f"{f'{K},{M}':>6}" for K in (2, 3, 4, 5) for M in (2, 3, 4)))
for interval in (2, 3, 4, 5, 6):
    row = []
    for K in (2, 3, 4, 5):
        for M in (2, 3, 4):
            out, _ = stalled(K, M, interval, 1, 600); by = {}
            for i, _, _, f in out: by.setdefault(i, set()).add(f)
            one = sum(len(v) == 1 for v in by.values()); row.append(f"{one}/{K}" if one else "-")
    print(f"   interval {interval}" + "".join(f"{x:>6}" for x in row), flush=True)

print("\n4. which migrants come back? Donor x has its best and 8 more niches, y has its own niche. A crossover child of y lands in the")
print("   migrant's niche with chance q[niche] and else in y's own; two of the eight niches are barren (q = 0). Crossovers 1-40, 41-80, 81-160:")
for pressure in (1.0, 0):
    tot = [Counter() for _ in range(3)]
    for seed in range(20):
        a, b, rng = IslandArchive(["x", "y"]), ImprovementBandit(["x", "y"], seed=seed), random.Random(seed)
        a.add("x", "xbest", 50.0, ("x", 0))
        for j in range(1, 9): a.add("x", f"x{j}", 50.0 - j, ("x", j))
        a.add("y", "y0", 10.0, ("y", 0)); q = {j: .3 for j in range(1, 9)}
        for j in (4, 8): q[j] = 0.0                 # the 4th and the last
        n = t = 0
        while n < 160:
            b.update("x", 0.0); t += 1              # keep ucb1 on y
            p = select_slot_plan(a, b, migration_interval=1, pressure=pressure)
            if p.island != "y": continue
            mig = p.parent_ids[-1]; j = int(mig[1:]); tot[0 if n < 40 else 1 if n < 80 else 2][j] += 1; n += 1
            a.add("y", f"s{t}", 9.0 - n / 1000, ("x", j) if rng.random() < q[j] else ("y", 0), p.parent_ids); b.update("y", 0.0)
    for c in tot:
        n = sum(c.values()); print(f"   pressure {pressure}: barren niches {100 * (c[4] + c[8]) / n:5.1f}% of crossovers; by niche {[c[j] for j in range(1, 9)]}", flush=True)
