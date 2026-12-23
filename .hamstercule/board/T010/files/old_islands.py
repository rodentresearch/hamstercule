"""Opt-in island MAP-Elites archive and AdaEvolve improvement-signal bandit.

Pure, stdlib-only Layer 2 building blocks for adaptive quality-diversity search:
- IslandArchive: K named islands, each with a MAP-Elites behavioral niche map,
  per-island best/history/stagnation tracking, and max/min + min_delta semantics.
- ImprovementBandit: per-arm EMA improvement velocity tracker (usable for both
  island allocation and model-family routing) with deterministic UCB1 and seeded
  Beta/Normal Thompson sampling.
- select_slot_plan: coordinated island/model/parent planner supporting periodic
  controlled cross-island crossover without collapsing niche diversity.
- Lossless JSON-compatible to_dict()/from_dict() serialization with strict
  validation on load (rejecting NaN, inf, and bools in numeric/discrete fields).
"""
from __future__ import annotations

import copy
import math
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, NamedTuple, Sequence

SCHEMA_VERSION = 1
VALID_MODES = ("max", "min")
VALID_BANDIT_STRATEGIES = ("ucb1", "thompson", "thompson_beta", "thompson_normal")
VALID_PARENT_STRATEGIES = ("balanced", "best", "uniform")
VALID_THOMPSON_MODES = ("beta", "normal")

Descriptor = tuple[int | str, ...]


# --------------------------------------------------------------------------- validation helpers

def _require_finite_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strict_min: bool = False,
    strict_max: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows float") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_value is not None:
        if strict_min and not (num > min_value):
            raise ValueError(f"{name} must be > {min_value}, got {num}")
        if not strict_min and not (num >= min_value):
            raise ValueError(f"{name} must be >= {min_value}, got {num}")
    if max_value is not None:
        if strict_max and not (num < max_value):
            raise ValueError(f"{name} must be < {max_value}, got {num}")
        if not strict_max and not (num <= max_value):
            raise ValueError(f"{name} must be <= {max_value}, got {num}")
    return num


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_mode(mode: Any) -> str:
    if not isinstance(mode, str) or mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")
    return mode


def _validate_descriptor(descriptor: Any, name: str = "descriptor") -> Descriptor:
    if not isinstance(descriptor, (tuple, list)) or len(descriptor) == 0:
        raise ValueError(f"{name} must be a non-empty tuple or list of int/str values")
    out: list[int | str] = []
    for i, item in enumerate(descriptor):
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise ValueError(
                f"{name}[{i}] must be an int (non-bool) or str, got {type(item).__name__}"
            )
        out.append(item)
    return tuple(out)


def _validate_parent_ids(parent_ids: Any, name: str = "parent_ids") -> tuple[str, ...]:
    if not isinstance(parent_ids, (tuple, list)):
        raise ValueError(f"{name} must be a tuple or list of non-empty strings")
    out: list[str] = []
    for i, pid in enumerate(parent_ids):
        out.append(_require_nonempty_str(pid, f"{name}[{i}]"))
    return tuple(out)


def _validate_json_value(value: Any, name: str) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} contains non-finite float {value!r}")
        return value
    if isinstance(value, list):
        return [_validate_json_value(item, f"{name}[{i}]") for i, item in enumerate(value)]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"{name} keys must be strings, got {type(k).__name__}")
            result[k] = _validate_json_value(v, f"{name}.{k}")
        return result
    raise ValueError(f"{name} contains non-JSON-compatible value of type {type(value).__name__}")


def _validate_metadata(metadata: Any, name: str = "metadata") -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise ValueError(f"{name} must be a mapping, got {type(metadata).__name__}")
    raw = dict(metadata)
    return _validate_json_value(raw, name)


