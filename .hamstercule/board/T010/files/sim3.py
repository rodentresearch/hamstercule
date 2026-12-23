"""The numbers of sim.py for the module as it is, against attempt 2's. Same environments, more repeats."""
import math, sys, time
from multiprocessing import Pool
sys.path[:0] = [".", ".hamstercule/board/T010/files"]
import sim
from sim import ENVS, K, Old, POL, Uniform, cell, lucky
from hamstercule.islands import ImprovementBandit, STRATEGIES

class Real:
    def __init__(s, how): s.b, s.how = ImprovementBandit([str(k) for k in range(K)]), how
    def pick(s, rng): return int(s.b.select(s.how, rng=rng))
    def told(s, k, g): s.b.update(str(k), g)

POL.clear(); POL["uniform"] = Uniform
for how in STRATEGIES:
    POL[f"old {how}"] = lambda how=how: Old(how)
    POL[f"new {how}"] = lambda how=how: Real(how)
sim.REPS = 300
if __name__ == "__main__":
    t0, jobs = time.time(), [(n, e, T) for T in (100, 400) for e in ENVS for n in POL]
    with Pool(8) as pool: got = dict(pool.imap_unordered(cell, jobs, chunksize=1))
    for T in (100, 400):
        print(f"\nT={T}: gain / uniform's" + " " * 4 + "".join(f"{e:>12}" for e in ENVS) + "   geo-mean      worst   lucky share")
        for n in POL:
            r = [got[n, e, T] / got["uniform", e, T] for e in ENVS]
            print(f"  {n:<20}" + "".join(f"{x:12.2f}" for x in r) + f"{math.exp(sum(map(math.log, r)) / len(r)):11.3f}{min(r):11.2f}{lucky(n):14.2f}")
    print(f"\n{time.time() - t0:.0f} s")
