"""Claims in the docstrings, one by one."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import math, random
from common import *
version()

print("\n1. '`seed` is for the Thompson draws': does the model bandit's seed matter in select_slot_plan? The island bandit's?")
def states():
    for t in range(30):
        a, b, m = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"]), ImprovementBandit(["c", "g", "o"]); rng = random.Random(t)
        for i in range(12):
            isl = rng.choice("xyz"); a.add(isl, f"c{i}", rng.random(), (rng.randrange(3),)); b.update(isl, rng.random() * .1); m.update(rng.choice("cgo"), rng.random() * .1)
        yield a, b, m
for s in STRATEGIES:
    diff = [0, 0]
    for a, b, m in states():
        base = select_slot_plan(a, b, m, strategy=s)
        for k, x in enumerate((m, b)):
            other = ImprovementBandit.from_dict({**x.to_dict(), "seed": 12345})
            diff[k] += base != (select_slot_plan(a, b, other, strategy=s) if x is m else select_slot_plan(a, other, m, strategy=s))
    print(f"   {s:<16} plans changed by another model seed: {diff[0]} of 30; by another island seed: {diff[1]} of 30")

print("\n2. 'The scale is the best of all and not the island's own ... or a weak island's easy steps would outweigh a strong one's'")
for mode, strong, weak in (("max", (100.0, 110.0), (1.0, 1.5)), ("min", (1.0, 0.9), (100.0, 50.0)), ("min", (.10, .09), (1.0, .8))):
    a = IslandArchive(["strong", "weak"], mode); a.add("strong", "s", strong[0], (0,)); a.add("weak", "w", weak[0], (0,))
    gs, gw = a.add("strong", "s2", strong[1], (0,)).gain, a.add("weak", "w2", weak[1], (0,)).gain
    print(f"   {mode}: strong {strong[0]} -> {strong[1]} gains {gs:.4f}; weak {weak[0]} -> {weak[1]} gains {gw:.4f}   (weak step over the best of all: {abs(weak[1] - weak[0]) / abs(a.best().score):.4f}; over its own score: {abs(weak[1] - weak[0]) / weak[0]:.4f})")

print("\n3. 'Without them ucb1 sends every slot of a round to the same arm': and the other strategies? Distinct plans among 6 without / with pending")
for s in STRATEGIES:
    for a, b, m in list(states())[:3]:
        bare = [select_slot_plan(a, b, m, strategy=s) for _ in range(6)]; plans = []
        for _ in range(6): plans.append(select_slot_plan(a, b, m, strategy=s, pending=plans))
        print(f"   {s:<16} without: {len(set(bare))} plan, islands {len({p.island for p in bare})}; with: {len(set(plans))} plans, islands {''.join(p.island for p in plans)}")

print("\n4. 'so that one champion does not end up on every island': an island with one niche. How often is the best of all the migrant?")
for niches in (1, 2, 3):
    a, b = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"])
    for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
        for k in range(niches): a.add(name, f"{name}{k}", score - k, (name, k))
    sent = n = 0
    for t in range(600):
        p = select_slot_plan(a, b); b.update(p.island, 0.0)
        if p.is_migration and p.island != "x": n += 1; sent += p.parent_ids[-1] == "x0"
    print(f"   {niches} niche(s) an island: the champion is the migrant in {sent} of {n} crossovers of y and z")

print("\n5. a failed attempt that raises the arm's own mean: `once` gained 0.5 long ago, `steady` gains 0.01 every time")
b = ImprovementBandit(["once", "steady"])
b.update("once", .5)
for _ in range(10): b.update("steady", .01)
last = b.means()
for n in range(1, 30):
    b.update("once", 0.0); now = b.means()
    if now["once"] > last["once"] + .05: print(f"   failure {n} of `once`: its own mean {last['once']:.3f} -> {now['once']:.3f}, the steady arm's {last['steady']:.3f} -> {now['steady']:.3f}")
    last = now
