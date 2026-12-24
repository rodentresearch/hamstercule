"""Is a change to the harness itself any better? The outer loop's benchmark: a chronological split of the run's own
history, two tiers of replay, and a holdout that may be looked at a fixed number of times. Opt-in: nothing calls it
until an outer loop does.

`build_splits` cuts what has settled into discovery < validation < holdout by time and freezes the cut in a private
folder. `run_tier_a` replays two context-selector settings over the same items, in this process, and pairs what came
out; `gate` is the statistical test on those pairs. `run_tier_b` runs a patched harness, only ever inside the [runner]
wrap and never in this repository's tree. `holdout_gate` is Tier A on the holdout: it spends one use of a budget kept
beside it and says pass or fail, no more.

Tier A runs no patched code. A policy given to it as a function runs in this process with everything this process
can read: never build one from a patch.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import context, gate as gate_, meta_safety, seed, selfupdate
from .compute import untar
from .gates import GateReport, HoldoutBudget, evaluate_gates
from .gitio import git, git_rc, rev
from .messages import defuse, terminal
from .render import PLACEHOLDER, fill, key
from .ws import WS, HamError, write_private

MANIFEST, BUDGET, LOCK = "manifest.json", "budget.json", "budget.lock"      # in the holdout's folder
SKEW = 60                   # seconds an item's time may be ahead of the clock
METRICS = ("precision", "recall", "chars_per_task")
SEED_METRICS = ("mrr", "recall", "precision", "chars_per_task")
SETTINGS = {"budget": "BUDGET", "per_source": "PER_SOURCE", "floor": "FLOOR", "weighting": "WEIGHTING"}
SEED_SETTINGS = {
    "k": "K",
    "weights": "WEIGHTS",
    "prose_weights": "PROSE_WEIGHTS",
    "prior_title": "PRIOR_TITLE",
    "prior_body": "PRIOR_BODY",
    "prior_decay": "PRIOR_DECAY",
}
SEED_LIST_LENGTHS = {"weights": 3, "prose_weights": 4}
_SEED_SIGNAL_KEYS = ("mentioned", "by_file", "hist", "by_mod", "named", "in_title")
SECURITY_TESTS = ("tests/test_fences.py", "tests/test_prompts.py", "tests/test_hostile_outputs.py",
                  "tests/test_security.py")
TAIL = 4000                 # characters of a step's stdout, and of its stderr, that are kept
_DONE = "ham-meta-replay: imported"
_SECRET = re.compile(r"^(HAM_|PYTHON)|KEY|TOKEN|SECRET|PASSW|CREDENTIAL", re.I)


def _finite(v) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


# --------------------------------------------------------------------------- the split

@dataclass(frozen=True)
class Splits:
    """The two splits that may be read, and how many items the third has. Each read of `discovery` or `validation`
    gives fresh copies. Nothing here says which items the holdout has, when they settled or where they are kept."""
    discovery_before: float
    val_before: float
    holdout_count: int
    _discovery: str = field(repr=False)
    _validation: str = field(repr=False)

    @property
    def discovery(self) -> list:
        return json.loads(self._discovery)

    @property
    def validation(self) -> list:
        return json.loads(self._validation)

    def summary(self) -> dict:
        """Plain JSON that may be published."""
        out = {"discovery_before": self.discovery_before, "val_before": self.val_before,
               "holdout": {"n": self.holdout_count}}
        for name, text in (("discovery", self._discovery), ("validation", self._validation)):
            times = [i["t"] for i in json.loads(text)]
            out[name] = {"n": len(times), "first": times[0], "last": times[-1],
                         "sha256": hashlib.sha256(text.encode()).hexdigest()}
        return out


def private_dir(ws, holdout_dir) -> Path:
    """The holdout's folder, resolved. ValueError unless it is below `.hamstercule/local/` (never published), or an
    absolute path that is not in this repository, in any of its worktrees."""
    if not isinstance(holdout_dir, (str, os.PathLike)) or not str(holdout_dir).strip():
        raise ValueError("holdout_dir must name a folder")
    given = Path(holdout_dir)
    path, root, local = (ws.root / given).resolve(), Path(ws.root).resolve(), ws.p("local").resolve()
    if path != local and path.is_relative_to(local):
        if path.is_relative_to(root) and git_rc(root, "ls-files", "--", str(path))[1]:
            raise ValueError("holdout_dir holds files git tracks: they are published with the repository")
        return path
    where = f"holdout_dir must be a folder below {WS}/local/, or an absolute path outside the repository"
    if not given.is_absolute() or path.is_relative_to(root) or root.is_relative_to(path) or \
            path.is_relative_to(ws.dir.resolve()):
        raise ValueError(where)
    near = next(p for p in (path, *path.parents) if p.is_dir())
    ours, theirs = (git_rc(d, "rev-parse", "--path-format=absolute", "--git-common-dir") for d in (root, near))
    if ours[0] == theirs[0] == 0 and Path(ours[1]).resolve() == Path(theirs[1]).resolve():
        raise ValueError(where + ": this one is in another worktree of it")
    return path


def _seed_cases(ws, board_rows) -> dict:
    """Build offline, strictly chronological `seed_case` records for landed board tasks whose commits resolve."""
    landed = []
    for tid, t, sha, d in board_rows:
        if not isinstance(sha, str) or not sha:
            continue
        full = rev(ws.root, sha)
        parent = rev(ws.root, f"{sha}^1") if full else None
        if not full or not parent:
            continue
        landed.append((t, tid, full, parent, d))
    if not landed:
        return {}
    landed.sort(key=lambda r: (r[0], r[1]))
    cdir = ws.p("local", "seed")
    earlier, out = [], {}
    for t, tid, full, parent, d in landed:
        title = d.get("title") or tid
        body = d.get("body") or ""
        changed = seed._changed_cached(ws.root, full, cdir)
        files = seed.index(ws.root, parent, cache=cdir)
        gold = [p for p in changed if p in files]
        if gold:
            out[tid] = {**seed.rank_signals(title, body, files, earlier), "gold": gold, "n_files": 5}
        earlier.append({"id": tid, "title": title, "body": body, "changed": changed})
    return out


def settled_items(ws, logs=(), program="claude", *, seed_cases=True) -> list:
    """What this run has finished, each at the time it settled: board tasks (`T012`) and the attempts in the
    record of its rounds (`R002/P1`). A landed `do` task with a saved log among `logs` (`T###.do.<n>...`, as
    `context.replay` takes them) also gets its `case`: what the context selector could have picked for it and what its
    agent used. When `seed_cases` is true, landed board tasks whose commit and first parent resolve also get their
    chronological offline `seed_case`."""
    from .board import SETTLED
    now, out, board_rows = time.time() + SKEW, [], []
    st = ws.read_json(ws.p("board", "state.json")) or {}
    events = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict)] if logs else []
    first = {}
    for log in logs:
        m = re.match(r"T\d+", Path(log).name)
        if m:
            first.setdefault(m[0], log)
    for tid, item in (st.get("items") or {}).items():
        t = item.get("done")
        if item.get("state") not in SETTLED or not _finite(t) or t > now:
            continue
        d = ws.read_json(ws.p("board", f"{tid}.json")) or {}
        strata = {k: str(d[k]) for k in ("kind", "difficulty") if d.get(k)}
        row = {"id": tid, "t": t, "source": "board", "state": item["state"], "landed": bool(item.get("landed")),
               "strata": strata}
        if tid in first:
            case, _ = context.replay_task(ws, st, events, tid, first[tid], program)
            if case:
                row["case"] = {**case, "used": sorted(map(list, case["used"]))}
        if seed_cases and item.get("landed"):
            board_rows.append((tid, t, item.get("landed"), d))
        out.append(row)
    if seed_cases and board_rows:
        built = _seed_cases(ws, board_rows)
        for row in out:
            if row["id"] in built:
                row["seed_case"] = built[row["id"]]
    for e in ws.record():
        if _finite(e.get("t")) and e["t"] <= now and e.get("slot") and isinstance(e.get("round"), int):
            out.append({"id": key(e), "t": e["t"], "source": "record", "state": e.get("status"),
                        "gate_score": e["gate_score"] if _finite(e.get("gate_score")) else None,
                        "strata": {k: str(e[k]) for k in ("family", "mode") if e.get(k)}})
    return out


def _dump(items) -> str:
    return json.dumps(items, sort_keys=True, allow_nan=False)


def _clean(items) -> list:
    """The items checked and in order of time. An error names no item: it may be one of the holdout's."""
    try:
        rows = json.loads(_dump(list(items)))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("items must be a list of plain JSON objects") from None
    now, ids = time.time() + SKEW, set()
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"].strip():
            raise ValueError("every item needs an id")
        if not _finite(r.get("t")):
            raise ValueError("every item needs a finite time `t`")
        if r["t"] > now:
            raise ValueError("an item's time is in the future")
        if not isinstance(r.get("strata", {}), dict):
            raise ValueError("an item's strata must be an object")
        if r["id"] in ids:
            raise ValueError("an item is there twice: it could be in two splits")
        ids.add(r["id"])
    return sorted(rows, key=lambda r: (r["t"], r["id"]))


