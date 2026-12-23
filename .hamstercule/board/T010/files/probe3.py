"""Second look at the rewrite: valid states that may not load, inconsistent ones that do, and the cost of a long run."""
import copy, json, math, random, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from hamstercule.islands import ImprovementBandit, IslandArchive, normalized_gain

print("Q1 a bandit that gains every time, saved after each attempt: first save that does not load, by decay")
for decay in (0.0, 1e-12, 0.5, 0.9, 0.99, 0.999, 1 - 1e-6, 1 - 1e-7, 1 - 1e-9, 1 - 1e-12, 1 - 2 ** -53):
    b, bad = ImprovementBandit(["a"], decay=decay), None
    for n in range(1, 2001):
        b.update("a", 0.01)
        try:
            ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict())))
        except ValueError as e:
            bad = (n, str(e)); break
    print(f"  decay={decay!r}: {bad}")

print("Q2 inconsistent histories that load")
a = IslandArchive(["x"], min_delta=0.1)
for i, (s, d) in enumerate(((1.0, 0), (2.0, 0), (1.5, 1))):
    a.add("x", f"c{i}", s, (d,))
good = a.to_dict()
def tried(what, edit):
    d = copy.deepcopy(good); edit(d["islands"][0])
    try:
        IslandArchive.from_dict(d); print(f"  LOADS   {what}")
    except ValueError as e:
        print(f"  refused {what}: {e}")
tried("an old candidate in the history beats the saved best", lambda i: i["history"][0].update(score=99.0))
tried("a candidate in the history has a niche that no elite holds", lambda i: i["history"][0].update(descriptor=[7]))
tried("an elite is dropped", lambda i: i["elites"].pop())
tried("an elite is not the one in the history", lambda i: i["elites"][1].update(score=1.4))

print("Q3 seconds for the last 100 adds of a long run, by its length")
for n in (1000, 10000, 30000):
    a, rng = IslandArchive(["x"]), random.Random(0)
    for i in range(n - 100):                                    # filled by hand, to time only the last ones
        c = a.add("x", f"c{i}", rng.random(), (rng.randrange(50),)) if i < 60 else None
        if c is None:
            break
    t = time.perf_counter()
    for i in range(60, 160):
        a.add("x", f"c{i}", rng.random(), (rng.randrange(50),))
    base = time.perf_counter() - t
    here = a.islands["x"]; proto = here.history[-1]
    here.history.extend(proto.__class__(f"h{k}", 0.0, proto.descriptor, "x", 1000 + k, (), None) for k in range(n))
    t = time.perf_counter()
    for i in range(160, 260):
        a.add("x", f"c{i}", rng.random(), (rng.randrange(50),))
    print(f"  history {n}: {time.perf_counter() - t:.3f} s (short history: {base:.4f} s)")

print("Q4 gains in min mode with positive losses:")
for inc, s, best in ((100.0, 90.0, 0.01), (0.01, 0.009, 0.01), (2.0, 1.5, 1.0), (1.0, 0.9, 1.0)):
    print(f"  {inc} -> {s} with best {best}: {normalized_gain(s, inc, 'min', 0.0, best):.4f}")
