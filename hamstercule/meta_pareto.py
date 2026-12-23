"""Pure stdlib GEPA multi-objective Pareto archive for outer-loop harness and prompt evolution.

Maintains a bounded non-dominated frontier over `(quality, efficiency, robustness)` (higher is better on every axis),
with deterministic NSGA-II crowding-distance and tie-break pruning, lineage tracking, seeded mutate/crossover parent
selection, and strict lossless JSON persistence. Nothing here reads a file or runs a command."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
import json
import math
import random

OBJECTIVES = ("quality", "efficiency", "robustness")
SELECT_MODES = ("mutate", "crossover")
_LINEAGE_STATUSES = ("frontier", "dominated", "pruned")
_VARIANT_KEYS = frozenset(
    ("variant_id", "patch_sha", "val_metrics", "parent_ids", "failure_traces", "created_at", "metadata")
)
_ARCHIVE_KEYS = frozenset(("version", "max_size", "frontier", "lineage"))
_LINEAGE_KEYS = frozenset(("variant_id", "patch_sha", "parent_ids", "val_metrics", "status"))


def _number(v, what: str) -> float:
    """`v` as a finite float; bool, NaN, inf, and non-numbers raise ValueError."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{what} must be a number, not {v!r}")
    try:
        out = float(v)
    except OverflowError:
        out = math.inf
    if not math.isfinite(out):
        raise ValueError(f"{what} must be finite, not {v!r}")
    return out


def _count(v, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ValueError(f"{what} must be a whole number of at least 1, not {v!r}")
    return v


def _text(v, what: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{what} must be a non-empty string, not {v!r}")
    return v


def _optional_text(v, what: str) -> str:
    if not isinstance(v, str):
        raise ValueError(f"{what} must be a string, not {v!r}")
    return v


def _string_tuple(values, what: str, *, allow_empty_item: bool = False) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray, memoryview, dict)):
        raise ValueError(f"{what} must be a sequence of strings, not {values!r}")
    try:
        items = list(values)
    except TypeError:
        raise ValueError(f"{what} must be a sequence of strings, not {values!r}") from None
    out = []
    for i, item in enumerate(items):
        if allow_empty_item:
            out.append(_optional_text(item, f"{what}[{i}]"))
        else:
            out.append(_text(item, f"{what}[{i}]"))
    return tuple(out)


def _validate_json_value(v, what: str):
    """Deep-copy and validate that `v` is strictly JSON-safe (no NaN/inf, string dict keys)."""
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError(f"{what} must be finite, not {v!r}")
        return v
    if isinstance(v, list):
        return [_validate_json_value(item, f"{what}[{i}]") for i, item in enumerate(v)]
    if isinstance(v, dict):
        out = {}
        for k, item in v.items():
            if not isinstance(k, str):
                raise ValueError(f"{what} keys must be strings, not {k!r}")
            out[k] = _validate_json_value(item, f"{what}[{k!r}]")
        return out
    raise ValueError(f"{what} contains non-JSON value {v!r}")


def _validate_metrics(metrics, what: str = "val_metrics") -> dict[str, float]:
    if not isinstance(metrics, Mapping):
        raise ValueError(f"{what} must be a mapping of metric names to finite numbers, not {metrics!r}")
    out: dict[str, float] = {}
    for k, v in metrics.items():
        key = _text(k, f"{what} key")
        out[key] = _number(v, f"{what}[{key!r}]")
    missing = [axis for axis in OBJECTIVES if axis not in out]
    if missing:
        raise ValueError(f"{what} is missing required objective(s): {', '.join(missing)}")
    return out


def _objective_vector(obj, what: str = "metrics") -> tuple[float, float, float]:
    """Extract a validated `(quality, efficiency, robustness)` triple from a variant, mapping, or 3-sequence."""
    if isinstance(obj, HarnessVariant):
        cleaned = _validate_metrics(obj.val_metrics, f"{what}.val_metrics")
        return (cleaned["quality"], cleaned["efficiency"], cleaned["robustness"])
    if isinstance(obj, Mapping):
        cleaned = _validate_metrics(obj, what)
        return (cleaned["quality"], cleaned["efficiency"], cleaned["robustness"])
    if isinstance(obj, (tuple, list)):
        if len(obj) != len(OBJECTIVES):
            raise ValueError(f"{what} must have {len(OBJECTIVES)} objectives, not {len(obj)}")
        return tuple(_number(v, f"{what}[{i}]") for i, v in enumerate(obj))
    raise ValueError(f"{what} must be a HarnessVariant, mapping, or 3-element sequence, not {obj!r}")


