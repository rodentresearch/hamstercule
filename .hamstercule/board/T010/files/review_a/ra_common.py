"""Shared by the review scripts: the rules written a second time, and what every reachable state must satisfy."""
import json
import math
import sys
from fractions import Fraction

sys.path.insert(0, ".")

from hamstercule import gate  # noqa: E402
from hamstercule.islands import IslandArchive  # noqa: E402


def better(a, b, mode, d):
    """The repo's rule itself, not the copy of it in islands.py."""
    return gate.better(a, b, mode, d)


def through_json(a):
    return IslandArchive.from_dict(json.loads(json.dumps(a.to_dict(), allow_nan=False)))


def text(a):
    return json.dumps(a.to_dict(), allow_nan=False)


class Model:
    """What the task and the docstrings say `add` does, from the full list of what was added."""

    def __init__(self, names, mode, d, baseline):
        self.mode, self.d, self.baseline = mode, float(d), baseline
        self.best, self.niches, self.count, self.since = {}, {n: {} for n in names}, dict.fromkeys(names, 0), {}
        self.top = None

    def beats(self, s, old):
        return old is None or better(s, old, self.mode, self.d)

    def add(self, island, s, desc):
        s = float(s)
        held, best, top = self.niches[island].get(desc), self.best.get(island), self.top
        g = self.beats(s, top)
        i = g or self.beats(s, best)
        n = i or self.beats(s, held)
        bars = [b for b in (self.baseline, best) if b is not None]
        bar = None if not bars else max(bars) if self.mode == "max" else min(bars)
        exact = Fraction(0)
        if bar is not None and better(s, bar, self.mode, self.d):
            scale = max(abs(Fraction(x)) for x in (s, bar, s if top is None else top))
            exact = abs(Fraction(s) - Fraction(bar)) / scale
        if g:
            self.top = s
        if i:
            self.best[island] = s
        if n:
            self.niches[island][desc] = s
        self.count[island] += 1
        self.since[island] = 0 if i else self.since.get(island, 0) + 1
        return held is None, n, i, g, exact, held, best, top, bar


def impossible(a):
    """Names of the properties that hold in every state `add` and `migrate` can reach, and do not hold in `a`."""
    out, mode, d, keep = [], a.mode, a.min_delta, a.max_history
    champ = None if a.champion_island is None else a.islands[a.champion_island].best
    if a.step != sum(i.evaluations for i in a.islands.values()):
        out.append("step is not the sum of evaluations")
    if (champ is None) != (a.step == 0):
        out.append("champion missing or too many")
    seen = {}
    for name, i in a.islands.items():
        n, h, e = i.evaluations, i.history, list(i.elites.values())
        if not n:
            if i.best is not None or h or e or i.stagnation:
                out.append("an empty island has something")
            continue
        if i.best is None or not h or not e:
            out.append("a used island lacks something")
            continue
        if i.elites.get(i.best.descriptor) is not i.best:
            out.append("the best does not hold its niche")
        if any(k != c.descriptor for k, c in i.elites.items()):
            out.append("an elite is under another key")
        if len(h) != (n if keep is None else min(n, keep)):
            out.append("history length")
        if any(x.step >= y.step for x, y in zip(h, h[1:])):
            out.append("history order")
        for c in (*h, *e):
            if c.island != name:
                out.append("a candidate names another island")
            if not 1 <= c.step <= a.step:
                out.append("a step out of range")
            if seen.setdefault(c.step, c) != c:
                out.append("two candidates on one step")
        if len({c.candidate_id for c in (*h, *e)}) != len({c.step for c in (*h, *e)}):
            out.append("two candidates share an id")
        for c in e:
            if better(c.score, i.best.score, mode, d):
                out.append("an elite beats the island's best")
            if better(c.score, champ.score, mode, d):
                out.append("an elite beats the best of all")
        # From here on: what from_dict may not look at.
        for c in h:
            if better(c.score, i.best.score, mode, d):
                out.append("HISTORY beats the island's best")
            if better(c.score, champ.score, mode, d):
                out.append("HISTORY beats the best of all")
            held = i.elites.get(c.descriptor)
            if held is None:
                out.append("HISTORY has a niche nobody holds")
            elif better(c.score, held.score, mode, d):
                out.append("HISTORY beats its niche's holder")
        after = sum(c.step > i.best.step for c in h)
        if i.best.step >= h[0].step:
            if i.stagnation != after:
                out.append("STAGNATION is not the number since the best")
        elif not len(h) <= i.stagnation < n:
            out.append("STAGNATION is less than the history since the best")
        if any(c.step >= h[0].step and c not in h for c in e):
            out.append("ELITE newer than the history's oldest is not in the history")
        if sum(c.step < h[0].step for c in e) > n - len(h):
            out.append("EVALUATIONS are fewer than the candidates on record")
        if h[0].step < n - len(h) + 1:
            out.append("EVALUATIONS are more than the steps there were")
    if a.step and max(i.history[-1].step for i in a.islands.values() if i.history) != a.step:
        out.append("LAST STEP is nobody's")
    return sorted(set(out))


def replay(a):
    """With the full history kept, adding it again must give the same archive: an exact test of "reachable"."""
    b = IslandArchive(list(a.islands), a.mode, a.min_delta, a.baseline, a.max_history)
    for c in sorted((c for i in a.islands.values() for c in i.history), key=lambda c: c.step):
        b.add(c.island, c.candidate_id, c.score, c.descriptor, c.parent_ids, c.model_family)
    return b


def finite(x):
    return x if math.isfinite(x) else math.copysign(sys.float_info.max, x) if x == x else 0.0
