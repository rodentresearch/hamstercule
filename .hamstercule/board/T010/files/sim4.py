"""Should ucb1 count every attempt ever made, or let old ones fade? The environments of sim.py, then an arm that joins late
and an arm that starts to gain after a stall. `fade k`: at each attempt all counts are multiplied by decay ** (1/arms)."""
import math, random, statistics as st, sys, time
from multiprocessing import Pool
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
import sim
from sim import ENVS, POL, Uniform, cell, lucky
from hamstercule.islands import ImprovementBandit

class Fading(ImprovementBandit):
    def __init__(s, arms, g=None, **kw):
        super().__init__(arms, **kw); s.g, s.vis = g, dict.fromkeys(s.arms, 0.0)
    def add_arm(s, name): super().add_arm(name); s.vis[name] = 0.0
    def update(s, arm, gain):
        super().update(arm, gain); g = s.g or s.decay ** (1 / len(s.arms))
        for k in s.vis: s.vis[k] *= g
        s.vis[arm] += 1
    def ucb1(s, arms=None, pending=None):
        means = s.means(arms); n = {k: s.vis[k] + (pending or {}).get(k, 0) for k in means}; N = max(1.0, sum(n.values()))
        return {k: m + s.exploration * math.sqrt(math.log(N) / n[k]) if n[k] else math.inf for k, m in means.items()}

R2 = 2 ** .5
MAKE = {"as is": lambda arms: ImprovementBandit(arms), "as is c1": lambda arms: ImprovementBandit(arms, exploration=1.0),
        **{f"fade {name} c{c:.2g}": lambda arms, g=g, c=c: Fading(arms, g, exploration=c)
           for name, g in (("k", None), (".98", .98), (".99", .99), (".995", .995)) for c in (R2, 1.0, .7)},
        "beta": lambda arms: ImprovementBandit(arms), "normal": lambda arms: ImprovementBandit(arms)}
HOW = {"beta": "thompson_beta", "normal": "thompson_normal"}

class Real:
    def __init__(s, name): s.b, s.how = MAKE[name]([str(k) for k in range(sim.K)]), HOW.get(name, "ucb1")
    def pick(s, rng): return int(s.b.select(s.how, rng=rng))
    def told(s, k, g): s.b.update(str(k), g)

POL.clear(); POL["uniform"] = Uniform
for name in MAKE: POL[name] = lambda name=name: Real(name)
sim.REPS = 200

def late(a):
    """300 attempts each for claude and gemini, then gpt joins and never gains. -> gpt's first run, its share of 100 slots"""
    name, leader, seed = a; rng, b = random.Random(seed), MAKE[name](["claude", "gemini"])
    hit = lambda arm: .01 * (arm == "claude" and rng.random() < leader)
    for i in range(600): arm = ("claude", "gemini")[i % 2]; b.update(arm, hit(arm))
    b.add_arm("gpt"); got = []
    for _ in range(400): got.append(b.select(HOW.get(name, "ucb1"), rng=rng)); b.update(got[-1], hit(got[-1]))
    return next((i for i, x in enumerate(got) if x != "gpt"), 400), got[:100].count("gpt") / 100

def wake(a):
    """Four arms stall for `before` slots; then a gains 0.001 every time; 50 slots later b could gain 0.1 every time.
    -> slots until b is tried (at most 2000), and the share of the next 500 slots it gets"""
    name, before, seed = a; rng, b, wait, n = random.Random(seed), MAKE[name](list("abcd")), None, 0
    for t in range(before + 2050):
        arm = b.select(HOW.get(name, "ucb1"), rng=rng); s = t - before
        if s >= 50 and arm == "b": wait = s - 50 if wait is None else wait; n += s < 550
        b.update(arm, .001 if arm == "a" and s >= 0 else .1 if arm == "b" and s >= 50 else 0.0)
        if s >= 550 and wait is not None: break
    return 2000 if wait is None else wait, n / 500

if __name__ == "__main__":
    t0 = time.time()
    with Pool(8) as pool:
        for K in (4, 8):
            if K == 8: continue
            jobs = [(n, e, T) for T in (100, 400) for e in ENVS for n in POL]
            got = dict(pool.imap_unordered(cell, jobs, chunksize=1))
            for T in (100, 400):
                print(f"\nT={T}: gain / uniform's" + " " * 4 + "".join(f"{e:>12}" for e in ENVS) + "   geo-mean      worst   lucky share")
                for n in POL:
                    r = [got[n, e, T] / got["uniform", e, T] for e in ENVS]
                    print(f"  {n:<20}" + "".join(f"{x:12.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}{min(r):11.2f}{lucky(n):14.2f}")
        print("\na model that never gains joins after 2 x 300 slots: slots in a row at first / share of 100; by how often the leader gains")
        for name in MAKE:
            row = []
            for leader in (0.0, .02, .2, 1.0):
                r = pool.map(late, [(name, leader, s) for s in range(20)])
                row.append(f"{st.mean(x[0] for x in r):6.0f} / {st.mean(x[1] for x in r):.2f}")
            print(f"  {name:<20}" + "   ".join(row))
        print("\nan arm that would gain 0.1 while another gains 0.001: slots until it is tried again, median / worst, share of 500; by stall before")
        for name in MAKE:
            row = []
            for before in (0, 40, 200, 1000):
                r = pool.map(wake, [(name, before, s) for s in range(11)])
                row.append(f"{st.median(x[0] for x in r):6.0f} / {max(x[0] for x in r):4} / {st.mean(x[1] for x in r):.2f}")
            print(f"  {name:<20}" + "   ".join(row))
    print(f"\n{time.time() - t0:.0f} s")