def _check_dict_keys(data: Any, required: set[str], optional: set[str], label: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a dict, got {type(data).__name__}")
    keys = set(data.keys())
    missing = required - keys
    if missing:
        raise ValueError(f"{label} missing required keys: {sorted(missing)}")
    extra = keys - (required | optional)
    if extra:
        raise ValueError(f"{label} contains unknown keys: {sorted(extra)}")
    return data


# --------------------------------------------------------------------------- score helpers

def directional_delta(score: float, incumbent: float, mode: str) -> float:
    """Signed directional improvement of `score` over `incumbent` (positive is better)."""
    mode = _validate_mode(mode)
    s = _require_finite_float(score, "score")
    inc = _require_finite_float(incumbent, "incumbent")
    delta = (s - inc) if mode == "max" else (inc - s)
    if not math.isfinite(delta):
        raise ValueError("directional delta overflowed float")
    return delta


def is_better(score: float, incumbent: float | None, mode: str, min_delta: float = 0.0) -> bool:
    """True if `score` beats `incumbent` by strictly more than `min_delta` in `mode`."""
    mode = _validate_mode(mode)
    s = _require_finite_float(score, "score")
    floor = _require_finite_float(min_delta, "min_delta", min_value=0.0)
    if incumbent is None:
        return True
    inc = _require_finite_float(incumbent, "incumbent")
    return (s > inc + floor) if mode == "max" else (s < inc - floor)


def normalized_improvement(
    score: float,
    incumbent: float | None,
    mode: str,
    *,
    min_delta: float = 0.0,
    scale_floor: float = 1.0,
) -> float:
    """Non-negative normalized gain above `incumbent`, zeroed below `min_delta`."""
    mode = _validate_mode(mode)
    s = _require_finite_float(score, "score")
    floor = _require_finite_float(min_delta, "min_delta", min_value=0.0)
    sf = _require_finite_float(scale_floor, "scale_floor", min_value=0.0, strict_min=True)
    if incumbent is None:
        return 0.0
    inc = _require_finite_float(incumbent, "incumbent")
    delta = (s - inc) if mode == "max" else (inc - s)
    if not math.isfinite(delta):
        raise ValueError("improvement delta overflowed float")
    if delta <= floor:
        return 0.0
    return delta / max(abs(inc), sf)


# --------------------------------------------------------------------------- archive data types

@dataclass(frozen=True)
class Candidate:
    """An evaluated candidate stored in an island's MAP-Elites niche map or history."""

    candidate_id: str
    score: float
    descriptor: Descriptor
    island: str
    parent_ids: tuple[str, ...] = ()
    model_family: str | None = None
    step: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_id", _require_nonempty_str(self.candidate_id, "candidate_id"))
        object.__setattr__(self, "score", _require_finite_float(self.score, "score"))
        object.__setattr__(self, "descriptor", _validate_descriptor(self.descriptor, "descriptor"))
        object.__setattr__(self, "island", _require_nonempty_str(self.island, "island"))
        object.__setattr__(self, "parent_ids", _validate_parent_ids(self.parent_ids, "parent_ids"))
        if self.model_family is not None:
            object.__setattr__(self, "model_family", _require_nonempty_str(self.model_family, "model_family"))
        object.__setattr__(self, "step", _require_int(self.step, "step", min_value=0))
        object.__setattr__(self, "metadata", copy.deepcopy(_validate_metadata(self.metadata, "metadata")))

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "score": self.score,
            "descriptor": list(self.descriptor),
            "island": self.island,
            "parent_ids": list(self.parent_ids),
            "model_family": self.model_family,
            "step": self.step,
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Candidate:
        d = _check_dict_keys(
            data,
            required={"candidate_id", "score", "descriptor", "island", "parent_ids", "model_family", "step", "metadata"},
            optional=set(),
            label="Candidate",
        )
        return cls(
            candidate_id=d["candidate_id"],
            score=d["score"],
            descriptor=d["descriptor"],
            island=d["island"],
            parent_ids=d["parent_ids"],
            model_family=d["model_family"],
            step=d["step"],
            metadata=d["metadata"],
        )


@dataclass(frozen=True)
class AddResult:
    """Outcome of recording an evaluated candidate into an IslandArchive."""

    candidate: Candidate
    niche_updated: bool
    niche_created: bool
    niche_delta: float
    island_improved: bool
    island_delta: float
    prev_island_best_score: float | None
    global_improved: bool
    global_delta: float
    prev_global_best_score: float | None


class SlotPlan(NamedTuple):
    """Planned assignment for one evaluation slot."""

    island: str
    parent_ids: tuple[str, ...]
    model_family: str | None
    is_migration: bool


@dataclass
class IslandState:
    """State of one island: MAP-Elites niche map plus best/history/stagnation."""

    name: str
    niches: dict[Descriptor, Candidate] = field(default_factory=dict)
    best: Candidate | None = None
    history: list[Candidate] = field(default_factory=list)
    evaluations: int = 0
    stagnation: int = 0

    def __post_init__(self) -> None:
        self.name = _require_nonempty_str(self.name, "island name")
        self.evaluations = _require_int(self.evaluations, "evaluations", min_value=0)
        self.stagnation = _require_int(self.stagnation, "stagnation", min_value=0)

    def to_dict(self) -> dict[str, Any]:
        # Deterministic ordering by JSON-safe type-tagged descriptor sort key.
        ordered_niches = sorted(
            self.niches.items(),
            key=lambda kv: tuple((0, v) if isinstance(v, int) else (1, v) for v in kv[0]),
        )
        return {
            "name": self.name,
            "niches": [
                {"descriptor": list(desc), "candidate": cand.to_dict()}
                for desc, cand in ordered_niches
            ],
            "best": self.best.to_dict() if self.best is not None else None,
            "history": [cand.to_dict() for cand in self.history],
            "evaluations": self.evaluations,
            "stagnation": self.stagnation,
        }

    @classmethod
    def from_dict(cls, data: Any) -> IslandState:
        d = _check_dict_keys(
            data,
            required={"name", "niches", "best", "history", "evaluations", "stagnation"},
            optional=set(),
            label="IslandState",
        )
        name = _require_nonempty_str(d["name"], "island.name")
        raw_niches = d["niches"]
        if not isinstance(raw_niches, list):
            raise ValueError("island.niches must be a list")
        niches: dict[Descriptor, Candidate] = {}
        for i, item in enumerate(raw_niches):
            entry = _check_dict_keys(
                item,
                required={"descriptor", "candidate"},
                optional=set(),
                label=f"island.niches[{i}]",
            )
            desc = _validate_descriptor(entry["descriptor"], f"island.niches[{i}].descriptor")
            if desc in niches:
                raise ValueError(f"duplicate niche descriptor {desc!r} in island {name!r}")
            cand = Candidate.from_dict(entry["candidate"])
            if cand.island != name:
                raise ValueError(
                    f"niche candidate island {cand.island!r} does not match island {name!r}"
                )
            if cand.descriptor != desc:
                raise ValueError(
                    f"niche candidate descriptor {cand.descriptor!r} does not match key {desc!r}"
                )
            niches[desc] = cand

        raw_best = d["best"]
        best: Candidate | None = None
        if raw_best is not None:
            best = Candidate.from_dict(raw_best)
            if best.island != name:
                raise ValueError(
                    f"best candidate island {best.island!r} does not match island {name!r}"
                )
        elif niches:
            raise ValueError(f"island {name!r} has populated niches but best is None")

        raw_history = d["history"]
        if not isinstance(raw_history, list):
            raise ValueError("island.history must be a list")
        history: list[Candidate] = []
        for i, item in enumerate(raw_history):
            cand = Candidate.from_dict(item)
            if cand.island != name:
                raise ValueError(
                    f"history[{i}] island {cand.island!r} does not match island {name!r}"
                )
            history.append(cand)

        evaluations = _require_int(d["evaluations"], "island.evaluations", min_value=0)
        stagnation = _require_int(d["stagnation"], "island.stagnation", min_value=0)
        if evaluations < len(history):
            raise ValueError(
                f"island {name!r} evaluations ({evaluations}) < history length ({len(history)})"
            )
        if stagnation > evaluations:
            raise ValueError(
                f"island {name!r} stagnation ({stagnation}) > evaluations ({evaluations})"
            )
        return cls(
            name=name,
            niches=niches,
            best=best,
            history=history,
            evaluations=evaluations,
            stagnation=stagnation,
        )


# --------------------------------------------------------------------------- IslandArchive

class IslandArchive:
    """Multi-island MAP-Elites quality-diversity archive supporting max/min modes."""

    def __init__(
        self,
        islands: Sequence[str],
        *,
        mode: str = "max",
        min_delta: float = 0.0,
        baseline: float | None = None,
        max_history: int | None = None,
    ) -> None:
        if not isinstance(islands, (list, tuple)) or len(islands) == 0:
            raise ValueError("islands must be a non-empty sequence of unique island names")
        self._mode = _validate_mode(mode)
        self._min_delta = _require_finite_float(min_delta, "min_delta", min_value=0.0)
        self._baseline = (
            None if baseline is None else _require_finite_float(baseline, "baseline")
        )
        self._max_history = (
            None if max_history is None else _require_int(max_history, "max_history", min_value=1)
        )
        self._step = 0
        self._islands: dict[str, IslandState] = {}
        for i, name in enumerate(islands):
            valid = _require_nonempty_str(name, f"islands[{i}]")
            if valid in self._islands:
                raise ValueError(f"duplicate island name: {valid!r}")
            self._islands[valid] = IslandState(name=valid)

    @classmethod
    def with_count(
        cls,
        count: int,
        *,
        prefix: str = "island",
        mode: str = "max",
        min_delta: float = 0.0,
        baseline: float | None = None,
        max_history: int | None = None,
    ) -> IslandArchive:
        k = _require_int(count, "count", min_value=1)
        pref = _require_nonempty_str(prefix, "prefix")
        return cls(
            [f"{pref}_{i}" for i in range(k)],
            mode=mode,
            min_delta=min_delta,
            baseline=baseline,
            max_history=max_history,
        )

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def min_delta(self) -> float:
        return self._min_delta

    @property
    def baseline(self) -> float | None:
        return self._baseline

    @property
    def max_history(self) -> int | None:
        return self._max_history

    @property
    def step(self) -> int:
        return self._step

    @property
    def island_names(self) -> tuple[str, ...]:
        return tuple(self._islands.keys())

    def _get_island(self, name: str) -> IslandState:
        if not isinstance(name, str) or name not in self._islands:
            raise ValueError(f"unknown island: {name!r}")
        return self._islands[name]

    def island(self, name: str) -> IslandState:
        return self._get_island(name)

    def _rank_key(self, cand: Candidate) -> tuple[float, int, str]:
        primary = -cand.score if self._mode == "max" else cand.score
        return (primary, cand.step, cand.candidate_id)

    def elites(self, island: str | None = None) -> list[Candidate]:
        """Occupied niche elites for one island (or all islands), sorted best-first."""
        if island is not None:
            pool = list(self._get_island(island).niches.values())
        else:
            pool = [c for st in self._islands.values() for c in st.niches.values()]
        return sorted(pool, key=self._rank_key)

    def best(self, island: str | None = None) -> Candidate | None:
        """Best candidate in one island or across all islands."""
        if island is not None:
            return self._get_island(island).best
        bests = [st.best for st in self._islands.values() if st.best is not None]
        if not bests:
            return None
        return min(bests, key=self._rank_key)

    def niche_count(self, island: str | None = None) -> int:
        if island is not None:
            return len(self._get_island(island).niches)
        return sum(len(st.niches) for st in self._islands.values())

    def history(self, island: str) -> tuple[Candidate, ...]:
        return tuple(self._get_island(island).history)

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        """Look up a candidate by id across niche elites and histories."""
        cid = _require_nonempty_str(candidate_id, "candidate_id")
        for st in self._islands.values():
            for cand in st.niches.values():
                if cand.candidate_id == cid:
                    return cand
        for st in self._islands.values():
            for cand in reversed(st.history):
                if cand.candidate_id == cid:
                    return cand
        return None

    def add(
        self,
        island: str,
        candidate_id: str,
        score: float,
        descriptor: Sequence[int | str],
        *,
        parent_ids: Sequence[str] = (),
        model_family: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AddResult:
        """Record an evaluated candidate in `island`, updating its MAP-Elites niche & best."""
        st = self._get_island(island)
        validated_score = _require_finite_float(score, "score")
        validated_desc = _validate_descriptor(descriptor, "descriptor")
        validated_parents = _validate_parent_ids(parent_ids, "parent_ids")
        validated_meta = _validate_metadata(metadata, "metadata")

        prev_global = self.best()
        prev_global_score = prev_global.score if prev_global is not None else self._baseline
        prev_island = st.best
        prev_island_score = prev_island.score if prev_island is not None else self._baseline

        # Compute all updates before mutating state so add() is atomic on overflow/error.
        prev_niche = st.niches.get(validated_desc)
        niche_created = prev_niche is None
        if prev_niche is None:
            niche_updated = True
            niche_delta = 0.0
        elif is_better(validated_score, prev_niche.score, self._mode, self._min_delta):
            niche_updated = True
            niche_delta = directional_delta(validated_score, prev_niche.score, self._mode)
        else:
            niche_updated = False
            niche_delta = 0.0

        if prev_island is None:
            island_improved = True
            if self._baseline is not None and is_better(
                validated_score, self._baseline, self._mode, self._min_delta
            ):
                island_delta = directional_delta(validated_score, self._baseline, self._mode)
            else:
                island_delta = 0.0
        elif is_better(validated_score, prev_island.score, self._mode, self._min_delta):
            island_improved = True
            island_delta = directional_delta(validated_score, prev_island.score, self._mode)
        else:
            island_improved = False
            island_delta = 0.0

        if prev_global is None:
            global_improved = True
            if self._baseline is not None and is_better(
                validated_score, self._baseline, self._mode, self._min_delta
            ):
                global_delta = directional_delta(validated_score, self._baseline, self._mode)
            else:
                global_delta = 0.0
        elif is_better(validated_score, prev_global.score, self._mode, self._min_delta):
            global_improved = True
            global_delta = directional_delta(validated_score, prev_global.score, self._mode)
        else:
            global_improved = False
            global_delta = 0.0

        # Candidate() validates the id and model family, so build it before touching any counter.
        cand = Candidate(
            candidate_id=candidate_id,
            score=validated_score,
            descriptor=validated_desc,
            island=st.name,
            parent_ids=validated_parents,
            model_family=model_family,
            step=self._step + 1,
            metadata=validated_meta,
        )

        self._step = cand.step
        st.evaluations += 1
        st.history.append(cand)
        if self._max_history is not None and len(st.history) > self._max_history:
            del st.history[:-self._max_history]
        if niche_updated:
            st.niches[validated_desc] = cand
        if island_improved:
            st.best = cand
            st.stagnation = 0
        else:
            st.stagnation += 1

        return AddResult(
            candidate=cand,
            niche_updated=niche_updated,
            niche_created=niche_created,
            niche_delta=niche_delta,
            island_improved=island_improved,
            island_delta=island_delta,
            prev_island_best_score=prev_island_score,
            global_improved=global_improved,
            global_delta=global_delta,
            prev_global_best_score=prev_global_score,
        )

    def sample_parents(
        self,
        island: str,
        count: int = 1,
        *,
        strategy: str = "balanced",
        rng: random.Random | None = None,
        seed: int | None = None,
        exclude_ids: Sequence[str] = (),
        rank_exponent: float = 1.0,
    ) -> list[Candidate]:
        """Sample up to `count` distinct parent elites from `island`'s MAP-Elites archive."""
        _ = self._get_island(island)
        want = _require_int(count, "count", min_value=0)
        if strategy not in VALID_PARENT_STRATEGIES:
            raise ValueError(f"strategy must be one of {VALID_PARENT_STRATEGIES}, got {strategy!r}")
        exp = _require_finite_float(rank_exponent, "rank_exponent", min_value=0.0)
        if rng is not None and seed is not None:
            raise ValueError("pass either rng or seed, not both")
        if seed is not None:
            _require_int(seed, "seed")

        excluded = set(exclude_ids)
        pool = [c for c in self.elites(island) if c.candidate_id not in excluded]
        if not pool or want == 0:
            return []
        take = min(want, len(pool))
        if strategy == "best":
            return pool[:take]

        local_rng = rng if rng is not None else (random.Random(seed) if seed is not None else random.Random())
        if strategy == "uniform":
            return local_rng.sample(pool, take)

        # Balanced (ShinkaEvolve rank-weighted) sampling without replacement.
        remaining = list(pool)
        weights = [1.0 / ((rank + 1) ** exp) for rank in range(len(remaining))]
        chosen: list[Candidate] = []
        for _ in range(take):
            total = sum(weights)
            r = local_rng.random() * total
            acc = 0.0
            pick = len(remaining) - 1
            for idx, w in enumerate(weights):
                acc += w
                if r <= acc:
                    pick = idx
                    break
            chosen.append(remaining.pop(pick))
            weights.pop(pick)
        return chosen

    def migrate_elite(
        self,
        source_island: str,
        target_island: str,
        *,
        candidate_id: str | None = None,
        prefer_novel_niche: bool = True,
        rng: random.Random | None = None,
        seed: int | None = None,
    ) -> AddResult | None:
        """Migrate one elite from `source_island` into `target_island`'s matching niche.

        Only touches the migrant's single behavioral niche (respecting mode and min_delta),
        so migration cannot wipe out unrelated niches in `target_island`.
        """
        src = self._get_island(source_island)
        dst = self._get_island(target_island)
        if src.name == dst.name:
            raise ValueError("source_island and target_island must be distinct")
        if rng is not None and seed is not None:
            raise ValueError("pass either rng or seed, not both")
        if seed is not None:
            _require_int(seed, "seed")

        dst_ids = {c.candidate_id for c in dst.niches.values()}
        if candidate_id is not None:
            cid = _require_nonempty_str(candidate_id, "candidate_id")
            migrant = next((c for c in src.niches.values() if c.candidate_id == cid), None)
            if migrant is None:
                raise ValueError(f"candidate {cid!r} is not an elite of island {src.name!r}")
        else:
            candidates = [c for c in self.elites(src.name) if c.candidate_id not in dst_ids]
            if not candidates:
                return None
            if prefer_novel_niche:
                novel = [c for c in candidates if c.descriptor not in dst.niches]
                if novel:
                    candidates = novel
            if rng is None and seed is None:
                migrant = candidates[0]
            else:
                local_rng = rng if rng is not None else random.Random(seed)
                weights = [1.0 / (rank + 1) for rank in range(len(candidates))]
                total = sum(weights)
                r = local_rng.random() * total
                acc = 0.0
                migrant = candidates[-1]
                for cand, w in zip(candidates, weights):
                    acc += w
                    if r <= acc:
                        migrant = cand
                        break

        meta = copy.deepcopy(migrant.metadata)
        meta["migrated_from"] = src.name
        return self.add(
            dst.name,
            migrant.candidate_id,
            migrant.score,
            migrant.descriptor,
            parent_ids=migrant.parent_ids,
            model_family=migrant.model_family,
            metadata=meta,
        )

    def summary(self) -> dict[str, Any]:
        gbest = self.best()
        return {
            "mode": self._mode,
            "min_delta": self._min_delta,
            "step": self._step,
            "global_best_id": gbest.candidate_id if gbest is not None else None,
            "global_best_score": gbest.score if gbest is not None else None,
            "islands": {
                name: {
                    "niches": len(st.niches),
                    "evaluations": st.evaluations,
                    "stagnation": st.stagnation,
                    "best_id": st.best.candidate_id if st.best is not None else None,
                    "best_score": st.best.score if st.best is not None else None,
                }
                for name, st in self._islands.items()
            },
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "mode": self._mode,
            "min_delta": self._min_delta,
            "baseline": self._baseline,
            "max_history": self._max_history,
            "step": self._step,
            "islands": [st.to_dict() for st in self._islands.values()],
        }

    @classmethod
    def from_dict(cls, data: Any) -> IslandArchive:
        d = _check_dict_keys(
            data,
            required={"version", "mode", "min_delta", "baseline", "max_history", "step", "islands"},
            optional=set(),
            label="IslandArchive",
        )
        version = _require_int(d["version"], "version", min_value=1)
        if version != SCHEMA_VERSION:
            raise ValueError(f"unsupported IslandArchive schema version: {version}")
        mode = _validate_mode(d["mode"])
        min_delta = _require_finite_float(d["min_delta"], "min_delta", min_value=0.0)
        baseline = (
            None if d["baseline"] is None else _require_finite_float(d["baseline"], "baseline")
        )
        max_history = (
            None
            if d["max_history"] is None
            else _require_int(d["max_history"], "max_history", min_value=1)
        )
        step = _require_int(d["step"], "step", min_value=0)
        raw_islands = d["islands"]
        if not isinstance(raw_islands, list) or len(raw_islands) == 0:
            raise ValueError("islands must be a non-empty list")

        states = [IslandState.from_dict(item) for item in raw_islands]
        names = [st.name for st in states]
        archive = cls(
            names,
            mode=mode,
            min_delta=min_delta,
            baseline=baseline,
            max_history=max_history,
        )
        total_evals = 0
        for st in states:
            if max_history is not None and len(st.history) > max_history:
                raise ValueError(
                    f"island {st.name!r} history length ({len(st.history)}) exceeds max_history ({max_history})"
                )
            total_evals += st.evaluations
            for cand in (*st.niches.values(), *st.history, *([st.best] if st.best else [])):
                if cand.step > step:
                    raise ValueError(f"candidate {cand.candidate_id!r} step ({cand.step}) > archive step ({step})")
            for cand in st.niches.values():
                if is_better(cand.score, st.best.score, mode, min_delta):
                    raise ValueError(f"island {st.name!r} best is beaten by its own elite {cand.candidate_id!r}")
            archive._islands[st.name] = st
        if step < total_evals:
            raise ValueError(f"archive step ({step}) < total island evaluations ({total_evals})")
        archive._step = step
        return archive

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, IslandArchive):
            return NotImplemented
        return self.to_dict() == other.to_dict()


# --------------------------------------------------------------------------- ImprovementBandit

@dataclass
class ArmStats:
    """Tracked improvement-velocity statistics for one bandit arm."""

    name: str
    attempts: int = 0
    successes: int = 0
    ema_velocity: float = 0.0
    ema_sq_velocity: float = 0.0
    total_gain: float = 0.0
    last_gain: float = 0.0
    beta_alpha: float = 1.0
    beta_beta: float = 1.0

    def __post_init__(self) -> None:
        self.name = _require_nonempty_str(self.name, "arm.name")
        self.attempts = _require_int(self.attempts, "arm.attempts", min_value=0)
        self.successes = _require_int(self.successes, "arm.successes", min_value=0)
        if self.successes > self.attempts:
            raise ValueError(f"arm {self.name!r} successes ({self.successes}) > attempts ({self.attempts})")
        self.ema_velocity = _require_finite_float(self.ema_velocity, "arm.ema_velocity", min_value=0.0)
        self.ema_sq_velocity = _require_finite_float(self.ema_sq_velocity, "arm.ema_sq_velocity", min_value=0.0)
        self.total_gain = _require_finite_float(self.total_gain, "arm.total_gain", min_value=0.0)
        self.last_gain = _require_finite_float(self.last_gain, "arm.last_gain", min_value=0.0)
        self.beta_alpha = _require_finite_float(
            self.beta_alpha, "arm.beta_alpha", min_value=0.0, strict_min=True
        )
        self.beta_beta = _require_finite_float(
            self.beta_beta, "arm.beta_beta", min_value=0.0, strict_min=True
        )
        if self.attempts == 0 and (
            self.ema_velocity != 0.0
            or self.ema_sq_velocity != 0.0
            or self.total_gain != 0.0
            or self.last_gain != 0.0
        ):
            raise ValueError(f"arm {self.name!r} has 0 attempts but non-zero velocity/gain stats")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "attempts": self.attempts,
            "successes": self.successes,
            "ema_velocity": self.ema_velocity,
            "ema_sq_velocity": self.ema_sq_velocity,
            "total_gain": self.total_gain,
            "last_gain": self.last_gain,
            "beta_alpha": self.beta_alpha,
            "beta_beta": self.beta_beta,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ArmStats:
        d = _check_dict_keys(
            data,
            required={
                "name",
                "attempts",
                "successes",
                "ema_velocity",
                "ema_sq_velocity",
                "total_gain",
                "last_gain",
                "beta_alpha",
                "beta_beta",
            },
            optional=set(),
            label="ArmStats",
        )
        return cls(**d)


class ImprovementBandit:
    """AdaEvolve-style improvement-velocity bandit with UCB1 and Beta/Normal Thompson sampling.

    Tracks an exponential moving average (EMA) of normalized positive gains above
    incumbent plus attempt counts per arm. Suitable for both island compute routing
    and model-family routing.
    """

    def __init__(
        self,
        arms: Sequence[str],
        *,
        alpha: float = 0.3,
        exploration_c: float = math.sqrt(2.0),
        prior_alpha: float = 1.0,
        prior_beta: float = 1.0,
        beta_decay: float = 1.0,
        scale_floor: float = 1.0,
        seed: int | None = None,
    ) -> None:
        if not isinstance(arms, (list, tuple)) or len(arms) == 0:
            raise ValueError("arms must be a non-empty sequence of unique arm names")
        self._alpha = _require_finite_float(alpha, "alpha", min_value=0.0, max_value=1.0, strict_min=True)
        self._exploration_c = _require_finite_float(exploration_c, "exploration_c", min_value=0.0)
        self._prior_alpha = _require_finite_float(
            prior_alpha, "prior_alpha", min_value=0.0, strict_min=True
        )
        self._prior_beta = _require_finite_float(
            prior_beta, "prior_beta", min_value=0.0, strict_min=True
        )
        self._beta_decay = _require_finite_float(
            beta_decay, "beta_decay", min_value=0.0, max_value=1.0, strict_min=True
        )
        self._scale_floor = _require_finite_float(
            scale_floor, "scale_floor", min_value=0.0, strict_min=True
        )
        self._seed = None if seed is None else _require_int(seed, "seed")
        self._thompson_draws = 0
        self._arms: dict[str, ArmStats] = {}
        for i, name in enumerate(arms):
            valid = _require_nonempty_str(name, f"arms[{i}]")
            if valid in self._arms:
                raise ValueError(f"duplicate arm name: {valid!r}")
            self._arms[valid] = ArmStats(
                name=valid,
                beta_alpha=self._prior_alpha,
                beta_beta=self._prior_beta,
            )

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def exploration_c(self) -> float:
        return self._exploration_c

    @property
    def prior_alpha(self) -> float:
        return self._prior_alpha

    @property
    def prior_beta(self) -> float:
        return self._prior_beta

    @property
    def beta_decay(self) -> float:
        return self._beta_decay

    @property
    def scale_floor(self) -> float:
        return self._scale_floor

    @property
    def seed(self) -> int | None:
        return self._seed

    @property
    def arm_names(self) -> tuple[str, ...]:
        return tuple(self._arms.keys())

    @property
    def total_attempts(self) -> int:
        return sum(st.attempts for st in self._arms.values())

    def add_arm(self, name: str) -> None:
        valid = _require_nonempty_str(name, "arm name")
        if valid in self._arms:
            raise ValueError(f"duplicate arm name: {valid!r}")
        self._arms[valid] = ArmStats(
            name=valid,
            beta_alpha=self._prior_alpha,
            beta_beta=self._prior_beta,
        )

    def _get_arm(self, name: str) -> ArmStats:
        if not isinstance(name, str) or name not in self._arms:
            raise ValueError(f"unknown arm: {name!r}")
        return self._arms[name]

    def stats(self, arm: str) -> ArmStats:
        return copy.copy(self._get_arm(arm))

    def _resolve_arms(self, arms: Sequence[str] | None) -> list[ArmStats]:
        if arms is None:
            return list(self._arms.values())
        if not isinstance(arms, (list, tuple)) or len(arms) == 0:
            raise ValueError("arms filter must be a non-empty sequence")
        seen: set[str] = set()
        resolved: list[ArmStats] = []
        for name in arms:
            st = self._get_arm(name)
            if st.name not in seen:
                seen.add(st.name)
                resolved.append(st)
        return resolved

    def update(
        self,
        arm: str,
        improvement: float,
        *,
        incumbent: float | None = None,
        scale: float | None = None,
        min_delta: float = 0.0,
    ) -> float:
        """Record one attempt for `arm` with directional gain `improvement`.

        Non-positive gains or gains at/below `min_delta` contribute 0.0 velocity.
        Returns the normalized positive gain incorporated into the arm's EMA.
        """
        st = self._get_arm(arm)
        raw = _require_finite_float(improvement, "improvement")
        floor = _require_finite_float(min_delta, "min_delta", min_value=0.0)
        if scale is not None and incumbent is not None:
            raise ValueError("pass either scale or incumbent, not both")

        if scale is not None:
            denom = _require_finite_float(scale, "scale", min_value=0.0, strict_min=True)
        elif incumbent is not None:
            inc = _require_finite_float(incumbent, "incumbent")
            denom = max(abs(inc), self._scale_floor)
        else:
            denom = 1.0

        positive = raw if raw > floor else 0.0
        norm_gain = positive / denom
        norm_sq = norm_gain * norm_gain
        new_total = st.total_gain + norm_gain
        if not (math.isfinite(norm_gain) and math.isfinite(norm_sq) and math.isfinite(new_total)):
            raise ValueError("normalized gain overflowed float")

        # Update EMA of normalized positive velocity (unbiased on first sample).
        if st.attempts == 0:
            st.ema_velocity = norm_gain
            st.ema_sq_velocity = norm_sq
        else:
            a = self._alpha
            st.ema_velocity = (1.0 - a) * st.ema_velocity + a * norm_gain
            st.ema_sq_velocity = (1.0 - a) * st.ema_sq_velocity + a * norm_sq

        st.attempts += 1
        if norm_gain > 0.0:
            st.successes += 1
        st.total_gain = new_total
        st.last_gain = norm_gain

        # Smooth monotone map [0, inf) -> [0, 1) for Beta posterior update.
        bounded_r = norm_gain / (1.0 + norm_gain)
        if self._beta_decay < 1.0:
            st.beta_alpha = (
                self._prior_alpha + self._beta_decay * (st.beta_alpha - self._prior_alpha) + bounded_r
            )
            st.beta_beta = (
                self._prior_beta
                + self._beta_decay * (st.beta_beta - self._prior_beta)
                + (1.0 - bounded_r)
            )
        else:
            st.beta_alpha += bounded_r
            st.beta_beta += 1.0 - bounded_r

        return norm_gain

    def record_evaluation(
        self,
        arm: str,
        score: float,
        incumbent: float | None,
        *,
        mode: str = "max",
        min_delta: float = 0.0,
    ) -> float:
        """Compute normalized positive improvement over `incumbent` and update `arm`."""
        gain = normalized_improvement(
            score,
            incumbent,
            mode,
            min_delta=min_delta,
            scale_floor=self._scale_floor,
        )
        return self.update(arm, gain)

    def ucb1_scores(self, arms: Sequence[str] | None = None) -> dict[str, float]:
        """Deterministic scale-invariant UCB1 scores (math.inf for untried arms)."""
        pool = self._resolve_arms(arms)
        if any(st.attempts == 0 for st in pool):
            return {
                st.name: (math.inf if st.attempts == 0 else st.ema_velocity)
                for st in pool
            }

        total = sum(st.attempts for st in pool)
        max_ema = max(st.ema_velocity for st in pool)
        log_total = math.log(total) if total > 1 else 0.0
        scores: dict[str, float] = {}
        for st in pool:
            exploit = (st.ema_velocity / max_ema) if max_ema > 0.0 else 0.0
            explore = self._exploration_c * math.sqrt(log_total / st.attempts)
            scores[st.name] = exploit + explore
        return scores

    def select_ucb1(self, arms: Sequence[str] | None = None) -> str:
        """Deterministically pick the highest-UCB1 arm, exploring untried arms first."""
        pool = self._resolve_arms(arms)
        for st in pool:
            if st.attempts == 0:
                return st.name
        scores = self.ucb1_scores([st.name for st in pool])
        # max() over ordered pool preserves deterministic registration-order tie breaking.
        return max(pool, key=lambda st: scores[st.name]).name

    def _thompson_rng(self, rng: random.Random | None, seed: int | None) -> random.Random:
        if rng is not None and seed is not None:
            raise ValueError("pass either rng or seed, not both")
        if rng is not None:
            return rng
        if seed is not None:
            _require_int(seed, "seed")
            return random.Random(seed)
        if self._seed is not None:
            draw_rng = random.Random(f"{self._seed}:{self._thompson_draws}")
            self._thompson_draws += 1
            return draw_rng
        return random.Random()

    def select_thompson(
        self,
        *,
        mode: str = "beta",
        arms: Sequence[str] | None = None,
        rng: random.Random | None = None,
        seed: int | None = None,
        explore_untried: bool = True,
    ) -> str:
        """Select an arm via seeded Beta or Normal Thompson sampling.

        Beta rewards are g / (1 + g) of the normalized gain, so gains far below 1 barely separate arms:
        pass `scale` to update() to bring them near 1, or use "normal" or UCB1, which rescale by the best arm.
        """
        if not isinstance(mode, str) or mode not in VALID_THOMPSON_MODES:
            raise ValueError(f"mode must be one of {VALID_THOMPSON_MODES}, got {mode!r}")
        if not isinstance(explore_untried, bool):
            raise ValueError("explore_untried must be a bool")

        pool = self._resolve_arms(arms)
        if explore_untried:
            for st in pool:
                if st.attempts == 0:
                    return st.name

        local_rng = self._thompson_rng(rng, seed)
        if mode == "beta":
            draws = {st.name: local_rng.betavariate(st.beta_alpha, st.beta_beta) for st in pool}
            return max(pool, key=lambda st: draws[st.name]).name

        # Normal Thompson sampling using EMA velocity mean and empirical+prior variance.
        max_ema = max((st.ema_velocity for st in pool), default=0.0)
        scale = max_ema if max_ema > 0.0 else 1.0
        prior_var = (0.5 * scale) ** 2
        draws = {}
        for st in pool:
            obs_var = max(0.0, st.ema_sq_velocity - st.ema_velocity * st.ema_velocity)
            post_std = math.sqrt((obs_var + prior_var) / (st.attempts + 1))
            draws[st.name] = local_rng.gauss(st.ema_velocity, post_std)
        return max(pool, key=lambda st: draws[st.name]).name

    def select(
        self,
        strategy: str = "ucb1",
        *,
        arms: Sequence[str] | None = None,
        rng: random.Random | None = None,
        seed: int | None = None,
        explore_untried: bool = True,
    ) -> str:
        """Unified arm selector supporting 'ucb1', 'thompson_beta', and 'thompson_normal'."""
        if strategy not in VALID_BANDIT_STRATEGIES:
            raise ValueError(
                f"strategy must be one of {VALID_BANDIT_STRATEGIES}, got {strategy!r}"
            )
        if strategy == "ucb1":
            return self.select_ucb1(arms=arms)
        tmode = "normal" if strategy == "thompson_normal" else "beta"
        return self.select_thompson(
            mode=tmode,
            arms=arms,
            rng=rng,
            seed=seed,
            explore_untried=explore_untried,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "alpha": self._alpha,
            "exploration_c": self._exploration_c,
            "prior_alpha": self._prior_alpha,
            "prior_beta": self._prior_beta,
            "beta_decay": self._beta_decay,
            "scale_floor": self._scale_floor,
            "seed": self._seed,
            "thompson_draws": self._thompson_draws,
            "arms": [st.to_dict() for st in self._arms.values()],
        }

    @classmethod
    def from_dict(cls, data: Any) -> ImprovementBandit:
        d = _check_dict_keys(
            data,
            required={
                "version",
                "alpha",
                "exploration_c",
                "prior_alpha",
                "prior_beta",
                "beta_decay",
                "scale_floor",
                "seed",
                "thompson_draws",
                "arms",
            },
            optional=set(),
            label="ImprovementBandit",
        )
        version = _require_int(d["version"], "version", min_value=1)
        if version != SCHEMA_VERSION:
            raise ValueError(f"unsupported ImprovementBandit schema version: {version}")
        raw_arms = d["arms"]
        if not isinstance(raw_arms, list) or len(raw_arms) == 0:
            raise ValueError("arms must be a non-empty list")
        parsed_arms = [ArmStats.from_dict(item) for item in raw_arms]
        bandit = cls(
            [st.name for st in parsed_arms],
            alpha=d["alpha"],
            exploration_c=d["exploration_c"],
            prior_alpha=d["prior_alpha"],
            prior_beta=d["prior_beta"],
            beta_decay=d["beta_decay"],
            scale_floor=d["scale_floor"],
            seed=d["seed"],
        )
        bandit._thompson_draws = _require_int(d["thompson_draws"], "thompson_draws", min_value=0)
        for st in parsed_arms:
            bandit._arms[st.name] = st
        return bandit

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ImprovementBandit):
            return NotImplemented
        return self.to_dict() == other.to_dict()


