"""Malformed input: which calls raise something other than ValueError, or take it silently?"""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import copy, json, math, random
from common import *
version()

def what(f):
    try: return f"accepted -> {f()!r}"
    except ValueError as e: return f"ValueError ({str(e)[:70]})"
    except Exception as e: return f"!! {type(e).__name__}: {str(e)[:80]}"

b = ImprovementBandit(["a", "b"]); b.update("a", 1.0); b.update("b", 0.0)
print("\n1. ImprovementBandit.select(strategy, pending=...)")
for pending in ({"a": -1}, {"a": True}, {"a": 1.5}, {"a": "1"}, {"a": None}, {"a": math.nan}, {"zz": 1}, {"zz": "junk"}, ["a", "b"], "ab", 3, [("a", 1)]):
    for s in STRATEGIES:
        print(f"   {s:<16} pending={pending!r:<16} {what(lambda: b.select(s, pending=pending))}")
print("\n2. select_slot_plan(pending=...) and others")
a = IslandArchive(["a", "b"]); a.add("a", "c1", 1.0, (0,)); a.add("b", "c2", 1.0, (0,))
plan = select_slot_plan(a, b)
for name, kw in (("None", {"pending": None}), ("generator", {"pending": (p for p in [plan])}), ("iter", {"pending": iter([plan])}),
                 ("plain tuples", {"pending": [tuple(plan)]}), ("json lists", {"pending": json.loads(json.dumps([plan]))}),
                 ("dict", {"pending": {"a": 1}}), ("parents 1.0", {"parents": 1.0}), ("parents None", {"parents": None}),
                 ("interval None", {"migration_interval": None}), ("interval True", {"migration_interval": True}),
                 ("pressure None", {"pressure": None}), ("pressure nan", {"pressure": math.nan}), ("pressure True", {"pressure": True}),
                 ("strategy None", {"strategy": None}), ("strategy []", {"strategy": []}), ("rng 0", {"rng": 0}), ("rng 7", {"rng": 7})):
    print(f"   {name:<16} {what(lambda: select_slot_plan(a, b, **kw))}")
print("\n3. from_dict: every value and every key replaced by junk; exceptions that are not ValueError, and odd acceptances")
good, junk, other, took = b.to_dict(), [None, [], {}, "", "x", (), [[]], {"a": 1}, 0, -1, 1.5, 1e400, 10 ** 400, 2 ** 53 + 1, b"x", object(), {1}, True, math.nan], Counter(), []
def paths(d, at=()):
    yield at
    if isinstance(d, (dict, list)):
        for k, v in d.items() if isinstance(d, dict) else enumerate(d): yield from paths(v, (*at, k))
for at in paths(good):
    for bad in junk:
        d = copy.deepcopy(good)
        if at:
            spot = d
            for k in at[:-1]: spot = spot[k]
            spot[at[-1]] = bad
        else: d = bad
        try: ImprovementBandit.from_dict(d); took.append((at, bad))
        except ValueError: pass
        except Exception as e: other[type(e).__name__, at] += 1
print("   not ValueError:", dict(other))
print("   accepted:", took)
print("\n4. states accepted that update cannot reach, and what they do")
for arm in ({"attempts": 5, "successes": 5, "reward": 1.0, "hits": 0.0}, {"attempts": 5, "successes": 1, "reward": 1e308, "hits": 1e-320},
            {"attempts": 2 ** 53, "successes": 2 ** 53, "reward": 1e308, "hits": 10.0}, {"attempts": 5, "successes": 5, "reward": 0.0, "hits": 1.0}):
    d = copy.deepcopy(good); d["arms"][0].update(arm)
    print("  ", arm, what(lambda: ImprovementBandit.from_dict(d).ucb1()))
