"""Schedules that keep step: crossovers by target and source, by model, models by island, slots by island, for many sizes of round.
The archive stands still (4 niches an island); gains are dealt by regime. Cells that chance alone (p < 1e-6) does not leave empty or so small are listed."""
import sys; sys.path.insert(0, ".")
import math, random, time
from collections import Counter
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, select_slot_plan

def low(n, p, k):
    """Chance of at most k of n with chance p."""
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))
def job(a):
    K, S, every, M, how, regime, drop = a; names = [f"i{k}" for k in range(K)]; arch = IslandArchive(names); r = random.Random(str(a))
    for n in names:
        for k in range(4): arch.add(n, f"{n}/{k}", 9. - k, (n, k))
    b, m = ImprovementBandit(names), ImprovementBandit([f"m{k}" for k in range(M)]); T = 120 * K
    slots, cross, src, models, xmodel, out, t = Counter(), Counter(), Counter(), Counter(), Counter(), [], 0
    while t < T:
        while len(out) < S:
            p = select_slot_plan(arch, b, m, migration_interval=every, strategy=how, pending=out); out.append(p)
        r.shuffle(out); back = S if regime != "async" else 1
        for _ in range(back):
            p = out.pop(); 
            if r.random() < drop: continue
            t += 1; slots[p.island] += 1; models[p.island, p.model_family] += 1
            if p.is_migration: cross[p.island] += 1; src[p.island, p.parent_ids[-1].split("/")[0]] += 1; xmodel[p.model_family] += 1
            g = {"stall": 0., "async": 0., "one climbs": .1 * (p.island == "i0" and r.random() < .3), "all climb": .1 * (r.random() < .3)}[regime]
            b.update(p.island, g); m.update(p.model_family, g)
    odd = []
    for n in names:
        if drop == 0 and cross[n] != slots[n] // every and abs(cross[n] - slots[n] / every) > 1 + S / every: odd.append(f"{n}: {cross[n]} crossovers of {slots[n]} slots")
        for o in names:
            if o != n and low(cross[n], 1 / (K - 1), src[n, o]) < 1e-6: odd.append(f"{o}->{n} {src[n, o]} of {cross[n]}")
        if regime in ("stall", "async"):
            if slots[n] < .6 * T / K: odd.append(f"{n} only {slots[n]} of {T} slots")
            odd += [f"{n} x m{k}: {models[n, f'm{k}']} of {slots[n]}" for k in range(M) if low(slots[n], 1 / M, models[n, f"m{k}"]) < 1e-6]
    if regime in ("stall", "async"): odd += [f"crossovers with m{k}: {xmodel[f'm{k}']} of {sum(cross.values())}" for k in range(M) if low(sum(cross.values()), 1 / M, xmodel[f"m{k}"]) < 1e-6]
    if regime == "one climbs" and slots["i0"] < 1.2 * T / K: odd.append(f"the climbing island got {slots['i0']} of {T}")
    return a, odd, min(slots.values()) / T * K if len(slots) == K else 0.
if __name__ == "__main__":
    t0 = time.time(); jobs = [(K, S, e, M, h, g, d) for K in (2, 3, 5) for S in (1, 2, 3, 5, 8) for e in (2, 3, 5) for M in (2, 3) for h in STRATEGIES for g in ("stall", "async", "one climbs", "all climb") for d in (0, .3)]
    random.Random(0).shuffle(jobs); done, bad, least = 0, [], {}
    with Pool(4) as pool:
        for a, odd, share in pool.imap_unordered(job, jobs, chunksize=2):
            done += 1; key = a[4], a[5]; least[key] = min(least.get(key, (9, None)), (share, a))
            if odd: bad.append((a, odd))
            if time.time() - t0 > 50: pool.terminate(); break
    print(f"{done} of {len(jobs)} settings (islands, slots out, interval, models, strategy, regime, chance of a lost result); {len(bad)} with something odd; {time.time() - t0:.0f} s")
    for a, odd in bad[:25]: print("  ", a, odd[:4])
    print("least share of an island, times the number of islands:"); [print("  ", k, f"{v[0]:.2f}", v[1]) for k, v in sorted(least.items())]
