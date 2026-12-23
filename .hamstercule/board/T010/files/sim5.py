"""Fading evidence for all three strategies, with 2, 4 and 8 arms. `visits` of an arm: its attempts, all multiplied by
decay ** (1/arms) at each attempt of any arm. ucb1 counts them; thompson takes them as the weight of the mean."""
import math, random, statistics as st, sys, time
from multiprocessing import Pool
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
from hamstercule.islands import ImprovementBandit

class Fading(ImprovementBandit):
    def __init__(s, arms, slow=1, weigh="visits", **kw):
        super().__init__(arms, **kw); s.slow, s.weigh, s.vis = slow, weigh, dict.fromkeys(s.arms, 0.0)
    def add_arm(s, name): super().add_arm(name); s.vis[name] = 0.0
    def update(s, arm, gain):
        super().update(arm, gain); g = s.decay ** (1 / len(s.arms) / s.slow)
        for k in s.vis: s.vis[k] *= g
        s.vis[arm] += 1
    def ucb1(s, arms=None, pending=None):
        means = s.means(arms); n = {k: s.vis[k] + (pending or {}).get(k, 0) for k in means}; N = max(1.0, sum(n.values()))
        return {k: m + s.exploration * math.sqrt(math.log(N) / n[k]) if n[k] else math.inf for k, m in means.items()}
    def thompson(s, kind="beta", arms=None, pending=None, rng=None):
        out = {}
        for k, m in s.means(arms).items():
            w = s.vis[k] if s.weigh == "visits" else min(s.vis[k], s._weight(s.arms[k].attempts))
            out[k] = rng.betavariate(1 + m * w, 1 + (1 - m) * w) if kind == "beta" else rng.gauss((m * w + .5) / (w + 1), .5 / math.sqrt(w + 1))
        return out

MAKE = {"ucb1 as is": lambda a: ImprovementBandit(a),
        **{f"ucb1 fade c{c:.2g}": lambda a, c=c: Fading(a, exploration=c) for c in (2 ** .5, 1.0, .85, .7, .5)},
        **{f"ucb1 fade/2 c{c:.2g}": lambda a, c=c: Fading(a, 2, exploration=c) for c in (1.0, .7, .5)},
        "beta as is": lambda a: ImprovementBandit(a), "beta visits": lambda a: Fading(a), "beta min": lambda a: Fading(a, 1, "min"),
        "beta visits/2": lambda a: Fading(a, 2), "beta min/2": lambda a: Fading(a, 2, "min"),
        "normal as is": lambda a: ImprovementBandit(a), "normal visits": lambda a: Fading(a), "normal min": lambda a: Fading(a, 1, "min"),
        "normal visits/2": lambda a: Fading(a, 2), "normal min/2": lambda a: Fading(a, 2, "min")}
def how(name): return {"beta": "thompson_beta", "norm": "thompson_normal"}.get(name[:4], "ucb1")
ENVS = ("dense", "sparse", "very sparse", "depleting", "switching", "rare big")

