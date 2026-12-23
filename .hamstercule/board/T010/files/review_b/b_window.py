"""Where from_dict refuses a reached state: prediction n * (1 - decay) in about 1e-8 .. 5.5e-8, and hits over the bound by at most 5.3e-9.
Then two fixes: a wider tolerance, and _weight by expm1."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import json, math, random
from common import *
version()

def scan(d, N, weight=None):
    """-> attempts at which the state is refused, the largest hits / bound - 1, and the largest relative error of _weight against a sum"""
    b = ImprovementBandit(["a"], decay=d); w = weight or b._weight
    bad, over, err, V = [], 0.0, 0.0, 0.0
    for n in range(1, N + 1):
        b.update("a", .01); V = d * V + 1; a = b.arms["a"]
        r = a.hits / min(a.successes, w(n)) - 1
        over = max(over, r); err = max(err, abs(w(n) / V - 1))
        if a.hits > min(a.successes, w(n)) * (1 + 1e-9): bad.append(n)
    return bad, over, err

print("\n1. every attempt gains; states refused by from_dict's own test, first and last, and how far hits is over the bound")
for name, d, N in (("0.99999999", .99999999, 100), ("0.999999999", .999999999, 200), ("0.9999999999", .9999999999, 2000),
                   ("0.99999999999", .99999999999, 20000), ("0.999999999999", .999999999999, 120000), ("1-1e-7", 1 - 1e-7, 100)):
    bad, over, err = scan(d, N)
    print(f"   decay {name:<15} {len(bad):>5} of {N} states refused" + (f", attempts {bad[0]}..{bad[-1]}, n*(1-decay) {bad[0] * (1 - d):.1e}..{bad[-1] * (1 - d):.1e}" if bad else "") + f"; hits over the bound by {over:.1e}; _weight off by {err:.1e}", flush=True)
b = ImprovementBandit(["a"], decay=.99999999)
for _ in range(3): b.update("a", .01)
try: ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict()))); print("   loaded")
except ValueError as e: print("   the module itself, decay 0.99999999 after three gains:", e)

rng = random.Random(3); worst = 0.0; n_bad = 0
for _ in range(400):
    d = 1 - math.exp(rng.uniform(math.log(1e-11), math.log(1e-6))); bad, over, _ = scan(d, min(3000, int(1e-7 / (1 - d)) + 3)); worst = max(worst, over); n_bad += bool(bad)
print(f"\n2. 400 random decays in 1-1e-6 .. 1-1e-11: {n_bad} have a refused state; hits is over the bound by {worst:.2e} at most (so 1e-8 would do)", flush=True)

def exact(d): return (lambda n: -math.expm1(n * math.log(d)) / (1 - d)) if d else (lambda n: float(n > 0))
worst = 0.0; ok = 0
for _ in range(400):
    d = 1 - math.exp(rng.uniform(math.log(1e-11), math.log(1)))
    if not 0 < d < 1: continue
    bad, over, err = scan(d, min(3000, int(1e-7 / (1 - d)) + 60), exact(d)); worst = max(worst, over, err); ok += not bad
print(f"3. _weight as -expm1(n * log(decay)) / (1 - decay): no refused state for {ok} of 400 decays, largest error {worst:.1e}", flush=True)