def _reject_json_constant(token: str):
    raise ValueError(f"invalid JSON constant: {token!r}")


def dominates(a, b) -> bool:
    """Return True iff `a` strictly Pareto-dominates `b` across `(quality, efficiency, robustness)`."""
    va = _objective_vector(a, "a")
    vb = _objective_vector(b, "b")
    return all(x >= y for x, y in zip(va, vb)) and any(x > y for x, y in zip(va, vb))


@dataclass(frozen=True)
class HarnessVariant:
    """One evaluated harness candidate on or tracked by the GEPA Pareto archive."""

    variant_id: str
    val_metrics: dict[str, float]
    patch_sha: str = ""
    parent_ids: tuple[str, ...] = ()
    failure_traces: tuple[str, ...] = ()
    created_at: str = ""
    metadata: dict[str, object] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "variant_id", _text(self.variant_id, "variant_id"))
        object.__setattr__(self, "val_metrics", _validate_metrics(self.val_metrics, "val_metrics"))
        object.__setattr__(self, "patch_sha", _optional_text(self.patch_sha, "patch_sha"))
        object.__setattr__(self, "parent_ids", _string_tuple(self.parent_ids, "parent_ids"))
        object.__setattr__(self, "failure_traces", _string_tuple(self.failure_traces, "failure_traces"))
        object.__setattr__(self, "created_at", _optional_text(self.created_at, "created_at"))
        if not isinstance(self.metadata, Mapping):
            raise ValueError(f"metadata must be a mapping, not {self.metadata!r}")
        object.__setattr__(self, "metadata", _validate_json_value(dict(self.metadata), "metadata"))

    def objective_vector(self) -> tuple[float, float, float]:
        metrics = _validate_metrics(self.val_metrics, "val_metrics")
        return (metrics["quality"], metrics["efficiency"], metrics["robustness"])

    def to_dict(self) -> dict[str, object]:
        return {
            "variant_id": self.variant_id,
            "patch_sha": self.patch_sha,
            "val_metrics": dict(_validate_metrics(self.val_metrics, "val_metrics")),
            "parent_ids": list(self.parent_ids),
            "failure_traces": list(self.failure_traces),
            "created_at": self.created_at,
            "metadata": _validate_json_value(dict(self.metadata), "metadata"),
        }

    @classmethod
    def from_dict(cls, data) -> HarnessVariant:
        if not isinstance(data, dict):
            raise ValueError(f"variant entry must be a dict, not {data!r}")
        unknown = set(data) - _VARIANT_KEYS
        if unknown:
            raise ValueError(f"variant entry has unknown key(s): {', '.join(sorted(unknown))}")
        if "variant_id" not in data or "val_metrics" not in data:
            raise ValueError("variant entry must include 'variant_id' and 'val_metrics'")
        parent_ids = data.get("parent_ids", ())
        if not isinstance(parent_ids, (list, tuple)):
            raise ValueError(f"parent_ids must be a list, not {parent_ids!r}")
        failure_traces = data.get("failure_traces", ())
        if not isinstance(failure_traces, (list, tuple)):
            raise ValueError(f"failure_traces must be a list, not {failure_traces!r}")
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError(f"metadata must be a dict, not {metadata!r}")
        return cls(
            variant_id=data["variant_id"],
            val_metrics=data["val_metrics"],
            patch_sha=data.get("patch_sha", ""),
            parent_ids=tuple(parent_ids),
            failure_traces=tuple(failure_traces),
            created_at=data.get("created_at", ""),
            metadata=metadata,
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), allow_nan=False)

    @classmethod
    def from_json(cls, text: str) -> HarnessVariant:
        if not isinstance(text, str):
            raise ValueError(f"JSON input must be a string, not {text!r}")
        return cls.from_dict(json.loads(text, parse_constant=_reject_json_constant))


