"""The last figure of test_copies_of_a_far_better_island...: of the 40 niches of y and z (5 runs), how many still hold a candidate of the island's own
line? For the module as it is, and with a rule broken. 24 rounds of other seeds."""
import sys; sys.path.insert(0, ".")
import random, statistics as st
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, select_slot_plan

class Champion(IslandArchive):              # the best migrates too
    def migrants(s, source, target): known = s._island(target).known(); return [c for c in s.elites(source) if c.candidate_id not in known]
class Anyone(Champion):                     # and whoever comes last holds the niche
    def _beats(s, c, old): return True
class Every(IslandArchive): every = 1       # every slot is a crossover
KINDS = {"as it is": IslandArchive, "every slot a crossover": Every, "the champion migrates": Champion, "and every niche goes to the last": Anyone}

def one(a):
    kind, how, salt = a; own = slots = 0
    for seed in range(5):
        a, b, rng = KINDS[kind](["x", "y", "z"]), ImprovementBandit(["x", "y", "z"], seed=1000 * salt + seed), random.Random(f"{salt}/{seed}")
        for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
            for k in range(4): a.add(name, f"{name}{k}", score - k, (k,))
        for i in range(200):
            p = select_slot_plan(a, b, strategy=how, migration_interval=getattr(a, "every", 5)); known = {k: c for i_ in a.islands.values() for k, c in i_.known().items()}
            child = max((known[k] for k in p.parent_ids), key=lambda c: c.score)
            new = a.add(p.island, f"s{i}", child.score + .5 * (p.island == "x" and rng.random() < .3), child.descriptor, p.parent_ids)
            b.update(p.island, new.gain); slots += p.island == "x"
        own += sum(c.score <= 10 for n in "yz" for c in a.elites(n))
    return own, slots
if __name__ == "__main__":
    with Pool(4) as pool:
        for kind in KINDS:
            for how in STRATEGIES:
                r = pool.map(one, [(kind, how, s) for s in range(24)])
                print(f"{kind:<34} {how:<16} own niches of 40: {min(x[0] for x in r)}-{max(x[0] for x in r)}, mean {st.mean(x[0] for x in r):.0f}   slots of x of 1000: {min(x[1] for x in r)}-{max(x[1] for x in r)}", flush=True)
