"""Opt-in promotion gates: does a candidate beat the incumbent by more than noise, and has the final holdout been
used up? Pure functions and records over scores somebody else measured (`gate.py` runs the evaluator); nothing here
reads a file or runs a command, and no run uses it unless its caller does."""
from __future__ import annotations

import copy
import json
import math
import random
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import NamedTuple

MODES = ("max", "min")


class DeltaCI(NamedTuple):
    """Mean improvement and its confidence interval. Above 0 is better, whichever way the score runs."""
    delta: float
    low: float
    high: float


class HoldoutExhausted(RuntimeError):
    """The holdout has been used as often as it may be."""


def _number(v, what):
    """`v` as a finite float; true is not a score of 1."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{what} must be a number, not {v!r}")
    try:
        v = float(v)
    except OverflowError:
        v = math.inf
    if not math.isfinite(v):
        raise ValueError(f"{what} must be finite, not {v!r}")
    return v


def _count(v, what):
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ValueError(f"{what} must be a whole number of at least 1, not {v!r}")
    return v


def _text(v, what):
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{what} must be a non-empty string, not {v!r}")
    return v


def _mode(v, what="mode"):
    if v not in MODES:
        raise ValueError(f"{what} must be 'max' or 'min', not {v!r}")
    return v


def _scores(values, what):
    if isinstance(values, (str, bytes, bytearray, memoryview, dict)):
        raise ValueError(f"{what} must be a list of numbers")
    try:
        values = list(values)
    except TypeError:
        raise ValueError(f"{what} must be a list of numbers, not {values!r}") from None
    if not values:
        raise ValueError(f"{what} is empty")
    return [_number(v, f"{what}[{i}]") for i, v in enumerate(values)]


def _mean(values):
    return math.fsum(values) / len(values)


def _percentile(ordered, q):
    at = q * (len(ordered) - 1)
    i = int(at)
    j = min(i + 1, len(ordered) - 1)
    if i == j or ordered[i] == ordered[j]:
        return ordered[i]
    w = at - i
    return ordered[i] * (1.0 - w) + ordered[j] * w


def bootstrap_delta_ci(candidate_scores, incumbent_scores, mode="max", paired=True, confidence=0.95, resamples=2000,
                       seed=0) -> DeltaCI:
    """The candidate's mean improvement with a two-sided percentile bootstrap interval; the same input and seed give
    the same interval. `paired`: score i of both sides is the same seed or split, and the differences are resampled;
    otherwise each side is resampled on its own. One score a side has no spread to resample: its interval is a point,
    which is why `evaluate_gates` also asks for `min_samples`."""
    _mode(mode)
    if not isinstance(paired, bool):
        raise ValueError(f"paired must be a bool, not {paired!r}")
    new, old = _scores(candidate_scores, "candidate_scores"), _scores(incumbent_scores, "incumbent_scores")
    if paired and len(new) != len(old):
        raise ValueError(f"paired scores need equal lengths, not {len(new)} and {len(old)}")
    confidence = _number(confidence, "confidence")
    if not 0 < confidence < 1:
        raise ValueError(f"confidence must be between 0 and 1, not {confidence!r}")
    _count(resamples, "resamples")
    if isinstance(seed, bool) or not isinstance(seed, int):     # None would seed from the clock
        raise ValueError(f"seed must be a whole number, not {seed!r}")
    if mode == "min":
        new, old = [-v for v in new], [-v for v in old]
    rand = random.Random(seed).random       # random() keeps its sequence across Python versions; choices() need not

    def redraw(values):
        n = len(values)
        return [values[int(rand() * n)] for _ in range(n)]

    try:
        if paired:
            diffs = [a - b for a, b in zip(new, old)]
            delta = _mean(diffs)
            means = sorted(_mean(redraw(diffs)) for _ in range(resamples))
        else:
            delta = _mean(new) - _mean(old)
            means = sorted(_mean(redraw(new)) - _mean(redraw(old)) for _ in range(resamples))
        tail = (1 - confidence) / 2
        ci = DeltaCI(delta, _percentile(means, tail), _percentile(means, 1 - tail))
    except (OverflowError, ValueError):     # fsum past the largest float, or inf - inf
        ci = DeltaCI(math.nan, math.nan, math.nan)
    if not all(map(math.isfinite, ci)):
        raise ValueError("scores are too large to compare")
    return ci


@dataclass(frozen=True)
class GateReport:
    """`gates` holds one plain dict per configured gate: name, passed, value, op, threshold (`value op threshold` is
    what had to hold; value is None where nothing was measured). `to_dict()` and `to_json()` are plain JSON."""
    passed: bool
    gates: list
    summary: str

    @property
    def passed_gates(self):
        return [g["name"] for g in self.gates if g["passed"]]

    @property
    def failed_gates(self):
        return [g["name"] for g in self.gates if not g["passed"]]

    def to_dict(self):
        return {**asdict(self), "passed_gates": self.passed_gates, "failed_gates": self.failed_gates}

    def to_json(self):
        return json.dumps(self.to_dict(), allow_nan=False)


OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b}


def evaluate_gates(candidate_scores, incumbent_scores, mode="max", *, min_delta=0.0, paired=True, confidence=0.95,
                   resamples=2000, seed=0, min_samples=2, runtime_s=None, max_runtime_s=None, complexity=None,
                   max_complexity=None, secondary_score=None, secondary_threshold=None,
                   secondary_mode=None) -> GateReport:
    """Promote only if every configured gate holds. Always configured: `samples` (scores on the smaller side, at least
    `min_samples`), `mean_delta` (improvement above `min_delta`) and `bootstrap_ci` (the interval's lower end above 0).
    A ceiling or `secondary_threshold` adds its gate, `runtime`, `complexity` or `secondary`; both limits are
    inclusive, and a limit whose measurement is missing fails. A measurement without a limit is not gated.
    The secondary score is read in `secondary_mode` (default: `mode`): for 'min' it must be at most the threshold.
    Invalid input, a NaN measurement included, raises ValueError."""
    new, old = _scores(candidate_scores, "candidate_scores"), _scores(incumbent_scores, "incumbent_scores")
    ci = bootstrap_delta_ci(new, old, mode, paired, confidence, resamples, seed)
    min_delta = _number(min_delta, "min_delta")
    if min_delta < 0:
        raise ValueError(f"min_delta must not be negative, not {min_delta!r}")
    secondary_mode = mode if secondary_mode is None else _mode(secondary_mode, "secondary_mode")
    gates = []

    def gate(name, value, op, threshold):
        gates.append({"name": name, "passed": value is not None and OPS[op](value, threshold), "value": value,
                      "op": op, "threshold": threshold})

    gate("samples", min(len(new), len(old)), ">=", _count(min_samples, "min_samples"))
    gate("mean_delta", ci.delta, ">", min_delta)
    gate("bootstrap_ci", ci.low, ">", 0.0)
    for name, value, value_name, op, limit, limit_name, non_negative in (
            ("runtime", runtime_s, "runtime_s", "<=", max_runtime_s, "max_runtime_s", True),
            ("complexity", complexity, "complexity", "<=", max_complexity, "max_complexity", False),
            ("secondary", secondary_score, "secondary_score", ">=" if secondary_mode == "max" else "<=",
             secondary_threshold, "secondary_threshold", False)):
        if value is not None:
            value = _number(value, value_name)
            if non_negative and value < 0:
                raise ValueError(f"{value_name} must not be negative, not {value!r}")
        if limit is not None:
            limit = _number(limit, limit_name)
            if non_negative and limit < 0:
                raise ValueError(f"{limit_name} must not be negative, not {limit!r}")
            gate(name, value, op, limit)

    failed = [g for g in gates if not g["passed"]]
    if failed:
        summary = f"rejected: {len(failed)} of {len(gates)} gates failed: " + "; ".join(
            f"{g['name']} (not measured)" if g["value"] is None else
            f"{g['name']} ({g['value']:.6g}, needs {g['op']} {g['threshold']:.6g})" for g in failed)
    else:
        summary = (f"promoted: all {len(gates)} gates passed; improvement {ci.delta:.6g}, "
                   f"{100 * confidence:g}% CI {ci.low:.6g} to {ci.high:.6g}")
    return GateReport(not failed, gates, summary)


class HoldoutBudget:
    """How often the final holdout may be looked at, and an append-only record of each look.

    Call `check()` before the holdout runs, `record()` once it has, and save `to_json()`: a look counts whatever it
    showed, so a run that gave no score is recorded with score None. The caller keeps two processes from working on
    the same saved budget at once."""

    def __init__(self, max_uses=1):
        self._max_uses = _count(max_uses, "max_uses")
        self._entries = []

    @property
    def max_uses(self):
        return self._max_uses

    @property
    def used(self):
        return len(self._entries)

    @property
    def entries(self):
        """Copies, oldest first: the record only grows, through `record`."""
        return tuple(copy.deepcopy(self._entries))

    @property
    def remaining(self):
        return self._max_uses - len(self._entries)

    @property
    def exhausted(self):
        return self.remaining < 1

    def check(self):
        """Raise HoldoutExhausted unless one more use is left."""
        if self.remaining < 1:
            last = self._entries[-1]
            raise HoldoutExhausted(f"holdout budget exhausted: {len(self._entries)} of {self._max_uses} uses spent, "
                                   f"last on {last['candidate_id']} at {last['timestamp']}")

    def record(self, candidate_id, evaluator, score, timestamp=None):
        """Spend one use and return its entry. `evaluator`: the command or a tag for it. `timestamp`: an ISO 8601
        string (default: now, UTC). With no use left, raises HoldoutExhausted and records nothing."""
        self.check()
        if timestamp is None:
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._entries.append({
            "use": len(self._entries) + 1, "timestamp": _text(timestamp, "timestamp"),
            "candidate_id": _text(candidate_id, "candidate_id"), "evaluator": _text(evaluator, "evaluator"),
            "score": None if score is None else _number(score, "score")})
        return dict(self._entries[-1])

    def to_dict(self):
        return {"max_uses": self._max_uses, "entries": list(self.entries)}

    @classmethod
    def from_dict(cls, data):
        """The budget `to_dict` gave. Raises ValueError for one that is malformed, overspent or misses an entry, so a
        damaged record never reads as unused budget."""
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError("a holdout budget needs max_uses and a list of entries")
        budget = cls(data.get("max_uses"))
        if len(data["entries"]) > budget.max_uses:
            raise ValueError(f"holdout budget overspent: {len(data['entries'])} entries for {budget.max_uses} uses")
        for i, e in enumerate(data["entries"], 1):
            if (not isinstance(e, dict) or set(e) != {"use", "timestamp", "candidate_id", "evaluator", "score"}
                    or isinstance(e["use"], bool) or not isinstance(e["use"], int) or e["use"] != i):
                raise ValueError(f"holdout entry {i} is malformed or out of order")
            budget.record(e["candidate_id"], e["evaluator"], e["score"], _text(e["timestamp"], "timestamp"))
        return budget

    def to_json(self):
        return json.dumps(self.to_dict(), allow_nan=False)

    @classmethod
    def from_json(cls, text):
        return cls.from_dict(json.loads(text))
