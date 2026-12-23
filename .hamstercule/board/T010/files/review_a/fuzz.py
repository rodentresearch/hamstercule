"""Damage saved archives, then load them: from_dict must raise ValueError, or give an archive that add/migrate could have
reached. An archive with its whole history has an exact test for that: add the history again and compare."""
import sys
sys.path.insert(0, ".")

import collections
import copy
import json
import math
import multiprocessing
import pickle
import platform
import random
import time
import traceback

from ra_common import finite, impossible, replay, text, through_json
from hamstercule.islands import IslandArchive

WEIRD = [None, True, False, math.nan, math.inf, -math.inf, "", " ", "x", "y", "nowhere", 0, 1, -1, 2, 3, 0.0, -0.0, 1.0, 1.5,
         5e-324, 1e308, -1e308, 2 ** 53, 2 ** 53 + 1, 10 ** 400, 10 ** 5000, [], {}, [0], ["a"], [[0]], [None], [1.0], [True],
         {"a": 1}, (), (0,), b"x", 1j, "max", "min", "1", "\ud800", "\u0000", {0}, object(), [{}], [[]], range(3)]


def base(rng):
    mode, keep = rng.choice(("max", "min")), rng.choice((None, None, 1, 2, 4))
    names = ["x", "y", "z"][:rng.randrange(1, 4)]
    a = IslandArchive(names, mode, rng.choice((0.0, 0.5, 2)), rng.choice((None, 0.3)), keep)
    for k in range(rng.randrange(0, 14)):
        if len(names) > 1 and rng.random() < 0.2:
            a.migrate(*rng.sample(names, 2))
        else:
            a.add(rng.choice(names), f"c{k}", rng.randrange(-3, 7) * 0.5, (rng.randrange(3), rng.choice("ab"))[:rng.randrange(1, 3)],
                  ["p"] * rng.randrange(2), rng.choice((None, "claude")))
    return a


def spots(data, at=()):
    """Every (container, key) in the state."""
    for k, v in list(data.items() if isinstance(data, dict) else enumerate(data)):
        yield data, k
        if isinstance(v, (dict, list)):
            yield from spots(v)


def damage(rng, data):
    for _ in range(rng.choice((1, 1, 1, 2, 3))):
        where = list(spots(data))
        lists = [v for v in (box[k] for box, k in where) if isinstance(v, list) and v]
        kind = rng.randrange(12)
        box, k = rng.choice(where)
        rows = [v for v in (box2[k2] for box2, k2 in where) if isinstance(v, dict) and "candidate_id" in v]
        try:
            if kind == 0:
                box[k] = copy.copy(rng.choice(WEIRD))
            elif kind == 1:                                             # a small change of a number
                nums = [(b, i) for b, i in where if type(b[i]) in (int, float)]
                b, i = rng.choice(nums)
                b[i] = b[i] + rng.choice((-2, -1, 1, 2))
            elif kind == 2:                                             # the value another one of that key has
                same = [(b, i) for b, i in where if i == k and b is not box]
                b, i = rng.choice(same)
                box[k] = copy.deepcopy(b[i])
            elif kind == 3:
                rng.shuffle(rng.choice(lists))
            elif kind == 4:
                xs = rng.choice(lists)
                xs.pop(rng.randrange(len(xs)))
            elif kind == 5:
                xs = rng.choice(lists)
                xs.insert(rng.randrange(len(xs) + 1), copy.deepcopy(rng.choice(xs)))
            elif kind == 6:                                             # a candidate copied to another list
                homes = [isl[key] for isl in data["islands"] for key in ("elites", "history")]
                home = rng.choice(homes)
                home.insert(rng.randrange(len(home) + 1), copy.deepcopy(rng.choice(rows)))
            elif kind == 7:                                             # a score, wherever that step is written
                row = rng.choice(rows)
                step, value = row["step"], row["score"] + rng.choice((-9.0, -1.0, 0.5, 1.0, 9.0))
                for r in rows:
                    if r["step"] == step:
                        r["score"] = value
            elif kind == 8:                                             # a niche, wherever that step is written
                row = rng.choice(rows)
                step, value = row["step"], rng.choice(([0], [1], [7], ["a"], [0, "b"]))
                for r in rows:
                    if r["step"] == step:
                        r["descriptor"] = list(value)
            elif kind == 9 and isinstance(box, dict):
                if rng.random() < 0.5:
                    del box[k]
                else:
                    box["other"] = 1
            elif kind == 10:
                row = rng.choice(rows)
                row["step"] = rng.randrange(0, 20)
            else:
                isl = rng.choice(data["islands"])
                key = rng.choice(("evaluations", "stagnation"))
                isl[key] = max(0, isl[key] + rng.choice((-1, 1, 3)))
        except (IndexError, KeyError, TypeError, ValueError, AttributeError) as e:
            assert not isinstance(e, OverflowError)
        except OverflowError:                       # 10 ** 400 + 0.5, here and not in the module
            pass
    return data


