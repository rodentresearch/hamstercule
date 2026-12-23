"""AdaptOrch task topology classifier and cross-family adversarial review policy.

Pure, stdlib-only building block for K013 Layers 1 & 3:
- Layer 1 (AdaptOrch, arXiv:2602.16873; Scaling Laws, arXiv:2512.08296): classify each board
  task into a coordination topology (`single_agent`, `lead_subagents`, or
  `cross_family_review`) and compute a bounded intra-task subagent budget so easy or linear
  sequential tasks avoid the 39%–70% multi-agent coordination penalty while hard / multi-module
  decomposable tasks fan out.
- Layer 3 (Cross-model heterogeneity, <10% subtle-defect overlap): decide whether a fast,
  read-only adversarial review task from an alternate model family (`avoid_family=author_family`)
  should gate landing, degrading cleanly without deadlock when no alternate family is online.
"""
from __future__ import annotations

import math
import posixpath
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Topology(StrEnum):
    """Coordination topologies assigned to board tasks."""

    SINGLE_AGENT = "single_agent"
    LEAD_SUBAGENTS = "lead_subagents"
    CROSS_FAMILY_REVIEW = "cross_family_review"


SINGLE_AGENT = Topology.SINGLE_AGENT
LEAD_SUBAGENTS = Topology.LEAD_SUBAGENTS
CROSS_FAMILY_REVIEW = Topology.CROSS_FAMILY_REVIEW
TOPOLOGIES: tuple[Topology, ...] = (SINGLE_AGENT, LEAD_SUBAGENTS, CROSS_FAMILY_REVIEW)

VALID_DIFFICULTIES: frozenset[str] = frozenset({"easy", "medium", "hard"})
VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high", "critical"})

# Canonical family aliases aligned with hamstercule.drive.HARNESSES and K013.
FAMILY_ALIASES: dict[str, str] = {
    "claude": "claude",
    "anthropic": "claude",
    "gpt": "gpt",
    "codex": "gpt",
    "openai": "gpt",
    "gemini": "gemini",
    "agy": "gemini",
    "antigravity": "gemini",
    "google": "gemini",
}

# Default cross-family reviewer preference order per canonical author family.
DEFAULT_REVIEWER_PREFERENCES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude", ("gpt", "gemini")),
    ("gpt", ("claude", "gemini")),
    ("gemini", ("gpt", "claude")),
)
_FALLBACK_REVIEWER_ORDER: tuple[str, ...] = ("gpt", "gemini", "claude")

# Mirrors hamstercule.ws.DEFAULTS["board"]["guarded"] without importing hamstercule.ws.
DEFAULT_GUARDED_PATHS: tuple[str, ...] = (
    "**/conftest.py",
    "**/pytest.ini",
    "**/tox.ini",
    "**/noxfile.py",
    "**/setup.cfg",
    "**/jest.config.*",
    "**/vitest.config.*",
    "**/vitest.workspace.*",
    "**/.mocharc*",
    ".github/workflows/**",
)

DEFAULT_SECURITY_PATHS: tuple[str, ...] = (
    "**/auth/**",
    "**/auth.*",
    "**/auth_*",
    "**/*_auth.*",
    "**/security/**",
    "**/security.*",
    "**/security_*",
    "**/*_security.*",
    "**/crypto/**",
    "**/crypto.*",
    "**/secrets/**",
    "**/secrets.*",
    "**/sandbox/**",
    "**/sandbox.*",
    "**/permissions/**",
    "**/permissions.*",
    "**/rbac/**",
    "**/oauth/**",
    "**/egress.py",
    "**/standing.py",
    "**/invites.py",
)

_TEST_PATH_PATTERNS: tuple[str, ...] = (
    "tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*.test.*",
    "**/*.spec.*",
)

_HIGH_RISK_TAGS: frozenset[str] = frozenset({"high-risk", "high_risk", "critical"})
_SECURITY_TAGS: frozenset[str] = frozenset({"security", "security-critical", "security_critical"})
_HOT_TAGS: frozenset[str] = frozenset({"hot", "core"})
_LINEAR_TAGS: frozenset[str] = frozenset({"linear", "sequential"})
_DECOMPOSABLE_TAGS: frozenset[str] = frozenset({"decomposable", "multi-module", "multi_module", "parallel"})

# Opt-in config.toml defaults (disabled by default so existing runs are unaffected).
DEFAULT_TOPOLOGY_CONFIG: dict[str, Any] = {
    "enabled": False,
    "multi_file_threshold": 3,
    "min_subagents": 2,
    "max_subagents": 6,
}

DEFAULT_REVIEW_GATE_CONFIG: dict[str, Any] = {
    "enabled": False,
    "on_hot": True,
    "on_hard": False,
    "wait_alternate_seconds": 120,
}

_GLOB_CHARS = frozenset("*?[")
_FAMILY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")


# --------------------------------------------------------------------------- validation helpers


