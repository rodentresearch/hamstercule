"""Random runs of add and migrate with hostile scores, parents and ids, against a second writing of the rules, in exact arithmetic and with
gate.better itself. After each step: flags, gain, every property of a reachable state, the mirrored run in the other mode, a trip through JSON.
    python3 prop2.py SECONDS SEED        (reviewer A's prop.py, with the rules as they are now)"""
import sys; sys.path[:0] = [".", ".hamstercule/board/T010/files/review_a"]
import collections, json, math, multiprocessing, platform, random, time, traceback
from fractions import Fraction as F
from ra_common import finite, impossible, replay, text, through_json
from hamstercule import gate
from hamstercule.islands import IslandArchive

MAX = sys.float_info.max
SPECIAL = [0.0, -0.0, 5e-324, -5e-324, 1e-323, 2.2250738585072014e-308, -2.2250738585072014e-308, 1e-300, 1.0, -1.0, .1, .1 + .2, 1e16, 2.0 ** 53,
           2 ** 53 + 1, 1e308, -1e308, MAX, -MAX, MAX / 2, 10 ** 300, -10 ** 308, 1, 0, -7]
DELTAS = [0.0, -0.0, 0, 0, 0, 5e-324, 1e-300, .1, .1 + .2, 1, 1e-16, 2.0 ** -53, 2.0 ** -52, 1e16, MAX / 2, 1e308, MAX]
NICHES = [(0,), (1,), ("0",), (0, "a"), ["0", "a"], (10 ** 30,), ("",), ["\u00e9\U0001f600", -1]]
BAD = [dict(score=x) for x in (math.nan, math.inf, True, "1", None, 10 ** 400, 1j, [1.0])] + \
    [dict(descriptor=x) for x in ((), (1.0,), (True,), "ab", {0: 1}, ([0],), ("\ud800",))] + \
    [dict(parent_ids=x) for x in ("p", ("",), (None,), {"p"}, ("\udfff",))] + \
    [dict(model_family=x) for x in ("", 0, "\ud800")] + [dict(candidate_id=x) for x in ("", [], None, "\ud800")] + [dict(island=x) for x in (None, [], "nowhere")]


class Model:
    """What the task and the docstrings say, kept as plain lists of (id, score, niche, parents, family, step)."""
    def __init__(s, names, mode, d, base, keep):
        s.mode, s.d, s.base, s.keep, s.all, s.best, s.top = mode, d, base, keep, {n: [] for n in names}, dict.fromkeys(names), None
        s.niches, s.since = {n: {} for n in names}, dict.fromkeys(names, 0)

    def beats(s, x, old): return old is None or gate.better(x, old, s.mode, s.d)
    def record(s, name): return {c[0]: c for c in (*(s.all[name] if s.keep is None else s.all[name][-s.keep:]), *s.niches[name].values())}
    def step(s): return sum(map(len, s.all.values()))

    def refused(s, name, cid, x, niche, parents, family):
        return any(cid in s.record(n) and (n == name or s.record(n)[cid][1:5] != (x, niche, parents, family)) for n in s.all)

    def worth(s, x, bar):
        """The gain as an exact number: what x is worth less what the bar is, as shares of the best there is."""
        if bar is None or not gate.better(x, bar, s.mode, s.d): return F(0)
        x, bar, top = F(x), F(bar), F(x if s.top is None else s.top[1])
        same = min(x, bar, top) > 0 or max(x, bar, top) < 0
        if same and abs(x) < abs(bar):                              # the smaller is the better: best / x
            return min(abs(x), abs(top)) * (1 / abs(x) - 1 / abs(bar))
        return abs(x - bar) / max(abs(x), abs(bar), abs(top))

    def add(s, name, cid, x, niche, parents, family):
        best, held, pick = s.best[name], s.niches[name].get(niche), max if s.mode == "max" else min
        bars = [b for b in (s.base, best and best[1], *(s.record(n)[p][1] for n in s.all for p in (*parents, cid) if p in s.record(n))) if b is not None]
        gain = s.worth(x, pick(bars) if bars else None)
        g = s.beats(x, s.top and s.top[1]); i = g or s.beats(x, best and best[1]); n = i or s.beats(x, held and held[1])
        c = (cid, x, niche, parents, family, s.step() + 1)
        s.all[name].append(c)
        if g: s.top = c
        if i: s.best[name] = c
        if n: s.niches[name][niche] = c
        s.since[name] = 0 if i else s.since[name] + 1
        return (held is None, n, i, g), gain

    def elites(s, name):
        return sorted(s.niches[name].values(), key=lambda c: (c is not s.best[name], -c[1] if s.mode == "max" else c[1], c[5]))

    def pool(s, a, b, all_=False):
        return [c for c in s.elites(a)[1:] if c[0] not in s.record(b) and (all_ or s.beats(c[1], s.niches[b].get(c[2]) and s.niches[b][c[2]][1]) or s.beats(c[1], s.best[b] and s.best[b][1]))]


