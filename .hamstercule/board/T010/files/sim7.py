"""How should a mean fade when its arm stops gaining? One clock (sim6). v is hits' size over visits; the mean is v / max v times
F0: the leader's hits/visits over its lifetime rate (at most 1)   F1: each arm's own    F2: its own, over at least 1 - decay
F3: the leader's, over at least 1 - decay   F4: the square root of F2.
`jump`: every arm's first attempt gains 30 times as much as later ones (all islands clear the baseline), then as `sparse`."""
import math, random, statistics as st, sys, time
from multiprocessing import Pool
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
import sim5
from sim5 import ENVS, MAKE, how, late, wake
from sim6 import One

class Fade(One):
    def __init__(s, arms, form, decay=.9, exploration=.7): super().__init__(arms, decay, exploration); s.form = form
    def means(s):
        v = {k: x[4] / x[2] if x[2] else 0. for k, x in s.a.items()}; b = max(v, key=v.get)
        if not v[b]: return dict.fromkeys(v, 0.)
        def f(k):
            n, wins, V, H, _ = s.a[k]
            if not wins or not V: return 0.
            r = wins / n if s.form in ("F0", "F1") else max(wins / n, 1 - s.d)
            y = min(1., H / V / r)
            return math.sqrt(y) if s.form == "F4" else y
        return {k: x / v[b] * f(b if s.form in ("F0", "F3") else k) for k, x in v.items()}

MAKE.clear()
MAKE.update({f"{s} {F} d{d} c{c}": (lambda a, F=F, d=d, c=c: Fade(a, F, d, c)) for s in ("ucb1",) for d in (.9, .8)
             for F in ("F0", "F1", "F2", "F3", "F4") for c in (.7, .5)})
MAKE.update({f"{s} {F} d{d}": (lambda a, F=F, d=d: Fade(a, F, d)) for s in ("beta", "normal") for d in (.9, .8) for F in ("F0", "F1", "F2", "F4")})
ALL = (*ENVS, "jump")

def cell(a):
    name, env, T, K, reps = a; total = 0.; arms = [str(k) for k in range(K)]
    for r in range(reps):
        w, q = random.Random(f"{env}/{r}"), random.Random(f"{name}/{env}/{r}")
        at, wins = sim5.world("sparse" if env == "jump" else env, K, w); b = None if name == "uniform" else MAKE[name](arms); n = [0] * K
        for t in range(T):
            k = q.randrange(K) if b is None else int(b.select(how(name), rng=q)); p, size = at(k, t); hit = q.random() < p
            first = env == "jump" and not n[k]; n[k] += 1
            if not first: total += p * size
            if hit: wins[k] += 1
            if b: b.update(str(k), .3 * q.uniform(.8, 1.2) if first else q.expovariate(1 / size) if hit and env != "dense" else size if hit else 0.)
    return a[:4], total / reps

def lucky(a):
    """After n attempts each without a gain, arm 1 gains once and nobody after: its share of the next 100 slots."""
    name, n, seed = a; b, q = MAKE[name](list("0123")), random.Random(seed)
    for i in range(4 * n): b.update(str(i % 4), 0.)
    b.update("1", .5); got = 0
    for _ in range(100): k = b.select(how(name), rng=q); got += k == "1"; b.update(k, 0.)
    return got / 100

if __name__ == "__main__":
    t0 = time.time(); sets = ((4, (100, 400), 200), (2, (300,), 200), (8, (300,), 100)); table = {}
    with Pool(8) as pool:
        for K, Ts, reps in sets:
            got = dict(pool.imap_unordered(cell, [(n, e, T, K, reps) for T in Ts for e in ALL for n in ("uniform", *MAKE)], chunksize=1))
            for T in Ts:
                for n in MAKE:
                    r = {e: got[n, e, T, K] / got["uniform", e, T, K] for e in ALL}
                    six = [r[e] for e in ENVS]
                    table[n, K, T] = math.exp(sum(map(math.log, six)) / 6), min(six), r["switching"], r["jump"]
        cols = [(K, T) for K, Ts, _ in sets for T in Ts]
        print("gain over a uniform split: geo-mean of the six / worst / switching / jump, by (arms, slots)\n" + " " * 20 + "".join(f"{str(c):>23}" for c in cols))
        for n in MAKE: print(f"  {n:<18}" + "".join("  " + "/".join(f"{x:4.2f}" for x in table[n, K, T]).rjust(21) for K, T in cols))
        print("\nshare of the next 100 slots after one gain that follows 0, 10, 100, 300 attempts each without; late model (leader 0, .02, .2, 1); wake (0, 40, 200, 1000)")
        for name in MAKE:
            row = [f"{st.mean(pool.map(lucky, [(name, n, s) for s in range(10)])):.2f}" for n in (0, 10, 100, 300)]
            for p in (0.0, .02, .2, 1.0):
                r = pool.map(late, [(name, p, s) for s in range(20)]); row.append(f"{st.mean(x[0] for x in r):3.0f}/{st.mean(x[1] for x in r):.2f}")
            for before in (0, 40, 200, 1000):
                r = pool.map(wake, [(name, before, s) for s in range(11)]); row.append(f"{st.median(x[0] for x in r):4.0f}/{st.mean(x[1] for x in r):.2f}")
            print(f"  {name:<18}" + "  ".join(row), flush=True)
    print(f"\n{time.time() - t0:.0f} s")