def _cut(rows, discovery_before, val_before) -> tuple:
    parts = ([r for r in rows if r["t"] < discovery_before],
             [r for r in rows if discovery_before <= r["t"] < val_before],
             [r for r in rows if r["t"] >= val_before])
    for name, part in zip(("discovery", "validation", "holdout"), parts):
        if not part:
            raise ValueError(f"the {name} split is empty at these cutoffs")
    return parts


def build_splits(ws, discovery_before, val_before, holdout_dir, *, items=None, logs=(), program="claude") -> Splits:
    """Cut settled history by time: discovery before `discovery_before`, validation from there to before `val_before`,
    holdout from there on, so that max(discovery) < min(validation) <= max(validation) < min(holdout). An item's time
    is when it settled. `items`: [{"id", "t", "strata"?, "case"?, ...}] instead of `settled_items(ws, logs, program)`.

    The first call for a `holdout_dir` freezes the cut there, all three splits. A later one with the same cutoffs
    gives that frozen cut back and reads neither the history nor `items`; one with other cutoffs is refused, since
    moving them would turn holdout items into ones that may be read. A new epoch takes a new folder."""
    for name, v in (("discovery_before", discovery_before), ("val_before", val_before)):
        if not _finite(v):
            raise ValueError(f"{name} must be a finite time in seconds, not {v!r}")
    if not discovery_before < val_before:
        raise ValueError("discovery_before must be earlier than val_before")
    if val_before > time.time():        # what settles later would still join the validation split
        raise ValueError("val_before must not be in the future")
    where = private_dir(ws, holdout_dir)
    if (where / MANIFEST).exists():
        return _public(_manifest(where, (discovery_before, val_before)))
    rows = _clean(settled_items(ws, logs, program) if items is None else items)
    parts = _cut(rows, discovery_before, val_before)
    with _locked(where, make=True):
        if not (where / MANIFEST).exists():     # else another process froze one meanwhile: that one counts
            write_private(where / MANIFEST, _dump({
                "version": 1, "discovery_before": discovery_before, "val_before": val_before,
                **dict(zip(("discovery", "validation", "holdout"), parts))}))
    return _public(_manifest(where, (discovery_before, val_before)))


