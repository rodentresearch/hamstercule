"""Which strategy should choose the model by default, when ucb1 chooses the island? The runs are those of review_b/common.py.
1. Only i1 climbs, 0.4 with claude, 0.1 with gpt, never with gemini: gains in 300 slots, by the order the models are listed in.
2. Only (i0, m1) and (i1, m0) gain, chance 0.3: gains in 1000 slots.   3. All pairs gain alike: share of the most used model.
4. The model that gains changes every 100 slots (0.4, the others 0.05): gains in 600 slots."""
import sys; sys.path[:0] = [".", ".hamstercule/board/T010/files/review_b"]
import itertools, statistics as st
from multiprocessing import Pool
from common import run
from hamstercule.islands import STRATEGIES

SKILL = {"claude": .4, "gpt": .1, "gemini": 0.0}
def job(a):
    what, how, x, seed = a
    if what == 1: return run(["i0", "i1", "i2"], list(x), lambda i, m: SKILL[m] * (i == "i1"), 300, 3, seed, model_strategy=how)[1]
    if what == 2: return run(["i0", "i1"], ["m0", "m1"], lambda i, m: .3 * (i[1] != m[1]), 1000, 2, seed, model_strategy=how)[1]
    if what == 3:
        pairs = run(["i0", "i1", "i2"], [f"m{k}" for k in range(x[0])], lambda i, m: x[1], 300, 1, seed, model_strategy=how)[0]
        return max(sum(n for (_, m), n in pairs.items() if m == f"m{k}") for k in range(x[0])) / 300
    t = [0]
    def chance(i, m): t[0] += 1; return .4 if m == f"m{(t[0] - 1) // 100 % 3}" else .05
    return run(["i0", "i1", "i2"], ["m0", "m1", "m2"], chance, 600, 3, seed, model_strategy=how)[1]

if __name__ == "__main__":
    cases = [(1, o) for o in itertools.permutations(SKILL)] + [(2, None)] + [(3, (M, p)) for M in (2, 3) for p in (.1, .3, 1.0)] + [(4, None)]
    jobs = [(w, how, x, s) for w, x in cases for how in STRATEGIES for s in range(40)]
    with Pool(6) as pool: got = dict(zip(jobs, pool.map(job, jobs, chunksize=20)))
    print("mean of 40 seeds (lowest)" + "".join(f"{h:>24}" for h in STRATEGIES))
    for w, x in cases:
        name = {1: "1 " + "/".join(str(m)[:3] for m in x or ()), 2: "2 crossed pairs", 3: f"3 models, chance {x}", 4: "4 switching"}[w]
        r = [[got[w, how, x, s] for s in range(40)] for how in STRATEGIES]
        print(f"{name:<25}" + "".join(f"{st.mean(v):>16.2f} ({(max if w == 3 else min)(v):5.2f})" for v in r), flush=True)
