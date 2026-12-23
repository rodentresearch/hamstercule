"""1. Any state from_dict accepts: does a method then raise or give a value that is not finite? 2. The fading, with a floor under the lifetime rate."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import math, random, statistics as st, time
from common import *
import k_fade
from k_fade import ENVS, K, Own, cell, lucky
from multiprocessing import Pool

class Floor(ImprovementBandit):
    """fade: the leader's recent rate over its lifetime rate, the latter counted as at least one gain in what decay remembers"""
    def means(self, arms=None):
        v = {n: self.velocity(n) for n in (self.arms if arms is None else list(arms))}; first = max(v, key=v.get)
        if not v[first]: return dict.fromkeys(v, 0.0)
        a = self.arms[first]; fade = min(1.0, a.hits / self._weight(a.attempts) / max(a.successes / a.attempts, 1 - self.decay))
        return {n: x / v[first] * fade for n, x in v.items()}
class Both(ImprovementBandit):
    """the same, but each arm by its own"""
    def means(self, arms=None):
        v = {n: self.velocity(n) for n in (self.arms if arms is None else list(arms))}; top = max(v.values())
        def fade(a): return min(1.0, a.hits / self._weight(a.attempts) / max(a.successes / a.attempts, 1 - self.decay)) if a.successes else 0.0
        return {n: x / top * fade(self.arms[n]) if top else 0.0 for n, x in v.items()}
KIND = {"as written": ImprovementBandit, "own fading": Own, "floor": Floor, "own + floor": Both}; k_fade.KIND = KIND

if __name__ == "__main__":
    version(); t0 = time.time(); rng = random.Random(0); took = bad = 0
    N, R, H, D = (0, 1, 2, 5, 100, 10 ** 6, 2 ** 53), (0.0, 5e-324, 1e-310, 1e-300, 1e-9, .5, 2.0, 1e300, 1.7e308), (0.0, 5e-324, 1e-310, 1e-9, .5, 1.0, 1.9, 9.99, 1e6), (0, 5e-324, .1, .5, .9, .999, 1 - 1e-9, 1 - 1e-15, math.nextafter(1, 0))
    for _ in range(40000):
        d = {"version": 1, "decay": rng.choice(D), "exploration": rng.choice((0, 1.4, 1e150)), "seed": 0, "arms": []}
        for name in "abc":
            n = rng.choice(N); d["arms"].append({"name": name, "attempts": n, "successes": rng.choice((0, min(1, n), n // 2, n)), "reward": rng.choice(R), "hits": rng.choice(H)})
        try: b = ImprovementBandit.from_dict(d)
        except ValueError: continue
        took += 1
        try:
            m, u, t = b.means(), b.ucb1(), {**b.thompson("beta"), **{k + "n": v for k, v in b.thompson("normal").items()}}
            ok = all(0 <= x <= 1 for x in m.values()) and all(math.isfinite(x) or not b.arms[k].attempts for k, x in u.items()) and all(map(math.isfinite, t.values())); b.select("ucb1")
        except Exception as e: ok = False; print("  ", type(e).__name__, e, d)
        bad += not ok
    print(f"\n1. {took} of 40000 random states accepted; methods that raised or gave a value out of range: {bad}", flush=True)
    print("\n2. slots in a row to an arm that gains once after a stall of `before` attempts each (4 arms, mean of 10 seeds)")
    for before in (10, 25, 100, 300):
        print(f"   before={before:<4}" + "".join(f"   {s} " + " / ".join(f"{kind} {st.mean(lucky(cls, s, before, k)[0] for k in range(10)):.0f}" for kind, cls in KIND.items()) for s in ("ucb1", "thompson_beta")), flush=True)
    jobs = [(k, s, e, T) for T in (100, 300) for e in ENVS for k, s in [("uniform", "-")] + [(k, s) for s in ("ucb1", "thompson_beta") for k in KIND]]
    with Pool(8) as pool: got = dict(pool.imap_unordered(cell, jobs, chunksize=1))
    for T in (100, 300):
        print(f"\n3. T={T}: gain over a uniform split's, 60 runs" + "".join(f"{e:>13}" for e in ENVS) + "   geo-mean")
        for s in ("ucb1", "thompson_beta"):
            for k in KIND:
                r = [got[k, s, e, T] / got["uniform", "-", e, T] for e in ENVS]; print(f"   {s:<14} {k:<12}" + " " * 19 + "".join(f"{x:13.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}", flush=True)
    print(f"{time.time() - t0:.0f} s")
