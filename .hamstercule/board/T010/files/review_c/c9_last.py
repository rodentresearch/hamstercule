"""1. test_copies_of_a_far_better_island...: its loop as it stands. How many of the 8 niches of y and z still hold their own line (scores up to 10), and can
`len(a.elites(name)) == 4` fail at all: the same with a rule by which every candidate takes every place and the champion is sent too.
2. Other fixes of the lifetime rate: a reference that fades as well, but 5 or 10 times more slowly; one capped at 0.3; none."""
import sys; sys.path[:0] = [".", ".hamstercule/board/T010/files/review_c"]
import random, statistics as st, time
from collections import Counter
from multiprocessing import Pool
import c7_fade2 as c7
from hamstercule import islands as I
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, _names, select_slot_plan

def loop(strategy, seed):
    a, b, rng = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"], seed=seed), random.Random(seed)
    for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
        for k in range(4): a.add(name, f"{name}{k}", score - k, (k,))
    for i in range(200):
        p = select_slot_plan(a, b, strategy=strategy); known = {k: c for island in a.islands.values() for k, c in island.known().items()}
        child = max((known[k] for k in p.parent_ids), key=lambda c: c.score); climbs = 0.5 * (p.island == "x" and rng.random() < 0.3)
        b.update(p.island, a.add(p.island, f"s{i}", child.score + climbs, child.descriptor, p.parent_ids).gain)
    return [len(a.elites(n)) for n in "xyz"], sum(c.score <= 10 for n in "yz" for c in a.elites(n)), a.best().score in {a.best(n).score for n in "yz"}

class Ref(ImprovementBandit):
    slow, cap = 0, 1.0
    def update(self, arm, gain):
        super().update(arm, gain); long = self.__dict__.setdefault("long", {}); g = self.decay ** (1 / len(self.arms) / self.slow) if self.slow else 1.0
        for n in self.arms: x = long.get(n, (0.0, 0.0)); long[n] = g * x[0] + (n == arm), g * x[1] + (n == arm and gain > 0)
    def means(self, arms=None):
        v = {n: self.velocity(n) for n in (self.arms if arms is None else _names(arms, "arms"))}; top = max(v.values())
        def fade(n): return min(1.0, self.arms[n].hits / self.arms[n].visits / max(min(self.cap, self.long[n][1] / self.long[n][0]), 1 - self.decay))
        return {n: x / top * fade(n) if x else 0.0 for n, x in v.items()}
c7.KINDS.update({"fades / 5": type("S5", (Ref,), {"slow": 5}), "fades / 10": type("S10", (Ref,), {"slow": 10}), "capped 0.3": type("C3", (Ref,), {"cap": .3})})

if __name__ == "__main__":
    t0 = time.time()
    for what in ("as it is", "every candidate takes every place, champions sent too"):
        if what != "as it is": I._better, IslandArchive.migrants = (lambda *a: True), lambda s, source, target: [c for c in s.elites(source) if c.candidate_id not in s.islands[target].known()]
        r = [loop(s, k) for s in STRATEGIES for k in range(5)]
        print(f"1. {what}: elites on x, y, z {dict(Counter(str(x[0]) for x in r))}; niches of y and z left to their own line, of 8, in the 15 runs: {sorted(x[1] for x in r)}; the champion's score is a best of y or z in {sum(x[2] for x in r)}", flush=True)
    import importlib; importlib.reload(I)                          # c7 keeps the module's own functions, `_better` was replaced in them: put it back
    c7.IslandArchive, c7.select_slot_plan = I.IslandArchive, I.select_slot_plan
    with Pool(4) as pool:
        print("\n2. A. models by thompson_beta; share of claude, four times as fast, in slots 101-200 / ... / 401-500, and the climb after slot 100 (60 seeds)")
        for easy in (.1, .9):
            for kind in c7.KINDS:
                v = pool.map(c7.planner, [(kind, "thompson_beta", easy, s) for s in range(60)], chunksize=5)
                print(f"   chance in slots 1-100: {easy}  {kind:<12} " + " / ".join(f"{st.mean(x[i] for x in v):.2f}" for i in range(4)) + f"   climbed {st.mean(x[4] for x in v):.2f}", flush=True)
        got = {}
        for k, v in pool.imap_unordered(c7.cell, [(k, h, w, s) for w in c7.WORLDS for k, h in [("uniform", "-")] + [(k, h) for k in c7.KINDS for h in STRATEGIES] for s in range(150)], chunksize=10): got.setdefault(k, []).append(v)
        print("\n   B. expected gain in 400 slots over that of a uniform split, 150 seeds\n" + " " * 33 + "".join(f"{w:>21}" for w in c7.WORLDS))
        for h in STRATEGIES:
            for k in c7.KINDS: print(f"   {h:<16} {k:<12} " + "".join(f"{st.mean(got[k, h, w]) / st.mean(got['uniform', '-', w]):21.2f}" for w in c7.WORLDS), flush=True)
    print(f"{time.time() - t0:.0f} s")
