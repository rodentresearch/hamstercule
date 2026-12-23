"""Random runs of add/migrate with hostile scores, against a second writing of the rules. After each step: the flags and
the gain, every property of a reachable state, the mirrored run in the other mode, and a trip through JSON."""
import sys
sys.path.insert(0, ".")

import collections
import json
import math
import multiprocessing
import platform
import random
import time
import traceback
from fractions import Fraction

from ra_common import Model, better, finite, impossible, replay, text, through_json
from hamstercule.islands import IslandArchive

MAX = sys.float_info.max
SPECIAL = [0.0, -0.0, 5e-324, -5e-324, 1e-323, 2.2250738585072014e-308, -2.2250738585072014e-308, 1e-300, 1.0, -1.0, 0.1,
           0.1 + 0.2, 1e16, 2.0 ** 53, 2 ** 53 + 1, 1e308, -1e308, MAX, -MAX, MAX / 2, 10 ** 300, -10 ** 308, 1, 0, -7]
DELTAS = [0.0, -0.0, 0, 5e-324, 1e-300, 0.1, 0.1 + 0.2, 1, 1e-16, 2.0 ** -53, 2.0 ** -52, 1e16, MAX / 2, 1e308, MAX]
NICHES = [(0,), (1,), ("0",), (0, "a"), ["0", "a"], (10 ** 30,), ("",), ["\u00e9\ud800", -1]]
BAD = [dict(score=math.nan), dict(score=math.inf), dict(score=True), dict(score="1"), dict(score=None),
       dict(score=10 ** 400), dict(score=1j), dict(score=[1.0]), dict(descriptor=()), dict(descriptor=(1.0,)),
       dict(descriptor=(True,)), dict(descriptor="ab"), dict(descriptor={0: 1}), dict(descriptor=([0],)),
       dict(descriptor=(10 ** 5000,)), dict(parent_ids="p"), dict(parent_ids=("",)), dict(parent_ids=(None,)),
       dict(parent_ids={"p"}), dict(model_family=""), dict(model_family=0), dict(candidate_id=""),
       dict(candidate_id=[]), dict(candidate_id=None), dict(island=None), dict(island=[]), dict(island="nowhere")]


def near(rng, x, d):
    y = finite(rng.choice((x, x + d, x - d, x + 2 * d, x + 1.5 * d, x + d / 2, -x)))
    for _ in range(rng.randrange(4)):
        y = finite(math.nextafter(y, rng.choice((math.inf, -math.inf))))
    return y


