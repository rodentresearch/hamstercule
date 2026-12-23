"""Which UCB1 scale routes slots best? Total gain of each policy over that of a uniform split, by environment.
N1: v/vmax (attempt 2's). N2: v/vmax times the leader's hit rate. N4: v/vmax times the leader's hit rate over its
lifetime rate, at most 1. v is AdaEvolve's decayed R/V. Runs in about a minute on 8 processes."""
import math, random, sys, time
from multiprocessing import Pool
sys.path[:0] = [".hamstercule/board/T010/files"]
import old_islands as old

K, REPS = 4, 300

class New:
    def __init__(s, norm, c, rho): s.norm, s.c, s.rho, s.n, s.R, s.H, s.S = norm, c, rho, [0]*K, [0.]*K, [0.]*K, [0]*K
    def V(s, k): return (1 - s.rho ** s.n[k]) / (1 - s.rho)
    def means(s):
        v = [s.R[k] / s.V(k) if s.n[k] else 0. for k in range(K)]
        b = max(range(K), key=lambda k: v[k])
        if v[b] <= 0: return [0.]*K, v, b
        h = s.H[b] / s.V(b)
        f = {"N1": 1., "N2": h, "N4": min(1., h / (s.S[b] / s.n[b]))}[s.norm]
        return [x / v[b] * f for x in v], v, b
    def pick(s, rng):
        for k in range(K):
            if not s.n[k]: return k
        m, _, _ = s.means(); L = math.log(sum(s.n))
        return max(range(K), key=lambda k: m[k] + s.c * math.sqrt(L / s.n[k]))
    def told(s, k, g):
        s.n[k] += 1; s.R[k] = s.rho * s.R[k] + g; s.H[k] = s.rho * s.H[k] + (g > 0); s.S[k] += g > 0

class Thompson(New):
    def __init__(s, kind, rho): super().__init__("N2", 0, rho); s.kind = kind
    def pick(s, rng):
        m, v, b = s.means(); S = s.R[b] / s.H[b] if s.H[b] else 1.
        def draw(k):
            V = s.V(k) if s.n[k] else 0.
            if s.kind == "beta": return rng.betavariate(1 + m[k] * V, 1 + max(0., 1 - m[k]) * V)
            g = s.R[k] / s.H[k] / S if s.H[k] else 0.
            return rng.gauss((V * m[k] + .5) / (V + 1), math.sqrt((max(0., m[k] * (g - m[k])) + .25) / (V + 1)))
        return max(range(K), key=draw)

class Old:
    def __init__(s, how): s.b, s.how = old.ImprovementBandit([str(k) for k in range(K)]), how
    def pick(s, rng): return int(s.b.select(s.how, rng=rng))
    def told(s, k, g): s.b.update(str(k), g)

class Uniform:
    def pick(s, rng): return rng.randrange(K)
    def told(s, k, g): pass

def world(env, rng):
    """-> f(arm, slot) giving (chance of a gain, its mean size) now, and a callback for a success."""
    wins = [0]*K
    if env in ("sparse", "very sparse"):
        p = {"sparse": [.25, .1, .1, .1], "very sparse": [.08, .02, .02, .02]}[env]; rng.shuffle(p)
        return (lambda k, t: (p[k], .01)), wins
    if env == "depleting":          # the hill climb: each success makes the next one rarer and smaller
        p0, d = [rng.uniform(.05, .5) for _ in range(K)], [rng.uniform(.75, .95) for _ in range(K)]
        return (lambda k, t: (p0[k] * d[k] ** wins[k], .02 * .95 ** wins[k])), wins
    if env == "switching":          # the productive arm changes every 60 slots
        order = [rng.randrange(K) for _ in range(20)]
        return (lambda k, t: (.35 if k == order[t // 60] else .05, .01)), wins
    if env == "rare big":           # one arm gains rarely but ten times as much
        p = [(.05, .1), (.2, .01), (.1, .01), (.1, .01)]; rng.shuffle(p)
        return (lambda k, t: p[k]), wins
    size = [.05, .025, .01, .005]; rng.shuffle(size)        # dense: every attempt gains
    return (lambda k, t: (1., size[k])), wins

POL = {"uniform": lambda: Uniform(), "old ucb1": lambda: Old("ucb1"), "old beta": lambda: Old("thompson_beta"),
       "old normal": lambda: Old("thompson_normal")}
for norm in ("N1", "N2", "N4"):
    for c in (1.41, .7, .35):
        for rho in (.7, .9): POL[f"{norm} c{c} r{rho}"] = lambda norm=norm, c=c, rho=rho: New(norm, c if c != 1.41 else 2**.5, rho)
for kind in ("beta", "normal"):
    for rho in (.7, .9, .95): POL[f"new {kind} r{rho}"] = lambda kind=kind, rho=rho: Thompson(kind, rho)
ENVS = ("dense", "sparse", "very sparse", "depleting", "switching", "rare big")

def cell(a):
    name, env, T = a; total = 0.
    for r in range(REPS):
        w, q = random.Random(f"{env}/{r}"), random.Random(f"{name}/{env}/{r}")
        at, wins = world(env, w); P = POL[name]()
        for t in range(T):
            k = P.pick(q); p, size = at(k, t); hit = q.random() < p
            total += p * size       # expected gain: less noise than the drawn one
            if hit: wins[k] += 1
            P.told(k, q.expovariate(1 / size) if hit and env != "dense" else size if hit else 0.)
    return a, total / REPS

def lucky(name, T=400):             # one gain at arm 1's first pull, none after: its share of the slots
    P, q, n = POL[name](), random.Random(1), [0]*K
    for t in range(T):
        k = P.pick(q); P.told(k, .5 if k == 1 and not n[1] else 0.); n[k] += 1
    return n[1] / T

if __name__ == "__main__":
    t0, jobs = time.time(), [(n, e, T) for T in (100, 400) for e in ENVS for n in POL]
    with Pool(8) as pool: got = dict(pool.imap_unordered(cell, jobs, chunksize=2))
    for T in (100, 400):
        print(f"\nT={T}: gain / uniform's" + " " * 4 + "".join(f"{e:>12}" for e in ENVS) + "   geo-mean   lucky arm's share of 400")
        for n in POL:
            r = [got[n, e, T] / got["uniform", e, T] for e in ENVS]
            print(f"  {n:<20}" + "".join(f"{x:12.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}{lucky(n):11.2f}")
    print(f"\n{time.time() - t0:.0f} s")
