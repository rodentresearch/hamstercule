"""The bandit against a second writing of it, from the list of all attempts; and any state that from_dict lets in must work.
    python3 bandit2.py SECONDS"""
import sys; sys.path.insert(0, ".")
import json, math, random, time
from collections import Counter
from hamstercule.islands import STRATEGIES, ImprovementBandit

def slow(log, names, decay, explore, pending):
    """(velocity, mean, ucb1) of each arm from [(arm, gain, how many arms there were)]."""
    left, slow, visits, hits, reward, long, wins = 1.0, 1.0, *(Counter() for _ in range(5))
    for arm, gain, k in reversed(log):
        visits[arm] += left; hits[arm] += left * (gain > 0); reward[arm] += left * max(gain, 0); long[arm] += slow; wins[arm] += slow * (gain > 0)
        left *= decay ** (1 / k); slow *= decay ** (.5 / k)
    v = {a: reward[a] / visits[a] if visits[a] else 0.0 for a in names}
    top = max(v.values())
    m = {a: v[a] / top * min(1, hits[a] / visits[a] / max(wins[a] / long[a], 1 - decay)) if v[a] else 0.0 for a in names}
    n = {a: visits[a] + pending.get(a, 0) for a in names}; N = max(1, sum(n.values()))
    return v, m, {a: m[a] + explore * math.sqrt(math.log(N) / n[a]) if n[a] else math.inf for a in names}

rng, t, c, trouble = random.Random(5), time.time(), Counter(), {}
def note(what, x): c[what] += 1; trouble.setdefault(what, x)
close = lambda x, y: x.keys() == y.keys() and all(math.isclose(x[k], y[k], rel_tol=1e-5, abs_tol=1e-9) for k in x)
while time.time() - t < int(sys.argv[1]) / 2:
    decay, explore = rng.choice((1e-9, .01, .5, .9, .9, .99, 1 - 1e-9)), rng.choice((0, .7, 1.4, 5))
    b, log, c["runs"] = ImprovementBandit([f"a{i}" for i in range(rng.randrange(1, 6))], decay, explore, rng.randrange(-9, 9)), [], c["runs"] + 1
    size = rng.choice((1e-9, 1., 1e9))
    for i in range(rng.choice((5, 40, 150))):
        if rng.random() < .03: b.add_arm(f"late{i}")
        how, some, pending = rng.choice(STRATEGIES), rng.sample(list(b.arms), rng.randrange(1, len(b.arms) + 1)), {a: rng.randrange(4) for a in b.arms if rng.random() < .3}
        arm = b.select(how, rng.choice((None, some)), pending)
        gain = rng.choice((0, 0, -1, rng.random())) * size
        b.update(arm, gain); log.append((arm, gain, len(b.arms))); c["updates"] += 1
        v, m, u = slow(log, some, decay, explore, pending)
        if not close({a: b.velocity(a) / size for a in some}, {a: x / size for a, x in v.items()}): note("VELOCITY differs", (log[-5:], v))
        if not close(b.means(some), m): note("MEANS differ", (decay, log[-5:], b.means(some), m))
        if not all(0 <= x <= 1 for x in b.means().values()): note("MEANS out of 0..1", b.to_dict())
        got = b.ucb1(some, pending)
        if decay > 1e-6 and not close(got, u): note("UCB1 differs", (decay, got, u))      # below that ln N is the rounding error of N
        if b.select("ucb1", some, pending) != next(a for a in some if got[a] == max(got.values())): note("SELECT is not the first of the highest", b.to_dict())
        b2 = ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict(), allow_nan=False)))
        if vars(b2) != vars(b) or json.dumps(b2.to_dict()) != json.dumps(b.to_dict()): note("ROUND TRIP is not the same", b.to_dict())
        if any(b2.select(s, some, pending) != b.select(s, some, pending) for s in STRATEGIES): note("CHOICE differs after a round trip", b.to_dict())
        if rng.random() < .2: b = b2
N = (0, 1, 2, 5, 100, 10 ** 6, 2 ** 53, 10 ** 300); X = (0.0, 5e-324, 1e-310, 1e-300, 1e-9, .5, 1.0, 1.9, 2.0, 9.99, 1e6, 1e300, 1.7e308); D = (.1, .5, .9, .999, 1 - 1e-9, math.nextafter(1, 0))
while time.time() - t < int(sys.argv[1]):
    d = {"version": 1, "decay": rng.choice(D), "exploration": rng.choice((0, .7, 1e150)), "seed": 0, "arms": []}
    for name in "abc":
        n = rng.choice(N); low = [x for x in X if x <= n]; v = rng.choice(low); h = rng.choice([x for x in low if x <= v])
        d["arms"].append({"name": name, "attempts": n, "visits": v, "hits": h, "reward": rng.choice(X), "long_visits": (V := rng.choice([x for x in low if x >= v])), "long_hits": rng.choice([x for x in low if h <= x <= V])})
    c["random states"] += 1
    try: b = ImprovementBandit.from_dict(d)
    except ValueError: continue
    c["random states let in"] += 1
    try:
        m, u, draws = b.means(), b.ucb1(), [b.thompson(k) for k in ("beta", "normal")]
        if not all(0 <= x <= 1 for x in m.values()): note("LET IN: a mean out of 0..1", (d, m))
        if any(math.isnan(x) or x == math.inf and b.arms[k].visits > 1e-300 for k, x in u.items()): note("LET IN: ucb1 is not finite", (d, u))
        if not all(math.isfinite(x) for r in draws for x in r.values()): note("LET IN: a draw is not finite", (d, draws))
        for s in STRATEGIES: b.update(b.select(s), 0.1)
        ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict(), allow_nan=False)))
    except Exception as e: note(f"LET IN, and then {type(e).__name__}: {str(e)[:60]}", d)
for k, v in sorted(c.items()): print(f"{v:>9}  {k}")
print("NOTHING WRONG" if not trouble else f"{len(trouble)} KINDS OF TROUBLE")
for k, v in trouble.items(): print(f"\n== {k}\n{str(v)[:1500]}")
