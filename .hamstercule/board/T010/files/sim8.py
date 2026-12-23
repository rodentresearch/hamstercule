"""What should an arm's recent hit rate be measured against, so that a stalled leader fades but an easy start long ago does not count for ever?
module: its lifetime rate (as reviewed)   floor: nothing but 1 - decay   cap .3: the lifetime rate, at most .3   slow M: its rate in a window M times as long
    python3 sim8.py worlds | planner | mine        (worlds and planner: reviewer C's c7_fade2.py; mine: sim7.py's measurements)"""
import sys; sys.path[:0] = [".", ".hamstercule/board/T010/files", ".hamstercule/board/T010/files/review_c"]
import math, statistics as st, time
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit, _names

class Var(ImprovementBandit):
    M, cap = None, 1.0
    def __init__(s, *a, **k): super().__init__(*a, **k); s.slow = {n: [0., 0., 0] for n in s.arms}
    def add_arm(s, name): super().add_arm(name); s.slow[name] = [0., 0., 0]
    def update(s, arm, gain):
        if s.M:
            f = s.decay ** (1 / s.M / len(s.arms))
            for x in s.slow.values(): x[0] *= f; x[1] *= f
            s.slow[arm][0] += 1; s.slow[arm][1] += gain > 0
        s.slow[arm][2] += gain > 0
        super().update(arm, gain)
    def means(s, arms=None):
        v = {n: s.velocity(n) for n in (s.arms if arms is None else _names(arms, "arms"))}; top = max(v.values())
        def fade(n):
            a = s.arms[n]; long = s.slow[n][2] / a.attempts if s.M is None else s.slow[n][1] / s.slow[n][0] if s.M else 0.
            return min(1., a.hits / a.visits / max(min(long, s.cap), 1 - s.decay))
        return {n: x / top * fade(n) if x else 0. for n, x in v.items()}

KINDS = {"module": Var, "floor": type("Floor", (Var,), {"M": 0}), "cap .3": type("Cap", (Var,), {"cap": .3}),
         **{f"slow {m}": type(f"Slow{m}", (Var,), {"M": m}) for m in (2, 3, 5)}}

if __name__ == "__main__":
    what, t0 = sys.argv[1], time.time()
    import c7_fade2 as C; C.KINDS = KINDS
    import sim7 as S; S.MAKE.clear(); S.MAKE.update({f"{h} {k}": cls for h in ("ucb1", "beta", "normal") for k, cls in KINDS.items()})
    with Pool(6) as pool:
        if what == "planner":
            print("share of claude, four times as fast as gpt, in slots 201-300 / 301-400 / 401-500, and how far the best score climbed after slot 100")
            for how in ("thompson_beta", "ucb1"):
                for easy in (.1, .5, .9):
                    for kind in KINDS:
                        v = pool.map(C.planner, [(kind, how, easy, s) for s in range(60)], chunksize=5)
                        print(f"   models by {how:<14} chance in slots 1-100: {easy}  {kind:<8} " + " / ".join(f"{st.mean(x[i] for x in v):.2f}" for i in (1, 2, 3)) + f"   climbed {st.mean(x[4] for x in v):.2f}", flush=True)
        if what == "worlds":
            got = {}
            for k, v in pool.imap_unordered(C.cell, [(k, h, w, s) for w in C.WORLDS for k, h in [("uniform", "-")] + [(k, h) for k in KINDS for h in STRATEGIES] for s in range(100)], chunksize=10): got.setdefault(k, []).append(v)
            print("expected gain in 400 slots over that of a uniform split, 100 seeds\n" + " " * 29 + "".join(f"{w:>21}" for w in C.WORLDS) + "   geo-mean")
            for h in STRATEGIES:
                for k in KINDS:
                    r = [st.mean(got[k, h, w]) / st.mean(got["uniform", "-", w]) for w in C.WORLDS]
                    print(f"   {h:<16} {k:<9} " + "".join(f"{x:21.2f}" for x in r) + f"{math.exp(st.mean(map(math.log, r))):11.2f}", flush=True)
        if what == "mine":
            sets, table = ((4, (100, 400), 100), (2, (300,), 100), (8, (300,), 50)), {}
            for K, Ts, reps in sets:
                got = dict(pool.imap_unordered(S.cell, [(n, e, T, K, reps) for T in Ts for e in S.ALL for n in ("uniform", *S.MAKE)], chunksize=1))
                for T in Ts:
                    for n in S.MAKE:
                        r = {e: got[n, e, T, K] / got["uniform", e, T, K] for e in S.ALL}; six = [r[e] for e in S.ENVS]
                        table[n, K, T] = math.exp(sum(map(math.log, six)) / 6), min(six), r["switching"], r["jump"]
            cols = [(K, T) for K, Ts, _ in sets for T in Ts]
            print("gain over a uniform split: geo-mean of the six / worst / switching / jump, by (arms, slots)\n" + " " * 16 + "".join(f"{str(c):>23}" for c in cols))
            for n in S.MAKE: print(f"  {n:<14}" + "".join("  " + "/".join(f"{x:4.2f}" for x in table[n, K, T]).rjust(21) for K, T in cols))
            print("\nlucky arm's share of the next 100 slots after 0, 10, 100, 300 stalled attempts each; late model (leader 0, .02, .2, 1); retry wait (0, 40, 200, 1000)")
            for n in S.MAKE:
                row = [f"{st.mean(pool.map(S.lucky, [(n, x, s) for s in range(10)])):.2f}" for x in (0, 10, 100, 300)]
                for p in (0.0, .02, .2, 1.0): r = pool.map(S.late, [(n, p, s) for s in range(20)]); row.append(f"{st.mean(x[0] for x in r):3.0f}/{st.mean(x[1] for x in r):.2f}")
                for before in (0, 40, 200, 1000): r = pool.map(S.wake, [(n, before, s) for s in range(11)]); row.append(f"{st.median(x[0] for x in r):4.0f}/{st.mean(x[1] for x in r):.2f}")
                print(f"  {n:<14}" + "  ".join(row), flush=True)
    print(f"\n{time.time() - t0:.0f} s")
