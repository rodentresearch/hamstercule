"""Each smallest fix alone, put into the text of the module in memory: is the fault gone, and which tests of tests/test_islands.py notice?
And: names given as a set; equal islands under each strategy; the planner in min mode as the mirror of max."""
import sys; sys.path[:0] = [".", "tests"]
import io, os, random, statistics as st, subprocess, types, unittest
from collections import Counter
from pathlib import Path
import hamstercule
SRC = Path("hamstercule/islands.py").read_text(encoding="utf-8")
def module(*subs):
    s = SRC
    for old, new in subs: assert s.count(old) == 1, (s.count(old), old); s = s.replace(old, new)
    m = types.ModuleType("hamstercule.islands"); m.__file__ = "hamstercule/islands.py"; sys.modules["hamstercule.islands"] = hamstercule.islands = m
    exec(compile(s, m.__file__, "exec"), m.__dict__); return m
def tests():
    sys.modules.pop("test_islands", None); import test_islands
    out = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromModule(test_islands))
    return f"{out.testsRun} tests, notice it: {sorted({t.id().split('test_islands.')[-1].split(' ')[0] for t, _ in out.failures + out.errors})}"
if sys.argv[1:] == ["set"]:
    m = module(); print(m.ImprovementBandit({"claude", "gemini", "gpt", "qwen"}).select()); sys.exit()

FADE = ("min(1.0, a.hits / a.visits / max(a.successes / a.attempts, 1 - self.decay))", "min(1.0, a.hits / a.visits / (1 - self.decay))")
COPY = ("for p in c.parent_ids if p in known]", "for p in (*c.parent_ids, candidate_id) if p in known]")
MIGRATE = ("if self._beats(c, there.get(c.descriptor))]", "if self._beats(c, there.get(c.descriptor)) or self._beats(c, self.best(target))]")
PENDING = ("    busy, families = Counter(", "    for p in pending:\n        archive._island(p.island)\n    busy, families = Counter(")
def faults(m):
    a = m.IslandArchive(["x", "y"])
    for name, i, s, d in (("x", "x0", 50.0, 0), ("x", "x1", 49.0, 1), ("y", "y0", 10.0, 0)): a.add(name, i, s, (d,))
    copy = a.add("y", "x1", 49.0, (1,)).gain
    a = m.IslandArchive(["y", "x"], min_delta=.1)
    for name, i, s, d in (("y", "y0", 1.0, 0), ("y", "y1", 1.09, 1), ("x", "x1", 1.12, 1), ("x", "x0", 5.0, 9)): a.add(name, i, s, (d,))
    moved = a.migrate("x", "y"); a, b, plans = m.IslandArchive(["x", "y", "z"]), m.ImprovementBandit(["x", "y", "z"]), []
    try:
        for _ in range(6): plans.append(m.select_slot_plan(a, b, pending=[p._asdict() for p in plans]))
        spread = dict(Counter(p.island for p in plans))
    except ValueError as e: spread = f"ValueError: {e}"
    return f"gain of a copy {copy:.2f}; migrate {moved and moved.candidate.candidate_id}; plans as dicts {spread}"
for name, subs in (("as it is", ()), ("fade", (FADE,)), ("copy", (COPY,)), ("migrate", (MIGRATE,)), ("pending", (PENDING,)), ("all four", (FADE, COPY, MIGRATE, PENDING))):
    m = module(*subs); print(f"{name:<9} {faults(m)}\n          {tests()}", flush=True)

print("\nthe first arm of ImprovementBandit({'claude', 'gemini', 'gpt', 'qwen'}), a set, in ten processes:",
      dict(Counter(subprocess.run([sys.executable, __file__, "set"], capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": str(k)}).stdout.strip() for k in range(10))))

m = module()
print("\nequal arms, each gains 0.1 with chance 0.3, 300 slots, 100 seeds: the least arm's share, mean / worst (fair: 1 / arms)")
for K in (2, 3, 5):
    for s in m.STRATEGIES:
        low = []
        for seed in range(100):
            r, b, n = random.Random(seed), m.ImprovementBandit([str(k) for k in range(K)], seed=seed), Counter({str(k): 0 for k in range(K)})
            for _ in range(300): arm = b.select(s); n[arm] += 1; b.update(arm, .1 * (r.random() < .3))
            low.append(min(n.values()) / 300)
        print(f"   {K} arms {s:<16} {st.mean(low):.2f} / {min(low):.3f}", flush=True)

wrong = plans = 0
for seed in range(120):
    r = random.Random(seed); delta, keep, base = r.choice((0., .2)), r.choice((None, 1, 4)), r.choice((None, .5)); how = r.choice(m.STRATEGIES)
    pair = [(s, m.IslandArchive(["x", "y", "z"], mode, delta, None if base is None else s * base, keep), m.ImprovementBandit(["x", "y", "z"]), m.ImprovementBandit(["c", "g"])) for s, mode in ((1, "max"), (-1, "min"))]
    out = []
    for t in range(80):
        while len(out) < 4:
            p, q = (m.select_slot_plan(a, b, c, strategy=how, migration_interval=3, parents=2, pending=out) for _, a, b, c in pair); plans += 1; wrong += p != q; out.append(p)
        p, score, d = out.pop(r.randrange(4)), r.gauss(t / 40, 1), (r.randrange(4),)
        for s, a, b, c in pair: g = a.add(p.island, f"c{t}", s * score, d, p.parent_ids, p.model_family).gain; b.update(p.island, g); c.update(p.model_family, g)
print(f"\nmin against max of the negated scores, through the planner with 4 slots out: {wrong} of {plans} plans differ")