def near(rng, x, d):
    y = finite(rng.choice((x, x + d, x - d, x + 2 * d, x + 1.5 * d, x + d / 2, -x)))
    for _ in range(rng.randrange(4)): y = finite(math.nextafter(y, rng.choice((math.inf, -math.inf))))
    return y


def run(seed):
    rng, count, examples = random.Random(seed), collections.Counter(), {}
    def note(what, example): count[what] += 1; examples.setdefault(what, example)
    mode, other = rng.choice((("max", "min"), ("min", "max")))
    names, d, keep, base = ["x", "y", "z"][:rng.randrange(1, 4)], rng.choice(DELTAS), rng.choice((None, None, 1, 2, 5)), rng.choice((None, None, *SPECIAL))
    a, m = IslandArchive(names, mode, d, base, keep), IslandArchive(names, other, d, None if base is None else -base, keep)
    model, log, scale = Model(names, mode, float(d), None if base is None else float(base), keep), [f"{mode} min_delta={d!r} baseline={base!r} max_history={keep}"], rng.choice((1e-3, 1., 1e10))
    for k in range(rng.choice((6, 15, 45))):
        before = text(a)
        scores = [c[1] for n in names for c in model.record(n).values()] or [0.0]
        if rng.random() < .15:
            args = {"island": names[0], "candidate_id": f"bad{k}", "score": 1.0, "descriptor": (0,), **rng.choice(BAD)}
            try: a.add(**args); note("BAD INPUT ACCEPTED", ascii(args))
            except ValueError: count["bad input refused"] += 1
            if text(a) != before or a.step != model.step(): note("BAD INPUT CHANGED THE STATE", ascii(args))
        if len(names) > 1 and rng.random() < .25:
            src, dst = rng.sample(names, 2)
            pressure, pool = rng.choice((0, .5, 1.0, 7, 1e308, math.inf)), model.pool(src, dst)
            if [c.candidate_id for c in a.migrants(src, dst)] != [c[0] for c in model.pool(src, dst, True)]: note("MIGRANTS differ", list(log))
            top = a.best()
            new, mirror = a.migrate(src, dst, pressure), m.migrate(src, dst, pressure)
            if (new is None) != (not pool) or (new is None) != (mirror is None): note("MIGRATE: None or not", list(log))
            if new is None:
                count["nobody to migrate"] += 1
                if text(a) != before: note("MIGRATE of nobody changed the state", list(log))
                continue
            c = new.candidate; log.append(f"migrate {src}->{dst} {c.candidate_id} {c.score!r} {c.descriptor}")
            if c.candidate_id not in [p[0] for p in pool]: note("MIGRATE took one that is not in the pool", list(log))
            want, gain = model.add(dst, c.candidate_id, c.score, c.descriptor, c.parent_ids, c.model_family)
            if tuple(new[1:]) != (*want, 0.0) or gain or a.best() is not top or not new.niche_best: note("MIGRATE: flags, gain or champion", list(log))
            if tuple(new[1:]) != tuple(mirror[1:]) or c.candidate_id != mirror.candidate.candidate_id: note("MIRROR of a migration differs", list(log))
            count["migrations"] += 1
        else:
            name, niche, pick = rng.choice(names), rng.choice(NICHES), rng.random()
            x = rng.choice(SPECIAL) if pick < .3 else near(rng, rng.choice(scores), float(d)) if pick < .8 else finite(rng.gauss(0, scale))
            family, cid, on = rng.choice((None, "claude", " g ")), f"c{k}", [c for n in names for c in model.record(n)]
            parents = [rng.choice([*on, "p", "q\n"]) for _ in range(rng.randrange(4))]
            if on and rng.random() < .15:                           # an id on record: the same candidate, or another
                cid = rng.choice(on); twin = next(model.record(n)[cid] for n in names if cid in model.record(n))
                if rng.random() < .7: _, x, niche, parents, family, _ = twin; parents = list(parents)
            row = (cid, float(x), tuple(niche), tuple(parents), family)
            log.append(f"add {name} {ascii(row)}")
            if model.refused(name, *row):
                for z, y in ((a, x), (m, -x)):
                    try: z.add(name, cid, y, niche, parents, family); note("AN ID ON RECORD WAS ACCEPTED", list(log))
                    except ValueError: count["id on record refused"] += 1
                if text(a) != before or a.step != model.step(): note("A REFUSED ID CHANGED THE STATE", list(log))
                log.pop(); continue
            count["copies of another island's"] += cid != f"c{k}"
            new, mirror = a.add(name, cid, x, niche, parents, family), m.add(name, cid, -x, niche, parents, family)
            parents.append("changed later")
            want, gain = model.add(name, *row)
            if new[1:5] != want: note("FLAGS differ from the model", (list(log), new[1:5], want))
            if tuple(new[1:]) != tuple(mirror[1:]): note("MIRROR differs", (list(log), new[1:], mirror[1:]))
            if not 0.0 <= new.gain <= 2.0: note("GAIN out of 0..2", (list(log), new.gain))
            if abs(F(new.gain) - gain) > F(1, 2 ** 51): note("GAIN far from the exact one", (list(log), new.gain, float(gain)))
            if new.gain and not new.island_best: note("GAIN without a new island best", list(log))
            count["gains"] += new.gain > 0
        count["steps"] += 1
        for what in impossible(a): note(f"INVARIANT: {what}", list(log))
        for name, i in a.islands.items():
            if [(c.candidate_id, c.score, c.descriptor, c.parent_ids, c.model_family, c.step) for c in a.elites(name)] != model.elites(name): note("ELITES differ", list(log))
            if [c.candidate_id for c in i.history] != [c[0] for c in (model.all[name] if keep is None else model.all[name][-keep:])]: note("HISTORY differs", list(log))
            if (i.evaluations, i.stagnation) != (len(model.all[name]), model.since[name]): note("COUNTS differ", list(log))
        if (a.best() and a.best().candidate_id) != (model.top and model.top[0]): note("CHAMPION differs", list(log))
        try: b = through_json(a)
        except Exception as e: note(f"REACHABLE STATE NOT LOADED: {type(e).__name__}: {e}", list(log)); break
        if text(b) != text(a) or vars(b) != vars(a) or impossible(b): note("ROUND TRIP is not the same", list(log))
        if keep is None and rng.random() < .2 and text(replay(a)) != text(a): note("REPLAY is not the same", list(log))
        if rng.random() < .3: a = b
    return count, examples