def crowding_distances(variants: list[HarnessVariant] | tuple[HarnessVariant, ...]) -> dict[str, float]:
    """Compute deterministic NSGA-II crowding distances across `(quality, efficiency, robustness)`."""
    items = list(variants)
    if not items:
        return {}
    if len(items) <= 2:
        return {v.variant_id: math.inf for v in items}

    distances = {v.variant_id: 0.0 for v in items}
    for axis in OBJECTIVES:
        ordered = sorted(items, key=lambda v: (v.val_metrics[axis], v.variant_id))
        span = ordered[-1].val_metrics[axis] - ordered[0].val_metrics[axis]
        if span <= 0.0:
            continue
        distances[ordered[0].variant_id] = math.inf
        distances[ordered[-1].variant_id] = math.inf
        for idx in range(1, len(ordered) - 1):
            vid = ordered[idx].variant_id
            if math.isinf(distances[vid]):
                continue
            gap = ordered[idx + 1].val_metrics[axis] - ordered[idx - 1].val_metrics[axis]
            distances[vid] += gap / span
    return distances


def _frontier_sort_key(variant: HarnessVariant):
    q, e, r = variant.objective_vector()
    return (-q, -e, -r, variant.variant_id)


def _lineage_entry(variant: HarnessVariant, status: str) -> dict[str, object]:
    return {
        "variant_id": variant.variant_id,
        "patch_sha": variant.patch_sha,
        "parent_ids": list(variant.parent_ids),
        "val_metrics": dict(variant.val_metrics),
        "status": status,
    }


