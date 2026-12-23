"""Dispatch: which open task a polling node should take, by the model family that suits it. Pure and standard library
only: it reads no clock, file or config, and changes nothing but a `FamilyBandit` it is told to update.

A task is a dict: `id`, `kind`, `opened` (when it was opened, on the clock of `now`), and optionally `difficulty`,
`hot`, `prefer_family`, `avoid_family` and, for a review, `author_family`. A node is a dict: `node` (its name),
`family`, and optionally `online`, `healthy` (both true unless said), `busy` (no free slot), `cooldown_until`, and
`tasks` (the ids it may take; all when absent). Tasks and nodes come as a list of these or as {id or name: dict}.

A task waits for a better node only while one could take it now. When every such node is offline, unhealthy, busy or
cooling down, whoever asks gets the task."""
from __future__ import annotations

import math

RESERVE_SECONDS = 60        # how long a fresh task is kept for its preferred family
AGE_SECONDS = 600           # waiting this long weighs as much as an affinity match
AFFINITY = {"research": ("gemini",), "do": ("claude",)}     # a review goes to any family but its author's
ALIASES = {"anthropic": "claude", "claude-code": "claude", "codex": "gpt", "openai": "gpt", "agy": "gemini",
           "antigravity": "gemini", "google": "gemini"}     # programs and makers, as the family names nodes register


def _number(x) -> float | None:
    """x as a finite float, else None."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        x = float(x)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def _word(x) -> str:
    return x.strip().lower() if isinstance(x, str) else ""


def _family(x) -> str:
    return ALIASES.get(_word(x), _word(x))


def _families(x) -> tuple:
    """One family or several, in order, without blanks and repeats."""
    several = (x,) if isinstance(x, str) else sorted(x, key=str) if isinstance(x, (set, frozenset)) else x or ()
    return tuple(dict.fromkeys(f for f in map(_family, several) if f))


def _rows(x, name) -> list:
    """The dicts of a list, or of a {name: dict} mapping with the name put in."""
    return [{**v, name: k} for k, v in x.items()] if isinstance(x, dict) else list(x or ())


class DispatchPolicy:
    """Which families a task prefers, and for how many seconds it is kept for them.

    `affinity` and `reserve` are keyed by `kind`, `kind/difficulty` or `kind/hot`; hot is looked up first, then the
    difficulty, then the kind. `affinity` adds to AFFINITY ("" or [] clears a kind); `reserve` holds seconds where
    they differ from `soft_reserve_seconds`. A task's own `prefer_family` comes before all of them."""

    def __init__(self, soft_reserve_seconds=RESERVE_SECONDS, affinity=None, reserve=None, age_seconds=AGE_SECONDS):
        self.affinity = {**AFFINITY, **{_word(k): _families(v) for k, v in (affinity or {}).items()}}
        self.reserve = {_word(k): v for k, v in (reserve or {}).items()}
        self.soft_reserve_seconds, self.age_seconds = soft_reserve_seconds, age_seconds
        for v in (soft_reserve_seconds, *self.reserve.values()):
            if _number(v) is None or v < 0:
                raise ValueError(f"reservation seconds must be a number of at least 0, not {v!r}")
        if not (_number(age_seconds) or 0) > 0:
            raise ValueError(f"age_seconds must be a number above 0, not {age_seconds!r}")

    @staticmethod
    def _find(table, task, default):
        kind = _word(task.get("kind"))
        keys = ([f"{kind}/hot"] if task.get("hot") else []) + [f"{kind}/{_word(task.get('difficulty'))}", kind]
        return next((table[k] for k in keys if k in table), default)

    def avoided(self, task) -> tuple:
        """The families that should not do this task: those it names, and the author's for a review."""
        author = task.get("author_family") if _word(task.get("kind")) == "review" else None
        return tuple(dict.fromkeys(_families(task.get("avoid_family")) + _families(author)))

    def preferred(self, task) -> tuple:
        """The families this task is better done by, less those it avoids; empty when any will do."""
        wanted = _families(task.get("prefer_family")) or self._find(self.affinity, task, ())
        return tuple(f for f in wanted if f not in self.avoided(task))

    def reserve_seconds(self, task) -> float:
        return self._find(self.reserve, task, self.soft_reserve_seconds)