def _check_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _check_int(value: Any, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _check_nonneg_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return fval


def normalize_family(family: str) -> str:
    """Validate and canonicalize a model family name (e.g. 'codex' -> 'gpt', 'agy' -> 'gemini')."""
    if not isinstance(family, str):
        raise TypeError(f"family must be a str, got {type(family).__name__}")
    cleaned = family.strip().lower()
    if not cleaned:
        raise ValueError("family must be a non-empty string")
    if not _FAMILY_RE.match(cleaned):
        raise ValueError(f"invalid family name {family!r}: expected lowercase identifier")
    return FAMILY_ALIASES.get(cleaned, cleaned)


def _validate_path_entry(raw: Any, name: str, *, allow_glob: bool = True) -> tuple[str, bool]:
    """Validate one repo-relative path or glob pattern.

    Returns (normalized_path, is_wide_entry) where is_wide_entry is True if the raw entry
    contains glob metacharacters or an explicit trailing directory slash.
    """
    if not isinstance(raw, str):
        raise TypeError(f"{name} entries must be str, got {type(raw).__name__}")
    if "\x00" in raw:
        raise ValueError(f"{name} entry must not contain NUL bytes: {raw!r}")
    text = raw.strip()
    if not text:
        raise ValueError(f"{name} entries must not be empty")
    if "\\" in text:
        raise ValueError(f"{name} entry must use forward slashes: {raw!r}")
    parts = text.split("/")
    if ".." in parts:
        raise ValueError(f"{name} entry must not contain '..' traversal: {raw!r}")
    has_glob = any(c in _GLOB_CHARS for c in text)
    if has_glob and not allow_glob:
        raise ValueError(f"{name} entry must not contain glob wildcards: {raw!r}")
    trailing_dir = text.endswith("/")
    norm = text
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not has_glob:
        norm = posixpath.normpath(norm)
    else:
        while "//" in norm:
            norm = norm.replace("//", "/")
        norm = norm.rstrip("/")
        while "**/**/" in norm:
            norm = norm.replace("**/**/", "**/")
    if not norm or norm == ".":
        raise ValueError(f"{name} entry resolves to repository root/empty: {raw!r}")
    return norm, (has_glob or trailing_dir)


def _validate_path_collection(
    values: Any, name: str, *, allow_glob: bool = True
) -> tuple[tuple[str, ...], bool]:
    """Validate a non-string iterable of repo-relative paths/globs and deduplicate while preserving order."""
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be a non-string iterable of path strings, got {type(values).__name__}")
    seen: set[str] = set()
    out: list[str] = []
    any_wide = False
    for raw in values:
        norm, is_wide = _validate_path_entry(raw, name, allow_glob=allow_glob)
        any_wide = any_wide or is_wide
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out), any_wide


def _validate_bool_or_paths(value: Any, name: str) -> tuple[bool, tuple[str, ...]]:
    """Validate a task flag that may be a bool (e.g. hot=True) or a list of matched file paths."""
    if value is None:
        return False, ()
    if isinstance(value, bool):
        return value, ()
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise TypeError(f"{name} must be a bool or iterable of paths, got {type(value).__name__}")
    paths, _ = _validate_path_collection(value, name, allow_glob=True)
    return bool(paths), paths


def _validate_string_collection(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise TypeError(f"{name} must be a non-string iterable of strings, got {type(value).__name__}")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"{name} entries must be str, got {type(item).__name__}")
        cleaned = item.strip()
        if not cleaned:
            raise ValueError(f"{name} entries must not be empty")
        out.append(cleaned)
    return tuple(out)


# --------------------------------------------------------------------------- linear-time NFA glob matcher


def _glob_tokens(pattern: str) -> list[tuple[str, Any]]:
    """Compile a normalized glob into NFA tokens (linear-time matching, ReDoS-safe)."""
    toks: list[tuple[str, Any]] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            toks.append(("dstar_slash", None))
            i += 3
        elif pattern.startswith("**", i):
            toks.append(("dstar", None))
            i += 2
        elif pattern[i] == "*":
            toks.append(("star", None))
            i += 1
        elif pattern[i] == "?":
            toks.append(("q", None))
            i += 1
        elif pattern[i] == "[" and "]" in pattern[i + 2 :]:
            j = pattern.index("]", i + 2)
            body = pattern[i + 1 : j]
            neg = body[:1] in ("!", "^")
            body = body[1:] if neg else body
            try:
                rx = re.compile("[" + ("^" if neg else "") + body.replace("\\", "\\\\") + "]")
            except re.error:
                toks.extend(("lit", ch) for ch in pattern[i : j + 1])
            else:
                toks.append(("cls", rx))
            i = j + 1
        else:
            toks.append(("lit", pattern[i]))
            i += 1
    return toks


def _glob_match(toks: list[tuple[str, Any]], text: str) -> bool:
    """Simulate the glob NFA over `text` in O(len(toks) * len(text))."""
    n = len(toks)

    def advance_eps(states: set[Any]) -> set[Any]:
        stack = list(states)
        while stack:
            s = stack.pop()
            if isinstance(s, int) and s < n and toks[s][0] in ("dstar_slash", "dstar", "star"):
                if s + 1 not in states:
                    states.add(s + 1)
                    stack.append(s + 1)
        return states

    states: set[Any] = advance_eps({0})
    for ch in text:
        nxt: set[Any] = set()
        for st in states:
            if isinstance(st, tuple):
                s = st[0]
                if ch == "/":
                    nxt.add(s)
                    nxt.add(s + 1)
                else:
                    nxt.add((s, True))
                continue
            if st >= n:
                continue
            kind, arg = toks[st]
            if kind == "dstar_slash":
                if ch == "/":
                    nxt.add(st)
                    nxt.add(st + 1)
                else:
                    nxt.add((st, True))
            elif kind == "dstar":
                nxt.add(st)
            elif kind == "star":
                if ch != "/":
                    nxt.add(st)
            elif kind == "q":
                if ch != "/":
                    nxt.add(st + 1)
            elif kind == "cls":
                if arg.fullmatch(ch):
                    nxt.add(st + 1)
            elif kind == "lit":
                if ch == arg:
                    nxt.add(st + 1)
        states = advance_eps(nxt)
        if not states:
            return False
    return n in states


