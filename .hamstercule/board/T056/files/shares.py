"""Who gets the slots, and how often does a result reach another island? For each choice of niche, over several seeds.

    python3 shares.py [SEEDS] [ROUNDS]      # from the repository root

Whole scripted rounds of three slots through engine.step, with the toy project's evaluator. Provers on island 1 improve
on what they build on, those on island 2 make it worse, and those on island 3 hand in what the evaluator refuses. A
prover that builds on a result keeps its method family, one that starts afresh takes a new one."""
import random
import sys
from collections import Counter
from multiprocessing import Pool

sys.path[:0] = [".", "tests"]
NICHES = {"(family, direction)": lambda d: d, "family": lambda d: d[:1], "one per island": lambda d: (0,)}
HOW = {"1": "good", "2": "regress", "3": "invalid"}


def play(job):
    niche, seed, rounds = job
    real = random.Random

    class Salted(real):
        def __init__(self, x=None):
            super().__init__(None if x is None else f"{seed}/{x}")
    random.Random = Salted
    from hamstercule import engine, islands
    from test_island_rounds import IslandRounds
    from test_rounds import run
    add = islands.IslandArchive.add
    islands.IslandArchive.add = lambda self, at, k, score, d, *a, **kw: add(self, at, k, score, NICHES[niche](d), *a, **kw)
    t = IslandRounds()
    try:
        ws, fam, sc, every = t.repo(islands=3, rounds=rounds, stall_rounds=0), {}, {"slots": 3, "prover": {}, "approach": {}}, []
        for r in range(1, rounds + 1):
            run(ws, sc, until=lambda v: v["round"] == r and v["phase"] == "prove")
            for s in engine.slots(ws, r):
                me = f"R{r:03}{s['slot']}"
                fam[f"R{r:03}/{s['slot']}"] = f = fam.get(s["base"]) or f"method{me}"
                sc["approach"][f"R{r:03}.{s['slot']}"] = f"{f}: variant{me}"
                sc["prover"][f"R{r:03}.{s['slot']}"] = HOW[s["island"]]
                every.append(s)
            run(ws, sc, until=lambda v: v["round"] > r)
        half = len(every) // 2
        return niche, Counter(s["island"] for s in every), Counter(s["island"] for s in every[half:]), \
            sum(bool(s["also"]) for s in every), sum(s["mode"] == "explore" for s in every if s["island"] != "3")
    finally:
        t.doCleanups()


if __name__ == "__main__":
    seeds, rounds = (int(x) for x in (*sys.argv[1:], *("6", "12")[len(sys.argv) - 1:]))
    with Pool(8, maxtasksperchild=1) as pool:
        got = pool.map(play, [(n, s, rounds) for n in NICHES for s in range(seeds)], chunksize=1)
    print(f"{seeds} runs of {rounds} rounds of 3 slots for each niche; island 1 improves, 2 gets worse, 3 gives no score")
    for n in NICHES:
        mine = [g for g in got if g[0] == n]
        span = lambda at, i: "{}-{}".format(*(f([g[at][i] for g in mine]) for f in (min, max)))    # noqa: E731
        print(f"  niche {n}: slots of islands 1, 2, 3: {', '.join(span(1, i) for i in '123')}; in the second half "
              f"{', '.join(span(2, i) for i in '123')}; slots with a parent from another island: "
              f"{sorted(g[3] for g in mine)}; fresh starts on islands 1 and 2: {sorted(g[4] for g in mine)}")