class FamilyBandit:
    """How often each family's work passed the hub's check, or was sent back, per (kind, difficulty).

    `score` is UCB1 on a Beta mean: the mean pass rate under a Beta(prior) belief, plus a bonus that shrinks as a
    family is tried and grows slowly while others are. With the default settings a family nobody has tried in a bucket
    outscores every family that has been tried there. Nothing is random: the same outcomes give the same scores."""

    def __init__(self, explore=0.5, prior=(1.0, 1.0)):
        self.explore, self.prior = _number(explore), tuple(map(_number, prior))
        if self.explore is None or self.explore < 0:
            raise ValueError(f"explore must be a number of at least 0, not {explore!r}")
        if len(self.prior) != 2 or not all(p and p > 0 for p in self.prior):
            raise ValueError(f"prior must be two numbers above 0, not {prior!r}")
        self.buckets = {}       # (kind, difficulty) -> family -> [passed, sent back]

    @staticmethod
    def _bucket(kind, difficulty) -> tuple:
        return _word(kind) or "unset", _word(difficulty) or "unset"

    def update(self, kind, difficulty, family, passed):
        """Count one outcome: `passed` true when the hub's check passed, false when the work was sent back. One
        without a family is dropped: it says nothing about any."""
        family = _family(family)
        if family:
            cell = self.buckets.setdefault(self._bucket(kind, difficulty), {}).setdefault(family, [0, 0])
            cell[0 if passed else 1] += 1

    def counts(self, kind, difficulty, family) -> tuple:
        """(passed, sent back)."""
        return tuple(self.buckets.get(self._bucket(kind, difficulty), {}).get(_family(family), (0, 0)))

    def pass_rate(self, kind, difficulty, family) -> float | None:
        """The observed share that passed; None before the first outcome."""
        good, bad = self.counts(kind, difficulty, family)
        return good / (good + bad) if good + bad else None

    def rework_rate(self, kind, difficulty, family) -> float | None:
        """The observed share that was sent back; None before the first outcome."""
        good, bad = self.counts(kind, difficulty, family)
        return bad / (good + bad) if good + bad else None

    def mean(self, kind, difficulty, family) -> float:
        good, bad = self.counts(kind, difficulty, family)
        a, b = self.prior
        return (good + a) / (good + bad + a + b)

    def score(self, kind, difficulty, family) -> float:
        mean = self.mean(kind, difficulty, family)
        if not _family(family):         # it can never be tried, so there is nothing to explore
            return mean
        total = sum(map(sum, self.buckets.get(self._bucket(kind, difficulty), {}).values()))
        tried = sum(self.counts(kind, difficulty, family))
        return mean + self.explore * math.sqrt(2 * math.log(total + 2) / (tried + 1))

    def to_dict(self) -> dict:
        out = {}
        for (kind, difficulty), cells in sorted(self.buckets.items()):
            out.setdefault(kind, {})[difficulty] = {f: list(c) for f, c in sorted(cells.items())}
        return {"version": 1, "explore": self.explore, "prior": list(self.prior), "buckets": out}

    @classmethod
    def from_dict(cls, d) -> "FamilyBandit":
        """The bandit `to_dict` wrote. Whatever cannot be read is left out, so that a damaged file costs what was
        learnt and not the dispatch: None or {} gives a new one."""
        d = d if isinstance(d, dict) else {}
        try:
            out = cls(d.get("explore", 0.5), d.get("prior", (1.0, 1.0)))
        except (TypeError, ValueError):
            out = cls()
        level = lambda x: x.items() if isinstance(x, dict) else ()
        for kind, by_difficulty in level(d.get("buckets")):
            for difficulty, cells in level(by_difficulty):
                for family, c in level(cells):
                    if (_family(family) and isinstance(c, (list, tuple)) and len(c) == 2
                            and all(type(n) is int and n >= 0 for n in c)):
                        bucket = out.buckets.setdefault(cls._bucket(kind, difficulty), {})
                        cell = bucket.setdefault(_family(family), [0, 0])
                        cell[0] += c[0]
                        cell[1] += c[1]
        return out