def path_matches(pattern: str, path: str) -> bool:
    """Return True if repo-relative `pattern` (file, folder, or glob) covers `path`."""
    pat, _ = _validate_path_entry(pattern, "pattern", allow_glob=True)
    target, _ = _validate_path_entry(path, "path", allow_glob=True)
    if target == pat or target.startswith(pat.rstrip("/") + "/"):
        return True
    if any(c in _GLOB_CHARS for c in pat):
        if _glob_match(_glob_tokens(pat), target):
            return True
        if not pat.endswith("/**") and _glob_match(_glob_tokens(pat.rstrip("/") + "/**"), target):
            return True
    return False


def matching_paths(patterns: Iterable[str], paths: Iterable[str]) -> tuple[str, ...]:
    """Return paths from `paths` covered by any pattern in `patterns`, preserving order."""
    norm_pats, _ = _validate_path_collection(patterns, "patterns", allow_glob=True)
    norm_paths, _ = _validate_path_collection(paths, "paths", allow_glob=True)
    if not norm_pats or not norm_paths:
        return ()
    return tuple(p for p in norm_paths if any(path_matches(pat, p) for pat in norm_pats))


def _is_test_path(path: str) -> bool:
    return any(path_matches(pat, path) for pat in _TEST_PATH_PATTERNS)


# --------------------------------------------------------------------------- policy & result dataclasses