def work(args):
    start, seconds = args
    total, examples, t, seed = collections.Counter(), {}, time.time(), start
    while time.time() - t < seconds:
        try: c, e = run(seed)
        except Exception: c, e = {"CRASH": 1}, {"CRASH": f"seed {seed}\n{traceback.format_exc()}"}
        total.update(c); total["runs"] += 1; seed += 1
        for k, v in e.items():
            if k not in examples or len(repr(v)) < len(repr(examples[k])): examples[k] = v
    return total, examples


if __name__ == "__main__":
    seconds, first = int(sys.argv[1]), int(sys.argv[2])
    total, examples = collections.Counter(), {}
    with multiprocessing.Pool(4) as pool:
        for c, e in pool.imap_unordered(work, [(first + i * 10 ** 7, seconds) for i in range(4)]):
            total.update(c)
            for k, v in e.items():
                if k not in examples or len(repr(v)) < len(repr(examples[k])): examples[k] = v
    print(platform.python_version())
    for k, v in sorted(total.items()): print(f"{v:>9}  {k}")
    print("NOTHING WRONG" if not examples else f"{len(examples)} KINDS OF TROUBLE")
    for k, v in sorted(examples.items()): print(f"\n== {k}\n" + (v if isinstance(v, str) else json.dumps(v, indent=1, default=str)[:2500]))
