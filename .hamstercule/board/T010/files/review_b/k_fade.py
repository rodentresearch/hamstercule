"""The fading of `means`: a lucky gain late in a stall, a big old gain next to steady small ones, and a variant that fades each arm by its own hits."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st, time
from multiprocessing import Pool
from common import *

class Own(ImprovementBandit):
    """Each arm faded as it gains less often than it has on the whole, not all of them by the fastest one's."""
    def means(self, arms=None):
        v = {name: self.velocity(name) for name in (self.arms if arms is None else list(arms))}; top = max(v.values())
        def fade(a): return min(1.0, a.hits / self._weight(a.attempts) / (a.successes / a.attempts)) if a.successes else 0.0
        return {name: x / top * fade(self.arms[name]) if top else 0.0 for name, x in v.items()}
KIND = {"as written": ImprovementBandit, "own fading": Own}

def lucky(cls, strategy, before, seed):
    b, arms = cls(list("abcd"), seed=seed), "abcd"
    for i in range(4 * before): b.update(arms[i % 4], 0.0)
    b.update("b", .01); got = []
    for _ in range(100): got.append(b.select(strategy)); b.update(got[-1], 0.0)
    return next((i for i, x in enumerate(got) if x != "b"), 100), got[:50].count("b") / 50

K = 4
def env(name, rng):
    if name in ("sparse", "very sparse"):
        p = {"sparse": [.25, .1, .1, .1], "very sparse": [.08, .02, .02, .02]}[name]; rng.shuffle(p); return lambda k, t, n, w: (p[k], .01)
    if name == "depleting":
        p, d = [rng.uniform(.05, .5) for _ in range(K)], [rng.uniform(.75, .95) for _ in range(K)]; return lambda k, t, n, w: (p[k] * d[k] ** w[k], .02 * .95 ** w[k])
    if name == "switching":
        o = [rng.randrange(K) for _ in range(20)]; return lambda k, t, n, w: (.35 if k == o[t // 60] else .05, .01)
    if name == "rare big":
        p = [(.05, .1), (.2, .01), (.1, .01), (.1, .01)]; rng.shuffle(p); return lambda k, t, n, w: p[k]
    if name == "dense":
        z = [.05, .025, .01, .005]; rng.shuffle(z); return lambda k, t, n, w: (1.0, z[k])
    if name == "first jump":                        # with a baseline: every arm's first attempt gains 0.5, then one arm climbs
        g = rng.randrange(K); return lambda k, t, n, w: (1.0, .5) if not n[k] else (.4 if k == g else .03, .01)
    g, o = rng.sample(range(K), 2)                  # "one old jump": one arm gained 0.5 at once and never again, another climbs
    return lambda k, t, n, w: (1.0, .5) if k == o and not n[k] else (0.0, 0.0) if k == o else (.4 if k == g else .03, .01)
ENVS = ("dense", "sparse", "very sparse", "depleting", "switching", "rare big", "first jump", "one old jump")

def cell(job):
    kind, strategy, e, T = job; tot = 0.0
    for r in range(60):
        rng, q = random.Random(f"{e}/{r}"), random.Random(f"{e}/{r}/{strategy}"); at = env(e, rng)
        b = KIND[kind]([str(k) for k in range(K)], seed=r) if kind in KIND else None; n, w = [0] * K, [0] * K
        for t in range(T):
            k = q.randrange(K) if b is None else int(b.select(strategy)); p, size = at(k, t, n, w); hit = q.random() < p
            tot += p * size * (size < .5); n[k] += 1; w[k] += hit
            if b: b.update(str(k), size * (q.expovariate(1) if e != "dense" and size < .5 else 1) if hit else 0.0)
    return job, tot / 60

if __name__ == "__main__":
    version(); t0 = time.time()
    print("\n1. four arms stalled for `before` attempts each, then b gains 0.01 once and nobody again: slots in a row to b, and its share of the next 50 (10 seeds)")
    for before in (10, 25, 100, 300):
        print(f"   before={before:<4}" + "  ".join(f"{s} {kind}: {st.mean(x[0] for x in r):.0f}, {st.mean(x[1] for x in r):.2f}" for s in ("ucb1", "thompson_beta") for kind, cls in KIND.items() for r in [[lucky(cls, s, before, k) for k in range(10)]]), flush=True)
    print("\n2. `once` gains 0.5 at its first attempt and never again; `steady` gains 0.01 every time. Slots to steady in 1-50, 51-100, 101-200")
    for s in STRATEGIES:
        for kind, cls in KIND.items():
            tot = [0, 0, 0]
            for seed in range(10):
                b = cls(["once", "steady"], seed=seed)
                for t in range(200):
                    arm = b.select(s); tot[0 if t < 50 else 1 if t < 100 else 2] += arm == "steady"
                    b.update(arm, .01 if arm == "steady" else .5 * (not b.arms["once"].attempts))
            print(f"   {s:<16} {kind:<11} {tot[0] / 10:.0f} of 50, {tot[1] / 10:.0f} of 50, {tot[2] / 10:.0f} of 100", flush=True)
    jobs = [(k, s, e, T) for T in (100, 300) for e in ENVS for k, s in [("uniform", "-")] + [(k, s) for s in STRATEGIES for k in KIND]]
    with Pool(6) as pool: got = dict(pool.imap_unordered(cell, jobs, chunksize=1))
    for T in (100, 300):
        print(f"\n3. T={T}: expected gain over a uniform split's, 60 runs" + "".join(f"{e:>13}" for e in ENVS))
        for s in STRATEGIES:
            for k in KIND: print(f"   {s:<16} {k:<11}" + " " * 25 + "".join(f"{got[k, s, e, T] / got['uniform', '-', e, T]:13.2f}" for e in ENVS), flush=True)
    print(f"{time.time() - t0:.0f} s")
