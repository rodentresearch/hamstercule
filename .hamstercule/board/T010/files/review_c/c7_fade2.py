"""The lifetime rate in `means`. A. Through the planner and the archive, with its defaults: claude alone for 100 slots of an easy start; then every model gains
1 slot in 10, claude by steps four times those of gpt, which joins with add_arm. B. Gains over a uniform split in six worlds, with and without that rate."""
import sys; sys.path.insert(0, ".")
import random, statistics as st, time
from collections import Counter
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, _names, select_slot_plan

class Floor(ImprovementBandit):
    def means(self, arms=None):
        v = {name: self.velocity(name) for name in (self.arms if arms is None else _names(arms, "arms"))}; top = max(v.values())
        return {n: x / top * min(1.0, self.arms[n].hits / self.arms[n].visits / (1 - self.decay)) if x else 0.0 for n, x in v.items()}
KINDS = {"module": ImprovementBandit, "no lifetime": Floor}

def planner(a):
    kind, how, easy, seed = a; r = random.Random(f"{how}/{easy}/{seed}"); arch = IslandArchive(["x", "y", "z"], baseline=10.0)
    b, m, slots, start = KINDS[kind](arch.islands, seed=seed), KINDS[kind](["claude"], seed=seed), Counter(), 0
    for t in range(500):
        if t == 100: m.add_arm("gpt"); start = arch.best().score
        p = select_slot_plan(arch, b, m, model_strategy=how); top = arch.best(p.island); base = top.score if top else 10.0
        hit = r.random() < (easy if t < 100 else .1); step = .4 if p.model_family == "claude" else .1
        new = arch.add(p.island, f"c{t}", base + step if hit else base - r.random(), (r.randrange(4),), p.parent_ids, p.model_family)
        b.update(p.island, new.gain); m.update(p.model_family, new.gain); slots[(t - 100) // 100 if t >= 100 else -1, p.model_family] += 1
    return [slots[k, "claude"] / 100 for k in range(4)] + [arch.best().score - start]

K = 4
def world(name, r):
    if name in ("sparse", "very sparse"): p = {"sparse": [.25, .1, .1, .1], "very sparse": [.08, .02, .02, .02]}[name]; r.shuffle(p); return lambda k, t, n, w: (p[k], .01)
    if name == "depleting": p, d = [r.uniform(.05, .5) for _ in range(K)], [r.uniform(.75, .95) for _ in range(K)]; return lambda k, t, n, w: (p[k] * d[k] ** w[k], .02 * .95 ** w[k])
    if name == "switching": o = [r.randrange(K) for _ in range(20)]; return lambda k, t, n, w: (.35 if k == o[t // 60] else .05, .01)
    o = list(range(K)); r.shuffle(o)
    if name == "dense, then stalled": return lambda k, t, n, w: (1.0 if n[k] < 60 else 0.0, .01) if k == o[0] else (.1 if k == o[1] else .02, .01)
    return lambda k, t, n, w: (.9, .01) if n[k] < 30 else (.1 if k == o[0] else .02, .01)                       # "easy start"
WORLDS = ("sparse", "very sparse", "depleting", "switching", "dense, then stalled", "easy start")
def cell(a):
    kind, how, name, seed = a; at, q = world(name, random.Random(f"{name}/{seed}")), random.Random(f"{name}/{how}/{seed}"); total, late = 0.0, 0.0
    b = KINDS[kind]([str(k) for k in range(K)], seed=seed) if kind in KINDS else None; n, w = [0] * K, [0] * K
    for t in range(400):
        k = q.randrange(K) if b is None else int(b.select(how)); p, size = at(k, t, n, w); hit = q.random() < p; n[k] += 1; w[k] += hit; total += p * size
        if b: b.update(str(k), size if hit else 0.0)
    return a[:3], total
if __name__ == "__main__":
    t0 = time.time()
    with Pool(4) as pool:
        print("A. share of claude, four times as fast as gpt, in slots 101-200 / 201-300 / 301-400 / 401-500, and how far the best score climbed after slot 100 (60 seeds)")
        for how in ("thompson_beta", "ucb1"):
            for easy in (.1, .5, .9):
                for kind in KINDS:
                    v = pool.map(planner, [(kind, how, easy, s) for s in range(60)], chunksize=5)
                    print(f"   models by {how:<14} chance in slots 1-100: {easy}  {kind:<12} " + " / ".join(f"{st.mean(x[i] for x in v):.2f}" for i in range(4)) + f"   climbed {st.mean(x[4] for x in v):.2f}", flush=True)
        got = {}
        for k, v in pool.imap_unordered(cell, [(k, h, w, s) for w in WORLDS for k, h in [("uniform", "-")] + [(k, h) for k in KINDS for h in STRATEGIES] for s in range(150)], chunksize=10): got.setdefault(k, []).append(v)
        print("\nB. expected gain in 400 slots over that of a uniform split, 150 seeds\n" + " " * 33 + "".join(f"{w:>21}" for w in WORLDS))
        for h in STRATEGIES:
            for k in KINDS: print(f"   {h:<16} {k:<12} " + "".join(f"{st.mean(got[k, h, w]) / st.mean(got['uniform', '-', w]):21.2f}" for w in WORLDS), flush=True)
    print(f"{time.time() - t0:.0f} s")
