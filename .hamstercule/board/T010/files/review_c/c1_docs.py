"""Claims in the docstrings and comments, each tried for a counterexample."""
import sys; sys.path.insert(0, ".")
import hashlib, itertools, json, math, os, random, subprocess
from collections import Counter
from hamstercule.islands import (STRATEGIES, ImprovementBandit, IslandArchive, normalized_gain, select_slot_plan)

def head(s): print(f"\n== {s}", flush=True)
def ids(cs): return [c.candidate_id for c in cs]

def digest():
    h = hashlib.sha256()
    for s in STRATEGIES:
        a = IslandArchive(["x", "y", "z"], min_delta=.01, baseline=.1); b, m = ImprovementBandit(a.islands), ImprovementBandit(["c", "g"])
        r = random.Random(3)
        for i in range(150):
            p = select_slot_plan(a, b, m, strategy=s, parents=2, migration_interval=3)
            new = a.add(p.island, f"c{i}", r.random() + i / 100, (r.choice("abc"), r.randrange(2)), p.parent_ids, p.model_family)
            b.update(p.island, new.gain); m.update(p.model_family, new.gain); a.migrate("x", "y") if i % 9 == 0 else None
            h.update(repr((p, new, ids(a.sample_parents("x", 2)))).encode())
        h.update(json.dumps([a.to_dict(), b.to_dict(), m.to_dict()]).encode())
    return h.hexdigest()[:16]
if sys.argv[1:] == ["digest"]: print(digest()); sys.exit()
print(sys.version)

head("0. the example of the module's docstring, as written (5 rounds of 8, one in five fails)")
rng, n, slots = random.Random(0), 0, 8
archive = IslandArchive(["greedy", "search", "learned"], mode="max", min_delta=0.01, baseline=0.5)
islands, models = ImprovementBandit(archive.islands), ImprovementBandit(["claude", "gemini"])
for k in range(5):
    plans = []
    for _ in range(slots):
        plans.append(select_slot_plan(archive, islands, models, pending=plans))
    for plan in plans:
        n += 1
        if rng.random() < .2:
            islands.update(plan.island, 0.0); models.update(plan.model_family, 0.0); continue
        new = archive.add(plan.island, f"c{n}", rng.random(), (rng.randrange(3),), plan.parent_ids, plan.model_family)
        islands.update(plan.island, new.gain)
        models.update(plan.model_family, new.gain)
    print("  round", k, dict(Counter(p.island for p in plans)), dict(Counter(p.model_family for p in plans)), "crossovers", sum(p.is_migration for p in plans), "distinct plans", len(set(plans)))

head("1. 'without it [baseline] the first candidate of an island gains nothing': a first candidate with a parent on record elsewhere")
a = IslandArchive(["x", "y"]); a.add("x", "p", 1.0, (0,))
print("  y's first candidate, child of x's p (1.0 -> 2.0), no baseline: gain", a.add("y", "c", 2.0, (0,), ["p"]).gain)

head("2a. 'A copy of a better island's migrant gains nothing': the copy recorded by add() and by migrate()")
def two(**kw):
    a = IslandArchive(["x", "y"], **kw)
    for name, i, s, d in (("x", "x0", 50.0, 0), ("x", "x1", 49.0, 1), ("y", "y0", 10.0, 0)): a.add(name, i, s, (d,))
    return a
print("  add('y', 'x1', 49.0, (1,)).gain =", two().add("y", "x1", 49.0, (1,)).gain, "  migrate('x', 'y').gain =", two().migrate("x", "y").gain)

head("2b. ... and a child that copies the migrant it was given, scored after the migrant lost its niche on x")
for keep in (None, 1, 2, 5):
    a, b = two(max_history=keep), ImprovementBandit(["x", "y"])
    b.update("x", 0.0); b.update("x", 0.0); b.update("y", 0.0)
    p = select_slot_plan(a, b, migration_interval=1)
    for k in range(3): a.add("x", f"later{k}", 49.2 + k / 10, (1,))
    new = a.add("y", "child", 49.0, (1,), p.parent_ids)
    print(f"  max_history={keep}: plan {tuple(p)}, three more on x, then the child (a copy of x1, 49.0): gain {new.gain}")

head("3. migrate: 'None when there is none' that can take its niche there")
def near():
    a = IslandArchive(["y", "x"], min_delta=.1)
    for name, i, s, d in (("y", "y0", 1.0, 0), ("y", "y1", 1.09, 1), ("x", "x1", 1.12, 1), ("x", "x0", 5.0, 9)): a.add(name, i, s, (d,))
    return a
a = near(); print("  migrants x -> y:", ids(a.migrants("x", "y")), " migrate:", a.migrate("x", "y"))
new = a.add("y", "x1", 1.12, (1,)); print("  the same copy by add: niche_best", new.niche_best, "island_best", new.island_best)

