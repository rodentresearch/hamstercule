"""Shared by the review_b scripts: which version of the module they ran, and a run loop like the module's docstring."""
import sys; sys.path.insert(0, ".")
import hashlib, random
from collections import Counter
from pathlib import Path
from hamstercule import islands as I
from hamstercule.islands import ImprovementBandit, IslandArchive, STRATEGIES, select_slot_plan

def version():
    print("islands.py md5", hashlib.md5(Path(I.__file__).read_bytes()).hexdigest(), "| python", sys.version.split()[0], flush=True)

class ByThompson(ImprovementBandit):
    """As a model bandit: seeded beta Thompson whatever `strategy` says (one candidate fix)."""
    def select(self, strategy="ucb1", arms=None, pending=None, rng=None):
        return super().select("thompson_beta", arms, pending, rng)

class Shuffled(ImprovementBandit):
    """As a model bandit: ucb1 with ties broken at random, by offering the arms in a random order (another)."""
    def select(self, strategy="ucb1", arms=None, pending=None, rng=None):
        return super().select(strategy, rng.sample(list(self.arms), len(self.arms)), pending, rng)

def run(islands, models, chance, slots=300, per_round=1, seed=0, baseline=None, model_bandit=ImprovementBandit,
        strategy="ucb1", step=.01, plan=select_slot_plan, **kw):
    """The loop of the module's docstring. A slot beats its island's best with chance(island, model), by about `step`.
    -> pairs (island, model) worked, number of gains, best score, the plans"""
    a, b, m = IslandArchive(islands, baseline=baseline), ImprovementBandit(islands), model_bandit(models)
    rng, pairs, gains, t, log = random.Random(seed), Counter(), 0, 0, []
    while t < slots:
        plans = []
        for _ in range(per_round):
            plans.append(plan(a, b, m, pending=plans, strategy=strategy, **kw))
        for p in plans:
            t += 1
            best, hit = a.best(p.island), rng.random() < chance(p.island, p.model_family)
            score = 1.0 if best is None else best.score * (1 + step * rng.uniform(.5, 1.5)) if hit else best.score * .99
            new = a.add(p.island, f"c{t}", score, (rng.randrange(4),), p.parent_ids, p.model_family)
            b.update(p.island, new.gain); m.update(p.model_family, new.gain)
            pairs[p.island, p.model_family] += 1; gains += new.gain > 0; log.append(p)
    return pairs, gains, a.best().score, log, a, b, m