# --------------------------------------------------------------------------- migration & slot planning

def _choose_donor_islands(
    archive: IslandArchive,
    target_island: str,
    slot_index: int,
    migration_interval: int,
    rng: random.Random | None,
) -> list[str]:
    """Return populated non-target donor islands ordered to prevent single-champion collapse."""
    names = archive.island_names
    target_idx = names.index(target_island)
    # Ring order relative to target island so deterministic fallback rotates across donors.
    ring = [
        names[(target_idx + offset) % len(names)]
        for offset in range(1, len(names))
        if archive.niche_count(names[(target_idx + offset) % len(names)]) > 0
    ]
    if not ring:
        return []
    if rng is not None:
        shuffled = list(ring)
        rng.shuffle(shuffled)
        return shuffled
    shift = (slot_index // max(1, migration_interval)) % len(ring)
    return ring[shift:] + ring[:shift]


def _pick_migrant_candidate(
    archive: IslandArchive,
    donor_island: str,
    target_island: str,
    *,
    exclude_ids: set[str],
    parent_strategy: str,
    rng: random.Random | None,
) -> Candidate | None:
    """Pick one elite from `donor_island`, preferring niches not yet occupied in `target_island`."""
    target_state = archive.island(target_island)
    target_descs = set(target_state.niches.keys())
    donor_elites = [c for c in archive.elites(donor_island) if c.candidate_id not in exclude_ids]
    if not donor_elites:
        return None
    novel = [c for c in donor_elites if c.descriptor not in target_descs]
    pool = novel if novel else donor_elites
    if parent_strategy == "best" or rng is None:
        return pool[0]
    if parent_strategy == "uniform":
        return rng.choice(pool)
    weights = [1.0 / (rank + 1) for rank in range(len(pool))]
    total = sum(weights)
    r = rng.random() * total
    acc = 0.0
    for cand, w in zip(pool, weights):
        acc += w
        if r <= acc:
            return cand
    return pool[-1]


def select_slot_plan(
    archive: IslandArchive,
    island_bandit: ImprovementBandit,
    model_bandit: ImprovementBandit | None = None,
    *,
    slot_index: int = 0,
    migration_interval: int = 5,
    parents_per_slot: int = 1,
    bandit_strategy: str = "ucb1",
    parent_strategy: str = "balanced",
    rng: random.Random | None = None,
    seed: int | None = None,
    force_migration: bool = False,
    allow_migration: bool = True,
    max_migrant_parents: int = 1,
) -> SlotPlan:
    """Plan one prover slot: (island, parent_ids, model_family, is_migration).

    Uses `island_bandit` and optional `model_bandit` to route compute toward
    high-velocity arms. When migration is due (every `migration_interval` slots
    after slot 0, or when `force_migration=True`) and another island holds elites,
    samples local parent(s) alongside bounded donor elite(s) from other islands
    so controlled crossover occurs without collapsing niche diversity.
    """
    if not isinstance(archive, IslandArchive):
        raise ValueError("archive must be an IslandArchive")
    if not isinstance(island_bandit, ImprovementBandit):
        raise ValueError("island_bandit must be an ImprovementBandit")
    if model_bandit is not None and not isinstance(model_bandit, ImprovementBandit):
        raise ValueError("model_bandit must be an ImprovementBandit or None")

    idx = _require_int(slot_index, "slot_index", min_value=0)
    interval = _require_int(migration_interval, "migration_interval", min_value=0)
    n_parents = _require_int(parents_per_slot, "parents_per_slot", min_value=1)
    max_migrants = _require_int(max_migrant_parents, "max_migrant_parents", min_value=1)
    if bandit_strategy not in VALID_BANDIT_STRATEGIES:
        raise ValueError(
            f"bandit_strategy must be one of {VALID_BANDIT_STRATEGIES}, got {bandit_strategy!r}"
        )
    if parent_strategy not in VALID_PARENT_STRATEGIES:
        raise ValueError(
            f"parent_strategy must be one of {VALID_PARENT_STRATEGIES}, got {parent_strategy!r}"
        )
    if not isinstance(force_migration, bool):
        raise ValueError("force_migration must be a bool")
    if not isinstance(allow_migration, bool):
        raise ValueError("allow_migration must be a bool")
    if rng is not None and seed is not None:
        raise ValueError("pass either rng or seed, not both")
    if seed is not None:
        _require_int(seed, "seed")

    local_rng = rng if rng is not None else (random.Random(seed) if seed is not None else None)

    target_island = island_bandit.select(
        bandit_strategy,
        arms=archive.island_names,
        rng=local_rng,
    )
    model_family = (
        model_bandit.select(bandit_strategy, rng=local_rng)
        if model_bandit is not None
        else None
    )

    periodic_due = interval > 0 and idx > 0 and (idx % interval == 0)
    target_has_elites = archive.niche_count(target_island) > 0
    donor_islands = _choose_donor_islands(archive, target_island, idx, interval, local_rng)

    # Periodic migration requires the target island to have its own elites so empty
    # islands start independently instead of being colonized by a single champion.
    should_migrate = (
        allow_migration
        and bool(donor_islands)
        and (force_migration or (periodic_due and target_has_elites))
    )

    if not should_migrate:
        local_parents = archive.sample_parents(
            target_island,
            count=n_parents,
            strategy=parent_strategy,
            rng=local_rng,
        )
        return SlotPlan(
            island=target_island,
            parent_ids=tuple(c.candidate_id for c in local_parents),
            model_family=model_family,
            is_migration=False,
        )

    # Controlled crossover: keep local parent(s) first, then add bounded migrant parent(s).
    migrant_budget = min(max_migrants, len(donor_islands))
    local_budget = max(1, n_parents - migrant_budget) if target_has_elites else 0
    local_parents = archive.sample_parents(
        target_island,
        count=local_budget,
        strategy=parent_strategy,
        rng=local_rng,
    )
    chosen_ids: list[str] = [c.candidate_id for c in local_parents]
    exclude: set[str] = set(chosen_ids) | {
        c.candidate_id for c in archive.island(target_island).niches.values()
    }

    migrants_added = 0
    for donor in donor_islands:
        if migrants_added >= migrant_budget:
            break
        migrant = _pick_migrant_candidate(
            archive,
            donor,
            target_island,
            exclude_ids=exclude,
            parent_strategy=parent_strategy,
            rng=local_rng,
        )
        if migrant is not None:
            chosen_ids.append(migrant.candidate_id)
            exclude.add(migrant.candidate_id)
            migrants_added += 1

    # Fallback if every donor elite was already present in target_island's niches.
    if migrants_added == 0:
        fallback_exclude = set(chosen_ids)
        for donor in donor_islands:
            migrant = _pick_migrant_candidate(
                archive,
                donor,
                target_island,
                exclude_ids=fallback_exclude,
                parent_strategy=parent_strategy,
                rng=local_rng,
            )
            if migrant is not None:
                chosen_ids.append(migrant.candidate_id)
                fallback_exclude.add(migrant.candidate_id)
                migrants_added += 1
                break

    return SlotPlan(
        island=target_island,
        parent_ids=tuple(chosen_ids),
        model_family=model_family,
        is_migration=migrants_added > 0,
    )
