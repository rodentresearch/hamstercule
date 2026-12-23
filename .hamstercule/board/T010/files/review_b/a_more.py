"""The lock between island and model when K != M, and a deterministic fix: an attempt the model made on this very island counts twice."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import itertools, time
from common import *
version(); t0 = time.time()

def counted(archive, island_bandit, model_bandit=None, *, pending=(), strategy="ucb1", **kw):
    """select_slot_plan, then the model chosen again with this island's own slots by model added to its pending."""
    p = select_slot_plan(archive, island_bandit, model_bandit, pending=pending, strategy=strategy, **kw)
    here = Counter(c.model_family for c in archive.islands[p.island].history) + Counter(q.model_family for q in pending if q.island == p.island)
    return p._replace(model_family=model_bandit.select(strategy, None, Counter(q.model_family for q in pending) + here))

FIX = {"as written": {}, "island's own count": {"plan": counted}, "models by thompson": {"model_bandit": ByThompson}}
print("\n1. every pair gains with chance 0.3; 10 seeds x 200 slots. Share of an island's slots by its most used model / that model's share overall; pairs worked")
for K, M in ((3, 2), (4, 2), (5, 2), (6, 3), (4, 3), (2, 2), (3, 3), (4, 4)):
    out = []
    for name, kw in FIX.items():
        have = want = 0; seen = []
        for s in range(10):
            pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(M)], lambda i, m: .3, 200, 1, s, **kw)[0]
            n = sum(pairs.values()); fam = Counter()
            for (i, m), c in pairs.items(): fam[m] += c
            have += sum(max(pairs[f"i{i}", f"m{m}"] for m in range(M)) for i in range(K)) / n / 10; want += max(fam.values()) / n / 10; seen.append(len(pairs))
        out.append(f"{name} {have:.2f}/{want:.2f} pairs {min(seen)}-{max(seen)} of {K * M}")
    print(f"   K={K} M={M}: " + "   ".join(out), flush=True)

print("\n2. only i1 climbs (0.4 with claude, 0.1 with gpt, never with gemini), 3 islands, 300 slots in rounds of 3, 10 seeds: mean gains by order of the models")
skill = {"claude": .4, "gpt": .1, "gemini": 0.0}
for name, kw in FIX.items():
    print(f"   {name:<20}" + "  ".join(f"{'/'.join(x[:3] for x in order)} {sum(run(['i0', 'i1', 'i2'], list(order), lambda i, m: skill[m] * (i == 'i1'), 300, 3, s, **kw)[1] for s in range(10)) / 10:5.1f}" for order in itertools.permutations(skill)), flush=True)
print("\n3. the same world with two models (claude 0.4, gemini 0) and 2 / 4 islands of which only i1 climbs: mean gains by order of the models")
for K in (2, 4, 3):
    for name, kw in FIX.items():
        print(f"   K={K} {name:<20}" + "  ".join(f"{'/'.join(x[:3] for x in order)} {sum(run([f'i{k}' for k in range(K)], list(order), lambda i, m: .4 * (m == 'claude') * (i == 'i1'), 300, 3, s, **kw)[1] for s in range(10)) / 10:5.1f}" for order in (["claude", "gemini"], ["gemini", "claude"])), flush=True)
print(f"{time.time() - t0:.0f} s")