def _manifest(where, cutoffs=None) -> dict:
    """The frozen cut, checked again. ValueError without one, for a damaged one, and for one with other cutoffs."""
    try:
        m = json.loads((where / MANIFEST).read_text())
        at = (m["discovery_before"], m["val_before"])
        parts = [m[k] for k in ("discovery", "validation", "holdout")]
        ok = list(_cut(_clean(sum(parts, [])), *at)) == parts
    except FileNotFoundError:
        raise ValueError("holdout_dir holds no frozen split: build_splits makes one") from None
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise ValueError("the frozen split in holdout_dir is damaged")
    if cutoffs and at != tuple(cutoffs):
        raise ValueError("holdout_dir already holds a split frozen at other cutoffs: a new epoch needs a new folder")
    return m


def _public(m) -> Splits:
    return Splits(m["discovery_before"], m["val_before"], len(m["holdout"]), _dump(m["discovery"]),
                  _dump(m["validation"]))


# --------------------------------------------------------------------------- Tier A: replay, nothing executed

def _policy_surface(baseline, candidate) -> str:
    """Determine whether a pair of policies targets 'context' or 'seed'."""
    keys = set()
    for p in (baseline, candidate):
        if isinstance(p, Mapping):
            keys |= set(p)
    if not keys:
        return "context"
    in_ctx, in_seed = keys <= set(SETTINGS), keys <= set(SEED_SETTINGS)
    if in_seed and not in_ctx:
        return "seed"
    if in_ctx:
        return "context"
    raise ValueError(
        f"settings must be among {', '.join(SETTINGS)} (context) or {', '.join(SEED_SETTINGS)} (seed), not mixed"
    )


def _seed_number(v, name, what) -> float:
    if not _finite(v) or v < 0:
        raise ValueError(f"{what} has an invalid seed setting {name}: expected a non-negative finite number")
    return float(v)


