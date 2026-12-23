"""Which agent program, model, effort and number of local copies a task gets: (role, kind, difficulty) -> route.

Pure: no files, no processes, nothing else of Hamstercule's. The caller says what is installed, what is cooling
down and what the run's defaults are. A policy is a list of rules, the same in JSON (node.json) and TOML:

    [[routing.rules]]
    kind = "do"                         # match keys: role, kind, difficulty; left out or "*" matches anything
    difficulty = "hard"
    harness = ["claude", "codex"]       # one program, or several in order of preference
    model = "opus"                      # for the first program named (Claude Code if none is, as in [models])
    codex_model = "gpt-6"               # `<program>_model`: for that one, as in [models]
    effort = "high"
    copies = 2

The rule with the most match keys wins; of equals, the one declared first. What it leaves out comes from `defaults`.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

DIFFICULTIES = ("easy", "medium", "hard")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MATCH_KEYS = ("role", "kind", "difficulty")
# Model families of the programs whose family is not their own name (as in drive.HARNESSES).
FAMILIES = {"codex": "gpt", "agy": "gemini", "omp": "pi", "droid": "factory"}
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")


class RoutingError(ValueError):
    """A policy, or what a route was asked for with, that makes no sense."""


def _text(value, what) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RoutingError(f"{what} must be non-empty text, not {value!r}")
    return value.strip()


def _name(value, what) -> str:
    name = _text(value, what).lower()
    if not _NAME.fullmatch(name):
        raise RoutingError(f"{what}: {value!r} is not a name")
    return name


def _key(value, what) -> str | None:
    """A match key: a name, or None for anything (None or "*")."""
    return None if value is None or value == "*" else _name(value, what)


def _names(value, what) -> tuple:
    """Program names in the order given, each once; those of a set, which has no order, by the alphabet."""
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise RoutingError(f"{what} must be a list of names, not {value!r}")
    names = tuple(dict.fromkeys(_name(v, what) for v in value))
    return tuple(sorted(names)) if isinstance(value, (set, frozenset)) else names


def _table(value, what) -> Mapping:
    if not isinstance(value, Mapping):
        raise RoutingError(f"{what} must be a table, not {value!r}")
    return value


@dataclass(frozen=True)
class RouteRule:
    """What tasks it is for (None: any) and what they get (None, or no harness: not said here)."""
    role: str | None = None
    kind: str | None = None
    difficulty: str | None = None
    harness: tuple = ()             # programs in order of preference; one name will do
    model: str | None = None        # for the first of them, or Claude Code if none is named
    effort: str | None = None
    copies: int | None = None       # 0: none
    models: dict = field(default_factory=dict, hash=False)      # program -> its model (`<program>_model`)

    def __post_init__(self):
        put = lambda k, v: object.__setattr__(self, k, v)
        for k in MATCH_KEYS:
            put(k, _key(getattr(self, k), k))
        if self.difficulty not in (None, *DIFFICULTIES):
            raise RoutingError(f"difficulty must be one of {', '.join(DIFFICULTIES)}, not {self.difficulty!r}")
        if self.harness is None or self.harness == "*":
            put("harness", ())
        elif isinstance(self.harness, str):
            put("harness", (_name(self.harness, "harness"),))
        elif isinstance(self.harness, (list, tuple)):
            put("harness", _names(self.harness, "harness"))
        else:
            raise RoutingError(f"harness must be a name or a list of names, not {self.harness!r}")
        if self.model is not None:
            put("model", _text(self.model, "model"))
        put("models", {_name(h, "models"): _text(m, f"{h}_model") for h, m in _table(self.models, "models").items()})
        if self.effort is not None:
            put("effort", _text(self.effort, "effort").lower())
            if self.effort not in EFFORTS:
                raise RoutingError(f"effort must be one of {', '.join(EFFORTS)}, not {self.effort!r}")
        if self.copies is not None and (type(self.copies) is not int or self.copies < 0):
            raise RoutingError(f"copies must be a whole number of at least 0, not {self.copies!r}")

    @classmethod
    def from_dict(cls, data, where="rule") -> RouteRule:
        given, models = {}, {}
        for k, v in _table(data, where).items():
            if k in (*MATCH_KEYS, "harness", "model", "effort", "copies"):
                given[k] = v
            elif isinstance(k, str) and k.endswith("_model") and k != "_model":
                models[k.removesuffix("_model")] = v
            else:
                raise RoutingError(f"{where}: unknown key {k!r}")
        if isinstance(given.get("harness"), (list, tuple)) and not given["harness"]:
            raise RoutingError(f"{where}: harness is an empty list; leave it out for any program")
        try:
            return cls(**given, models=models)
        except RoutingError as e:
            raise RoutingError(f"{where}: {e}") from None

    def to_dict(self) -> dict:
        """The plain form, for JSON or TOML: from_dict gives an equal rule back."""
        out = {k: getattr(self, k) for k in (*MATCH_KEYS, "model", "effort", "copies") if getattr(self, k) is not None}
        if self.harness:
            out["harness"] = self.harness[0] if len(self.harness) == 1 else list(self.harness)
        return {**out, **{f"{h}_model": m for h, m in self.models.items()}}

    @property
    def specificity(self) -> int:
        return sum(getattr(self, k) is not None for k in MATCH_KEYS)

    def matches(self, role=None, kind=None, difficulty=None) -> bool:
        """A task that does not say its difficulty (role, kind) matches only rules that do not ask for one."""
        return self.role in (None, role) and self.kind in (None, kind) and self.difficulty in (None, difficulty)

    def model_for(self, harness) -> str | None:
        """The model this rule names for a program. One meant for another program is never passed on."""
        own = self.harness[0] if self.harness else "claude"
        return self.models.get(harness) or (self.model if harness == own else None)


@dataclass(frozen=True)
class RoutingPolicy:
    rules: tuple = ()

    def __post_init__(self):
        if not isinstance(self.rules, (list, tuple)) or not all(isinstance(r, RouteRule) for r in self.rules):
            raise RoutingError("rules must be a list of RouteRule")
        object.__setattr__(self, "rules", tuple(self.rules))

    @classmethod
    def from_dict(cls, data) -> RoutingPolicy:
        """The `routing` table of a node.json or config.toml: {"rules": [...]}. None or {}: no rules."""
        data = _table({} if data is None else data, "routing")
        for k in data:
            if k != "rules":
                raise RoutingError(f"routing: unknown key {k!r}")
        rules = data.get("rules", [])
        if not isinstance(rules, (list, tuple)):
            raise RoutingError(f"routing.rules must be a list, not {rules!r}")
        return cls(tuple(RouteRule.from_dict(r, f"routing.rules[{i}]") for i, r in enumerate(rules)))

    @classmethod
    def from_models(cls, data) -> RoutingPolicy:
        """The [models] table of a config.toml: a rule per role, and `default` for the others. An empty entry
        counts as none, as it does there."""
        rules = []
        for role, hint in _table({} if data is None else data, "models").items():
            where = f"models.{role}"
            for k in MATCH_KEYS:
                if k in _table(hint, where):
                    raise RoutingError(f"{where}: unknown key {k!r}")
            if hint:
                rules.append(RouteRule.from_dict({**hint, "role": None if role == "default" else role}, where))
        return cls(tuple(rules))

    def to_dict(self) -> dict:
        return {"rules": [r.to_dict() for r in self.rules]}

    def match(self, role=None, kind=None, difficulty=None) -> RouteRule | None:
        """The most specific rule for such a task, the first declared of equals."""
        return max((r for r in self.rules if r.matches(role, kind, difficulty)), key=lambda r: r.specificity,
                   default=None)


@dataclass(frozen=True)
class RouteDecision:
    """None for model, effort or copies: nobody said, so the program's (or the caller's) own default."""
    harness: str
    model: str | None = None
    effort: str | None = None
    copies: int | None = None
    matched_rule: RouteRule | None = None
    fallback_reason: str | None = None      # why it is not the first choice, or what could not be respected


def resolve_route(policy, task_meta, available_harnesses, harness_families=None, cooling_down=None,
                  avoid_family=None, defaults=None) -> RouteDecision:
    """The route of one task.

    policy: a RoutingPolicy, its plain form, or None. task_meta: a mapping; `role`, `kind` and `difficulty` are read.
    available_harnesses: the programs installed and enabled here, in the node's order of preference.
    harness_families: program -> model family, over FAMILIES; a program in neither is its own family.
    cooling_down: the programs to leave alone for now. avoid_family: the family (or families) not wanted.
    defaults: what the rule leaves out: a RouteRule or its plain form (a [models] entry is one), or a RoutingPolicy,
    of which the rule for this task counts.

    Programs are tried in the order the rule names them, then the defaults, then as available. One cooling down
    is taken only if all are; one of the avoided family only if no other family is left among the rest."""
    if not isinstance(policy, RoutingPolicy):
        policy = RoutingPolicy.from_dict(policy)
    meta = _table(task_meta, "task_meta")
    about = {k: _key(meta.get(k) or None, f"task_meta.{k}") for k in MATCH_KEYS}
    available = _names(available_harnesses, "available_harnesses")
    if not available:
        raise RoutingError("no agent program is available to route to")
    cooling = set(_names(() if cooling_down is None else cooling_down, "cooling_down"))
    said = _table({} if harness_families is None else harness_families, "harness_families")
    families = {**FAMILIES, **{_name(h, "harness_families"): _name(f, "harness_families") for h, f in said.items()}}
    avoid = () if not avoid_family else _names([avoid_family] if isinstance(avoid_family, str) else avoid_family,
                                               "avoid_family")
    if isinstance(defaults, RoutingPolicy):
        defaults = defaults.match(**about)
    elif defaults is not None and not isinstance(defaults, RouteRule):
        defaults = RouteRule.from_dict(defaults, "defaults")
    base = defaults or RouteRule()
    matched = policy.match(**about)
    rule = matched or RouteRule()

    family = lambda h: families.get(h, h)
    rested = [h for h in available if h not in cooling]
    pool = rested or available
    other = [h for h in pool if family(h) not in avoid]
    pool = other or pool
    order = list(dict.fromkeys((*rule.harness, *base.harness, *available)))
    at = next(i for i, h in enumerate(order) if h in pool)
    harness = order[at]

    why = [f"{h} is not available" if h not in available else
           f"{h} is cooling down" if rested and h in cooling else
           f"{h} is of the avoided family {family(h)}" for h in order[:at]]
    if not rested:
        why.append("every available program is cooling down")
    if not other:
        why.append(f"no eligible program outside the avoided family {', '.join(avoid)}")
    model = rule.model_for(harness)
    if at and rule.model and not model:
        why.append(f"model {rule.model} is not for {harness}")
    first = lambda a, b: b if a is None else a          # 0 copies is an answer too
    return RouteDecision(harness, first(model, base.model_for(harness)), first(rule.effort, base.effort),
                         first(rule.copies, base.copies), matched, "; ".join(why) or None)
