"""The smallest input for each suspected defect, run once and printed."""
import sys
sys.path.insert(0, ".")

import copy
import json
import math
import platform
import random
import time

from ra_common import impossible, replay, text, through_json
from hamstercule.islands import ImprovementBandit, IslandArchive, normalized_gain, select_slot_plan


def ids(cs):
    return [c.candidate_id for c in cs]


def title(s):
    print(f"\n==== {s}", flush=True)


def load(data, what):
    try:
        b = IslandArchive.from_dict(data)
    except ValueError as e:
        print(f"  {what}: refused ({str(e)[:100]})")
        return None
    except BaseException as e:
        print(f"  {what}: {type(e).__name__} ({str(e)[:100]})")
        return None
    print(f"  {what}: ACCEPTED; impossible because: {impossible(b) or 'nothing I check'}")
    return b


print(platform.python_version())

title("1. a niche and an island best taken by less than min_delta")
a = IslandArchive(["x"], "max", min_delta=0.1)
a.add("x", "first", 1.0, ("p",))
a.add("x", "holder", 1.09, ("q",))
new = a.add("x", "taker", 1.12, ("q",))
print("  one island:", new[1:], "holder 1.09 -> 1.12, by", 1.12 - 1.09)
a = IslandArchive(["x", "y"], "max", min_delta=0.1)
a.add("x", "champion", 1.0, (0,))
a.add("y", "yes", 1.09, (0,))
new = a.add("y", "taker", 1.12, (0,))
print("  two islands:", new[1:], "(new_niche, niche_best, island_best, global_best, gain)")

title("2. a new best of all with gain 0.0")
for mode, s in (("max", 1), ("min", -1)):
    a = IslandArchive(["x", "y"], mode, min_delta=0.1)
    a.add("x", "champion", 1.0 * s, (0,))
    a.add("y", "yes", 1.09 * s, (0,))
    print(f"  {mode}: beats the best of all by 0.12:", a.add("y", "taker", 1.12 * s, (0,))[1:])
a = IslandArchive(["x", "y"])
a.add("x", "champion", 1.0, (0,))
print("  first of its island, far above the best of all, no baseline:", a.add("y", "yes", 100.0, (0,))[1:])

title("3. migrate: a champion that is all its island has")
for mode, s in (("max", 1), ("min", -1)):
    a = IslandArchive(["x", "y", "z"], mode)
    for name, score in (("x", 9.0), ("y", 1.0), ("z", 0.5)):
        a.add(name, f"{name}0", score * s, ("only",))
    print(f"  {mode}: before", {n: ids(a.elites(n)) for n in a.islands})
    for source, target in (("x", "y"), ("y", "z")):
        new = a.migrate(source, target)
        print(f"  {mode}: migrate {source}->{target}:", new and (new.candidate.candidate_id, new[1:]))
    print(f"  {mode}: after ", {n: ids(a.elites(n)) for n in a.islands}, "champion", a.best().candidate_id)
print("  how often, with random scores: k niches, 3 islands, n random adds each, then one ring of migrations;")
print("  share of runs that leave the best of all on every island, and the ONLY elite of every island:")
for k in (1, 2, 3, 6):
    for n in (1, 3, 10):
        every = only = 0
        for seed in range(400):
            rng = random.Random(f"{k}/{n}/{seed}")
            a = IslandArchive(["x", "y", "z"])
            for i in range(n):
                for name in "xyz":
                    a.add(name, f"{name}{i}", rng.random(), (rng.randrange(k),))
            ring = ["x", "y", "z", "x", "y"]
            for source, target in zip(ring, ring[1:]):
                a.migrate(source, target)
            top = a.best().candidate_id
            every += all(top in ids(a.elites(name)) for name in "xyz")
            only += all(ids(a.elites(name)) == [top] for name in "xyz")
        print(f"    niches {k} adds {n:>2}: on every island {every / 400:.2f}, the only elite everywhere {only / 400:.2f}")

title("4. from_dict: states that do not go together")
a = IslandArchive(["x", "y"], "max", 0.0)
a.add("x", "a", 1.0, (0,))
a.add("x", "b", 2.0, (0,))
a.add("y", "c", 1.0, (1,))
good = a.to_dict()
print("  the state:", json.dumps(good)[:900])


def edit(path, value, data=good):
    data = copy.deepcopy(data)
    *way, last = path
    spot = data
    for k in way:
        spot = spot[k]
    spot[last] = value
    return data


b = load(edit(("islands", 0, "history", 0, "score"), 1e9), "history: a scored 1e9, best is b with 2.0")
if b:
    print("    best():", b.best().candidate_id, b.best().score, "| max of history:", max(c.score for c in b.islands["x"].history))
load(edit(("islands", 0, "history", 0, "descriptor"), [77]), "history: a in niche 77, which nobody holds")
load(edit(("islands", 0, "stagnation"), 1), "stagnation 1 though the last candidate is the best")
a3 = IslandArchive(["x"], "max", 0.0)
for i, s in enumerate((5.0, 1.0, 2.0)):
    a3.add("x", f"c{i}", s, (i,))
load(edit(("islands", 0, "stagnation"), 0, a3.to_dict()), "stagnation 0 though the best is two candidates old")
t = IslandArchive(["x", "y"], "max", 0.0, max_history=1)
for i, (name, s) in enumerate((("x", 1.0), ("x", 2.0), ("x", 3.0), ("y", 1.0))):
    t.add(name, f"c{i}", s, (i,))
tg = t.to_dict()
load(edit(("islands", 0, "evaluations"), 2, tg), "max_history=1: evaluations 2 instead of 3")
load(edit(("islands", 0, "evaluations"), 900, tg), "max_history=1: evaluations 900 instead of 3")
load(edit(("islands", 0, "history", 0, "step"), 1, edit(("islands", 0, "elites", 0, "step"), 1,
     edit(("islands", 0, "elites", 2, "step"), 3, tg))), "max_history=1: the newest candidate on the oldest step")
