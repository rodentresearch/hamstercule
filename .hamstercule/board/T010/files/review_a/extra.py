"""Four more questions: is the draw what the docstring says for two parents too, and is it without an rng; what does the scale
of a gain do to the slots in min mode; do the tests ever reach the two chained rules of `add`; which names break a draw."""
import sys
sys.path.insert(0, ".")

import collections
import importlib.util
import math
import pathlib
import random
import unittest

from hamstercule import islands
from hamstercule.islands import ImprovementBandit, IslandArchive, _draw

print("==== 1. the draw, against the exact chances of drawing one after the other without replacement")
for pressure in (0, 0.5, 1.0, 3.0):
    n, times, rng = 4, 200_000, random.Random(5)
    w = [(i + 1) ** -pressure for i in range(n)]
    got = collections.Counter(tuple(_draw(list(range(n)), 2, pressure, rng)) for _ in range(times))
    chi = 0.0
    for i in range(n):
        for j in range(n):
            if i != j:
                want = times * w[i] / sum(w) * w[j] / (sum(w) - w[i])
                chi += (got[i, j] - want) ** 2 / want
    print(f"  pressure {pressure}: chi-square {chi:.1f} with 11 degrees of freedom (99.9% is below 31.3)")
a = IslandArchive(["x", "y"])
for i in range(4):
    for name in "xy":
        a.add(name, f"{name}{i}", -float(i), (i,))
got, both = collections.Counter(), collections.Counter()
for a.step in range(8, 40_008):
    p, q = (int(a.sample_parents(name)[0].candidate_id[1:]) for name in "xy")
    got[p] += 1
    both[p, q] += 1
w = [1 / (i + 1) for i in range(4)]
chi = sum((got[i] - (e := 40_000 * w[i] / sum(w))) ** 2 / e for i in range(4))
chi2 = sum((both[i, j] - (e := 40_000 * w[i] * w[j] / sum(w) ** 2)) ** 2 / e for i in range(4) for j in range(4))
print(f"  without an rng, over 40000 steps: chi-square {chi:.1f} (3 df, 99.9% below 16.3); two islands at the same step "
      f"{chi2:.1f} (15 df, 99.9% below 37.7)")

print("==== 2. slots in max and in min mode: the leader gains 1% an attempt, the island 100 times worse gains 5%")
for mode in ("max", "min"):
    for strategy in islands.STRATEGIES:
        score = {"leader": 100.0, "weak": 1.0} if mode == "max" else {"leader": 1.0, "weak": 100.0}
        step = {"leader": 0.01, "weak": 0.05}
        a, b, slots = IslandArchive(list(score), mode), ImprovementBandit(list(score)), collections.Counter()
        for name, s in score.items():
            a.add(name, name, s, (0,))
        first = {}
        for i in range(60):
            name = b.select(strategy)
            score[name] *= 1 + step[name] if mode == "max" else 1 - step[name]
            gain = a.add(name, f"s{i}", score[name], (0,)).gain
            first.setdefault(name, gain)
            b.update(name, gain)
            slots[name] += 1
        print(f"  {mode} {strategy:<15} slots {dict(slots)}; first gains", {k: round(v, 5) for k, v in first.items()},
              "; final", {k: round(v, 2) for k, v in score.items()})

print("==== 3. how often the tests reach the chained rules of `add`")
seen = collections.Counter()
real = IslandArchive.add


def add(self, island, candidate_id, score, descriptor, *more, **kw):
    here = self._island(island) if isinstance(island, str) and island in self.islands else None
    held = here and isinstance(descriptor, tuple) and here.elites.get(descriptor)
    best, top = here and here.best, self.best()
    new = real(self, island, candidate_id, score, descriptor, *more, **kw)
    s, better = new.candidate.score, islands._better
    seen["adds"] += 1
    if new.global_best and best and not better(s, best.score, self.mode, self.min_delta):
        seen["a new best of all that does not beat its island's best by min_delta"] += 1
    if new.island_best and held and not better(s, held.score, self.mode, self.min_delta):
        seen["a new island best that does not beat its niche's holder by min_delta"] += 1
    if self.min_delta:
        seen["adds with a min_delta"] += 1
    return new


spec = importlib.util.spec_from_file_location("test_islands", pathlib.Path("tests/test_islands.py"))
tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tests)
IslandArchive.add = add
suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in (tests.Archive, tests.Slots, tests.Saved))
result = unittest.TextTestRunner(stream=open("/dev/null", "w")).run(suite)
IslandArchive.add = real
print(f"  {result.testsRun} tests, {len(result.failures) + len(result.errors)} failed")
for what in ("adds", "adds with a min_delta", "a new best of all that does not beat its island's best by min_delta",
             "a new island best that does not beat its niche's holder by min_delta"):
    print(f"  {seen[what]:>7} {what}")

print("==== 4. how often they come up when min_delta is a tenth or half of the noise in the scores")
for d in (0.1, 0.5):
    seen.clear()
    IslandArchive.add = add
    for seed in range(200):
        rng, a = random.Random(seed), IslandArchive(["x", "y", "z"], min_delta=d)
        for i in range(100):
            a.add(rng.choice("xyz"), f"c{i}", rng.gauss(i / 50, 1), (rng.randrange(4),))
    IslandArchive.add = real
    print(f"  min_delta {d}, 200 runs of 100 adds:", dict(seen))

print("==== 5. a name that is no valid text")
a = IslandArchive(["\ud800", "x"])
a.add("\ud800", "c", 1.0, (0,))
for what, call in (("sample_parents", lambda: a.sample_parents("\ud800")), ("migrate", lambda: a.migrate("\ud800", "x"))):
    try:
        print(f"  {what}:", call())
    except Exception as e:
        print(f"  {what}: {type(e).__mro__[0].__name__}, a ValueError: {isinstance(e, ValueError)}")
print("  math.inf pressure, no draw needed:", len(a.sample_parents("x", 1, math.inf)))
