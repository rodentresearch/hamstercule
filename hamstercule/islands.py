"""Islands: a MAP-Elites archive split into islands that search apart, and a bandit that sends slots to where the score
still improves. After AdaEvolve (arXiv:2602.20133) and ShinkaEvolve (arXiv:2509.19349).

Pure and opt-in: nothing here reads the workspace, the clock or the system's entropy, and nothing calls it until a
caller does. A round of slots goes:

    archive = IslandArchive(["greedy", "search", "learned"], mode="max", min_delta=0.01, baseline=0.5)
    islands, models = ImprovementBandit(archive.islands), ImprovementBandit(["claude", "gemini"])
    plans = []
    for _ in range(slots):
        plans.append(select_slot_plan(archive, islands, models, pending=plans))
    for plan in plans:                      # as each is scored; one that gave no score is an update with gain 0.0
        new = archive.add(plan.island, candidate_id, score, descriptor, plan.parent_ids, plan.model_family)
        islands.update(plan.island, new.gain)
        models.update(plan.model_family, new.gain)

Without an `rng`, a draw is seeded from the state it is made in, so the same state always gives the same choice.
"""
from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from typing import NamedTuple

VERSION = 1
MODES = ("max", "min")
STRATEGIES = ("ucb1", "thompson_beta", "thompson_normal")


# ---- checks, for arguments and for saved state alike

def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _number(v, what, low=None):
    """`v` as a finite float of at least `low`; true is not a score of 1."""
    _require(isinstance(v, (int, float)) and not isinstance(v, bool), f"{what} must be a number, not {v!r}")
    try:
        v = float(v)
    except OverflowError:
        v = math.inf
    _require(math.isfinite(v), f"{what} must be finite, not {v!r}")
    _require(low is None or v >= low, f"{what} must be at least {low}, not {v!r}")
    return v


def _count(v, what, low=0):
    _number(v, what, low)
    _require(isinstance(v, int), f"{what} must be a whole number, not {v!r}")
    return v


def _unicode(v):
    v.encode()              # a ValueError for half a surrogate pair: JSON would make one character of two such halves
    return v


def _text(v, what):
    _require(isinstance(v, str) and v.strip(), f"{what} must be a non-empty string, not {v!r}")
    return _unicode(v)


def _names(values, what):
    # A set has another order in each process, and with it other choices.
    _require(isinstance(values, Iterable) and not isinstance(values, (str, bytes, set, frozenset)),
             f"{what} must be a list of names, not {type(values).__name__}")
    names = [_text(v, what) for v in values]
    _require(names and len(set(names)) == len(names), f"{what} must be one or more different names, not {names!r}")
    return names


def _descriptor(v):
    plain = isinstance(v, (list, tuple)) and all(isinstance(x, (int, str)) and not isinstance(x, bool) for x in v)
    _require(plain and v, f"descriptor must be a non-empty list of whole numbers and strings, not {v!r}")
    return tuple(_unicode(x) if isinstance(x, str) else x for x in v)


def _mode(v):
    _require(v in MODES, f"mode must be 'max' or 'min', not {v!r}")
    return v


def _record(data, keys, what):
    """`data`, a dict of exactly `keys`: one that lacks a key, or has one that nobody reads, was not saved here."""
    _require(isinstance(data, dict) and set(data) == set(keys), f"{what} must be a record of exactly {', '.join(keys)}")
    if "version" in keys:
        _require(_count(data["version"], "version") == VERSION, f"{what} was saved as version {data['version']}, "
                 f"and this code reads {VERSION}")
    return data


def _records(values, keys, what):
    _require(isinstance(values, list), f"{what} must be a list, not {type(values).__name__}")
    return [_record(v, keys, f"{what}[{i}]") for i, v in enumerate(values)]


# ---- scores

def _better(score, incumbent, mode, min_delta):
    """The rule of `gate.better`, for scores already checked."""
    return score > incumbent + min_delta if mode == "max" else score < incumbent - min_delta


