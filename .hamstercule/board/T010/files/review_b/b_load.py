"""Does from_dict take every state that update reaches? Decay from 0 to just below 1; long runs without a gain; tiny and huge gains."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import json, math, random
from common import *
version()

def again(b):
    c = ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict(), allow_nan=False)))
    assert c.to_dict() == b.to_dict()
    return c

def refused(decay, gains):
    """The attempts after which the state is refused, and the first message."""
    b, bad, why = ImprovementBandit(["a"], decay=decay), [], None
    for n, g in enumerate(gains, 1):
        b.update("a", g)
        try: again(b)
        except ValueError as e: bad.append(n); why = why or (str(e), b.to_dict()["arms"][0])
    return bad, why

print("\n1. every attempt gains 0.01, 60 attempts: after how many of them is the reached state refused?")
named = [("0", 0), ("1e-300", 1e-300), ("0.1", .1), ("0.5", .5), ("0.8", .8), ("0.9", .9), ("0.95", .95), ("0.99", .99), ("0.999", .999),
         ("1-1e-4", 1 - 1e-4), ("1-1e-5", 1 - 1e-5), ("1-1e-6", 1 - 1e-6), ("1-1e-7", 1 - 1e-7), ("1-1e-8", 1 - 1e-8), ("1-1e-9", 1 - 1e-9),
         ("1-1e-10", 1 - 1e-10), ("1-1e-11", 1 - 1e-11), ("1-1e-12", 1 - 1e-12), ("1-1e-13", 1 - 1e-13), ("1-1e-14", 1 - 1e-14),
         ("1-1e-15", 1 - 1e-15), ("nextafter(1,0)", math.nextafter(1, 0))]
for name, d in named:
    bad, why = refused(d, [.01] * 60)
    print(f"   decay {name:<15} refused after {len(bad)} of 60 attempts" + (f", first {bad[:6]}: {why}" if bad else ""), flush=True)

print("\n2. share of random decays for which some state on the way (60 gains) is refused")
rng = random.Random(0)
for lo, hi in ((0, .9), (.9, .999), (1e-6, 1e-4), (1e-7, 1e-6), (3e-8, 1e-7), (1e-8, 3e-8), (1e-9, 1e-8), (1e-12, 1e-9), (1e-15, 1e-12)):
    n, bad = 300, 0
    for _ in range(n):
        d = rng.uniform(lo, hi) if hi >= .9 else 1 - math.exp(rng.uniform(math.log(lo), math.log(hi)))
        bad += bool(refused(d, [.01] * 60)[0])
    print(f"   {'decay' if hi >= .9 else '1 - decay'} in {lo:g}..{hi:g}: {bad} of {n}", flush=True)

print("\n3. long runs: gains, then thousands without one; every state loaded, means and choices finite")
for d in (.5, .6, .9, .95, .99):
    for first in (1.0, 5e-324, 1e-310, 1e-300, 1e300):
        b, seen = ImprovementBandit(["a", "b"], decay=d), []
        b.update("a", first); b.update("b", 0.0)
        steps, last_nonzero = int(900 / -math.log(d)) if d > .5 else 1500, 0
        steps = min(steps, 90000)
        for n in range(1, steps):
            b.update("a", 0.0)
            v, m = b.velocity("a"), b.means()
            assert math.isfinite(v) and all(0 <= x <= 1 for x in m.values()), (d, first, n, v, m)
            if v: last_nonzero = n
            if n % 97 == 0 or n > steps - 5:
                again(b)
                for s in STRATEGIES: b.select(s)
        a = b.arms["a"]
        print(f"   decay {d} gain {first:g}: {steps} attempts, velocity last above 0 after {last_nonzero}; ends at reward {a.reward!r} hits {a.hits!r}", flush=True)

print("\n4. random gains and decays below 1-1e-7, mixed arms, 200 bandits x 300 updates: refused states")
bad = 0
for k in range(200):
    d = rng.choice([rng.random(), 1 - 10 ** -rng.uniform(0, 7)])
    b, p = ImprovementBandit(["a", "b", "c"], decay=d), rng.choice([.02, .3, .9, 1])
    for _ in range(300):
        b.update(rng.choice("abc"), 10 ** rng.uniform(-320, 2) if rng.random() < p else 0.0)
        try: again(b)
        except ValueError as e: bad += 1; print("   ", d, e)
print("   refused:", bad)