def _up(node, now) -> bool:
    cooling = (_number(node.get("cooldown_until")) or 0) > now
    return bool(node.get("online", True) and node.get("healthy", True)) and not cooling


def _free(node, task, now) -> bool:
    """Could this node take this task now?"""
    may = node.get("tasks")
    return _up(node, now) and not node.get("busy") and (may is None or task.get("id") in may)


def _age(task, now) -> float | None:
    """Seconds since the task was opened; None when that is not known."""
    opened = _number(task.get("opened"))
    return None if opened is None else now - opened


def held_for(task, node_info, online_nodes, now, policy) -> str | None:
    """Why this node should leave this task to another one for now, or None when it may take it.

    A family the task avoids leaves it for as long as a node of another known family is free to take it. A family the
    task does not prefer leaves it while it is younger than its reservation and a node of a preferred family is free."""
    mine = _family(node_info.get("family"))
    free = {}
    for n in _rows(online_nodes, "node"):
        if n.get("node") != node_info.get("node") and _family(n.get("family")) and _free(n, task, now):
            free.setdefault(_family(n.get("family")), n.get("node"))
    avoided, preferred = policy.avoided(task), policy.preferred(task)
    if mine in avoided:
        other = next((f for f in sorted(free) if f not in avoided), None)
        if other:
            return f"avoids {mine}, and {free[other]} ({other}) is free"
    wanted = next((f for f in preferred if f in free), None)
    age, grace = _age(task, now), policy.reserve_seconds(task)
    # A task whose age is unknown, or that seems to come from the future (the clock was set back), is not kept: its
    # reservation might never end.
    if mine not in preferred and wanted and age is not None and -grace <= age < grace:
        return f"kept for {wanted} for {math.ceil(grace - max(0, age))}s more, and {free[wanted]} is free"
    return None


def _parts(task, node, now, policy, bandit) -> tuple:
    mine, preferred, avoided = _family(node.get("family")), policy.preferred(task), policy.avoided(task)
    fits = mine in preferred or bool(mine and avoided and not preferred and mine not in avoided)
    learnt = bandit.score(task.get("kind"), task.get("difficulty"), mine) if bandit else 0.0
    # x / (1 + x) keeps the order of the bandit's scores and stays below 1, the weight of an affinity match.
    return float(fits), learnt / (1 + learnt), max(0.0, _age(task, now) or 0.0) / policy.age_seconds


def score(task, node_info, now, policy, bandit=None) -> float:
    """How well this task suits this node: 1 for an affinity match, less than 1 for what the bandit learnt, and 1 for
    every `policy.age_seconds` it has waited. The first two stay below 2 together, so a task that has waited
    2 * age_seconds longer than another always comes before it."""
    return sum(_parts(task, node_info, now, policy, bandit))


def pick_task_for_node(open_tasks, node_info, online_nodes, now, policy, bandit=None) -> tuple:
    """(id of the task this node should take, why), or (None, why there is none). `open_tasks` are those this node may
    take: the caller has checked scope, dependencies and roles. The best score wins, then the older task."""
    tasks = _rows(open_tasks, "id")
    if not tasks:
        return None, "no open task"
    if not _up(node_info, now):
        return None, "this node is offline, unhealthy or cooling down"
    online, ready, held = _rows(online_nodes, "node"), [], []
    for t in tasks:
        why = held_for(t, node_info, online, now, policy)
        if why:
            held.append(f"{t.get('id')}: {why}")
        else:
            ready.append(t)
    if not ready:
        return None, "; ".join(held[:3]) + (f"; and {len(held) - 3} more" if len(held) > 3 else "")
    best = min(ready, key=lambda t: (-score(t, node_info, now, policy, bandit), -(_age(t, now) or 0),
                                     len(str(t.get("id"))), str(t.get("id"))))
    fits, learnt, _ = _parts(best, node_info, now, policy, bandit)
    age, wanted = _age(best, now), " or ".join(policy.preferred(best))
    why = "affinity match" if fits else f"no {wanted} node to wait for" if wanted else "no family preferred"
    return best.get("id"), (why + (f", bandit {learnt:.2f}" if bandit else "")
                            + (f", waited {max(0, age):.0f}s" if age is not None else ""))