def _valid_seed_settings(p, what) -> dict:
    if not isinstance(p, Mapping) or set(p) - set(SEED_SETTINGS):
        raise ValueError(f"{what} must be a function, or settings among {', '.join(SEED_SETTINGS)}")
    out = {}
    for k, name in SEED_SETTINGS.items():
        v = p.get(k, getattr(seed, name))
        if k in SEED_LIST_LENGTHS:
            want = SEED_LIST_LENGTHS[k]
            if not isinstance(v, (list, tuple)) or len(v) != want:
                raise ValueError(f"{what} has an invalid seed setting {k}: expected {want} numbers")
            out[k] = [_seed_number(x, k, what) for x in v]
        else:
            out[k] = _seed_number(v, k, what)
    return out


def _policy(p, what, surface="context"):
    """(a function from an item to its row of metrics, whether it needs the item's `case` or `seed_case`)."""
    metric_names = SEED_METRICS if surface == "seed" else METRICS
    shares = ("mrr", "recall", "precision") if surface == "seed" else ("precision", "recall")
    if callable(p):
        def given(item):
            row = p(json.loads(_dump(item)))
            if not isinstance(row, Mapping) or not all(_finite(row.get(k)) for k in metric_names) or \
                    not all(0 <= row[k] <= 1 for k in shares) or row["chars_per_task"] < 0:
                raise ValueError(f"{what} must give {', '.join(metric_names)} for every item")
            return {k: float(row[k]) for k in metric_names}
        return given, False
    if surface == "seed":
        s = _valid_seed_settings(p, what)

        def seed_replayed(item):
            sc = item["seed_case"]
            gold = sc.get("gold")
            if not isinstance(gold, list) or not gold:
                raise ValueError("seed_case needs a non-empty list of `gold` paths")
            k = sc.get("n_files", 5)
            if isinstance(k, bool) or not isinstance(k, int) or k < 1:
                raise ValueError("seed_case `n_files` must be a positive whole number")
            if "files" in sc and isinstance(sc["files"], Mapping):
                ranked = seed.rank(sc.get("title") or "", sc.get("body") or "", sc["files"],
                                   sc.get("earlier") or [], n_files=k, settings=s)["ranked"]
            elif all(key_ in sc for key_ in _SEED_SIGNAL_KEYS):
                ranked = seed._fuse(sc["mentioned"], sc["by_file"], sc["hist"], sc["by_mod"],
                                    sc["named"], sc["in_title"], settings=s)
            else:
                raise ValueError("seed_case must provide either (files, title, body, earlier) or ranking lists")
            m = seed.metrics(ranked, gold, k=k)
            if m is None:
                raise ValueError("seed_case needs a non-empty list of `gold` paths")
            return {"mrr": float(m["MRR"]), "recall": float(m[f"R@{k}"]), "precision": float(m[f"P@{k}"]),
                    "chars_per_task": float(min(k, len(ranked)))}
        return seed_replayed, True
    if not isinstance(p, Mapping) or set(p) - set(SETTINGS):
        raise ValueError(f"{what} must be a function, or settings among {', '.join(SETTINGS)}")
    s = {k: p.get(k, getattr(context, name)) for k, name in SETTINGS.items()}
    if s["weighting"] not in context.WEIGHTINGS or not all(_finite(s[k]) for k in ("budget", "per_source", "floor")):
        raise ValueError(f"{what} has a setting the context selector does not know")

    def replayed(item):
        case = {**item["case"], "used": {tuple(u) for u in item["case"]["used"]}}
        m = context.measure([case], s["budget"], s["per_source"], s["floor"], s["weighting"])["all"]
        # Nothing to find: nothing was missed, and picking nothing was right. Something to find and nothing picked: 0.
        return {"precision": float(m["precision"] if m["picked"] else not m["wanted"]),
                "recall": float(m["recall"] if m["wanted"] else 1), "chars_per_task": float(m["chars"])}
    return replayed, True


def _pair(old, new) -> dict:
    return {"baseline": old, "candidate": new, "delta": [b - a for a, b in zip(old, new)]}


def prompt_pairs(baseline, candidate) -> dict:
    """Two sets of prompt templates ({name: text}) compared one by one: `chars`, the rendered length with each
    placeholder filled by its own name, and `contract`, 1 while a template keeps every placeholder where it was, asks
    for none that nothing fills, and closes its fences; 0 once it does not, or is gone."""
    for texts in (baseline, candidate):
        if not isinstance(texts, Mapping) or not all(isinstance(x, str) for kv in texts.items() for x in kv):
            raise ValueError("prompts must be two {name: text} mappings")
    names, slots = sorted({*baseline, *candidate}), meta_safety._slots
    if not names:
        raise ValueError("prompts are empty")

    def chars(text):
        return float(len(fill(text, {n: n for n in PLACEHOLDER.findall(text)})))

    def kept(name):
        old, new = baseline.get(name), candidate.get(name)
        if new is None:
            return False
        was, now = slots(old or ""), slots(new)
        asks = {n for _, n in now} - {n for _, n in was} - meta_safety.GIVEN
        fences = meta_safety._balanced(new) if old is None else \
            meta_safety._fence_lines(old) == meta_safety._fence_lines(new)
        return fences and set(was) <= set(now) and not asks

    return {"names": names,
            "chars": _pair([chars(baseline.get(n, "")) for n in names], [chars(candidate.get(n, "")) for n in names]),
            "contract": _pair([1.0] * len(names), [float(kept(n)) for n in names])}