def world(env, K, rng):
    wins = [0] * K
    if env in ("sparse", "very sparse"):
        hi, lo = {"sparse": (.25, .1), "very sparse": (.08, .02)}[env]; p = [hi] + [lo] * (K - 1); rng.shuffle(p)
        return (lambda k, t: (p[k], .01)), wins
    if env == "depleting":
        p0, d = [rng.uniform(.05, .5) for _ in range(K)], [rng.uniform(.75, .95) for _ in range(K)]
        return (lambda k, t: (p0[k] * d[k] ** wins[k], .02 * .95 ** wins[k])), wins
    if env == "switching":
        order = [rng.randrange(K) for _ in range(20)]
        return (lambda k, t: (.35 if k == order[t // 60] else .05, .01)), wins
    if env == "rare big":
        p = [(.05, .1), (.2, .01), *[(.1, .01)] * (K - 2)]; rng.shuffle(p)
        return (lambda k, t: p[k]), wins
    size = [.05 / 2 ** j for j in range(K)]; rng.shuffle(size)
    return (lambda k, t: (1., size[k])), wins

def cell(a):
    name, env, T, K, reps = a; total = 0.; arms = [str(k) for k in range(K)]
    for r in range(reps):
        w, q = random.Random(f"{env}/{r}"), random.Random(f"{name}/{env}/{r}")
        at, wins = world(env, K, w); b = None if name == "uniform" else MAKE[name](arms)
        for t in range(T):
            k = q.randrange(K) if b is None else int(b.select(how(name), rng=q)); p, size = at(k, t); hit = q.random() < p
            total += p * size
            if hit: wins[k] += 1
            if b: b.update(str(k), q.expovariate(1 / size) if hit and env != "dense" else size if hit else 0.)
    return a[:4], total / reps

def lucky(name, K=4, T=400):
    b, q, n = MAKE[name]([str(k) for k in range(K)]), random.Random(1), [0] * K
    for t in range(T): k = int(b.select(how(name), rng=q)); b.update(str(k), .5 if k == 1 and not n[1] else 0.); n[k] += 1
    return n[1] / T

def late(a):
    name, leader, seed = a; rng, b = random.Random(seed), MAKE[name](["claude", "gemini"])
    hit = lambda arm: .01 * (arm == "claude" and rng.random() < leader)
    for i in range(600): arm = ("claude", "gemini")[i % 2]; b.update(arm, hit(arm))
    b.add_arm("gpt"); got = []
    for _ in range(400): got.append(b.select(how(name), rng=rng)); b.update(got[-1], hit(got[-1]))
    return next((i for i, x in enumerate(got) if x != "gpt"), 400), got[:100].count("gpt") / 100

def wake(a):
    name, before, seed = a; rng, b, wait, n = random.Random(seed), MAKE[name](list("abcd")), None, 0
    for t in range(before + 2050):
        arm = b.select(how(name), rng=rng); s = t - before
        if s >= 50 and arm == "b": wait = s - 50 if wait is None else wait; n += s < 550
        b.update(arm, .001 if arm == "a" and s >= 0 else .1 if arm == "b" and s >= 50 else 0.0)
        if s >= 550 and wait is not None: break
    return 2000 if wait is None else wait, n / 500

if __name__ == "__main__":
    t0 = time.time()
    with Pool(8) as pool:
        for K, Ts, reps in ((4, (100, 400), 200), (2, (300,), 100), (8, (300,), 100)):
            got = dict(pool.imap_unordered(cell, [(n, e, T, K, reps) for T in Ts for e in ENVS for n in ("uniform", *MAKE)], chunksize=1))
            for T in Ts:
                print(f"\n{K} arms, {T} slots: gain / uniform's" + "".join(f"{e:>12}" for e in ENVS) + "   geo-mean   worst  lucky")
                for n in MAKE:
                    r = [got[n, e, T, K] / got["uniform", e, T, K] for e in ENVS]
                    print(f"  {n:<33}" + "".join(f"{x:12.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}{min(r):8.2f}{lucky(n, K):7.2f}")
        print("\na model that never gains joins after 2 x 300 slots: slots in a row / share of 100, by how often the leader gains (0, .02, .2, 1)"
              "\nthen: slots until an arm that would now gain 0.1 is tried, while another gains 0.001: median / worst / share of 500, after a stall of 0, 40, 200, 1000")
        for name in MAKE:
            row = [pool.map(late, [(name, p, s) for s in range(20)]) for p in (0.0, .02, .2, 1.0)]
            row = [f"{st.mean(x[0] for x in r):4.0f}/{st.mean(x[1] for x in r):.2f}" for r in row]
            for before in (0, 40, 200, 1000):
                r = pool.map(wake, [(name, before, s) for s in range(11)])
                row.append(f"{st.median(x[0] for x in r):5.0f}/{max(x[0] for x in r):4}/{st.mean(x[1] for x in r):.2f}")
            print(f"  {name:<18}" + "  ".join(row), flush=True)
    print(f"\n{time.time() - t0:.0f} s")