def normalized_gain(score, incumbent, mode="max", min_delta=0.0, best=None) -> float:
    """How far `score` beats `incumbent`, in shares of the best there is: `best`, that of all islands, or `score` if it
    is better still. 0.0 when it does not beat it by more than `min_delta`, or has nothing to beat; never above 2.

    Shares of the best of all, not of the island's own (AdaEvolve, eq. 4), or a weak island's easy steps would outweigh
    a strong one's: 1 to 1.5 gains less than 100 to 110. Where a score nearer to 0 is the better, as with a loss, it is
    worth best / score, and 100 to 50 gains less than 1 to 0.9. When one of them is 0, or they are on both sides of it,
    they are shares of the largest."""
    _mode(mode)
    score, min_delta = _number(score, "score"), _number(min_delta, "min_delta", 0)
    incumbent = None if incumbent is None else _number(incumbent, "incumbent")
    best = score if best is None else _number(best, "best")
    if incumbent is None or not _better(score, incumbent, mode, min_delta):
        return 0.0
    a, b, c = abs(score), abs(incumbent), abs(best)
    if a < b and (min(score, incumbent, best) > 0 or max(score, incumbent, best) < 0):
        return min(a, c) / a - min(a, c) / b
    return abs(score / max(a, b, c) - incumbent / max(a, b, c))         # divided first: the difference may overflow


# ---- the archive

@dataclass(frozen=True)
class Candidate:
    """A scored candidate. `descriptor` is its niche: how it is built or behaves, not how well it does. `step` is its
    number in the archive, from 1."""
    candidate_id: str
    score: float
    descriptor: tuple[int | str, ...]
    island: str
    step: int
    parent_ids: tuple[str, ...]
    model_family: str | None

    def same(self, other) -> bool:
        """Whether `other` is this candidate as well, or a copy of it on another island."""
        return replace(self, island=other.island, step=other.step) == other

    def to_dict(self):
        """Plain JSON, without the island, which the state it is saved in names."""
        return {"candidate_id": self.candidate_id, "score": self.score, "descriptor": list(self.descriptor),
                "step": self.step, "parent_ids": list(self.parent_ids), "model_family": self.model_family}


def _candidate(island, step, candidate_id, score, descriptor, parent_ids, model_family):
    _require(isinstance(parent_ids, (list, tuple)), f"parent_ids must be a list of candidate ids, not {parent_ids!r}")
    return Candidate(_text(candidate_id, "candidate_id"), _number(score, "score"), _descriptor(descriptor), island,
                     _count(step, "step", 1), tuple(_text(p, "parent_ids") for p in parent_ids),
                     None if model_family is None else _text(model_family, "model_family"))


@dataclass
class Island:
    """`elites` maps each niche to the candidate that holds it, and `best` is one of them. `history` has the candidates
    added, oldest first, or the last `max_history` of them. `evaluations` is how many there were, copies included, and
    `stagnation` how many since the best last changed."""
    elites: dict[tuple, Candidate] = field(default_factory=dict)
    best: Candidate | None = None
    history: list[Candidate] = field(default_factory=list)
    evaluations: int = 0
    stagnation: int = 0

    def known(self) -> dict[str, Candidate]:
        """The candidates it still has on record, by id."""
        return {c.candidate_id: c for c in (*self.history, *self.elites.values())}


class AddResult(NamedTuple):
    """What a candidate changed: whether it opened its niche, and whether it now holds the niche, is the island's best
    and is the best of all. `gain`, for the bandits, is its `normalized_gain` over all that there was to beat: the
    baseline, the island's best until then and, on any island, its parents. So a child that only repeats a migrant from
    a better island gains nothing, and neither does a copy."""
    candidate: Candidate
    new_niche: bool
    niche_best: bool
    island_best: bool
    global_best: bool
    gain: float


