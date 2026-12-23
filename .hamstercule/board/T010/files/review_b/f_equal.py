"""f_credit with nobody ahead at the start, and what the crossovers' gains do to two models that are equally good."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st, time
from common import *
version(); t0 = time.time()

def world(strategy, credit, seed, start, take, slots=200, p=.3, step=.5, interval=5):
    names = ["x", "y", "z"]
    a, b, m = IslandArchive(names), ImprovementBandit(names, seed=seed), ImprovementBandit(["m0", "m1"])
    rng, where, desc, claimed, n, fam = random.Random(seed), {}, {}, Counter(), Counter(), Counter()
    for k, s in zip(names, start):
        for j in range(3): a.add(k, f"{k}{j}", s - j, (k, j)); where[f"{k}{j}"] = s - j; desc[f"{k}{j}"] = (k, j)
    for t in range(slots):
        q = select_slot_plan(a, b, m, migration_interval=interval, strategy=strategy); n[q.island] += 1; fam[q.model_family] += 1
        own, best_parent = where[q.parent_ids[0]], max(where[k] for k in q.parent_ids)
        score = best_parent if q.is_migration and rng.random() < take else own
        if q.island == "x" and rng.random() < p: score = a.best("x").score + step * rng.uniform(.5, 1.5)
        top, before = a.best(), a.best(q.island).score
        new = a.add(q.island, f"s{t}", score, desc[q.parent_ids[0]], q.parent_ids); where[f"s{t}"] = score; desc[f"s{t}"] = desc[q.parent_ids[0]]
        g = new.gain
        if credit == "over parents": g = I.normalized_gain(score, max(before, best_parent), "max", 0.0, top.score) if score > max(before, best_parent) else 0.0
        b.update(q.island, g); m.update(q.model_family, g); claimed[q.island] += g
    return n["x"] / slots, a.best().score, claimed, max(fam.values()) / slots

for start in ((50.0, 50.0, 50.0), (50.0, 45.0, 40.0), (50.0, 10.0, 8.0)):
    print(f"\nstart {start}, 200 slots, 15 seeds: share of slots to x (the only one that makes anything new), best score, gain credited x/y/z, the busier of two equal models", flush=True)
    for take in (1.0, .5):
        for s in ("ucb1", "thompson_beta"):
            for credit in ("as written", "over parents"):
                r = [world(s, credit, k, start, take) for k in range(15)]; c = sum((x[2] for x in r), Counter())
                print(f"   take {take} {s:<14} {credit:<13} x {st.mean(x[0] for x in r):.2f}  best {st.mean(x[1] for x in r):5.1f}  credited " + "/".join(f"{c[k] / 15:.2f}" for k in "xyz") + f"  busier model {st.mean(x[3] for x in r):.2f}", flush=True)
print(f"{time.time() - t0:.0f} s")
