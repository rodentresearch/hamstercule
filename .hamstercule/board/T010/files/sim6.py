"""One clock or two? `two`: gains fade per attempt of their own arm, attempts per attempt of any (sim5's `fade`, `visits`).
`one`: gains, hits and attempts all fade per attempt of any arm, by decay ** (1/arms), as in discounted UCB (arXiv:0805.3415)."""
import math, random, statistics as st, sys, time
from multiprocessing import Pool
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
import sim5
from sim5 import ENVS, MAKE, Fading, cell, how, late, lucky, wake

class One:
    def __init__(s, arms, decay=.9, exploration=.7, level=True):
        s.d, s.c, s.level, s.a = decay, exploration, level, {k: [0, 0, 0., 0., 0.] for k in arms}      # n, wins, V, H, R
    def add_arm(s, name): s.a[name] = [0, 0, 0., 0., 0.]
    def update(s, arm, gain):
        g, gain = s.d ** (1 / len(s.a)), max(0., gain)
        for x in s.a.values(): x[2] *= g; x[3] *= g; x[4] *= g
        x = s.a[arm]; x[0] += 1; x[1] += gain > 0; x[2] += 1; x[3] += gain > 0; x[4] += gain
    def means(s):
        v = {k: x[4] / x[2] if x[2] else 0. for k, x in s.a.items()}; b = max(v, key=v.get)
        if not v[b]: return dict.fromkeys(v, 0.)
        n, wins, V, H, _ = s.a[b]; f = min(1., H / V / (wins / n))
        return {k: x / v[b] * f for k, x in v.items()}
    def select(s, strategy="ucb1", rng=None, **_):
        m = s.means()
        if strategy == "ucb1":
            N = max(1., sum(x[2] for x in s.a.values()))
            score = {k: m[k] + s.c * math.sqrt(math.log(N) / x[2]) if x[2] else math.inf for k, x in s.a.items()}
        elif strategy == "thompson_beta": score = {k: rng.betavariate(1 + m[k] * x[2], 1 + (1 - m[k]) * x[2]) for k, x in s.a.items()}
        else: score = {k: rng.gauss((m[k] * x[2] + .5) / (x[2] + 1), .5 / math.sqrt(x[2] + 1)) for k, x in s.a.items()}
        return max(score, key=score.get)

MAKE.clear()
MAKE.update({**{f"ucb1 two d.9 c{c}": lambda a, c=c: Fading(a, exploration=c) for c in (1.0, .7, .5)},
             **{f"ucb1 one d{d} c{c}": lambda a, d=d, c=c: One(a, d, c) for d in (.9, .8, .7) for c in (1.0, .7, .5)},
             "beta two d.9": lambda a: Fading(a), "normal two d.9": lambda a: Fading(a),
             **{f"{k} one d{d}": lambda a, d=d: One(a, d) for k in ("beta", "normal") for d in (.9, .8, .7)}})

if __name__ == "__main__":
    t0 = time.time()
    with Pool(8) as pool:
        sets = ((4, (100, 400), 200), (2, (300,), 200), (8, (300,), 100))
        table = {}
        for K, Ts, reps in sets:
            got = dict(pool.imap_unordered(cell, [(n, e, T, K, reps) for T in Ts for e in ENVS for n in ("uniform", *MAKE)], chunksize=1))
            for T in Ts:
                for n in MAKE:
                    r = [got[n, e, T, K] / got["uniform", e, T, K] for e in ENVS]
                    table[n, K, T] = math.exp(sum(map(math.log, r)) / len(r)), min(r), r[ENVS.index("switching")]
        cols = [(K, T) for K, Ts, _ in sets for T in Ts]
        print("gain over a uniform split: geo-mean / worst / switching, by (arms, slots); a stalled lucky arm's share (4 arms)\n" + " " * 22 + "".join(f"{str(c):>18}" for c in cols))
        for n in MAKE:
            print(f"  {n:<20}" + "".join(f"  {table[n, K, T][0]:5.3f}/{table[n, K, T][1]:4.2f}/{table[n, K, T][2]:4.2f}" for K, T in cols) + f"{lucky(n):8.2f}")
        print("\nlate model: slots in a row / share of 100, leader gains 0, .02, .2, 1; then wake: median / worst / share of 500, stall 0, 40, 200, 1000")
        for name in MAKE:
            row = [pool.map(late, [(name, p, s) for s in range(20)]) for p in (0.0, .02, .2, 1.0)]
            row = [f"{st.mean(x[0] for x in r):4.0f}/{st.mean(x[1] for x in r):.2f}" for r in row]
            for before in (0, 40, 200, 1000):
                r = pool.map(wake, [(name, before, s) for s in range(11)])
                row.append(f"{st.median(x[0] for x in r):5.0f}/{max(x[0] for x in r):4}/{st.mean(x[1] for x in r):.2f}")
            print(f"  {name:<20}" + "  ".join(row), flush=True)
    print(f"\n{time.time() - t0:.0f} s")