def _slices(items, windows) -> dict:
    """{name: the items' positions} for each stratum, and for `windows` stretches of time."""
    out = {}
    for i, item in enumerate(items):
        for k, v in sorted(item.get("strata", {}).items()):
            out.setdefault(f"{k}={v}", []).append(i)
    n = len(items)
    for w in range(windows if windows > 1 else 0):
        out[f"window {w + 1}/{windows}"] = list(range(n * w // windows, n * (w + 1) // windows))
    return out


def run_tier_a(items, baseline, candidate, *, quality=None, prompts=None, windows=3, min_slice=2) -> dict:
    """Replay both sides over the same items (`splits.discovery` or `splits.validation`) and pair the results. The
    same input gives the same output, and all of it is plain JSON.

    `baseline`, `candidate`: settings of the context selector (`SETTINGS`, scored by `context.measure` on each item's
    `case`), settings of the seed ranker (`SEED_SETTINGS`, scored by `seed.rank` / `seed.metrics` on each item's
    `seed_case`), or a function from an item to its metrics dict. An item that a side cannot be replayed on is skipped
    for both. `prompts`: (baseline, candidate) templates for `prompt_pairs`.

    `pairs[metric]` has the paired lists `gate` tests, in the order of `ids`; `delta` is candidate less baseline.
    `metrics` has, for each side, what a `meta_pareto` archive ranks, higher being better: `quality`, the mean of that
    metric; `efficiency`, minus the mean cost per task (characters for context, files for seed, plus prompt chars); and
    `robustness`, the lowest mean quality over all items and every slice (stratum or window) of at least `min_slice`,
    and 0 for a candidate that breaks a prompt."""
    surface = _policy_surface(baseline, candidate)
    if quality is None:
        quality = "mrr" if surface == "seed" else "precision"
    allowed_quality = ("mrr", "recall") if surface == "seed" else ("precision", "recall")
    if quality not in allowed_quality:
        raise ValueError(f"quality must be {' or '.join(allowed_quality)}")
    for name, v, least in (("windows", windows, 0), ("min_slice", min_slice, 1)):
        if isinstance(v, bool) or not isinstance(v, int) or v < least:
            raise ValueError(f"{name} must be a whole number of at least {least}")
    (old, a), (new, b) = _policy(baseline, "baseline", surface), _policy(candidate, "candidate", surface)
    every = _clean(items)
    items = _replayable(every, a or b, surface)
    if not items:
        need = "seed settings need items with a `seed_case`" if surface == "seed" \
            else "settings need items with a `case`"
        raise ValueError(f"no item can be replayed: {need}")
    metric_names = SEED_METRICS if surface == "seed" else METRICS
    rows = [(old(i), new(i)) for i in items]
    pairs = {m: _pair([r[m] for r, _ in rows], [r[m] for _, r in rows]) for m in metric_names}
    sides = ("baseline", "candidate")
    slices = {name: {"n": len(at), "counted": len(at) >= min_slice,
                     **{side: statistics.fmean(pairs[quality][side][i] for i in at) for side in sides}}
              for name, at in _slices(items, windows).items() if at}
    about = prompt_pairs(*prompts) if prompts is not None else None
    metrics = {}
    for side in sides:
        mean = statistics.fmean(pairs[quality][side])
        worst = min([mean, *(s[side] for s in slices.values() if s["counted"])])
        cost = statistics.fmean(pairs["chars_per_task"][side])
        if about:
            cost += statistics.fmean(about["chars"][side])
            worst = min(worst, *about["contract"][side])
        metrics[side] = {"quality": mean, "efficiency": -cost, "robustness": worst}
    return {"n": len(items), "skipped": len(every) - len(items), "quality": quality, "surface": surface,
            "ids": [i["id"] for i in items], "metrics": metrics, "pairs": pairs, "slices": slices, "prompts": about}


def _replayable(items, needs_case, surface="context") -> list:
    if not needs_case:
        return list(items)
    if surface == "seed":
        return [i for i in items if isinstance(i.get("seed_case"), dict) and bool(i["seed_case"].get("gold"))]
    return [i for i in items if isinstance(i.get("case"), dict)]


def _gate_options(options) -> dict:
    """What `gate` hands on to `evaluate_gates`, tried on made-up scores so that a wrong one raises before any use."""
    if set(options) & {"mode", "paired"}:
        raise ValueError("the pairs decide `mode` and `paired`")
    evaluate_gates([1.0, 1.0], [0.0, 0.0], **options)
    return options


def gate(result, metric=None, **options) -> GateReport:
    """T011's gates on what `run_tier_a` gave: is the candidate better on `metric` (default: the result's `quality`)
    by more than noise? For context, mean recall must not fall below baseline. For seed, the paired secondary metric
    (`recall` when gating `mrr`, `mrr` when gating `recall`) and mean cost must not regress. It must break no prompt.
    `options` go to `gates.evaluate_gates` (min_samples, min_delta, confidence, seed, ...)."""
    surface = result.get("surface", "context")
    metric_names = SEED_METRICS if surface == "seed" else METRICS
    metric = metric or result["quality"]
    if metric not in metric_names:
        raise ValueError(f"metric must be one of {', '.join(metric_names)}")
    options = _gate_options(options)
    if "secondary_threshold" not in options and "secondary_score" not in options:
        sec = "mrr" if surface == "seed" and metric == "recall" else "recall"
        sec_scores = {side: statistics.fmean(result["pairs"][sec][side]) for side in ("baseline", "candidate")}
        options = {**options, "secondary_score": sec_scores["candidate"], "secondary_mode": "max",
                   "secondary_threshold": sec_scores["baseline"] - 1e-9}
    pair = result["pairs"][metric]
    mode = "min" if metric == "chars_per_task" else "max"
    report = evaluate_gates(pair["candidate"], pair["baseline"], mode, **options)
    extra = []
    if surface == "seed" and metric != "chars_per_task":
        cost = {side: statistics.fmean(result["pairs"]["chars_per_task"][side]) for side in ("baseline", "candidate")}
        limit = cost["baseline"] + 1e-9
        extra.append({"name": "cost", "passed": cost["candidate"] <= limit, "value": cost["candidate"],
                      "op": "<=", "threshold": limit})
    if result.get("prompts"):
        share = statistics.fmean(result["prompts"]["contract"]["candidate"])
        extra.append({"name": "prompts", "passed": share >= 1, "value": share, "op": ">=", "threshold": 1.0})
    if not extra:
        return report
    gates = [*report.gates, *extra]
    ok = report.passed and all(g["passed"] for g in extra)
    bad = [g["name"] for g in extra if not g["passed"]]
    if not bad:
        return GateReport(ok, gates, report.summary)
    prefix = "rejected: the candidate breaks a prompt; " if "prompts" in bad else \
        f"rejected: {', '.join(bad)} regressed; "
    return GateReport(ok, gates, prefix + report.summary)


# --------------------------------------------------------------------------- Tier B: the patched harness, wrapped

def wrap_refusal(ws) -> str:
    """Why patched code may not run here, or ''. What `replay.blocked` asks of the wrap, with no way round it: checks
    on GitHub or the cluster do not stand in for one."""
    return "" if "{cmd}" in (ws.cfg["runner"].get("wrap") or "") else \
        "a patched harness only runs inside a [runner] wrap with {cmd}, and there is none"


def run_tier_b(ws, base_commit, patch_diff, *, tests=SECURITY_TESTS, timeout=1800) -> dict:
    """Try a patch to the harness (a unified diff against `base_commit`): does every module import and `ham --help`
    answer (`selfupdate.TRY`), and do the security and fence tests pass? Each step runs inside the [runner] wrap in a
    fresh copy of the patched tree, so that no step can prepare the next one's files; `{dir}` is that copy and `{tmp}`
    an empty folder. The first step that fails is the last one run.

    Gives plain JSON: `status` is `refused` (no usable wrap: nothing was run, nothing was unpacked), `rejected` (the
    patch does not apply), `failed` or `passed`; `ok` is true for `passed` only; `tree` is the git tree that was run,
    the same id `meta_safety` gives. `steps` has each one's exit status and the end of its stdout and stderr.

    This repository's tree, index, objects and `.hamstercule/` are not written to. What else the code can reach is up
    to the wrap. Run `meta_safety.check_patch_safety` first: a patch that edits these tests would pass them."""
    if not isinstance(patch_diff, str):
        raise ValueError("patch_diff must be text")
    if isinstance(tests, (str, bytes)) or not tests or not all(
            isinstance(t, str) and t and t[0] not in "-/" and ".." not in PurePosixPath(t).parts for t in tests):
        raise ValueError("tests must be a list of paths inside the repository")
    if not _finite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    res = {"status": "refused", "ok": False, "reason": wrap_refusal(ws), "base": None, "tree": None, "steps": []}
    if res["reason"]:
        return res
    base = rev(ws.root, str(base_commit))
    if not base:
        return {**res, "status": "rejected", "reason": "the base is not a commit of this repository"}
    res["base"] = base
    tmp = Path(tempfile.mkdtemp(prefix="ham-meta-replay-")).resolve()
    try:
        repo = tmp / "git"          # outside {dir} and {tmp}: it borrows this repository's objects
        repo.mkdir()
        tree, why = meta_safety._apply(ws.root, repo, base, patch_diff)
        if not tree:
            return {**res, "status": "rejected", "reason": f"the patch does not apply to its base: {why}"}
        res["tree"] = tree
        tar = git(repo, "archive", "--format=tar", tree, binary=True)
        python = lambda at, *args: shlex.join(      # noqa: E731
            ["env", f"PYTHONPATH={at}", "PYTHONDONTWRITEBYTECODE=1", "python3", *args])
        for name, cmd in (
                ("import", lambda at: python(at, "-c", f"{selfupdate.TRY}\nprint({_DONE!r})", str(at))),
                ("security", lambda at: python(at, "-m", "unittest", *tests))):
            try:
                untar(tar, tmp / name / "tree")
            except (tarfile.TarError, OSError, ValueError):
                return {**res, "status": "rejected", "reason": "the patched tree cannot be unpacked safely"}
            (tmp / name / "tmp").mkdir()
            at = tmp / name / "tree"
            step = {"name": name, **_wrapped(ws, cmd(at), at, tmp / name / "tmp", timeout)}
            why = _step_failed(step)
            res["steps"].append(step)
            if why:
                return {**res, "status": "failed", "reason": f"{name}: {why}"}
        return {**res, "status": "passed", "ok": True, "reason": ""}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _step_failed(step) -> str:
    """Why a step is no pass, or ''. Exit status 0 is not enough: a module that exits while it is imported gives it."""
    if step["timed_out"]:
        return f"no answer within {step['timed_out']:g}s"
    if step["exit"]:
        return f"exited {step['exit']}"
    if step["name"] == "import":
        return "" if step["stdout"].rstrip().endswith(_DONE) else "it stopped before every module was imported"
    ran = re.findall(r"^Ran (\d+) tests? in .*\n\s*OK(.*)$", step["stderr"], re.M)
    skipped = re.search(r"skipped=(\d+)", ran[-1][1]) if ran else None
    return "" if ran and int(ran[-1][0]) > int(skipped[1] if skipped else 0) else "it exited before any test had run"


def _wrapped(ws, cmd, tree, tmp, timeout) -> dict:
    """Run one command inside the [runner] wrap. The wrap's own environment is this process's without what looks like
    a credential and without what would send Python or `ham` elsewhere."""
    full = gate_.fill(ws.cfg["runner"]["wrap"], dir=shlex.quote(str(tree)), tmp=shlex.quote(str(tmp)),
                      cmd=shlex.quote(cmd))
    env = {**{k: v for k, v in os.environ.items() if not _SECRET.search(k)}, "TMPDIR": str(tmp)}
    t0, late = time.time(), None
    p = subprocess.Popen(full, shell=True, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)
    bufs = (bytearray(), bytearray())
    readers = [threading.Thread(target=gate_._drain, args=(pipe, b), daemon=True)
               for pipe, b in zip((p.stdout, p.stderr), bufs)]
    for r in readers:
        r.start()
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        late = timeout
    finally:
        gate_._end(p)               # what it left running goes too: its folder is about to
        for r, pipe in zip(readers, (p.stdout, p.stderr)):
            r.join(timeout=5)
            if not r.is_alive():
                pipe.close()
    out, err = (defuse(terminal(bytes(b).decode(errors="replace")))[-TAIL:] for b in bufs)
    return {"exit": None if late else p.returncode, "timed_out": late, "seconds": round(time.time() - t0, 1),
            "stdout": out, "stderr": err}


# --------------------------------------------------------------------------- the holdout and its budget

@contextlib.contextmanager
def _locked(where, make=False):
    """Hold the folder's lock, against other processes and other threads of this one. Gives its descriptor."""
    if make:
        where.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(where / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _load(where, fd, max_uses=None) -> HoldoutBudget:
    """The saved budget, or a new one of `max_uses` where none was ever saved. The lock is held."""
    try:
        budget = HoldoutBudget.from_json((where / BUDGET).read_text())
    except FileNotFoundError:
        if os.fstat(fd).st_size:            # `_save` leaves a mark in the lock file
            raise ValueError("the holdout's budget was removed: it does not count as unused") from None
        if max_uses is None:
            raise ValueError("no holdout budget has been started here") from None
        return HoldoutBudget(max_uses)
    if max_uses is not None and budget.max_uses != max_uses:
        raise ValueError(f"this holdout's budget is {budget.max_uses} uses, not {max_uses}: "
                         "a new one needs a new epoch")
    return budget


def _save(where, fd, budget):
    write_private(where / BUDGET, budget.to_json())
    os.pwrite(fd, b"1", 0)


def holdout_budget(ws, holdout_dir) -> HoldoutBudget:
    """A copy of the saved budget, to look at. Spending goes through `spend_holdout`."""
    where = private_dir(ws, holdout_dir)
    if not where.is_dir():
        raise ValueError("no holdout budget has been started here")
    with _locked(where) as fd:
        return _load(where, fd)


def spend_holdout(ws, holdout_dir, candidate_id, evaluator, max_uses=1) -> dict:
    """Spend one use and save that, in one locked step, before the holdout is looked at: a run that dies has had its
    look. Gives the entry, its score still None. Raises HoldoutExhausted when no use is left. `max_uses` counts the
    first time; later it has to be the same."""
    where = private_dir(ws, holdout_dir)
    with _locked(where, make=True) as fd:
        budget = _load(where, fd, max_uses)
        entry = budget.record(candidate_id, evaluator, None)
        _save(where, fd, budget)
    return entry


def _score_use(where, use, score):
    """Write down what a use that was spent came to."""
    with _locked(where) as fd:
        d = _load(where, fd).to_dict()
        d["entries"][use - 1]["score"] = score
        _save(where, fd, HoldoutBudget.from_dict(d))


def holdout_gate(ws, holdout_dir, candidate_id, baseline, candidate, *, max_uses=1, evaluator="meta_replay.run_tier_a",
                 metric=None, prompts=None, **options) -> dict:
    """Spend one use of the holdout frozen in `holdout_dir` on this candidate, and say whether it passed `gate` there.
    Raises HoldoutExhausted, with nothing read out, once the uses are spent, and ValueError, with none spent, for
    arguments that could not have given a verdict.

    What comes back is all that may be shown: {"passed", "gates": {name: passed}, "error", "candidate_id", "use",
    "max_uses", "remaining"}. No score is in it, since scores of repeated looks are what a search overfits to; the
    mean gain is kept in the private budget. A replay that broke is no pass, and `error` is only its kind: the
    message could quote an item."""
    surface = _policy_surface(baseline, candidate)
    metric_names = SEED_METRICS if surface == "seed" else METRICS
    if metric is None:
        metric = "mrr" if surface == "seed" else "precision"
    if metric not in metric_names:
        raise ValueError(f"metric must be one of {', '.join(metric_names)}")
    options = _gate_options(options)
    needs = _policy(baseline, "baseline", surface)[1] | _policy(candidate, "candidate", surface)[1]
    if prompts is not None:
        prompt_pairs(*prompts)
    where = private_dir(ws, holdout_dir)
    items = _manifest(where)["holdout"]
    if not _replayable(items, needs, surface):
        need = "seed settings need items with a `seed_case`" if surface == "seed" \
            else "settings need items with a `case`"
        raise ValueError(f"no item of the holdout can be replayed: {need}")
    entry = spend_holdout(ws, holdout_dir, candidate_id, evaluator, max_uses)
    out = {"passed": False, "gates": {}, "error": None, "candidate_id": candidate_id, "use": entry["use"],
           "max_uses": max_uses, "remaining": max_uses - entry["use"]}
    quality = metric if metric in ("precision", "recall", "mrr") else ("mrr" if surface == "seed" else "precision")
    try:
        result = run_tier_a(items, baseline, candidate, prompts=prompts, quality=quality)
        report, gain = gate(result, metric, **options), statistics.fmean(result["pairs"][metric]["delta"])
    except Exception as e:      # noqa: BLE001  its text may quote an item
        return {**out, "error": type(e).__name__}
    _score_use(where, entry["use"], -gain if metric == "chars_per_task" else gain)
    return {**out, "passed": report.passed, "gates": {g["name"]: g["passed"] for g in report.gates}}