def _rng(rng, *state):
    """`rng`, or without one a generator seeded from the state that the draw is made in."""
    return random.Random("/".join(map(str, state))) if rng is None else rng


def _draw(pool, count, pressure, rng):
    """Up to `count` of `pool`, which is best first, without replacement and each with a chance in proportion to
    rank ** -pressure (ShinkaEvolve's power law): 0 is uniform, and math.inf takes the best."""
    _count(count, "count")
    if pressure == math.inf:
        return pool[:count]
    _number(pressure, "pressure", 0)
    # Give each an exponential waiting time with its chance as the rate: the order they come up in is such a draw. The
    # times are compared by their logarithms, so that no pressure overflows.
    wait = [pressure * math.log(i + 1) + math.log(-math.log(rng.random() or 0.5)) for i in range(len(pool))]
    return [pool[i] for i in sorted(range(len(pool)), key=wait.__getitem__)[:count]]


class IslandArchive:
    """Named islands, each with a MAP-Elites map from niche to its best candidate, and with a best and a history of its
    own: a leader on one island leaves the niches of the others alone.

    It takes more than `min_delta` over the best of all, the island's best or the niche's holder to take that place, so
    noise moves none of them. Each place brings the next with it: the best of all is its island's best, and that holds
    its niche, so both can be drawn as parents. `baseline` is the score the run started from, which a gain has to beat
    too; without it the first candidate of an island gains nothing, unless it beats a parent. `max_history` keeps that
    many candidates an island besides its elites (None: all). Let it be several times the slots of a round: a parent
    that is no longer on record when its child is scored cannot count in the child's gain."""

    def __init__(self, islands, mode="max", min_delta=0.0, baseline=None, max_history=None):
        self.mode = _mode(mode)
        self.min_delta = _number(min_delta, "min_delta", 0)
        self.baseline = None if baseline is None else _number(baseline, "baseline")
        self.max_history = None if max_history is None else _count(max_history, "max_history", 1)
        self.islands = {name: Island() for name in _names(islands, "islands")}
        self.champion_island = None         # the island whose best is the best of all
        self.step = 0                       # candidates added so far

    def _island(self, name):
        _require(isinstance(name, str) and name in self.islands,
                 f"no island {name!r}: they are {', '.join(self.islands)}")
        return self.islands[name]

    def _beats(self, c, old):
        return old is None or _better(c.score, old.score, self.mode, self.min_delta)

    def best(self, island=None) -> Candidate | None:
        """The best of `island`, or of all; None before its first candidate."""
        name = self.champion_island if island is None else island
        return None if name is None else self._island(name).best

    def elites(self, island) -> list[Candidate]:
        """The candidates that hold the island's niches: its best first, then the others by score, then by age."""
        here, sign = self._island(island), -1 if self.mode == "max" else 1
        return sorted(here.elites.values(), key=lambda c: (c is not here.best, sign * c.score, c.step))

    def add(self, island, candidate_id, score, descriptor, parent_ids=(), model_family=None) -> AddResult:
        """Record a scored candidate. Raises ValueError, and changes nothing, for bad input and for an id on record
        already: an id names one candidate, and another island may only have a copy of it."""
        here, champion = self._island(island), self.best()
        c = _candidate(island, self.step + 1, candidate_id, score, descriptor, parent_ids, model_family)
        bars = [self.baseline, here.best and here.best.score]
        for name, i in self.islands.items():
            known = i.known()
            twin = known.get(candidate_id)
            _require(twin is None or name != island and twin.same(c), f"{candidate_id} is already on island {name}")
            bars += [known[p].score for p in (*c.parent_ids, candidate_id) if p in known]
        bar = (max if self.mode == "max" else min)((s for s in bars if s is not None), default=None)
        gain = normalized_gain(c.score, bar, self.mode, self.min_delta, champion and champion.score)

        # Each takes in the one before it. A niche's holder may be ahead of the island's best by up to min_delta, and
        # that of the best of all: a new best that does not beat it by as much would otherwise not hold its own niche.
        held = here.elites.get(c.descriptor)
        global_best = self._beats(c, champion)
        island_best = global_best or self._beats(c, here.best)
        niche_best = island_best or self._beats(c, held)

        self.step = c.step
        if global_best:
            self.champion_island = island
        if island_best:
            here.best = c
        if niche_best:
            here.elites[c.descriptor] = c
        here.history.append(c)
        if self.max_history:
            del here.history[:-self.max_history]
        here.evaluations += 1
        here.stagnation = 0 if island_best else here.stagnation + 1
        return AddResult(c, held is None, niche_best, island_best, global_best, gain)

    def sample_parents(self, island, count=1, pressure=1.0, rng=None) -> list[Candidate]:
        """Up to `count` different elites of `island`, the better ones more often: rank r with a chance in proportion to
        r ** -pressure. 0 draws all alike; math.inf takes the best."""
        return _draw(self.elites(island), count, pressure, _rng(rng, self.step, island))

    def migrants(self, source, target) -> list[Candidate]:
        """The elites of `source` that `target` has no record of, best first. The best of `source` is never among them
        (as in ShinkaEvolve), so that the others do not all take over its line; with a single elite it sends none."""
        known = self._island(target).known()
        _require(source != target, f"island {source} cannot send migrants to itself")
        return [c for c in self.elites(source)[1:] if c.candidate_id not in known]

    def migrate(self, source, target, pressure=1.0, rng=None) -> AddResult | None:
        """Copy to `target` one of the `migrants` that would take their niche there; it touches no other. None when
        there is none. Like any copy it gains 0.0: `target` did not make it, so no bandit should be credited."""
        there = self._island(target)
        pool = [c for c in self.migrants(source, target)
                if any(self._beats(c, old) for old in (there.best, there.elites.get(c.descriptor)))]
        if not pool:
            return None
        c = _draw(pool, 1, pressure, _rng(rng, self.step, source, target))[0]
        return self.add(target, c.candidate_id, c.score, c.descriptor, c.parent_ids, c.model_family)

    def to_dict(self) -> dict:
        """The whole state as plain JSON. An island's elites are saved best first, which is how its best is known."""
        return {"version": VERSION, "mode": self.mode, "min_delta": self.min_delta, "baseline": self.baseline,
                "max_history": self.max_history, "champion_island": self.champion_island,
                "islands": [{"name": name, "evaluations": i.evaluations, "stagnation": i.stagnation,
                             "elites": [c.to_dict() for c in self.elites(name)],
                             "history": [c.to_dict() for c in i.history]} for name, i in self.islands.items()]}

    @classmethod
    def from_dict(cls, data) -> IslandArchive:
        """The archive that `to_dict` gave. Raises ValueError for a value of the wrong kind, NaN, inf and true for a
        number included, and for bests, histories, steps and counts that do not go together."""
        _record(data, ("version", "mode", "min_delta", "baseline", "max_history", "champion_island", "islands"),
                "archive")
        rows = _records(data["islands"], ("name", "evaluations", "stagnation", "elites", "history"), "islands")
        self = cls([r["name"] for r in rows], data["mode"], data["min_delta"], data["baseline"], data["max_history"])
        keys = "candidate_id", "score", "descriptor", "step", "parent_ids", "model_family"
        for (name, here), r in zip(self.islands.items(), rows):
            elites, here.history = ([_candidate(name, **c) for c in _records(r[k], keys, k)]
                                    for k in ("elites", "history"))
            here.elites, here.best = {c.descriptor: c for c in elites}, elites[0] if elites else None
            _require(len(here.elites) == len(elites), f"island {name}: two elites share a niche")
            here.evaluations, here.stagnation = (_count(r[k], k) for k in ("evaluations", "stagnation"))
            self.step += here.evaluations
        self.champion_island = data["champion_island"]
        self._check()
        return self

    def _check(self):
        """Raises ValueError unless the counts, steps, ids, niches and bests of what is on record go together. The
        history is not added again, so a best that is within `min_delta` of an earlier one is let through."""
        top, at, named = self.best(), {}, {}
        _require((self.champion_island is None) == (top is None) == (self.step == 0),
                 "champion_island must be an island with a best, or None when none has one")
        for name, i in self.islands.items():
            every, steps = list(dict.fromkeys((*i.history, *i.elites.values()))), [c.step for c in i.history]
            n, since = i.evaluations, sum(s > i.best.step for s in steps if i.best)
            for ok, why in (
                    (len(steps) == min(n, self.max_history or n), "its history is not as long as its evaluations say"),
                    (steps == sorted(c.step for c in every)[-len(steps):], "its history is not its last candidates"),
                    (len(i.known()) == len(every) <= n, "two candidates share an id, or some were not evaluated"),
                    (since == i.stagnation or since == len(steps) < i.stagnation < n,
                     "its stagnation is not the count since its best")):
                _require(ok, f"island {name}: {why}")
            for c in every:
                _require(not any(self._beats(c, b) for b in (i.elites.get(c.descriptor), i.best, top)),
                         f"island {name}: {c.candidate_id} beats what is saved as the best, or its niche is empty")
                _require(at.setdefault(c.step, c) == c, f"{c.candidate_id} has the step of another candidate")
                _require(named.setdefault(c.candidate_id, c).same(c), f"{c.candidate_id} is two different candidates")
        _require(max(at, default=0) == self.step, "the evaluations do not add up to the last step")