class ParetoArchive:
    """Bounded GEPA multi-objective Pareto archive with deterministic crowding-distance pruning and lineage."""

    def __init__(self, max_size: int = 12):
        self._max_size = _count(max_size, "max_size")
        self._frontier: list[HarnessVariant] = []
        self._lineage: dict[str, dict[str, object]] = {}

    @property
    def max_size(self) -> int:
        return self._max_size

    def __len__(self) -> int:
        return len(self._frontier)

    def get(self, variant_id: str) -> HarnessVariant | None:
        """Return the frontier variant with `variant_id`, or None if not currently on the frontier."""
        vid = _text(variant_id, "variant_id")
        for variant in self._frontier:
            if variant.variant_id == vid:
                return variant
        return None

    def frontier(self) -> list[HarnessVariant]:
        """Return a deterministically ordered copy of the active non-dominated frontier."""
        return sorted(self._frontier, key=_frontier_sort_key)

    def crowding_distances(self) -> dict[str, float]:
        """Return crowding distances for all variants currently on the frontier."""
        return crowding_distances(self._frontier)

    def is_dominated(self, metrics) -> bool:
        """Return True iff any active frontier variant strictly dominates `metrics`."""
        target = _objective_vector(metrics, "metrics")
        return any(dominates(member.objective_vector(), target) for member in self._frontier)

    def add(self, variant: HarnessVariant) -> bool:
        """Attempt to admit `variant` to the Pareto frontier.

        Returns True if `variant` is present on the frontier after dominance filtering and crowding-distance pruning,
        and False if it was dominated or pruned. Lineage is always recorded. Duplicate `variant_id` raises ValueError.
        """
        if not isinstance(variant, HarnessVariant):
            raise ValueError(f"variant must be a HarnessVariant, not {variant!r}")
        clean_variant = HarnessVariant.from_dict(variant.to_dict())
        if clean_variant.variant_id in self._lineage or any(
            v.variant_id == clean_variant.variant_id for v in self._frontier
        ):
            raise ValueError(f"variant_id {clean_variant.variant_id!r} already exists in archive")

        if self.is_dominated(clean_variant):
            self._lineage[clean_variant.variant_id] = _lineage_entry(clean_variant, "dominated")
            return False

        kept: list[HarnessVariant] = []
        for member in self._frontier:
            if dominates(clean_variant, member):
                self._lineage[member.variant_id] = _lineage_entry(member, "dominated")
            else:
                kept.append(member)
        kept.append(clean_variant)
        self._lineage[clean_variant.variant_id] = _lineage_entry(clean_variant, "frontier")

        self._frontier = kept
        self._prune()
        return any(v.variant_id == clean_variant.variant_id for v in self._frontier)

    def _prune(self) -> None:
        """Iteratively prune the most crowded frontier variant until `len(frontier) <= max_size`."""
        while len(self._frontier) > self._max_size:
            dists = crowding_distances(self._frontier)
            axis_max = {axis: max(v.val_metrics[axis] for v in self._frontier) for axis in OBJECTIVES}

            def keep_rank(v: HarnessVariant):
                q, e, r = v.objective_vector()
                max_axes = sum(1 for axis in OBJECTIVES if v.val_metrics[axis] == axis_max[axis])
                return (dists[v.variant_id], max_axes, q, e, r)

            # Two-pass stable sort: tie-break exact equals by keeping the lexicographically earlier variant_id.
            ranked = sorted(self._frontier, key=lambda v: v.variant_id)
            ranked.sort(key=keep_rank, reverse=True)
            dropped = ranked.pop()
            self._lineage[dropped.variant_id] = _lineage_entry(dropped, "pruned")
            self._frontier = ranked

    def _resolve_rng(self, rng) -> random.Random:
        if rng is None:
            return random.Random(0)
        if isinstance(rng, random.Random):
            return rng
        if isinstance(rng, int) and not isinstance(rng, bool):
            return random.Random(rng)
        raise ValueError(f"rng must be a random.Random, an int seed, or None, not {rng!r}")

    def select_parents(self, mode: str = "mutate", rng=None) -> list[HarnessVariant]:
        """Select 1 parent (`mode='mutate'`) or 2 complementary parents (`mode='crossover'`) from the frontier."""
        if mode not in SELECT_MODES:
            raise ValueError(f"mode must be one of {SELECT_MODES!r}, not {mode!r}")
        rand = self._resolve_rng(rng)
        candidates = self.frontier()
        if not candidates:
            raise ValueError("cannot select parents from an empty archive")
        if len(candidates) == 1:
            return [candidates[0]]

        if mode == "mutate":
            dists = crowding_distances(candidates)
            finite_dists = [d for d in dists.values() if math.isfinite(d)]
            max_finite = max(finite_dists) if finite_dists else 1.0
            weights: list[float] = []
            for v in candidates:
                d = dists[v.variant_id]
                diversity_bonus = 1.0 if math.isinf(d) else (d / max_finite if max_finite > 0.0 else 0.0)
                failure_bonus = 2.0 * min(len(v.failure_traces), 3) if v.failure_traces else 0.0
                weights.append(1.0 + failure_bonus + 0.5 * diversity_bonus)
            idx = _weighted_index(weights, rand)
            return [candidates[idx]]

        # mode == "crossover": sample a pair of distinct complementary frontier variants.
        norms = _normalized_objectives(candidates)
        pairs: list[tuple[HarnessVariant, HarnessVariant]] = []
        pair_weights: list[float] = []
        for i in range(len(candidates)):
            a = candidates[i]
            na = norms[a.variant_id]
            sum_a = math.fsum(na)
            for j in range(i + 1, len(candidates)):
                b = candidates[j]
                nb = norms[b.variant_id]
                sum_b = math.fsum(nb)
                envelope = math.fsum(max(x, y) for x, y in zip(na, nb))
                complementarity = max(0.0, envelope - max(sum_a, sum_b))
                l1_dist = math.fsum(abs(x - y) for x, y in zip(na, nb))
                weight = (1e-3 + complementarity + 0.1 * l1_dist) ** 2
                pairs.append((a, b))
                pair_weights.append(weight)
        idx = _weighted_index(pair_weights, rand)
        a, b = pairs[idx]
        return [a, b]

    def lineage_record(self, variant_id: str) -> dict[str, object] | None:
        """Return a copy of the lineage record for `variant_id`, or None if unknown."""
        vid = _text(variant_id, "variant_id")
        rec = self._lineage.get(vid)
        return copy.deepcopy(rec) if rec is not None else None

    def lineage(self, variant_id: str) -> list[dict[str, object]]:
        """Return the BFS ancestor chain starting at `variant_id` (empty list if unknown)."""
        vid = _text(variant_id, "variant_id")
        if vid not in self._lineage:
            return []
        chain: list[dict[str, object]] = []
        seen: set[str] = set()
        queue = deque([vid])
        while queue:
            cur = queue.popleft()
            if cur in seen or cur not in self._lineage:
                continue
            seen.add(cur)
            rec = copy.deepcopy(self._lineage[cur])
            chain.append(rec)
            for pid in rec["parent_ids"]:
                if pid not in seen and pid in self._lineage:
                    queue.append(pid)
        return chain

    def to_dict(self) -> dict[str, object]:
        return {
            "version": 1,
            "max_size": self._max_size,
            "frontier": [v.to_dict() for v in self.frontier()],
            "lineage": {vid: copy.deepcopy(rec) for vid, rec in sorted(self._lineage.items())},
        }

    @classmethod
    def from_dict(cls, data) -> ParetoArchive:
        if not isinstance(data, dict):
            raise ValueError(f"archive data must be a dict, not {data!r}")
        unknown = set(data) - _ARCHIVE_KEYS
        if unknown:
            raise ValueError(f"archive data has unknown key(s): {', '.join(sorted(unknown))}")
        if "version" in data:
            ver = data["version"]
            if isinstance(ver, bool) or ver != 1:
                raise ValueError(f"unsupported archive version: {ver!r}")
        if "max_size" not in data or "frontier" not in data:
            raise ValueError("archive data must include 'max_size' and 'frontier'")
        archive = cls(max_size=data["max_size"])

        raw_frontier = data["frontier"]
        if not isinstance(raw_frontier, list):
            raise ValueError(f"frontier must be a list, not {raw_frontier!r}")
        if len(raw_frontier) > archive.max_size:
            raise ValueError(f"frontier size {len(raw_frontier)} exceeds max_size {archive.max_size}")

        loaded: list[HarnessVariant] = []
        seen_ids: set[str] = set()
        for entry in raw_frontier:
            variant = HarnessVariant.from_dict(entry)
            if variant.variant_id in seen_ids:
                raise ValueError(f"duplicate variant_id in frontier: {variant.variant_id!r}")
            seen_ids.add(variant.variant_id)
            loaded.append(variant)

        for i, a in enumerate(loaded):
            for j, b in enumerate(loaded):
                if i != j and dominates(a, b):
                    raise ValueError(
                        f"corrupted frontier: {a.variant_id!r} dominates {b.variant_id!r}"
                    )

        lineage: dict[str, dict[str, object]] = {}
        if "lineage" in data:
            raw_lineage = data["lineage"]
            if not isinstance(raw_lineage, dict):
                raise ValueError(f"lineage must be a dict, not {raw_lineage!r}")
            for key, rec in raw_lineage.items():
                vid = _text(key, "lineage key")
                if not isinstance(rec, dict):
                    raise ValueError(f"lineage[{vid!r}] must be a dict, not {rec!r}")
                if set(rec) != _LINEAGE_KEYS:
                    raise ValueError(f"lineage[{vid!r}] has invalid keys: {sorted(rec)}")
                if rec["variant_id"] != vid:
                    raise ValueError(f"lineage[{vid!r}].variant_id mismatch: {rec['variant_id']!r}")
                if rec["status"] not in _LINEAGE_STATUSES:
                    raise ValueError(f"lineage[{vid!r}].status invalid: {rec['status']!r}")
                lineage[vid] = {
                    "variant_id": vid,
                    "patch_sha": _optional_text(rec["patch_sha"], f"lineage[{vid!r}].patch_sha"),
                    "parent_ids": list(_string_tuple(rec["parent_ids"], f"lineage[{vid!r}].parent_ids")),
                    "val_metrics": _validate_metrics(rec["val_metrics"], f"lineage[{vid!r}].val_metrics"),
                    "status": rec["status"],
                }

        for variant in loaded:
            if variant.variant_id in lineage and lineage[variant.variant_id]["status"] != "frontier":
                raise ValueError(
                    f"frontier variant {variant.variant_id!r} has non-frontier lineage status "
                    f"{lineage[variant.variant_id]['status']!r}"
                )
            lineage.setdefault(variant.variant_id, _lineage_entry(variant, "frontier"))

        archive._frontier = sorted(loaded, key=_frontier_sort_key)
        archive._lineage = lineage
        return archive

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), allow_nan=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> ParetoArchive:
        if not isinstance(text, str):
            raise ValueError(f"JSON input must be a string, not {text!r}")
        return cls.from_dict(json.loads(text, parse_constant=_reject_json_constant))


def _weighted_index(weights: list[float], rng: random.Random) -> int:
    total = math.fsum(weights)
    pick = rng.random() * total
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if pick < acc:
            return i
    return len(weights) - 1


def _normalized_objectives(variants: list[HarnessVariant]) -> dict[str, tuple[float, float, float]]:
    mins = [min(v.val_metrics[axis] for v in variants) for axis in OBJECTIVES]
    maxs = [max(v.val_metrics[axis] for v in variants) for axis in OBJECTIVES]
    spans = [hi - lo for lo, hi in zip(mins, maxs)]
    out: dict[str, tuple[float, float, float]] = {}
    for v in variants:
        vec = v.objective_vector()
        out[v.variant_id] = tuple(
            (val - lo) / span if span > 0.0 else 0.5
            for val, lo, span in zip(vec, mins, spans)
        )
    return out