def _normalize_reviewer_preferences(
    raw: Any,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validate and normalize reviewer preference mappings into an immutable table."""
    items: list[tuple[Any, Any]]
    if isinstance(raw, Mapping):
        items = list(raw.items())
    elif isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Iterable):
        raise TypeError(f"reviewer_preferences must be a mapping or iterable of pairs, got {type(raw).__name__}")
    else:
        items = []
        for entry in raw:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise TypeError("reviewer_preferences iterable entries must be (author_family, preferred_families) pairs")
            items.append(entry)

    seen_authors: set[str] = set()
    out: list[tuple[str, tuple[str, ...]]] = []
    for author_raw, prefs_raw in items:
        author = normalize_family(author_raw)
        if author in seen_authors:
            raise ValueError(f"duplicate author family {author!r} in reviewer_preferences")
        seen_authors.add(author)
        if isinstance(prefs_raw, (str, bytes, bytearray)) or not isinstance(prefs_raw, Iterable):
            raise TypeError(
                f"reviewer_preferences[{author!r}] must be a non-string iterable of family names, "
                f"got {type(prefs_raw).__name__}"
            )
        prefs: list[str] = []
        seen_prefs: set[str] = set()
        for pref_raw in prefs_raw:
            pref = normalize_family(pref_raw)
            if pref == author:
                raise ValueError(f"reviewer_preferences[{author!r}] cannot prefer author's own family {author!r}")
            if pref not in seen_prefs:
                seen_prefs.add(pref)
                prefs.append(pref)
        if not prefs:
            raise ValueError(f"reviewer_preferences[{author!r}] must contain at least one alternate family")
        out.append((author, tuple(prefs)))
    return tuple(out)


@dataclass(frozen=True)
class TopologyPolicy:
    """Configuration controlling AdaptOrch topology classification and subagent scaling."""

    enabled: bool = True
    multi_file_threshold: int = 3
    multi_module_threshold: int = 2
    min_subagents: int = 2
    max_subagents: int = 6
    hard_base_subagents: int = 3
    subagents_per_module: int = 1
    hot_paths: tuple[str, ...] = ()
    guarded_paths: tuple[str, ...] = DEFAULT_GUARDED_PATHS
    security_paths: tuple[str, ...] = DEFAULT_SECURITY_PATHS
    cross_review_on_hot: bool = True
    cross_review_on_guarded: bool = True
    cross_review_on_security: bool = True
    cross_review_on_high_risk: bool = True
    cross_review_on_hard: bool = False
    preserve_linear_easy: bool = True

    def __post_init__(self) -> None:
        _check_bool(self.enabled, "enabled")
        _check_int(self.multi_file_threshold, "multi_file_threshold", minimum=2)
        _check_int(self.multi_module_threshold, "multi_module_threshold", minimum=2)
        _check_int(self.min_subagents, "min_subagents", minimum=1)
        _check_int(self.max_subagents, "max_subagents", minimum=self.min_subagents)
        _check_int(
            self.hard_base_subagents,
            "hard_base_subagents",
            minimum=self.min_subagents,
            maximum=self.max_subagents,
        )
        _check_int(self.subagents_per_module, "subagents_per_module", minimum=1)
        _check_bool(self.cross_review_on_hot, "cross_review_on_hot")
        _check_bool(self.cross_review_on_guarded, "cross_review_on_guarded")
        _check_bool(self.cross_review_on_security, "cross_review_on_security")
        _check_bool(self.cross_review_on_high_risk, "cross_review_on_high_risk")
        _check_bool(self.cross_review_on_hard, "cross_review_on_hard")
        _check_bool(self.preserve_linear_easy, "preserve_linear_easy")

        hot, _ = _validate_path_collection(self.hot_paths, "hot_paths", allow_glob=True)
        guarded, _ = _validate_path_collection(self.guarded_paths, "guarded_paths", allow_glob=True)
        security, _ = _validate_path_collection(self.security_paths, "security_paths", allow_glob=True)
        object.__setattr__(self, "hot_paths", hot)
        object.__setattr__(self, "guarded_paths", guarded)
        object.__setattr__(self, "security_paths", security)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> TopologyPolicy:
        if not isinstance(data, Mapping):
            raise TypeError(f"policy must be a TopologyPolicy or mapping, got {type(data).__name__}")
        valid_fields = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - valid_fields)
        if unknown:
            raise ValueError(f"unknown TopologyPolicy option(s): {', '.join(unknown)}")
        return cls(**dict(data))


@dataclass(frozen=True)
class TopologyPlan:
    """Classification result for one board task."""

    topology: Topology
    recommended_subagents: int
    require_cross_review: bool
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.topology, Topology):
            if isinstance(self.topology, str) and self.topology in {t.value for t in TOPOLOGIES}:
                object.__setattr__(self, "topology", Topology(self.topology))
            else:
                raise ValueError(f"invalid topology {self.topology!r}")
        _check_int(self.recommended_subagents, "recommended_subagents", minimum=0)
        _check_bool(self.require_cross_review, "require_cross_review")
        if self.topology is Topology.SINGLE_AGENT and self.recommended_subagents != 0:
            raise ValueError("single_agent topology must have recommended_subagents=0")
        if self.topology is Topology.LEAD_SUBAGENTS and self.recommended_subagents < 1:
            raise ValueError("lead_subagents topology must have recommended_subagents >= 1")
        if isinstance(self.reasons, (str, bytes, bytearray)) or not isinstance(self.reasons, Iterable):
            raise TypeError("reasons must be a non-string iterable of strings")
        norm_reasons = tuple(str(r) for r in self.reasons)
        object.__setattr__(self, "reasons", norm_reasons)

    @property
    def total_agents(self) -> int:
        """Total intra-task agents including the lead (1 for single_agent, 1 + subagents otherwise)."""
        return 1 + self.recommended_subagents

    @property
    def implementation_topology(self) -> Topology:
        """Execution topology for implementation (can combine lead_subagents with cross_family_review)."""
        return Topology.LEAD_SUBAGENTS if self.recommended_subagents > 0 else Topology.SINGLE_AGENT

    def to_dict(self) -> dict[str, Any]:
        return {
            "topology": str(self.topology),
            "implementation_topology": str(self.implementation_topology),
            "recommended_subagents": self.recommended_subagents,
            "total_agents": self.total_agents,
            "require_cross_review": self.require_cross_review,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class ReviewGatePolicy:
    """Configuration controlling the opt-in cross-family adversarial review gate."""

    enabled: bool = True
    on_hot: bool = True
    on_guarded: bool = True
    on_security: bool = True
    on_high_risk: bool = True
    on_hard: bool = False
    online_window_seconds: float = 180.0
    wait_alternate_seconds: float = 120.0
    hot_paths: tuple[str, ...] = ()
    guarded_paths: tuple[str, ...] = DEFAULT_GUARDED_PATHS
    security_paths: tuple[str, ...] = DEFAULT_SECURITY_PATHS
    reviewer_preferences: tuple[tuple[str, tuple[str, ...]], ...] = DEFAULT_REVIEWER_PREFERENCES
    review_minutes: int = 15
    max_findings: int = 10

    def __post_init__(self) -> None:
        _check_bool(self.enabled, "enabled")
        _check_bool(self.on_hot, "on_hot")
        _check_bool(self.on_guarded, "on_guarded")
        _check_bool(self.on_security, "on_security")
        _check_bool(self.on_high_risk, "on_high_risk")
        _check_bool(self.on_hard, "on_hard")
        win = _check_nonneg_finite(self.online_window_seconds, "online_window_seconds")
        wait = _check_nonneg_finite(self.wait_alternate_seconds, "wait_alternate_seconds")
        _check_int(self.review_minutes, "review_minutes", minimum=1, maximum=120)
        _check_int(self.max_findings, "max_findings", minimum=1, maximum=100)

        hot, _ = _validate_path_collection(self.hot_paths, "hot_paths", allow_glob=True)
        guarded, _ = _validate_path_collection(self.guarded_paths, "guarded_paths", allow_glob=True)
        security, _ = _validate_path_collection(self.security_paths, "security_paths", allow_glob=True)
        prefs = _normalize_reviewer_preferences(self.reviewer_preferences)

        object.__setattr__(self, "online_window_seconds", win)
        object.__setattr__(self, "wait_alternate_seconds", wait)
        object.__setattr__(self, "hot_paths", hot)
        object.__setattr__(self, "guarded_paths", guarded)
        object.__setattr__(self, "security_paths", security)
        object.__setattr__(self, "reviewer_preferences", prefs)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ReviewGatePolicy:
        if not isinstance(data, Mapping):
            raise TypeError(f"policy must be a ReviewGatePolicy or mapping, got {type(data).__name__}")
        valid_fields = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - valid_fields)
        if unknown:
            raise ValueError(f"unknown ReviewGatePolicy option(s): {', '.join(unknown)}")
        return cls(**dict(data))


@dataclass(frozen=True)
class ReviewSpec:
    """Structured specification for a bounded read-only cross-family adversarial review task."""

    task_id: str
    title: str
    kind: str = "review"
    read_only: bool = True
    avoid_family: str = ""
    preferred_family: str = ""
    candidate_families: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    focus: tuple[str, ...] = ()
    minutes: int = 15
    wait_alternate_seconds: float = 120.0
    max_findings: int = 10

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "kind": self.kind,
            "read_only": self.read_only,
            "avoid_family": self.avoid_family,
            "preferred_family": self.preferred_family,
            "candidate_families": list(self.candidate_families),
            "target_paths": list(self.target_paths),
            "focus": list(self.focus),
            "minutes": self.minutes,
            "wait_alternate_seconds": self.wait_alternate_seconds,
            "max_findings": self.max_findings,
        }


@dataclass(frozen=True)
class ReviewGateDecision:
    """Decision from `review_gate_plan`: run cross-family review, skip, or degrade cleanly."""

    should_review: bool
    degraded: bool
    reason: str
    author_family: str
    avoid_family: str | None = None
    preferred_family: str | None = None
    available_families: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    spec: ReviewSpec | None = None

    @property
    def status(self) -> str:
        """Compact decision state: 'required', 'degraded_skip', or 'skipped'."""
        if self.should_review:
            return "required"
        if self.degraded:
            return "degraded_skip"
        return "skipped"

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_review": self.should_review,
            "degraded": self.degraded,
            "status": self.status,
            "reason": self.reason,
            "author_family": self.author_family,
            "avoid_family": self.avoid_family,
            "preferred_family": self.preferred_family,
            "available_families": list(self.available_families),
            "triggers": list(self.triggers),
            "spec": self.spec.to_dict() if self.spec is not None else None,
        }


# --------------------------------------------------------------------------- task parsing & classification


@dataclass(frozen=True)
class _ParsedTask:
    task_id: str
    title: str
    kind: str
    difficulty: str | None
    paths: tuple[str, ...]
    wide_scope: bool
    hot_flag: bool
    guarded_flag: bool
    security_flag: bool
    high_risk_flag: bool
    linear_flag: bool
    decomposable_flag: bool


def _parse_task(task: Mapping[str, Any]) -> _ParsedTask:
    if not isinstance(task, Mapping):
        raise TypeError(f"task must be a mapping, got {type(task).__name__}")

    task_id = task.get("id", "")
    if task_id is None:
        task_id = ""
    if not isinstance(task_id, str):
        raise TypeError(f"task['id'] must be a str, got {type(task_id).__name__}")

    title = task.get("title", "")
    if title is None:
        title = ""
    if not isinstance(title, str):
        raise TypeError(f"task['title'] must be a str, got {type(title).__name__}")

    kind_raw = task.get("kind", "do")
    if kind_raw is None:
        kind_raw = "do"
    if not isinstance(kind_raw, str):
        raise TypeError(f"task['kind'] must be a str, got {type(kind_raw).__name__}")
    kind = kind_raw.strip().lower()
    if not kind:
        raise ValueError("task['kind'] must not be empty")

    diff_raw = task.get("difficulty")
    difficulty: str | None = None
    if diff_raw is not None:
        if not isinstance(diff_raw, str):
            raise TypeError(f"task['difficulty'] must be a str or None, got {type(diff_raw).__name__}")
        cleaned_diff = diff_raw.strip().lower()
        if cleaned_diff:
            if cleaned_diff not in VALID_DIFFICULTIES:
                raise ValueError(
                    f"task['difficulty'] must be one of {sorted(VALID_DIFFICULTIES)}, got {diff_raw!r}"
                )
            difficulty = cleaned_diff

    scope_raw = task.get("scope")
    if scope_raw is None:
        scope_paths, scope_wide = (), False
    else:
        scope_paths, scope_wide = _validate_path_collection(scope_raw, "task['scope']", allow_glob=True)

    files_raw = task.get("files")
    if files_raw is None:
        files_paths: tuple[str, ...] = ()
    else:
        files_paths, _ = _validate_path_collection(files_raw, "task['files']", allow_glob=True)

    changed_raw = task.get("changed_files")
    if changed_raw is None:
        changed_paths: tuple[str, ...] = ()
    else:
        changed_paths, _ = _validate_path_collection(changed_raw, "task['changed_files']", allow_glob=True)

    wide_flag = False
    if task.get("wide_scope") is not None:
        wide_flag = _check_bool(task["wide_scope"], "task['wide_scope']")

    hot_flag, hot_listed = _validate_bool_or_paths(task.get("hot"), "task['hot']")
    guarded_flag, guarded_listed = _validate_bool_or_paths(task.get("guarded"), "task['guarded']")

    security_flag = False
    if task.get("security_critical") is not None:
        security_flag = _check_bool(task["security_critical"], "task['security_critical']")

    high_risk_flag = False
    if task.get("high_risk") is not None:
        high_risk_flag = _check_bool(task["high_risk"], "task['high_risk']")

    risk_raw = task.get("risk")
    if risk_raw is not None:
        if not isinstance(risk_raw, str):
            raise TypeError(f"task['risk'] must be a str or None, got {type(risk_raw).__name__}")
        cleaned_risk = risk_raw.strip().lower()
        if cleaned_risk not in VALID_RISKS:
            raise ValueError(f"task['risk'] must be one of {sorted(VALID_RISKS)}, got {risk_raw!r}")
        if cleaned_risk in ("high", "critical"):
            high_risk_flag = True

    linear_flag = False
    for key in ("sequential", "linear"):
        if task.get(key) is not None:
            linear_flag = linear_flag or _check_bool(task[key], f"task[{key!r}]")

    decomposable_flag = False
    if task.get("decomposable") is not None:
        decomposable_flag = _check_bool(task["decomposable"], "task['decomposable']")

    if task.get("deps") is not None:
        _validate_string_collection(task["deps"], "task['deps']")

    if task.get("avoid_family") is not None:
        normalize_family(task["avoid_family"])

    tags = frozenset(t.lower() for t in _validate_string_collection(task.get("tags"), "task['tags']"))
    if tags & _HIGH_RISK_TAGS:
        high_risk_flag = True
    if tags & _SECURITY_TAGS:
        security_flag = True
    if tags & _HOT_TAGS:
        hot_flag = True
    if tags & _LINEAR_TAGS:
        linear_flag = True
    if tags & _DECOMPOSABLE_TAGS:
        decomposable_flag = True

    if linear_flag and decomposable_flag:
        raise ValueError("task cannot be marked both sequential/linear and decomposable")

    seen: set[str] = set()
    merged_paths: list[str] = []
    for p in (*scope_paths, *files_paths, *changed_paths, *hot_listed, *guarded_listed):
        if p not in seen:
            seen.add(p)
            merged_paths.append(p)

    return _ParsedTask(
        task_id=task_id.strip(),
        title=title.strip(),
        kind=kind,
        difficulty=difficulty,
        paths=tuple(merged_paths),
        wide_scope=wide_flag or scope_wide,
        hot_flag=hot_flag,
        guarded_flag=guarded_flag,
        security_flag=security_flag,
        high_risk_flag=high_risk_flag,
        linear_flag=linear_flag,
        decomposable_flag=decomposable_flag,
    )


def _distinct_modules(paths: tuple[str, ...]) -> set[str]:
    """Count distinct non-test module directories covered by `paths`."""
    modules: set[str] = set()
    for p in paths:
        if _is_test_path(p):
            continue
        parent = posixpath.dirname(p)
        modules.add(parent if parent else ".")
    return modules


def _compute_subagents(parsed: _ParsedTask, policy: TopologyPolicy) -> tuple[int, list[str]]:
    """Compute recommended intra-task subagent budget (0 for single_agent)."""
    reasons: list[str] = []

    if parsed.linear_flag:
        reasons.append("explicitly sequential/linear task preserved as single_agent")
        return 0, reasons

    if parsed.difficulty == "easy" and policy.preserve_linear_easy and not parsed.decomposable_flag:
        reasons.append("easy task preserved as single_agent to avoid sequential multi-agent overhead")
        return 0, reasons

    n_files = len(parsed.paths)
    modules = _distinct_modules(parsed.paths)
    n_modules = len(modules)
    is_hard = parsed.difficulty == "hard"
    is_multi_file = n_files >= policy.multi_file_threshold
    is_multi_module = n_modules >= policy.multi_module_threshold and n_files >= 2

    fan_out = is_hard or is_multi_file or is_multi_module or parsed.wide_scope or parsed.decomposable_flag
    if not fan_out:
        if n_files <= 1:
            reasons.append("single-file or unscoped non-hard task assigned to single_agent")
        else:
            reasons.append(
                f"small scope ({n_files} files < {policy.multi_file_threshold}) assigned to single_agent"
            )
        return 0, reasons

    budget = policy.min_subagents
    if is_hard:
        budget = max(budget, policy.hard_base_subagents)
        reasons.append("hard difficulty enables lead_subagents decomposition")
    if is_multi_file:
        extra_steps = (n_files - policy.multi_file_threshold) // 2
        file_budget = policy.min_subagents + extra_steps * policy.subagents_per_module
        budget = max(budget, file_budget)
        reasons.append(f"multi-file scope ({n_files} paths >= {policy.multi_file_threshold})")
    if is_multi_module:
        budget = max(budget, n_modules * policy.subagents_per_module)
        reasons.append(f"multi-module scope ({n_modules} distinct modules)")
    if parsed.wide_scope:
        budget = max(budget, min(policy.max_subagents, policy.min_subagents + 1))
        reasons.append("wide scope (directory/glob) warrants parallel decomposition")
    if parsed.decomposable_flag:
        reasons.append("task marked decomposable for parallel subagents")

    # Synergy bump when a hard task also spans multiple files/modules or wide scope.
    if is_hard and (is_multi_file or is_multi_module or parsed.wide_scope):
        budget += 1

    budget = max(policy.min_subagents, min(policy.max_subagents, budget))
    return budget, reasons


def _cross_review_triggers(
    parsed: _ParsedTask,
    hot_patterns: tuple[str, ...],
    policy: TopologyPolicy,
) -> list[tuple[str, str]]:
    """Return list of (trigger_kind, human_reason) pairs requiring cross-family review."""
    triggers: list[tuple[str, str]] = []

    if policy.cross_review_on_hot:
        matched_hot = matching_paths(hot_patterns, parsed.paths) if hot_patterns and parsed.paths else ()
        if matched_hot:
            triggers.append(("hot", f"touches hot path(s): {', '.join(matched_hot[:5])}"))
        elif parsed.hot_flag:
            triggers.append(("hot", "task marked hot/core"))

    if policy.cross_review_on_guarded:
        matched_guarded = (
            matching_paths(policy.guarded_paths, parsed.paths) if policy.guarded_paths and parsed.paths else ()
        )
        if matched_guarded:
            triggers.append(("guarded", f"touches guarded check/CI path(s): {', '.join(matched_guarded[:5])}"))
        elif parsed.guarded_flag:
            triggers.append(("guarded", "task marked guarded"))

    if policy.cross_review_on_security:
        non_test_paths = tuple(p for p in parsed.paths if not _is_test_path(p))
        matched_sec = (
            matching_paths(policy.security_paths, non_test_paths)
            if policy.security_paths and non_test_paths
            else ()
        )
        if matched_sec:
            triggers.append(("security", f"touches security-sensitive path(s): {', '.join(matched_sec[:5])}"))
        elif parsed.security_flag:
            triggers.append(("security", "task marked security-critical"))

    if policy.cross_review_on_high_risk and parsed.high_risk_flag:
        triggers.append(("high_risk", "task marked high-risk"))

    if policy.cross_review_on_hard and parsed.difficulty == "hard":
        triggers.append(("hard", "hard task configured for cross-family review"))

    return triggers


def _coerce_topology_policy(policy: TopologyPolicy | Mapping[str, Any] | None) -> TopologyPolicy:
    if policy is None:
        return TopologyPolicy()
    if isinstance(policy, TopologyPolicy):
        return policy
    return TopologyPolicy.from_mapping(policy)


def classify_topology(
    task: Mapping[str, Any],
    hot_paths: Iterable[str] = (),
    policy: TopologyPolicy | Mapping[str, Any] | None = None,
) -> TopologyPlan:
    """Classify a board task into an AdaptOrch coordination topology and subagent budget.

    Args:
        task: Mapping describing a board task (e.g. difficulty, scope, files, hot, guarded,
            high_risk, security_critical, sequential/linear, decomposable, wide_scope, tags).
        hot_paths: Iterable of repository-relative hot file/directory/glob patterns.
        policy: Optional TopologyPolicy or mapping overriding thresholds and triggers.

    Returns:
        TopologyPlan(topology, recommended_subagents, require_cross_review, reasons).
    """
    parsed = _parse_task(task)
    extra_hot, _ = _validate_path_collection(hot_paths, "hot_paths", allow_glob=True)
    pol = _coerce_topology_policy(policy)

    if not pol.enabled:
        return TopologyPlan(
            topology=Topology.SINGLE_AGENT,
            recommended_subagents=0,
            require_cross_review=False,
            reasons=("topology classification disabled by policy; defaulting to single_agent",),
        )

    all_hot = tuple(dict.fromkeys((*pol.hot_paths, *extra_hot)))
    subagents, subagent_reasons = _compute_subagents(parsed, pol)
    review_triggers = _cross_review_triggers(parsed, all_hot, pol)
    require_cross_review = bool(review_triggers)

    reasons: list[str] = []
    if require_cross_review:
        topology = Topology.CROSS_FAMILY_REVIEW
        reasons.extend(why for _, why in review_triggers)
        if subagents > 0:
            reasons.append(f"combined with lead_subagents ({subagents} subagents) for implementation")
            reasons.extend(subagent_reasons)
        else:
            reasons.extend(subagent_reasons)
    elif subagents > 0:
        topology = Topology.LEAD_SUBAGENTS
        reasons.extend(subagent_reasons)
    else:
        topology = Topology.SINGLE_AGENT
        reasons.extend(subagent_reasons)

    return TopologyPlan(
        topology=topology,
        recommended_subagents=subagents,
        require_cross_review=require_cross_review,
        reasons=tuple(reasons),
    )


# --------------------------------------------------------------------------- cross-family review gate


def _coerce_review_policy(policy: ReviewGatePolicy | Mapping[str, Any] | None) -> ReviewGatePolicy:
    if policy is None:
        return ReviewGatePolicy()
    if isinstance(policy, ReviewGatePolicy):
        return policy
    return ReviewGatePolicy.from_mapping(policy)


def _resolve_online_families(
    online_families: Iterable[str] | Mapping[str, float | int],
    *,
    window_seconds: float,
    now: float | None,
) -> set[str]:
    """Validate `online_families` and return the canonical set of families currently online.

    Accepts either:
    - an iterable of online family names (all treated as currently online), or
    - a mapping of {family_name: last_seen_unix_timestamp} filtered by `now - last_seen <= window_seconds`.
    """
    if isinstance(online_families, Mapping):
        effective_now = time.time() if now is None else _check_nonneg_finite(now, "now")
        latest_by_family: dict[str, float] = {}
        for fam_raw, ts_raw in online_families.items():
            fam = normalize_family(fam_raw)
            ts = _check_nonneg_finite(ts_raw, f"online_families[{fam_raw!r}]")
            prev = latest_by_family.get(fam)
            if prev is None or ts > prev:
                latest_by_family[fam] = ts
        return {fam for fam, ts in latest_by_family.items() if effective_now - ts <= window_seconds}

    if now is not None:
        _check_nonneg_finite(now, "now")

    if isinstance(online_families, (str, bytes, bytearray)) or not isinstance(online_families, Iterable):
        raise TypeError(
            "online_families must be a non-string iterable of family names or a mapping of {family: last_seen}, "
            f"got {type(online_families).__name__}"
        )
    return {normalize_family(fam) for fam in online_families}


def _rank_alternate_families(
    author_family: str,
    online_set: set[str],
    preferences: tuple[tuple[str, tuple[str, ...]], ...],
) -> tuple[str, ...]:
    """Order online families other than `author_family` by configured reviewer preference."""
    alternates = online_set - {author_family}
    if not alternates:
        return ()
    pref_map = dict(preferences)
    order = pref_map.get(author_family, _FALLBACK_REVIEWER_ORDER)
    ranked = [fam for fam in order if fam in alternates]
    remaining = sorted(alternates - set(ranked))
    return tuple([*ranked, *remaining])


def _review_focus(trigger_kinds: set[str]) -> tuple[str, ...]:
    focus: list[str] = ["correctness, edge cases, and regressions"]
    if "hot" in trigger_kinds:
        focus.append("core hot-path invariants, failure modes, and blast radius")
    if "guarded" in trigger_kinds:
        focus.append("test/CI configuration integrity and check-runner soundness")
    if "security" in trigger_kinds:
        focus.append("security boundaries, input validation, privilege checks, and TOCTOU races")
    if "high_risk" in trigger_kinds:
        focus.append("high-risk assumptions, error handling, and rollback safety")
    if "hard" in trigger_kinds:
        focus.append("concurrency, state transitions, and cross-module contract invariants")
    return tuple(focus)


def review_gate_plan(
    task: Mapping[str, Any],
    author_family: str,
    online_families: Iterable[str] | Mapping[str, float | int],
    policy: ReviewGatePolicy | Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
    hot_paths: Iterable[str] = (),
) -> ReviewGateDecision:
    """Decide whether a read-only cross-family adversarial review task should gate landing.

    Args:
        task: Mapping describing the board task (descriptor and optional submission flags/files).
        author_family: Model family of the agent that authored the change (aliases normalized).
        online_families: Currently online families as either an iterable of family names or a
            mapping of {family: last_seen_timestamp} filtered by `policy.online_window_seconds`.
        policy: Optional ReviewGatePolicy or mapping (e.g. `board.review_gate` config section).
        now: Optional current timestamp (seconds) used when `online_families` is a timestamp map.
        hot_paths: Optional extra hot path patterns in addition to `policy.hot_paths`.

    Returns:
        ReviewGateDecision indicating whether to run a read-only review (with `spec`), skip,
        or degrade cleanly when no alternate family is online.
    """
    parsed = _parse_task(task)
    norm_author = normalize_family(author_family)
    extra_hot, _ = _validate_path_collection(hot_paths, "hot_paths", allow_glob=True)
    pol = _coerce_review_policy(policy)
    online_set = _resolve_online_families(
        online_families,
        window_seconds=pol.online_window_seconds,
        now=now,
    )
    ranked_alternates = _rank_alternate_families(norm_author, online_set, pol.reviewer_preferences)

    if not pol.enabled:
        return ReviewGateDecision(
            should_review=False,
            degraded=False,
            reason="cross-family review gate is disabled by policy",
            author_family=norm_author,
            avoid_family=None,
            preferred_family=None,
            available_families=ranked_alternates,
            triggers=(),
            spec=None,
        )

    topo_policy = TopologyPolicy(
        enabled=True,
        hot_paths=tuple(dict.fromkeys((*pol.hot_paths, *extra_hot))),
        guarded_paths=pol.guarded_paths,
        security_paths=pol.security_paths,
        cross_review_on_hot=pol.on_hot,
        cross_review_on_guarded=pol.on_guarded,
        cross_review_on_security=pol.on_security,
        cross_review_on_high_risk=pol.on_high_risk,
        cross_review_on_hard=pol.on_hard,
    )
    triggers = _cross_review_triggers(parsed, topo_policy.hot_paths, topo_policy)
    if not triggers:
        return ReviewGateDecision(
            should_review=False,
            degraded=False,
            reason="task does not trigger cross-family review gate",
            author_family=norm_author,
            avoid_family=None,
            preferred_family=None,
            available_families=ranked_alternates,
            triggers=(),
            spec=None,
        )

    trigger_reasons = tuple(why for _, why in triggers)
    trigger_kinds = {kind for kind, _ in triggers}

    if not ranked_alternates:
        return ReviewGateDecision(
            should_review=False,
            degraded=True,
            reason=(
                f"cross-family review triggered ({'; '.join(trigger_reasons)}), but no alternate family "
                f"other than {norm_author!r} is online within {pol.online_window_seconds:g}s; "
                "skipping review gate to avoid deadlock"
            ),
            author_family=norm_author,
            avoid_family=norm_author,
            preferred_family=None,
            available_families=(),
            triggers=trigger_reasons,
            spec=None,
        )

    preferred = ranked_alternates[0]
    subject = parsed.title or parsed.task_id or "board change"
    review_title = f"Cross-family adversarial review ({preferred} vs {norm_author}): {subject}"[:200]
    spec = ReviewSpec(
        task_id=parsed.task_id,
        title=review_title,
        kind="review",
        read_only=True,
        avoid_family=norm_author,
        preferred_family=preferred,
        candidate_families=ranked_alternates,
        target_paths=parsed.paths,
        focus=_review_focus(trigger_kinds),
        minutes=pol.review_minutes,
        wait_alternate_seconds=pol.wait_alternate_seconds,
        max_findings=pol.max_findings,
    )
    return ReviewGateDecision(
        should_review=True,
        degraded=False,
        reason=(
            f"cross-family review required ({'; '.join(trigger_reasons)}); "
            f"selected preferred reviewer family {preferred!r} avoiding {norm_author!r}"
        ),
        author_family=norm_author,
        avoid_family=norm_author,
        preferred_family=preferred,
        available_families=ranked_alternates,
        triggers=trigger_reasons,
        spec=spec,
    )


__all__ = [
    "CROSS_FAMILY_REVIEW",
    "DEFAULT_GUARDED_PATHS",
    "DEFAULT_REVIEWER_PREFERENCES",
    "DEFAULT_REVIEW_GATE_CONFIG",
    "DEFAULT_SECURITY_PATHS",
    "DEFAULT_TOPOLOGY_CONFIG",
    "FAMILY_ALIASES",
    "LEAD_SUBAGENTS",
    "ReviewGateDecision",
    "ReviewGatePolicy",
    "ReviewSpec",
    "SINGLE_AGENT",
    "TOPOLOGIES",
    "Topology",
    "TopologyPlan",
    "TopologyPolicy",
    "classify_topology",
    "matching_paths",
    "normalize_family",
    "path_matches",
    "review_gate_plan",
]
