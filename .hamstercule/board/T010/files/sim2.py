"""Thompson variants on N4 means (the leader's score fades with its hit rate over its lifetime rate). Uses sim.py."""
import math, sys, time
from multiprocessing import Pool
sys.path[:0] = [".hamstercule/board/T010/files"]
import sim
from sim import ENVS, K, New, POL, cell, lucky

class T4(New):
    def __init__(s, kind, rho, prior): super().__init__("N4", 0, rho); s.kind, s.prior = kind, prior
    def pick(s, rng):
        m, v, b = s.means(); top = v[b]
        def draw(k):
            V = s.V(k) if s.n[k] else 0.
            if s.kind == "beta": return rng.betavariate(1 + m[k] * V, 1 + max(0., 1 - m[k]) * V)
            # spread of its gains, in units of the leader's velocity
            g = s.R[k] / s.H[k] / top if s.H[k] and top else 0.
            var = max(0., v[k] / top * (g - v[k] / top)) if top else 0.
            mean = (V * m[k] + s.prior) / (V + 1)
            return rng.gauss(mean, math.sqrt((var if s.kind == "wide" else 0.) + .25) / math.sqrt(V + 1))
        return max(range(K), key=draw)

keep = ("uniform", "old ucb1", "old beta", "old normal", "N4 c1.41 r0.9", "new beta r0.9", "new normal r0.9")
for n in [n for n in POL if n not in keep]: del POL[n]
for rho in (.9, .95):
    POL[f"N4 beta r{rho}"] = lambda rho=rho: T4("beta", rho, 0)
    for kind in ("normal", "wide"):
        for prior in (0., .5): POL[f"N4 {kind} p{prior} r{rho}"] = lambda kind=kind, rho=rho, prior=prior: T4(kind, rho, prior)

if __name__ == "__main__":
    t0, jobs = time.time(), [(n, e, T) for T in (100, 400) for e in ENVS for n in POL]
    with Pool(8) as pool: got = dict(pool.imap_unordered(cell, jobs, chunksize=2))
    for T in (100, 400):
        print(f"\nT={T}: gain / uniform's" + " " * 4 + "".join(f"{e:>12}" for e in ENVS) + "   geo-mean   lucky share")
        for n in POL:
            r = [got[n, e, T] / got["uniform", e, T] for e in ENVS]
            print(f"  {n:<20}" + "".join(f"{x:12.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}{lucky(n):11.2f}")
    print(f"\n{time.time() - t0:.0f} s")
