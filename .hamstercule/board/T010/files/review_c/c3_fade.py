"""`means` fades an arm by its hits now over its hits in its whole life, and `attempts` / `successes` never fade. So does an easy start,
long past, still move slots? Two arms or three, gains of one size with a chance each; after the easy start the chances never change."""
import sys; sys.path.insert(0, ".")
import io, random, statistics as st, time, unittest
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit

class Floor(ImprovementBandit):
    """The same without the lifetime rate: an arm has to keep up one gain in 1 / (1 - decay), no more."""
    def means(self, arms=None):
        v = {name: self.velocity(name) for name in (self.arms if arms is None else list(arms))}; top = max(v.values())
        return {n: x / top * min(1.0, self.arms[n].hits / self.arms[n].visits / (1 - self.decay)) if x else 0.0 for n, x in v.items()}
KINDS = {"module": ImprovementBandit, "no lifetime": Floor}

def late(a):
    """`old` had n0 attempts that gained with chance p0; `new` joins. From then on old gains `size` times as much as new, both with chance p."""
    kind, s, n0, p0, p, size, seed = a; r = random.Random(f"{a}"); b = KINDS[kind](["old"], seed=seed)
    for _ in range(n0): b.update("old", .01 * size * (r.random() < p0))
    b.add_arm("new"); got = []
    for _ in range(400):
        arm = b.select(s); got.append(arm == "old"); b.update(arm, .01 * (size if arm == "old" else 1) * (r.random() < p))
    return sum(got[:100]) / 100, sum(got[100:200]) / 100, sum(got[200:]) / 200

def early(a):
    """Three arms, n0 attempts each that gained with chance p0. From then on `fast` gains with chance p, the others with p / 5."""
    kind, s, n0, p0, p, _, seed = a; r = random.Random(f"{a}"); b = KINDS[kind](["o1", "fast", "o2"], seed=seed)
    for i in range(3 * n0): b.update(("o1", "fast", "o2")[i % 3], .01 * (r.random() < p0))
    got = []
    for _ in range(400):
        arm = b.select(s); got.append(arm == "fast"); b.update(arm, .01 * (r.random() < (p if arm == "fast" else p / 5)))
    return sum(got[:100]) / 100, sum(got[100:200]) / 100, sum(got[200:]) / 200

if __name__ == "__main__":
    t0 = time.time(); N = 60
    with Pool(4) as pool:
        def row(f, *a): x = pool.map(f, [(*a, k) for k in range(N)], chunksize=5); return "/".join(f"{st.mean(v[i] for v in x):.2f}" for i in range(3))
        print("share of slots 1-100 / 101-200 / 201-400 after the easy start, 60 seeds")
        for size in (1, 2, 4):
            for p in (.1, .3):
                print(f"\nLATE: old gains {size}x as much as new, both with chance {p}: share of OLD (fair for equal arms: 0.50)")
                for n0, p0 in ((100, p), (50, .9), (100, .9), (300, .9)):
                    print(f"   old before: {n0} attempts, chance {p0:<4}" + "".join(f"  {s[:13]} {k}: {row(late, k, s, n0, p0, p, size)}" for s in STRATEGIES for k in KINDS), flush=True)
        for p in (.1, .3):
            print(f"\nEARLY: fast gains with chance {p}, the two others {p / 5:.2f}: share of FAST (uniform: 0.33)")
            for n0, p0 in ((0, 0), (30, .9), (100, .9)):
                print(f"   each before: {n0} attempts, chance {p0:<4}" + "".join(f"  {s[:13]} {k}: {row(early, k, s, n0, p0, p, 1)}" for s in STRATEGIES for k in KINDS), flush=True)
    print(f"{time.time() - t0:.0f} s")
    sys.path.insert(0, "tests"); import test_islands
    ImprovementBandit.means = Floor.means
    out = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromModule(test_islands))
    print("tests that fail without the lifetime rate:", sorted({t.id().split(".")[-1].split(" ")[0] for t, _ in out.failures + out.errors}), "of", out.testsRun)
