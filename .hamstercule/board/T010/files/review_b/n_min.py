"""'The scale is the best of all and not the island's own, or a weak island's easy steps would outweigh a strong one's.' The same world in max and in min
mode: the strong island is 100 times better and improves its own best by 1% with chance 0.3, the weak one by 5% with chance 0.3. Who gets the slots?"""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st
from common import *
version()
def share(mode, strategy, seed, sign=1, slots=200):
    a, b, rng = IslandArchive(["strong", "weak"], mode), ImprovementBandit(["strong", "weak"], seed=seed), random.Random(seed)
    big = (mode == "max") == (sign > 0)                         # is the better score the larger number, in size?
    for k, s in (("strong", 100.0 if big else 1.0), ("weak", 1.0 if big else 100.0)): a.add(k, k, sign * s, (0,))
    n = Counter(); credited = Counter()
    for t in range(slots):
        k = b.select(strategy); n[k] += 1; step = .01 if k == "strong" else .05
        s = a.best(k).score * ((1 + step) if big else (1 - step)) if rng.random() < .3 else a.best(k).score
        g = a.add(k, f"c{t}", s, (0,)).gain; b.update(k, g); credited[k] += g
    return n["strong"] / slots, credited["strong"] / max(1, n["strong"]), credited["weak"] / max(1, n["weak"])
for mode, sign, what in (("max", 1, "max, scores 100 and 1"), ("min", 1, "min, scores 1 and 100"), ("max", -1, "max, scores -1 and -100")):
    for s in STRATEGIES:
        r = [share(mode, s, k, sign) for k in range(20)]
        print(f"   {what:<24} {s:<16} slots to the strong island {st.mean(x[0] for x in r):.2f}; gain per slot: strong {st.mean(x[1] for x in r):.4f}, weak {st.mean(x[2] for x in r):.4f}", flush=True)