def run(seed):
    rng, count, examples = random.Random(seed), collections.Counter(), {}

    def note(what, example):
        count[what] += 1
        if what not in examples:
            examples[what] = example

    mode, other = rng.choice((("max", "min"), ("min", "max")))
    names = ["x", "y", "z"][:rng.randrange(1, 4)]
    d, keep = rng.choice(DELTAS), rng.choice((None, None, 1, 2, 5))
    base = rng.choice((None, None, *SPECIAL))
    a = IslandArchive(names, mode, d, base, keep)
    m = IslandArchive(names, other, d, None if base is None else -base, keep)
    model = Model(names, mode, d, None if base is None else float(base))
    log = [f"mode={mode} min_delta={d!r} baseline={base!r} max_history={keep}"]
    scale = rng.choice((1e-3, 1.0, 1e10))
    for k in range(rng.choice((6, 15, 45))):
        before = text(a)
        known = [c.score for i in a.islands.values() for c in (*i.elites.values(), *i.history)] or [0.0]
        if rng.random() < 0.15:                                     # bad input: refused, and nothing has changed
            args = {"island": names[0], "candidate_id": f"bad{k}", "score": 1.0, "descriptor": (0,), **rng.choice(BAD)}
            try:
                a.add(**args)
                note("BAD INPUT ACCEPTED", repr(args)[:200])
            except ValueError:
                count["bad input refused"] += 1
            except Exception as e:
                note(f"BAD INPUT: {type(e).__name__}", repr(args)[:200])
            if text(a) != before:
                note("BAD INPUT CHANGED THE STATE", repr(args)[:200])
        if len(names) > 1 and rng.random() < 0.25:
            source, target = rng.sample(names, 2)
            pressure = rng.choice((0, 0.5, 1.0, 7, 1e308, math.inf))
            pool = a.migrants(source, target)
            if pool and pool[0] is a.best(source) and len(a.islands[source].elites) > 1:
                note("THE BEST IS A MIGRANT", list(log))
            others = {n: (dict(i.elites), i.best, list(i.history), i.evaluations, i.stagnation)
                      for n, i in a.islands.items() if n != target}
            here, top = dict(a.islands[target].elites), a.best()
            new, mirror = a.migrate(source, target, pressure), m.migrate(source, target, pressure)
            if (new is None) != (not pool) or (new is None) != (mirror is None):
                note("MIGRATE: None or not", list(log))
            if new is None:
                if text(a) != before:
                    note("MIGRATE of nobody changed the state", list(log))
                continue
            c = new.candidate
            log.append(f"migrate {source}->{target} {c.candidate_id} {c.score!r} {c.descriptor}")
            if new.global_best or a.best() is not top or new.gain != 0.0:
                note("MIGRATE changed the champion or has a gain", list(log))
            if others != {n: (dict(i.elites), i.best, list(i.history), i.evaluations, i.stagnation)
                          for n, i in a.islands.items() if n != target}:
                note("MIGRATE changed another island", list(log))
            if {k: v for k, v in here.items() if k != c.descriptor} != \
                    {k: v for k, v in a.islands[target].elites.items() if k != c.descriptor}:
                note("MIGRATE touched another niche", list(log))
            where, score, desc = target, c.score, c.descriptor
            want = model.add(where, score, desc)
            if new[1:5] != want[:4]:
                note("MIGRATE FLAGS differ from the model", (list(log), new[1:5], want[:4]))
            if tuple(new[1:]) != tuple(mirror[1:]) or new.candidate.candidate_id != mirror.candidate.candidate_id:
                note("MIRROR of a migration differs", list(log))
        else:
            where, desc = rng.choice(names), rng.choice(NICHES)
            pick = rng.random()
            score = rng.choice(SPECIAL) if pick < 0.3 else near(rng, rng.choice(known), float(d)) if pick < 0.8 else \
                finite(rng.gauss(0, scale))
            cid = f"c{k}"
            if rng.random() < 0.1:                                  # an id of another island, or a forgotten one
                cid = f"c{rng.randrange(k + 1)}"
                if cid in a.islands[where].known():
                    try:
                        a.add(where, cid, score, desc)
                        note("AN ID ON RECORD WAS ACCEPTED", list(log))
                    except ValueError:
                        count["id on record refused"] += 1
                    if text(a) != before:
                        note("A REFUSED ID CHANGED THE STATE", list(log))
                    continue
            parents = [rng.choice(("p", "q\n", "\u00e9"))] * rng.randrange(3)
            family = rng.choice((None, "claude", " g "))
            log.append(f"add {where} {cid} {score!r} {tuple(desc)}")
            new = a.add(where, cid, score, desc, parents, family)
            mirror = m.add(where, cid, -score, desc, parents, family)
            if isinstance(desc, list):
                desc = tuple(desc)
            parents.append("changed later")
            want = model.add(where, score, desc)
            held, best, top, bar = want[5:]
            if new[1:5] != want[:4]:
                note("FLAGS differ from the model", (list(log), new[1:5], want[:4]))
            if tuple(new[1:]) != tuple(mirror[1:]):
                note("MIRROR differs", (list(log), new[1:], mirror[1:]))
            if not (0.0 <= new.gain <= 2.0):
                note("GAIN out of 0..2", (list(log), new.gain))
            if abs(Fraction(new.gain) - want[4]) > Fraction(1, 2 ** 51):
                note("GAIN far from the exact one", (list(log), new.gain, float(want[4])))
            if new.gain == 0 and want[4] > 0:
                note("gain 0.0 where the exact one is above 0", (log[0], log[-1], f"bar={bar!r} top={top!r}", float(want[4])))
            if new.gain and not new.island_best:
                note("GAIN without a new island best", list(log))
            # What the docstrings say, taken by the letter.
            if new.niche_best and held is not None and not better(float(score), held, mode, float(d)):
                note("doc: a niche taken without beating its holder by more than min_delta", (list(log), f"holder {held!r}"))
            if new.island_best and best is not None and not better(float(score), best, mode, float(d)):
                note("doc: an island best without beating the last one by more than min_delta", (list(log), f"best {best!r}"))
            if new.global_best and top is not None and best is not None and base is None and new.gain == 0:
                note("a new best of all, on a used island, with gain 0.0", (list(log), f"best {best!r} top {top!r}"))
            if new.global_best and top is not None and best is None and base is None and new.gain == 0:
                note("a new best of all, first on its island, with gain 0.0", (list(log), f"top {top!r}"))
        count["steps"] += 1
        bad = impossible(a)
        for what in bad:
            note(f"INVARIANT: {what}", list(log))
        if bad:
            break
        for name, i in a.islands.items():
            es = a.elites(name)
            if es and (es[0] is not i.best or [(c.score, c.step) for c in es[1:]] !=
                       sorted(((c.score, c.step) for c in es[1:]), key=lambda p: (-p[0] if mode == "max" else p[0], p[1]))):
                note("ELITES are out of order", list(log))
            if {c.descriptor: c.score for c in es} != model.niches[name] or (i.best and i.best.score) != model.best.get(name):
                note("STATE differs from the model", list(log))
            if i.evaluations != model.count[name] or i.stagnation != model.since.get(name, 0):
                note("COUNTS differ from the model", list(log))
            if [c.candidate_id for c in es] != [c.candidate_id for c in m.elites(name)]:
                note("MIRROR ELITES differ", list(log))
        try:
            b = through_json(a)
        except Exception as e:
            note(f"REACHABLE STATE NOT LOADED: {type(e).__name__}: {e}", list(log))
            break
        if text(b) != text(a) or vars(b) != vars(a) or impossible(b):
            note("ROUND TRIP is not the same", list(log))
        if keep is None and rng.random() < 0.2 and text(replay(a)) != text(a):
            note("REPLAY is not the same", list(log))
        if rng.random() < 0.3:
            a = b
    return count, examples