head("4. 'Two bandits that both go by ucb1 ... an island only ever gets one of the models': models that each island ever got, islands x models")
def pairs(K, M, gain, per, T=600):
    a = IslandArchive([f"i{k}" for k in range(K)]); b, m = ImprovementBandit(a.islands), ImprovementBandit([f"m{k}" for k in range(M)])
    r, got = random.Random(1), {}
    for _ in range(T // per):
        plans = []
        for _ in range(per): plans.append(select_slot_plan(a, b, m, strategy="ucb1", model_strategy="ucb1", pending=plans))
        for p in plans:
            got.setdefault(p.island, Counter())[p.model_family] += 1; g = gain(r); b.update(p.island, g); m.update(p.model_family, g)
    return got
for name, gain in (("nobody gains", lambda r: 0.0), ("1 in 5 gains", lambda r: .1 * (r.random() < .2)), ("all gain alike", lambda r: .1)):
    for per in (1, 4):
        print(f"  {name}, rounds of {per}: " + "  ".join(f"{K}x{M}:" + "/".join(str(len(c)) for c in pairs(K, M, gain, per).values()) for K in (2, 3, 4) for M in (2, 3, 4)), flush=True)
print("  3 islands and 2 models, nobody gains, one at a time:", {k: dict(v) for k, v in pairs(3, 2, lambda r: 0.0, 1).items()})

head("5. 'so that no champion ends up on every island': one that was the champion a moment ago")
a = IslandArchive(["x", "y", "z"])
for name, i, s, d in (("y", "y0", 1.0, 5), ("z", "z0", 1.0, 5), ("x", "A", 9.0, 0), ("x", "B", 9.1, 1)): a.add(name, i, s, (d,))
a.migrate("x", "y"); a.migrate("x", "z"); print("  ", {k: ids(a.elites(k)) for k in a.islands})

head("6. '100 to 50 gains less than 1 to 0.9' (min), by the best of all")
for best in (.9, 1e-9, 0.0, -1e-9): print(f"  best {best}: 100 -> 50 gains {normalized_gain(50., 100., 'min', 0., best):.4g}, 1 -> 0.9 gains {normalized_gain(.9, 1., 'min', 0., best):.4g}")

head("7. `pending` as the dicts of plan._asdict(), as an unknown island, as a string: does the round still spread?")
for how, form in (("tuples", lambda p: p), ("lists", list), ("dicts", lambda p: p._asdict()), ("unknown island", lambda p: ("typo", *p[1:])), ("'abcd'", lambda p: "abcd")):
    a, b, m, plans = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"]), ImprovementBandit(["c", "g"]), []
    for _ in range(6): plans.append(select_slot_plan(a, b, m, pending=[form(p) for p in plans]))
    print(f"  {how:<15}", dict(Counter(p.island for p in plans)))

head("8. 'the same state always gives the same choice': another process, another hash seed")
print("  ", {s: subprocess.run([sys.executable, __file__, "digest"], env={**os.environ, "PYTHONHASHSEED": s}, capture_output=True, text=True).stdout.strip() for s in ("0", "1", "77", "random")})

head("9. '`decay` of it is left after as many attempts as there are arms'")
for K in (1, 2, 3, 7):
    b = ImprovementBandit([str(k) for k in range(K)]); b.update("0", .3)
    if K > 1:
        for _ in range(K): b.update("1", 0.0)
        print(f"  {K} arms: visits {b.arms['0'].visits:.12f} reward / 0.3 {b.arms['0'].reward / .3:.12f}")

head("10. 'an arm that was given up is tried again after a while': longest wait of `idle` in 6000 slots, while `busy` gains every time")
for s in STRATEGIES:
    for c in (.7, 0):
        b, last, worst, tries = ImprovementBandit(["busy", "idle"], exploration=c), 0, 0, 0
        for t in range(6000):
            arm = b.select(s); b.update(arm, .1 * (arm == "busy"))
            if arm == "idle": worst, last, tries = max(worst, t - last), t, tries + 1
        print(f"  {s:<16} exploration {c}: tried {tries} times, longest wait {max(worst, 6000 - last)}")

head("11. draws: 'without replacement and each with a chance in proportion to rank ** -pressure', ordered pairs against the exact chances")
a = IslandArchive(["x"])
for i in range(5): a.add("x", f"{i}", -float(i), (i,))
for p in (0, 1.5):
    r, N = random.Random(5), 120000; got = Counter(tuple(ids(a.sample_parents("x", 2, p, r))) for _ in range(N)); w = [(i + 1) ** -p for i in range(5)]
    chi = sum((got[str(i), str(j)] - (e := N * w[i] / sum(w) * w[j] / (sum(w) - w[i]))) ** 2 / e for i, j in itertools.permutations(range(5), 2))
    print(f"  pressure {p}: chi2 {chi:.1f} on 19 degrees (99.9%: 43.8)")