# ---- the bandit

@dataclass
class Arm:
    """`attempts` counts all that it made. `visits`, `hits` and `reward` add up its attempts, those that gained and what
    they gained, and fade. `long_visits` and `long_hits` are the first two again, and fade half as fast."""
    attempts: int = 0
    visits: float = 0.0
    hits: float = 0.0
    reward: float = 0.0
    long_visits: float = 0.0
    long_hits: float = 0.0


class ImprovementBandit:
    """Which arm still improves the score? The arms are islands, or model families; keep one bandit for each.

    What is known of an arm fades as the run goes on: `decay` of it is left after as many attempts as there are arms,
    whichever arms made them (discounted UCB, arXiv:0805.3415). So an arm's velocity is its recent gain per attempt, an
    exponential moving average (AdaEvolve's R / V, eq. 5); an arm that was given up is tried again after a while; and
    one that joins late need not catch up with all that the others ever did. `exploration` is UCB1's constant, and
    `seed` is for the random draws."""

    def __init__(self, arms, decay=0.9, exploration=0.7, seed=0):
        self.decay = _number(decay, "decay")
        _require(0 < self.decay < 1, f"decay must be above 0 and below 1, not {decay!r}")
        self.exploration = _number(exploration, "exploration", 0)
        _require(isinstance(seed, int) and not isinstance(seed, bool), f"seed must be a whole number, not {seed!r}")
        self.seed = seed
        self.arms = {name: Arm() for name in _names(arms, "arms")}

    def add_arm(self, name):
        """A new arm, not tried yet, such as a model family that joined the run."""
        _require(_text(name, "arm") not in self.arms, f"there is an arm {name!r} already")
        self.arms[name] = Arm()

    def _arm(self, name):
        _require(isinstance(name, str) and name in self.arms, f"no arm {name!r}: they are {', '.join(self.arms)}")
        return self.arms[name]

    def update(self, arm, gain):
        """Record an attempt by `arm` and the normalized gain it made; at zero or below, it gained nothing."""
        a, gain = self._arm(arm), max(0.0, _number(gain, "gain"))
        _number(a.reward + gain, "the sum of gains")
        half = self.decay ** (0.5 / len(self.arms))
        for x in self.arms.values():
            x.visits, x.hits, x.reward = (half * half * n for n in (x.visits, x.hits, x.reward))
            x.long_visits, x.long_hits = half * x.long_visits, half * x.long_hits
        a.attempts, a.visits, a.long_visits, a.reward = a.attempts + 1, a.visits + 1, a.long_visits + 1, a.reward + gain
        if gain:
            a.hits, a.long_hits = a.hits + 1, a.long_hits + 1

    def velocity(self, arm) -> float:
        """The arm's recent gain per attempt; 0.0 before its first."""
        a = self._arm(arm)
        return _number(a.reward / a.visits, "velocity") if a.visits else 0.0

    def means(self, arms=None) -> dict[str, float]:
        """What an attempt by each arm is worth, 0 to 1: its velocity as a share of the fastest arm's, less if it gains
        less often of late than over a time twice as long, or than once in 1 / (1 - decay) attempts.

        The share makes a choice independent of the scale of the scores. The rest lets a leader go: without it an arm
        that was lucky once stays at 1.0 until another gains, however long ago that was, and takes most of the slots. It
        looks at twice the time, not at all the arm ever did, or an easy start would count against it for ever."""
        v = {name: self.velocity(name) for name in (self.arms if arms is None else _names(arms, "arms"))}
        top = max(v.values())

        def slowing(a):
            return min(1.0, a.hits / a.visits / max(a.long_hits / a.long_visits, 1 - self.decay))
        return {name: x / top * slowing(self.arms[name]) if x else 0.0 for name, x in v.items()}

    def _waiting(self, pending):
        """`pending`, {arm: attempts given out and not recorded yet}, once it is checked."""
        for name, n in (pending or {}).items():
            self._arm(name)
            _count(n, "pending")
        return pending or {}

    def ucb1(self, arms=None, pending=None) -> dict[str, float]:
        """Each arm's mean plus exploration * sqrt(ln N / n), for its n of N `visits`; inf for an arm not tried yet.
        `pending`: {arm: attempts given out and not recorded yet}, which count in n and N."""
        means, waiting = self.means(arms), self._waiting(pending)
        n = {name: self.arms[name].visits + waiting.get(name, 0) for name in means}
        wide = self.exploration * math.sqrt(math.log(max(1.0, sum(n.values()))))
        return {name: m + wide / math.sqrt(n[name]) if n[name] else math.inf for name, m in means.items()}

    def thompson(self, kind="beta", arms=None, pending=None, rng=None) -> dict[str, float]:
        """One draw per arm of what its mean may be, given as many attempts as its `visits`: from a beta distribution
        that starts uniform, or from a normal one that starts at 0.5 with that deviation. Without `rng` the draws depend
        on `seed`, the arms, and how many attempts are made and pending."""
        _require(kind in ("beta", "normal"), f"kind must be 'beta' or 'normal', not {kind!r}")
        made, waiting = sum(a.attempts for a in self.arms.values()), sum(self._waiting(pending).values())
        rng, out = _rng(rng, self.seed, list(self.arms), made, waiting), {}
        for name, m in self.means(arms).items():
            w = self.arms[name].visits
            out[name] = rng.betavariate(1 + m * w, 1 + (1 - m) * w) if kind == "beta" else \
                rng.gauss((m * w + 0.5) / (w + 1), 0.5 / math.sqrt(w + 1))
        return out

    def select(self, strategy="ucb1", arms=None, pending=None, rng=None) -> str:
        """The arm to try next, out of `arms` (default: all): the highest by `ucb1`, so arms not tried yet come first
        and in order, or by `thompson` of either kind. Pass `pending` to choose for several slots at once."""
        _require(strategy in STRATEGIES, f"strategy must be one of {', '.join(STRATEGIES)}, not {strategy!r}")
        scores = self.ucb1(arms, pending) if strategy == "ucb1" else \
            self.thompson(strategy.removeprefix("thompson_"), arms, pending, rng)
        return max(scores, key=scores.get)

    def to_dict(self) -> dict:
        return {"version": VERSION, "decay": self.decay, "exploration": self.exploration, "seed": self.seed,
                "arms": [{"name": name, **asdict(a)} for name, a in self.arms.items()]}

    @classmethod
    def from_dict(cls, data) -> ImprovementBandit:
        """The bandit that `to_dict` gave. Raises ValueError as `IslandArchive.from_dict` does."""
        _record(data, ("version", "decay", "exploration", "seed", "arms"), "bandit")
        faded = "visits", "hits", "reward", "long_visits", "long_hits"
        rows = _records(data["arms"], ("name", "attempts", *faded), "arms")
        self = cls([r["name"] for r in rows], data["decay"], data["exploration"], data["seed"])
        for r in rows:
            a = Arm(_count(r["attempts"], "attempts"), *(_number(r[k], k, 0) for k in faded))
            _require(a.hits <= a.visits <= a.long_visits <= a.attempts and a.hits <= a.long_hits <= a.long_visits
                     and (a.long_hits or not a.reward), f"arm {r['name']}: its counts and gains do not go together")
            self.arms[r["name"]] = a
            self.velocity(r["name"])            # raises if it is not finite: random.betavariate never returns for a NaN
        return self


