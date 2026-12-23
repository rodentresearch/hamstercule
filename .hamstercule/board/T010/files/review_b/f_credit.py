"""What a crossover's gain does to the bandits. x climbs by itself; y and z do not, and their crossover children are as good as the
better parent (what an agent handed a much better parent does). Usage as in the module's docstring against two others."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st
from common import *
version()

def world(strategy, credit, seed, slots=300, S=1, p=.3, step=.5, take=1.0, interval=5, start=(50.0, 10.0, 8.0)):
    names = ["x", "y", "z"]
    a, b, m = IslandArchive(names), ImprovementBandit(names, seed=seed), ImprovementBandit(["m0", "m1"])
    rng, t, where, claimed = random.Random(seed), 0, {}, Counter()
    for n, s in zip(names, start):
        for j in range(3): a.add(n, f"{n}{j}", s - j, (n, j)); where[f"{n}{j}"] = s - j
    n = Counter()
    while t < slots:
        plans = []
        for _ in range(S): plans.append(select_slot_plan(a, b, m, migration_interval=interval, strategy=strategy, pending=plans))
        for q in plans:
            t += 1; n[q.island] += 1
            own, best_parent = where[q.parent_ids[0]], max(where[k] for k in q.parent_ids)
            score = own
            if q.is_migration and rng.random() < take: score = best_parent
            if q.island == "x" and rng.random() < p: score = a.best("x").score + step * rng.uniform(.5, 1.5)
            top = a.best(); before = a.best(q.island).score
            new = a.add(q.island, f"s{t}", score, a.islands[q.island].known()[q.parent_ids[0]].descriptor, q.parent_ids); where[f"s{t}"] = score
            g = new.gain
            if q.is_migration and credit == "none": g = 0.0                          # AdaEvolve: what comes by migration is no gain
            if q.is_migration and credit == "over parents":                           # ShinkaEvolve: over the best parent
                g = I.normalized_gain(score, max(before, best_parent), "max", 0.0, top.score)
            b.update(q.island, g); m.update(q.model_family, g); claimed[q.island] += g
    return n["x"] / slots, a.best().score, claimed

print("\nslots to x, the only island that makes anything new, and the best score after 300 slots (start 50); 20 seeds")
for take in (1.0, .5):
    for interval in (5, 3):
        for s in STRATEGIES:
            for credit in ("as written", "over parents", "none"):
                r = [world(s, credit, k, take=take, interval=interval) for k in range(20)]
                c = sum((x[2] for x in r), Counter())
                print(f"   take {take} interval {interval} {s:<16} {credit:<13} x gets {st.mean(x[0] for x in r):.2f}  best {st.mean(x[1] for x in r):6.1f}   gain credited to x/y/z per run "
                      + "/".join(f"{c[k] / 20:.2f}" for k in "xyz"), flush=True)