def show(data):
    try:
        return repr(data)[:1500]
    except ValueError:
        return "(it has an integer of more than 4300 digits)"


def keep_smallest(examples, what, value):
    if what not in examples or len(repr(value)) < len(repr(examples[what])):
        examples[what] = value


def work(args):
    seed, seconds = args
    rng, count, examples, t = random.Random(seed), collections.Counter(), {}, time.time()
    while time.time() - t < seconds:
        a = base(rng)
        good = a.to_dict()
        try:
            assert text(IslandArchive.from_dict(copy.deepcopy(good))) == text(a)
        except Exception as e:
            keep_smallest(examples, "GOOD STATE REFUSED", (repr(e), good))
            continue
        for _ in range(12):
            data = damage(rng, copy.deepcopy(good))
            frozen = pickle.dumps(data)
            count["damaged"] += 1
            try:
                b = IslandArchive.from_dict(data)
            except ValueError:
                count["refused"] += 1
                if pickle.dumps(data) != frozen:
                    keep_smallest(examples, "THE CALLER'S DATA WAS CHANGED", show(data))
                continue
            except Exception as e:
                count[f"NOT A ValueError: {type(e).__name__}"] += 1
                keep_smallest(examples, f"NOT A ValueError: {type(e).__name__}", (repr(e), show(data),
                                                                                  traceback.format_exc()[-900:]))
                continue
            if pickle.dumps(data) != frozen:
                keep_smallest(examples, "THE CALLER'S DATA WAS CHANGED", show(data))
            try:
                same = text(b) == json.dumps(good)
            except Exception as e:
                keep_smallest(examples, f"ACCEPTED, but not JSON: {type(e).__name__}", show(data))
                continue
            if same:
                count["accepted: the same archive"] += 1
                continue
            bad = impossible(b)
            exact = None
            if b.max_history is None:
                try:
                    exact = text(replay(b)) == text(b)
                except ValueError:
                    exact = False
            if not bad and exact is not False:
                count["accepted: another archive that can be"] += 1
            for what in bad:
                what = f"ACCEPTED IMPOSSIBLE ({'whole history' if b.max_history is None else 'trimmed history'}): {what}"
                count[what] += 1
                keep_smallest(examples, what, b.to_dict())
            if exact is False and not bad:
                count["ACCEPTED IMPOSSIBLE (whole history): only the replay shows it"] += 1
                keep_smallest(examples, "ACCEPTED IMPOSSIBLE (whole history): only the replay shows it",
                              (b.to_dict(), "the replay gives", replay(b).to_dict()))
            # Does an archive that was let in go on, and can what it becomes be loaded?
            try:
                names = list(b.islands)
                for k in range(8):
                    if len(names) > 1 and rng.random() < 0.3:
                        b.migrate(*rng.sample(names, 2))
                    else:
                        b.add(rng.choice(names), f"later{k}", finite(rng.gauss(0, 5)), (rng.randrange(3),))
                    assert text(through_json(b)) == text(b)
                    b.sample_parents(rng.choice(names), 2)
                    impossible(b)
            except Exception as e:
                what = f"LET IN, and later {type(e).__name__}: {str(e)[:60]}"
                count[what] += 1
                keep_smallest(examples, what, show(data))
    return count, examples


if __name__ == "__main__":
    print(platform.python_version(), flush=True)
    total, examples = collections.Counter(), {}
    with multiprocessing.Pool(6) as pool:
        for c, e in pool.imap_unordered(work, [(1000 + i, int(sys.argv[1]) if len(sys.argv) > 1 else 32) for i in range(6)]):
            total.update(c)
            for k, v in e.items():
                keep_smallest(examples, k, v)
    for k, v in sorted(total.items()):
        print(f"{v:>9}  {k}")
    for k, v in sorted(examples.items()):
        print(f"\n== {k}")
        print(v if isinstance(v, str) else json.dumps(v, default=repr)[:2600])