def work(args):
    start, seconds = args
    total, examples, t, seed = collections.Counter(), {}, time.time(), start
    while time.time() - t < seconds:
        try:
            c, e = run(seed)
        except Exception:
            c, e = {"CRASH": 1}, {"CRASH": f"seed {seed}\n{traceback.format_exc()}"}
        total.update(c)
        total["runs"] += 1
        for k, v in e.items():
            if k not in examples or len(repr(v)) < len(repr(examples[k])):
                examples[k] = v
        seed += 1
    return total, examples


if __name__ == "__main__":
    print(platform.python_version(), multiprocessing.cpu_count(), "cpus", flush=True)
    total, examples = collections.Counter(), {}
    with multiprocessing.Pool(6) as pool:
        for c, e in pool.imap_unordered(work, [(i * 10 ** 7, int(sys.argv[1]) if len(sys.argv) > 1 else 35) for i in range(6)]):
            total.update(c)
            for k, v in e.items():
                if k not in examples or len(repr(v)) < len(repr(examples[k])):
                    examples[k] = v
    for k, v in sorted(total.items()):
        print(f"{v:>9}  {k}")
    for k, v in sorted(examples.items()):
        print(f"\n== {k}")
        print(v if isinstance(v, str) else json.dumps(v, indent=1, default=str)[:2500])