# ---- a slot of a round

class SlotPlan(NamedTuple):
    """Where a slot works. With no parents it starts afresh; in a migration the last one is from another island."""
    island: str
    parent_ids: tuple[str, ...]
    model_family: str | None
    is_migration: bool


def select_slot_plan(archive, island_bandit, model_bandit=None, *, migration_interval=5, parents=1, strategy="ucb1",
                     model_strategy="thompson_beta", pressure=1.0, pending=(), rng=None) -> SlotPlan:
    """Plan one slot: the island and the model family their bandits choose, and up to `parents` elites of that island.

    Every `migration_interval`-th slot of an island (0: none) is a crossover, with one parent more: one of
    `IslandArchive.migrants` from another island, each that has any being as likely. The slot still works on its own
    island and from its own parents, and an island with none yet gets no migrant, so that it starts a line of its own
    and does not continue another's. Each island's slots are counted by themselves: a count over all of them can keep
    step with ucb1 going round the islands, and send every migrant to the same one.

    `strategy` is for the island and `model_strategy` for the model. Two bandits that both go by ucb1 are told the same
    gains at the same time and keep in step too: with as many models as islands, each island only ever gets one of them.
    So leave one of the two random.

    `pending`: the plans made and not recorded yet, without which every slot of a round gets the same plan. `pressure`
    is for the parents, as in `IslandArchive.sample_parents`. Without `rng`, the draws depend on the bandits' seeds."""
    _count(migration_interval, "migration_interval")
    _count(parents, "parents", 1)
    pending = [SlotPlan(*p) for p in pending or ()]
    busy = Counter(p.island for p in pending)
    families = Counter(p.model_family for p in pending if p.model_family is not None)
    made = sum(a.attempts for a in island_bandit.arms.values())
    rng = _rng(rng, island_bandit.seed, model_bandit and model_bandit.seed, archive.step, made, len(pending))
    island = island_bandit.select(strategy, list(archive.islands), busy, rng)
    family = None if model_bandit is None else model_bandit.select(model_strategy, None, families, rng)
    chosen, migrant = archive.sample_parents(island, parents, pressure, rng), []
    nth = island_bandit.arms[island].attempts + busy[island] + 1
    if chosen and migration_interval and nth % migration_interval == 0:
        pools = [pool for name in archive.islands if name != island and (pool := archive.migrants(name, island))]
        if pools:
            migrant = _draw(rng.choice(pools), 1, pressure, rng)
    return SlotPlan(island, tuple(c.candidate_id for c in chosen + migrant), family, bool(migrant))