d = copy.deepcopy(tg)
d["islands"][1]["evaluations"] = 1
d["islands"][1]["elites"] += [dict(d["islands"][1]["elites"][0], candidate_id=f"n{i}", descriptor=[f"n{i}"], step=i, score=0.5)
                              for i in (1,)]
d["islands"][0]["elites"] = [e for e in d["islands"][0]["elites"] if e["step"] != 1]
load(d, "max_history=1: an island of 1 evaluation with 2 elites")
print("  within min_delta, another best than the one that was first:")
m = IslandArchive(["x"], "max", 0.5)
m.add("x", "a", 1.0, (0,))
m.add("x", "b", 1.2, (1,))
md = m.to_dict()
md["islands"][0]["elites"].reverse()
b = load(md, "elites reversed, b first")
if b:
    print("    replay says the best is", replay(b).best().candidate_id, "- loaded:", b.best().candidate_id)

title("5. the scale of a gain when the better scores are the smaller ones")
print("  max, doc's own numbers : weak 1->1.5", normalized_gain(1.5, 1, best=100), " strong 100->110", normalized_gain(110, 100, best=100))
print("  min, positive scores   : weak 1000->500", normalized_gain(500, 1000, "min", best=1.0),
      " strong 1->0.9", normalized_gain(0.9, 1, "min", best=1.0))
print("  min, scale is `best`?  : 110->100 with best=1:", normalized_gain(100, 110, "min", best=1.0),
      " and with best=100:", normalized_gain(100, 110, "min", best=100.0))
print("  max, negative scores   : weak -1000->-500", normalized_gain(-500, -1000, best=-1.0), " strong -1->-0.9",
      normalized_gain(-0.9, -1, best=-1.0))

title("6. AddResult says the gain is over the island's best until then")
a = IslandArchive(["x"], baseline=10.0)
print("  first, 12.0 over baseline 10:", a.add("x", "a", 12.0, (0,)).gain, "(no island best until then)")
a = IslandArchive(["x"], baseline=10.0)
a.add("x", "a", 5.0, (0,))
r = a.add("x", "b", 8.0, (0,))
print("  8.0 after an island best of 5.0, baseline 10:", r.gain, "normalized_gain over the island's best:", normalized_gain(8.0, 5.0, best=5.0))

title("7. strings of two surrogate halves")
a = IslandArchive(["x"])
a.add("x", "\ud83d\ude00", 1.0, (0,))
a.add("x", "\U0001f600", 2.0, (1,))
try:
    through_json(a)
    print("  loaded")
except ValueError as e:
    print("  a state that add accepted is refused:", str(e)[:120].encode("ascii", "backslashreplace").decode())
a = IslandArchive(["x"])
a.add("x", "\ud83d\ude00", 1.0, (0,))
print("  one id alone comes back the same:", text(through_json(a)) == text(a), through_json(a).best() == a.best())

title("8. nesting")
for depth in (500, 900, 990, 2000, 5000, 9000, 20000, 200000):
    v = []
    for _ in range(depth):
        v = [v]
    got = {}
    for what, call in (("from_dict", lambda: IslandArchive.from_dict({**good, "mode": v})),
                       ("add score", lambda: IslandArchive(["x"]).add("x", "a", v, (0,))),
                       ("add descriptor", lambda: IslandArchive(["x"]).add("x", "a", 1.0, v))):
        try:
            call()
        except BaseException as e:
            got[what] = type(e).__name__
    try:
        json.loads("[" * depth + "]" * depth)
        got["json.loads"] = "ok"
    except BaseException as e:
        got["json.loads"] = type(e).__name__
    print(f"  depth {depth}: {got}")
    while v:                                    # taken apart by hand, so that freeing it does not recurse
        v = v[0]

title("9. migrate in a loop with a short history")
for keep in (None, 1):
    a = IslandArchive(["x", "y"], max_history=keep)
    for i in range(3):
        a.add("x", f"x{i}", 3.0 - i, (i,))
        a.add("y", f"y{i}", 30.0 - i, (i,))
    n = 0
    while n < 5000 and a.migrate("x", "y"):
        n += 1
    print(f"  max_history={keep}: `while a.migrate('x', 'y')` ran {n} times; y: evaluations "
          f"{a.islands['y'].evaluations}, stagnation {a.islands['y'].stagnation}")

title("10. cost: every check formats its message, also when it passes")
for n in (2000, 10000):
    a, rng = IslandArchive(["x", "y", "z"]), random.Random(1)
    t0 = time.perf_counter()
    for i in range(n):
        a.add("xyz"[i % 3], f"c{i}", rng.random(), (rng.randrange(20),), ("p1", "p2"), "claude")
    t1 = time.perf_counter()
    b = ImprovementBandit(a.islands)
    for name in "xyz":
        b.update(name, 0.1)
    t2 = time.perf_counter()
    for _ in range(5):
        select_slot_plan(a, b)
    t3 = time.perf_counter()
    b.select(arms=list(a.islands))
    t4 = time.perf_counter()
    print(f"  {n} candidates: {n} adds {t1 - t0:.2f}s, the last ones {(t1 - t0) / n * 2e3:.2f} ms each; select_slot_plan "
          f"{(t3 - t2) / 5 * 1e3:.1f} ms; the same select with a list of names {(t4 - t3) * 1e3:.3f} ms")
    size = len(text(a))
    t5 = time.perf_counter()
    through_json(a)
    print(f"    saved {size >> 10} KB, saved and loaded in {time.perf_counter() - t5:.2f}s")
