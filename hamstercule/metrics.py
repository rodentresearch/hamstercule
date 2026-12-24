"""What a run can say about itself: how often leases lapse, work comes back, reviewers disagree, and checks of
one's own work had to be accepted. Computed from the files a run already keeps; nothing is collected elsewhere.

These are the numbers to watch before trusting a setup with more agents: no published study covers verified
collaboration between agents of different owners, so a run has to measure itself.
"""
from __future__ import annotations

import bisect
import copy
import datetime
import functools
import hashlib
import itertools
import json
import math
import random
import re
import statistics
import time
from collections import Counter
from fractions import Fraction
from pathlib import Path

from . import board, feed, gitio, messages, monitor, standing, stream
from .engine import family, superseded
from .hub import MEASURE_KINDS, measure

NOT_MEASURED = [
    "catch rate on planted errors: plant a known-wrong change or entry and see whether review rejects it",
    "the same work by one agent on the same budget: the baseline every multi-agent number should be read against",
    'what the rounds add over plain sampling: run the same problem with round.control = "independent" (provers '
    'share nothing) and "random" (each sees three earlier accepted results drawn at random), and compare the '
    "champions at the same number of agent calls",
]


def rate(part, whole):
    return round(part / whole, 3) if whole else None


def sent_back_why(e) -> str:
    """Why the hub sent a task back, in four words: conflict, check, already_present or other."""
    why = " ".join(map(str, e.get("why") or []))
    return "conflict" if "conflicts in" in why else "check" if "the check" in why else \
        "already_present" if "already there" in why else "weakened_tests" if "weakens tests" in why else "other"


def spread(xs) -> dict:
    """Median and p90 (nearest rank) of the values there are, and how many: a missing value is skipped, never 0."""
    xs = sorted(xs)
    return {"median": statistics.median(xs) if xs else None,
            "p90": xs[math.ceil(0.9 * len(xs)) - 1] if xs else None, "n": len(xs)}


def task_kind(ws, tid) -> str:
    """do, research, review, triage, prove, ...: a board task's kind from its descriptor, any other from its id."""
    item, _, part = str(tid).partition(".")
    part = part.split(".")[0]
    if part == "do":
        return (board.descriptor(ws, item) or {}).get("kind") or "do"
    return part or "other"


def agents(ws, ev) -> dict:
    """What each agent process run did, as its node measured it (stream.Activity's `measure`): the snapshot of each
    run with the highest seq, from `agent_measure` events (the final one, which wins a tie) and the `measure` inside
    `agent_activity`; what became of the work it was part of; and totals per program. `agent_activity` from nodes
    too old to measure is only counted, since it cannot be put down to a program."""
    best, first, last, legacy = {}, {}, {}, {}
    for i, e in enumerate(ev):
        if e["event"] == "agent_measure":
            m, final = measure(e), 1
        elif e["event"] == "agent_activity" and "measure" in e:
            m, final = measure(e["measure"]), 0
        else:
            if e["event"] == "agent_activity":
                c = e.get("calls")
                legacy[str(e.get("task"))] = legacy.get(str(e.get("task")), 0) + \
                    (c if isinstance(c, int) and not isinstance(c, bool) and c > 0 else 0)
            continue
        if not m:
            continue
        first.setdefault(m["run"], i)
        last[m["run"]] = i
        if m["run"] not in best or (m["seq"], final) >= best[m["run"]][0]:
            best[m["run"]] = ((m["seq"], final), {"task": e.get("task"), "node": e.get("node"), **m})
    # where each task's work went, in the order of the log (`t` is whole seconds, so it ties)
    handed, verdicts, sent_back = {}, {}, {}
    for i, e in enumerate(ev):
        if e["event"] in ("submitted", "lease_released", "lease_expired"):
            handed.setdefault((e.get("task"), e.get("node")), []).append(i)
        elif e["event"] in ("task_completed", "task_sent_back"):
            verdicts.setdefault(e.get("task"), []).append(i)
            if e["event"] == "task_sent_back":
                sent_back.setdefault(e.get("task"), []).append(i)
    opened, scored, leased_t = {}, {}, {}
    for i, e in enumerate(ev):
        if e["event"] == "leased" and _num(e.get("t")) and math.isfinite(e["t"]):
            leased_t.setdefault(str(e.get("task")).split(".")[0], e["t"])
        if e["event"] == "task_open" or (e["event"] == "leased" and isinstance(e.get("arms"), dict)):
            opened.setdefault(e.get("task"), []).append((i, e.get("arms")))
        elif e["event"] == "seed_scored" and isinstance(e.get("off"), bool):
            scored[e.get("task")] = e["off"]
    after = lambda idx, i: idx[bisect.bisect_right(idx, i)] if idx and idx[-1] > i else None
    runs = []
    for run, (_, r) in sorted(best.items(), key=lambda kv: last[kv[0]]):
        r = {k: r[k] for k in ("v", "task", "node", "program", "run", "ended", "elapsed_ms", "calls", "child", "failed",
                               "kinds", "contains", "first_edit_attempt_ms", "first_edit_ms", "before_edit")}
        r["v"] = r["v"] if isinstance(r["v"], int) and not isinstance(r["v"], bool) else 0
        item = str(r["task"]).split(".")[0]
        r["item"] = item
        r["leased_t"] = leased_t.get(item)
        r["started"] = r["calls"] > 0
        diff = (board.descriptor(ws, item) or {}).get("difficulty")
        r["difficulty"] = diff if diff in DIFFICULTIES else "unlabelled"
        r["attempt"] = (1 + bisect.bisect_left(sent_back.get(item, ()), first[run])
                        + bisect.bisect_left(sent_back.get(f"{item}.do", ()), first[run]))
        r["kind"], r["seq"] = task_kind(ws, r["task"]), best[run][1]["seq"]
        if r["kind"] == "do":
            r["arms"] = arms_of(opened, scored, r["task"], first[run], ARMS)
        r["outcome"], r["settled_at"] = "not_handed_in", None
        j = after(handed.get((r["task"], r["node"])), last[run])
        if j is not None and ev[j]["event"] == "submitted":
            k = after(sorted(set(verdicts.get(item, [])) | set(verdicts.get(r["task"], []))), j)
            if k is None:
                r["outcome"] = "pending"
            elif ev[k]["event"] == "task_completed":     # done as no change (T161): settled, not landed
                r["outcome"] = "no_change" if ev[k].get("outcome") == "no change" else "landed"
                r["settled_at"] = k
            else:
                r["outcome"], r["reason"], r["settled_at"] = "sent_back", sent_back_why(ev[k]), k
        runs.append(r)

    def totals(group):
        out = {}
        for prog in sorted({r["program"] for r in group}):
            out[prog] = {f"v{v}": tally([r for r in group if r["program"] == prog and r["v"] == v])
                         for v in sorted({r["v"] for r in group if r["program"] == prog})}
            out[prog]["versions"] = {k: t["runs"] for k, t in out[prog].items()}
        return out

    def tally(mine):
        done = [r for r in mine if r["ended"]]
        landed = sum(r["outcome"] == "landed" for r in mine)
        same = sum(r["outcome"] == "no_change" for r in mine)
        back = [r for r in mine if r["outcome"] == "sent_back"]
        before = [r["before_edit"] for r in done if r["before_edit"]]
        kinds = {k: sum(r["kinds"][k] for r in mine) for k in MEASURE_KINDS}
        calls = sum(r["calls"] for r in mine)
        return {"runs": len(mine), "ended": len(done),
                "with_edit": sum(r["first_edit_ms"] is not None for r in mine),
                "no_edit": sum(r["first_edit_ms"] is None for r in done),
                "landed": landed, "no_change": same, "sent_back": len(back), "settled": landed + same + len(back),
                "rework_rate": rate(len(back), landed + same + len(back)),
                "sent_back_why": dict(Counter(r["reason"] for r in back)),
                "pending": sum(r["outcome"] == "pending" for r in mine),
                "not_handed_in": sum(r["outcome"] == "not_handed_in" for r in mine),
                **{k: spread(r[k] for r in done if r[k] is not None)
                   for k in ("elapsed_ms", "first_edit_ms", "calls")},
                "before_edit": {**{k: spread(b[k] for b in before)["median"]
                                   for k in ("calls", "read", "search")}, "n": len(before)},
                "kinds": kinds, "calls_total": calls, "unknown_share": rate(kinds["unknown"], calls)}

    # Opened `do` items per cell, run-wide: items whose FIRST `task_open` carries a dict `arms` with bool values,
    # and precedes the end of the A/B window (AMEND window_end). Later items are after the window: their runs are
    # excluded from the units and the items from the SRM counts.
    # Items the board canceled or replaced (supersede or split) never ran as A/B items: they are left out of the
    # opened and not-settled counts. Failed and sent-back items stay in: they are real attrition.
    wend = window_end(ws, ev)
    dropped = {str(e["task"]).split(".")[0] for e in ev
               if e.get("event") in ("task_canceled", "task_superseded") and e.get("task")}
    first_open, opened_items = {}, {}
    for i, e in enumerate(ev):
        if e["event"] != "task_open" or not e.get("task") or task_kind(ws, e["task"]) != "do":
            continue
        item = str(e["task"]).split(".")[0]
        if item in first_open:
            continue
        first_open[item] = i
        if (wend is not None and i > wend) or item in dropped:
            continue
        arms = e.get("arms")
        if isinstance(arms, dict) and all(isinstance(arms.get(a), bool) for a in CORE_ARMS):
            opened_items[item] = f"seed_{'on' if arms['seed'] else 'off'}/map_{'on' if arms['map'] else 'off'}"
    opened_counts = {c: sum(1 for cell in opened_items.values() if cell == c) for c in CELLS}

    ab, pooled = {}, {}
    do_runs = [r for r in runs if r["kind"] == "do"]
    for r in do_runs:
        r["after_window"] = wend is not None and first_open.get(r["item"], -1) > wend
    versions = sorted({r["v"] for r in do_runs})
    by_vp, settled_items = {}, set()
    for v in versions:
        mine = [r for r in do_runs if r["v"] == v]
        for prog in sorted({r["program"] for r in mine}):
            us, excl = units(runs, prog, v)
            by_vp[(v, prog)] = (us, excl)
            settled_items.update(r["item"] for r in us)
    not_settled_counts = {c: sum(1 for item, cell in opened_items.items()
                                 if cell == c and item not in settled_items)
                          for c in CELLS}
    for v in versions:
        mine = [r for r in do_runs if r["v"] == v]
        all_u, all_excl = [], Counter({k: 0 for k in EXCLUDE_REASONS})
        for prog in sorted({r["program"] for r in mine}):
            us, excl = by_vp[(v, prog)]
            us, at = freeze(us)
            excl = excl + Counter({"after final": len(by_vp[(v, prog)][0]) - len(us)})
            excl = Counter({k: excl.get(k, 0) for k in EXCLUDE_REASONS})
            ab.setdefault(prog, {})[f"v{v}"] = {
                **ab_block(us, opened=opened_counts, not_settled=not_settled_counts,
                           prereg=(v == PREREG_CLASSIFIER), window_ended=wend is not None),
                "sensitivity": sensitivity(us, prereg=(v == PREREG_CLASSIFIER), window_ended=wend is not None),
                "units": [r["item"] for r in us],
                "excluded": dict(excl),
                "frozen_at": None if at is None else {"event": at, "name": ev[at]["event"],
                                                      "task": str(ev[at].get("task")), "n": len(us)},
                "prereg": v == PREREG_CLASSIFIER,
            }
            all_u.extend(us)
            all_excl.update(excl)
        pooled[f"v{v}"] = {
            "label": "exploratory",
            **ab_block(all_u, strata_of=lambda r: f"{r['program']}/{r['difficulty']}",
                       opened=opened_counts, not_settled=not_settled_counts,
                       prereg=(v == PREREG_CLASSIFIER)),
            "units": [r["item"] for r in all_u],
            "excluded": dict(all_excl),
            "prereg": v == PREREG_CLASSIFIER,
        }
    ab = {prog: ab[prog] for prog in sorted(ab)}
    ab_no_units = [prog for prog, vs in ab.items() if not any(b["units"] for b in vs.values())]
    return {"runs": runs, "by_program": totals([r for r in runs if r["kind"] == "do"]),
            "by_program_other_kinds": totals([r for r in runs if r["kind"] != "do"]),
            "ab": ab, "ab_pooled": pooled, "ab_no_units": ab_no_units, "ab_window_ended": wend is not None,
            "legacy": {"tasks": len(legacy), "calls": sum(legacy.values())}}


# The A/B arms of a `do` task (board.issue's task_open `arms`): the seed and the code map are the pre-registered
# 2x2 (CELLS, the count rule, SRM); the context skill (T182), the context selector (T184) and the refocus notes
# (T212, drive.Refocus) and the feed (feed.py; split by feed.hidden, not by one bit) are each reported as their own
# on/off comparison beside them, never crossed into more cells.
# A task_open without an arm's key was not in that arm's experiment: its runs count for the arms they do have.
CORE_ARMS = ("seed", "map")
ARMS = CORE_ARMS + ("skill", "context", "refocus", "feed")
ARM_BITS = {"seed": 0, "map": 1, "skill": 2, "context": 3, "refocus": 4}   # board.issue: the bit that turns it off
CELLS = tuple(f"seed_{s}/map_{m}" for s in ("on", "off") for m in ("on", "off"))
MIN_SIDE = 5            # units on each side of a factor before its main effect is given
DIFFICULTIES = ("easy", "medium", "hard")
EXCLUDE_REASONS = ("never started", "arms unknown", "attempt > 1", "not handed in", "pending", "duplicate",
                   "after window", "after final")
METRICS = ("first_edit_ms", "elapsed_ms", "calls", "before_read", "before_search")
EXACT_CAP = 20000
SAMPLE_DRAWS = 10000

PREREG = {
    "window": "do tasks whose first task_open carries arms, from T092 (t=1796153477) to the loop-3 test stage",
    "unit": "first settled attempt of each do item (landed or sent back), per program and classifier version",
    "exclude": ["kind != do", "classifier v != CLASSIFIER", "calls == 0 (never started)", "not handed in",
                "pending", "attempt > 1", "arms unknown"],
    "primary": "seed main effect on log first_edit_ms, difficulty-stratified, two-sided, alpha 0.10",
    "secondary": ["map main effect on log first_edit_ms",
                  "both factors on log elapsed_ms, log1p calls, log1p before_edit.read, log1p before_edit.search"],
    "strata": "descriptor difficulty (easy/medium/hard/unlabelled)",
    "final_at": "n >= 16 settled units with >= 3 in every cell, or the test stage, whichever is first; one look",
    "success": "ratio on/off <= 0.80 and the 90% interval upper end < 1.00",
    "harm": "the 90% interval lower end > 1.00 on the primary metric",
    "guardrail": "sent back (on side) - sent back (off side) <= 1 task, and the on side rate <= 25%",
    "otherwise": "not shown: report the estimate and interval, and claim no effect",
    "estimator": ("difference in means of the transformed metric, on minus off, within difficulty strata, weighted "
                  "by stratum size, over strata with both sides; two-sided randomization p from exact relabellings "
                  "within strata when there are at most 20000, else 10000 draws of random.Random(0); 90% interval "
                  "by test inversion over shifts on a 0.02 log grid"),
    "assignment": ("task-number bits in board.issue: alternation by posting order, not randomization, so p and "
                   "interval are model-based"),
}
PREREG_DIGEST = hashlib.sha256(json.dumps(PREREG, sort_keys=True).encode()).hexdigest()[:12]
# The CLASSIFIER that PREREG's "classifier v != CLASSIFIER" meant when it was registered (AMEND and AMEND-2: "CLASSIFIER
# 2" unchanged). A later classifier is not pre-registered: its blocks are exploratory, and v2's stay as they were.
PREREG_CLASSIFIER = 2
# The one declared amendment of PREREG (T124 report, (a) and Recommendation 1). Its digest is pinned: never edit it.
AMEND = {
    "amends": "fa555fc75447",
    "type": "sample size / stopping rule",
    "reason": ("the loop-3 test stage (T120) ended the PREREG window with every pre-registered verdict at n too "
               "small; MIN_SIDE was not met, so no estimate was computed and no alpha was spent; the window is "
               "extended once, on unit counts only"),
    "timing": "after the data were accessed, before any pre-registered estimate existed",
    "exposures": [
        "(i) the T120 report printed per-unit first-edit times of every window unit by cell",
        "(ii) ham metrics printed the effects of the exploratory pooled block, with status final (n=18)",
        "(iii) T124 saw those pooled numbers in its job output and masked them in what it handed in",
        "(iv) the loop-3 feedback and the loop-4 brainstorm decided the extension because n was too small, "
        "not on an effect",
        "(v) the latest-runs table of ham metrics prints per-run first-edit times and is not masked",
    ],
    "final_at": ("per program: n >= 16 settled units with >= 3 in every cell, or the first task_open of the loop-4 "
                 "ab-final test task, whichever is first; one look"),
    "window_end": ("do items whose first task_open precedes the first task_open of the loop-4 ab-final test task; "
                   "later items are excluded as after window, and units still pending at the snapshot as pending"),
    "masked": ("while a block is interim, ham metrics (text and --json) prints no effect, ratio, interval, p or "
               "verdict for it, for the pre-registered and the pooled blocks; the pooled block is exploratory and "
               "is unmasked only when the window has ended"),
    "sensitivity": ("the primary and secondary effects again with strata period x difficulty, period = before or "
                    "after t 1796163266 (T119, commit 1667ea0, landed) by the first leased event of the item; "
                    "reported beside the primary result, never replacing it"),
    "unchanged": ("PREREG, CLASSIFIER 2, RULES_DIGEST, the task-number bit rule, MIN_SIDE, the estimator and the "
                  "verdict rule"),
}
AMEND_DIGEST = hashlib.sha256(json.dumps(AMEND, sort_keys=True).encode()).hexdigest()[:12]
MASKED = f"masked until final (AMEND {AMEND_DIGEST})"
AMEND_SPLIT_T = 1796163266      # AMEND sensitivity: T119 (commit 1667ea0, sandboxed agents) landed at this t
PERIODS = ("before", "after", "unknown")
AB_FINAL_TEST = {"n": 4, "track": "ab-final", "stage": "test"}     # loop.tag()'s `loop` on the task that ends it
# The second declared amendment (T146, from T143's deviations 8 and 9 and its 'What to change' 1-4). It fixes the
# instrument only: PREREG and AMEND stay as pinned, and so do the verdict rule and the estimator. Its digest is
# pinned: never edit it.
AMEND2 = {
    "amends": "74bdf4b7a253",
    "type": "instrument: stopping rule, blinding and reporting",
    "reason": ("T143 found that ab_block kept adding units after the count rule first held, so 'one look' allowed "
               "looks at n=17 and n=20; that interim blocks were unmasked once the count rule held, so a new "
               "pre-registration was not blind from its first commit; that the AMEND_COMMIT stamp had 8 characters "
               "where git prints 7; and that the SRM opened and not-settled counts are run-wide, not per program"),
    "timing": ("after the frozen seed x code-map A/B closed (T143 opened) and its verdicts were read; T143 reports "
               "the same primary verdicts (Claude seed and map not shown) at n=17 and n=20; at n=17 the AMEND "
               "sensitivity split reads harm for Claude's map, where n=20 read not shown (T146)"),
    "final_at": ("count: a per-program block's units are fixed at the event where its count rule first holds (the "
                 "settling event at which n >= 16 settled units with >= 3 in every cell first hold); units that "
                 "settle later are excluded as after final"),
    "masked": ("ham metrics (text and --json) masks every per-program and pooled block until the A/B window ends, "
               "whatever the count rule says"),
    "commit": "AMEND and AMEND-2 name their landing commits by the first 7 characters of the sha, with or without git",
    "srm": ("opened and not settled count every program's window items and are labelled run-wide; units are the "
            "block's own"),
    "unchanged": ("PREREG, AMEND, CLASSIFIER 2, RULES_DIGEST, the task-number bit rule, MIN_SIDE, the estimator, the "
                  "verdict rule, the window end and the sensitivity split"),
}
AMEND2_DIGEST = hashlib.sha256(json.dumps(AMEND2, sort_keys=True).encode()).hexdigest()[:12]
MASKED2 = f"masked until the A/B window ends (AMEND-2 {AMEND2_DIGEST})"


def window_end(ws, ev) -> int | None:
    """Index in `ev` of the first `task_open` of the loop-4 ab-final test task (AMEND final_at and window_end): the
    first whose item's board descriptor has `loop` == AB_FINAL_TEST. None while the window is open."""
    loops = {}
    for i, e in enumerate(ev):
        if e.get("event") != "task_open" or not e.get("task"):
            continue
        item = str(e["task"]).split(".")[0]
        if item not in loops:
            loops[item] = (board.descriptor(ws, item) or {}).get("loop")
        if loops[item] == AB_FINAL_TEST:
            return i
    return None


# The commits that added PREREG and AMEND, stamped so that a copy without .git (a compute job) still names them.
# A commit cannot hold its own hash, so each stamp lands after its marker (T139). Every stamp and every sha from git
# is SHORT characters long (AMEND-2), so output is the same with and without .git, whatever git's own abbreviation.
SHORT = 7
PREREG_COMMIT = "1f07d9d"
AMEND_COMMIT = "b7640a6"
AMEND2_COMMIT = None            # not stamped yet: a later commit stamps it, as T139 did for AMEND
UNSTAMPED = "a commit not stamped yet"


def landed_in(marker: str, fallback: str | None) -> str:
    """The first SHORT characters of the sha of the oldest commit whose diff adds or removes `marker` in
    hamstercule/metrics.py; `fallback` when git fails or finds nothing (no .git in a compute job's copy), and
    UNSTAMPED when that is None too."""
    fallback = fallback[:SHORT] if fallback else UNSTAMPED
    here = Path(__file__).resolve()
    try:
        rc, out, _ = gitio.git_rc(here.parent, "log", "--format=%H", f"-S{marker}", "--", here.name)
    except OSError:
        return fallback
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[-1][:SHORT] if rc == 0 and lines else fallback


@functools.lru_cache(maxsize=1)
def prereg_commit() -> str:
    """Short sha of the commit that added `PREREG = {`, computed once per process; PREREG_COMMIT without git."""
    return landed_in("PREREG = {", PREREG_COMMIT)


@functools.lru_cache(maxsize=1)
def amend_commit() -> str:
    """Short sha of the commit that added `AMEND = {`, computed once per process; AMEND_COMMIT without git."""
    return landed_in("AMEND = {", AMEND_COMMIT)


@functools.lru_cache(maxsize=1)
def amend2_commit() -> str:
    """Short sha of the commit that added `AMEND2 = {`, computed once per process; AMEND2_COMMIT (or UNSTAMPED)
    without git."""
    return landed_in("AMEND2 = {", AMEND2_COMMIT)


def mask(a: dict, window: bool = True) -> dict:
    """A deep copy of `agents()` with every interim per-program A/B block and every pooled (exploratory) block
    masked under AMEND: each effect with a ratio becomes a `why` with its n_on and n_off, and every verdict reads
    MASKED. Cells, counts, SRM, balance, the unit summary and the guardrail stay as they are. The pooled blocks are
    unmasked once the A/B window has ended (`ab_window_ended`). A block's `sensitivity` is masked with it.
    By default (`window`, AMEND-2) a per-program block final by count is masked too (MASKED2) until the window
    ends, so that no block shows an estimate before then; `window=False` gives AMEND's mask alone."""
    out = copy.deepcopy(a)
    ended = bool(out.get("ab_window_ended"))
    blocks = [(b, MASKED if b.get("status") != "final" else MASKED2 if window and not ended else None)
              for vs in (out.get("ab") or {}).values() for b in vs.values()]
    blocks += [(b, None if ended else MASKED) for b in (out.get("ab_pooled") or {}).values()]
    for b, why in blocks:
        b["masked"] = why is not None
        if why is None:
            continue
        # A block's AMEND sensitivity split is masked exactly when the block is.
        for x in (b, b.get("sensitivity")):
            if not isinstance(x, dict):
                continue
            for f, ms in x.get("effects", {}).items():
                for m, e in ms.items():
                    if "ratio" in e:
                        ms[m] = {"why": why, "n_on": e.get("n_on"), "n_off": e.get("n_off")}
            x["verdict"] = {f: why for f in x.get("verdict", {})}
    return out


def by_count(us) -> bool:
    """AMEND final_at, by count: n >= 16 units with >= 3 in every cell."""
    c = Counter(_cell_of(r) for r in us)
    return sum(c[cell] for cell in CELLS) >= 16 and all(c[cell] >= 3 for cell in CELLS)


def freeze(us) -> tuple[list, int | None]:
    """AMEND-2 final_at: a block's units as they stood at the event where its count rule first held, and that
    event's index (`settled_at`, the verdict that settled a unit); all of `us` and None when it never held. Units
    are added in the order they settled; the ones that settle later are 'after final'."""
    order = sorted((r for r in us if isinstance(r.get("settled_at"), int)), key=lambda r: r["settled_at"])
    for i, r in enumerate(order):
        if i + 1 < len(order) and order[i + 1]["settled_at"] == r["settled_at"]:
            continue            # one event settles them together
        if by_count(order[:i + 1]):
            at = r["settled_at"]
            return [x for x in us if not isinstance(x.get("settled_at"), int) or x["settled_at"] <= at], at
    return list(us), None


def period(r) -> str:
    """AMEND sensitivity period of a run: `before` or `after` AMEND_SPLIT_T by the `t` of its item's first `leased`
    event (`leased_t`), `unknown` when there is none."""
    t = r.get("leased_t")
    if not _num(t):
        return "unknown"
    return "before" if t < AMEND_SPLIT_T else "after"


def sensitivity(us, prereg=True, window_ended=False) -> dict:
    """AMEND's pre-specified sensitivity analysis of a per-program block: the same units through `ab_block`, with
    strata period x difficulty in place of difficulty alone. Reported beside the block's own result, never in its
    place."""
    b = ab_block(us, strata_of=lambda r: f"{period(r)}/{r.get('difficulty', 'unlabelled')}", prereg=prereg,
                 window_ended=window_ended)
    return {"label": "sensitivity (AMEND)", "periods": {p: sum(1 for r in us if period(r) == p) for p in PERIODS},
            "effects": b["effects"], "verdict": b["verdict"]}


def arms_of(opened, scored, task, upto, arms=CORE_ARMS) -> dict:
    """Which A/B arm a `do` run was in, for each of `arms` (the seed and map by default; agents() asks for all ARMS,
    the skill or context arm left out where its event does not name it: that run was not in that experiment): from the `arms` of the latest `task_open` or
    `leased` event of its task at or before the run started (`opened`: task -> [(index, arms)]), else (seed only)
    from its item's `seed_scored.off` (`scored`: item -> off), else unknown. Never from the task number: the
    switches can change between loops, and parity would confound the two arms."""
    item = str(task).split(".")[0]
    out = {a: "unknown" for a in CORE_ARMS}
    seen = sorted(opened.get(task, []) + (opened.get(item, []) if item != task else []))
    k = bisect.bisect_right([i for i, _ in seen], upto)
    if k and isinstance(seen[k - 1][1], dict):
        for a in arms:
            if isinstance(seen[k - 1][1].get(a), bool):
                out[a] = "on" if seen[k - 1][1][a] else "off"
    if out["seed"] == "unknown" and item in scored:
        out["seed"] = "off" if scored[item] else "on"
    return out


def _item_key(item: str) -> tuple:
    s = str(item)
    m = re.fullmatch(r"([A-Za-z]*)(\d+)", s)
    return (0, m.group(1), int(m.group(2)), s) if m else (1, "", 0, s)


def units(runs, program, v, need_arms=True) -> tuple[list, Counter]:
    """First settled attempt of each `do` item for one program and classifier version, and counts of excluded runs.
    A/B units (`need_arms`) also leave out the runs of items first opened after the A/B window."""
    excl = Counter({k: 0 for k in EXCLUDE_REASONS})
    kept, seen = [], set()
    for r in runs:
        if r.get("program") != program or r.get("v") != v or r.get("kind") != "do":
            continue
        if need_arms and r.get("after_window"):
            excl["after window"] += 1
        elif not r.get("started"):
            excl["never started"] += 1
        elif need_arms and any((r.get("arms") or {}).get(a, "unknown") == "unknown" for a in CORE_ARMS):
            excl["arms unknown"] += 1
        elif r.get("attempt", 1) > 1:
            excl["attempt > 1"] += 1
        elif r.get("outcome") == "not_handed_in":
            excl["not handed in"] += 1
        elif r.get("outcome") == "pending":
            excl["pending"] += 1
        elif r["item"] in seen:
            excl["duplicate"] += 1
        else:
            seen.add(r["item"])
            kept.append(r)
    kept.sort(key=lambda r: _item_key(r["item"]))
    return kept, excl


def value(run, metric) -> float | None:
    """Transformed metric value for a live run or replay baseline row, or None when missing or not a number."""
    if not isinstance(run, dict):
        return None
    if metric in ("first_edit_ms", "elapsed_ms"):
        x = run.get(metric)
        return math.log(max(x, 1)) if _num(x) and math.isfinite(x) else None
    if metric == "calls":
        x = run.get("calls")
        return math.log1p(x) if _num(x) and math.isfinite(x) and x >= 0 else None
    if metric in ("before_read", "before_search"):
        be = run.get("before_edit")
        if not isinstance(be, dict):
            return None
        x = be.get("read" if metric == "before_read" else "search")
        return math.log1p(x) if _num(x) and math.isfinite(x) and x >= 0 else None
    return None


def _strata_split(on, strata):
    """Group indices by stratum (sorted); separate two-sided strata from one-sided dropped strata."""
    by = {}
    for i, s in enumerate(strata):
        by.setdefault(s, []).append(i)
    kept, dropped, n_on, n_off = [], [], 0, 0
    for s in sorted(by):
        ii = by[s]
        m = sum(1 for i in ii if on[i])
        if 0 < m < len(ii):
            kept.append((ii, m))
            n_on += m
            n_off += len(ii) - m
        else:
            dropped.append(s)
    return kept, dropped, n_on, n_off


def _r4(x: float) -> float:
    v = round(x, 4)
    return 0.0 if v == 0 else v


def effect(y, on, strata, alpha=0.10) -> dict:
    """Stratified mean difference of y (on minus off, strata weighted by size, strata with both sides only),
    two-sided randomization p (exact up to EXACT_CAP relabellings, else SAMPLE_DRAWS from random.Random(0)),
    and a (1 - alpha) interval by test inversion over constant shifts on a 0.02 grid."""
    y = [float(v) for v in y]
    on = [bool(v) for v in on]
    kept, dropped, n_on, n_off = _strata_split(on, strata)
    w = n_on + n_off
    if not w:
        return {"est": None, "ratio": None, "ci": None, "p": None, "relabellings": 0, "exact": True,
                "n_on": 0, "n_off": 0, "dropped": dropped}

    a_base = b_base = est = 0.0
    stratum_data = []
    total = 1
    for ii, m in kept:
        n = len(ii)
        c = (n * n) / (w * m * (n - m))
        ys = [y[i] for i in ii]
        gs = [1.0 if on[i] else 0.0 for i in ii]
        wy = [c * v for v in ys]
        wg = [c * g for g in gs]
        a_base -= (n / (w * (n - m))) * sum(ys)
        b_base -= (n * m) / (w * (n - m))
        est += sum(v for v, g in zip(wy, gs) if g)
        stratum_data.append((n, m, wy, wg))
        total *= math.comb(n, m)
    est += a_base

    if total <= EXACT_CAP:
        exact = True
        acc = [(a_base, b_base)]
        for n, m, wy, wg in stratum_data:
            combos = []
            for comb in itertools.combinations(range(n), m):
                sy = sg = 0.0
                for j in comb:
                    sy += wy[j]
                    sg += wg[j]
                combos.append((sy, sg))
            acc = [(a + sy, b + sg) for a, b in acc for sy, sg in combos]
        pairs = acc
    else:
        exact = False
        rng = random.Random(0)
        pairs = [(est, 1.0)]
        for _ in range(SAMPLE_DRAWS):
            sy, sg = a_base, b_base
            for n, m, wy, wg in stratum_data:
                for j in rng.sample(range(n), m):
                    sy += wy[j]
                    sg += wg[j]
            pairs.append((sy, sg))

    n_rel = len(pairs)

    def p_at(d: float) -> float:
        thresh = abs(est - d) - 1e-12
        hits = 0
        for a, b in pairs:
            if abs(a - d * b) >= thresh:
                hits += 1
        return hits / n_rel

    p0 = p_at(0.0)
    ci = None
    if p_at(est) > alpha:
        lo = hi = est
        for k in range(1, 151):
            d = est + 0.02 * k
            if p_at(d) > alpha:
                hi = d
            else:
                break
        for k in range(1, 151):
            d = est - 0.02 * k
            if p_at(d) > alpha:
                lo = d
            else:
                break
        ci = [_r4(math.exp(lo)), _r4(math.exp(hi))]
    return {
        "est": _r4(est),
        "ratio": _r4(math.exp(est)),
        "ci": ci,
        "p": _r4(p0),
        "relabellings": n_rel,
        "exact": exact,
        "n_on": n_on,
        "n_off": n_off,
        "dropped": dropped,
    }


def srm_p(counts) -> float | None:
    """Exact multinomial test of `counts` against equal shares by enumeration; None when the total is 0."""
    cs = [int(c) for c in counts]
    k, n = len(cs), sum(cs)
    if k == 0 or n <= 0 or any(c < 0 for c in cs):
        return None
    if k == 1:
        return 1.0
    fact = [math.factorial(i) for i in range(max(n, k) + 1)]
    w_obs = fact[n] // math.prod(fact[c] for c in cs)
    limit = w_obs * (10**9 + 1)
    k_fact = fact[k]
    total = 0

    def walk(rem_n: int, rem_k: int, cap: int, w: int, prev: int, run: int, mult_denom: int):
        nonlocal total
        if rem_k == 1:
            if rem_n <= cap and w * 10**9 <= limit:
                md = mult_denom * (fact[run + 1] if rem_n == prev else fact[run])
                total += w * (k_fact // md)
            return
        lo = (rem_n + rem_k - 1) // rem_k
        hi = min(rem_n, cap)
        for x in range(hi, lo - 1, -1):
            nw = w * math.comb(rem_n, x)
            if x == prev:
                walk(rem_n - x, rem_k - 1, x, nw, x, run + 1, mult_denom)
            else:
                walk(rem_n - x, rem_k - 1, x, nw, x, 1, mult_denom * fact[run])

    walk(n, k, n, 1, -1, 0, 1)
    return total / (k ** n)


def _cell_of(r) -> str:
    arms = r.get("arms") or {}
    return ("unknown" if any(arms.get(a) not in ("on", "off") for a in CORE_ARMS)
            else f"seed_{arms['seed']}/map_{arms['map']}")


def _verdict(e, guardrail_ok: bool, srm_flag: bool, prereg: bool) -> str:
    if not prereg:
        base = "not pre-registered"
    elif e.get("ratio") is None:
        base = "n too small"
    else:
        ci = e.get("ci")
        if ci and e["ratio"] <= 0.80 and ci[1] < 1.00:
            base = "success"
        elif ci and ci[0] > 1.00:
            base = "harm"
        else:
            base = "not shown"
    out = base
    if srm_flag:
        out += " (untrusted: sample ratio mismatch)"
    if base == "success" and not guardrail_ok:
        out += " (guardrail failed)"
    return out


def ab_block(us, strata_of=None, opened=None, not_settled=None, prereg=True, window_ended=False) -> dict:
    """The seed x code-map 2x2 over first settled attempts: the four cells (and unknown), plus an on and an off cell
    for the skill and the context arm where some unit was in their experiment (never crossed with the 2x2), each factor's
    stratified main effect across METRICS when each side has at least MIN_SIDE units in two-sided strata,
    and trust checks (SRM, difficulty balance, unit summary, sent-back guardrail, status and verdict).
    Final (AMEND final_at) by count, or at the end of the A/B window (`window_ended`); `final_by` says which,
    count first when both hold, None while interim."""
    strata_of = strata_of or (lambda r: r.get("difficulty", "unlabelled"))
    arm = lambda r, f: (r.get("arms") or {}).get(f, "unknown")
    # The seed and the map always; the skill, the context selector and refocus where some unit was in their experiment.
    arms = [f for f in ARMS if f in CORE_ARMS or any(arm(r, f) in ("on", "off") for r in us)]
    groups = [(key, lambda r, key=key: key == _cell_of(r)) for key in CELLS + ("unknown",)]
    groups += [(f"{f}_{s}", lambda r, f=f, s=s: arm(r, f) == s) for f in arms if f not in CORE_ARMS
               for s in ("on", "off")]
    cells = {}
    for key, inside in groups:
        mine = [r for r in us if inside(r)]
        landed = sum(r["outcome"] == "landed" for r in mine)
        same = sum(r["outcome"] == "no_change" for r in mine)
        back = sum(r["outcome"] == "sent_back" for r in mine)
        before = [r["before_edit"]["read"] for r in mine if r["before_edit"]]
        cells[key] = {"n": len(mine), "first_edit_ms": spread(r["first_edit_ms"] for r in mine
                                                               if r["first_edit_ms"] is not None),
                      "before_edit_read": statistics.median(before) if before else None,
                      "elapsed_ms": spread(r["elapsed_ms"] for r in mine if r["elapsed_ms"] is not None),
                      "landed": landed, "no_change": same, "sent_back": back,
                      "rework_rate": rate(back, landed + same + back)}
    effects = {}
    for f in arms:
        effects[f] = {}
        for m in METRICS:
            pts = [(v, arm(r, f) == "on", strata_of(r)) for r in us
                   if arm(r, f) in ("on", "off") and (v := value(r, m)) is not None]
            ys = [p[0] for p in pts]
            ons = [p[1] for p in pts]
            ss = [p[2] for p in pts]
            _, _, n_on, n_off = _strata_split(ons, ss)
            if n_on >= MIN_SIDE and n_off >= MIN_SIDE:
                effects[f][m] = effect(ys, ons, ss)
            else:
                effects[f][m] = {"why": "n too small", "n_on": n_on, "n_off": n_off}

    opened_c = {c: int((opened or {}).get(c, 0)) for c in CELLS}
    units_c = {c: cells[c]["n"] for c in CELLS}
    not_settled_c = {c: int((not_settled or {}).get(c, 0)) for c in CELLS}
    opened_p = srm_p([opened_c[c] for c in CELLS])
    units_p = srm_p([units_c[c] for c in CELLS])
    not_settled_p = srm_p([not_settled_c[c] for c in CELLS])
    srm_flag = bool(
        any(p is not None and p < 0.05 for p in (opened_p, units_p, not_settled_p))
        or (sum(units_c.values()) >= 8 and any(units_c[c] == 0 for c in CELLS))
    )
    srm = {
        "opened": opened_c, "opened_p": opened_p,
        "units": units_c, "units_p": units_p,
        "not_settled": not_settled_c, "not_settled_p": not_settled_p,
        "flag": srm_flag,
        "scope": {"opened": "run-wide", "units": "block", "not_settled": "run-wide"},    # AMEND-2
    }
    balance = {
        d: {c: sum(1 for r in us if r.get("difficulty", "unlabelled") == d and _cell_of(r) == c) for c in CELLS}
        for d in DIFFICULTIES + ("unlabelled",)
    }
    before = [r["before_edit"] for r in us if isinstance(r.get("before_edit"), dict)]
    back = sum(r["outcome"] == "sent_back" for r in us)
    summary = {
        "n": len(us),
        "first_edit_ms": spread(r["first_edit_ms"] for r in us if r.get("first_edit_ms") is not None),
        "elapsed_ms": spread(r["elapsed_ms"] for r in us if r.get("elapsed_ms") is not None),
        "calls": spread(r["calls"] for r in us if r.get("calls") is not None),
        "before_edit": {
            "read": spread(b["read"] for b in before if b.get("read") is not None)["median"],
            "search": spread(b["search"] for b in before if b.get("search") is not None)["median"],
            "n": len(before),
        },
        "sent_back": back,
        "rework_rate": rate(back, len(us)),
    }
    guardrail = {}
    for f in arms:
        on_u = [r for r in us if (r.get("arms") or {}).get(f) == "on"]
        off_u = [r for r in us if (r.get("arms") or {}).get(f) == "off"]
        sb_on = sum(r["outcome"] == "sent_back" for r in on_u)
        sb_off = sum(r["outcome"] == "sent_back" for r in off_u)
        guardrail[f] = {
            "on": {"sent_back": sb_on, "n": len(on_u), "rate": rate(sb_on, len(on_u))},
            "off": {"sent_back": sb_off, "n": len(off_u), "rate": rate(sb_off, len(off_u))},
            "ok": (sb_on - sb_off <= 1) and (sb_on * 4 <= len(on_u)),
        }
    final_by = "count" if by_count(us) else "window end" if window_ended else None
    status = "final" if final_by else "interim"
    # PREREG covers the seed x map 2x2 only: the skill, context and refocus arms are never pre-registered.
    verdict = {f: _verdict(effects[f]["first_edit_ms"], guardrail[f]["ok"], srm_flag, prereg and f in CORE_ARMS)
               for f in arms}
    return {
        "cells": cells, "effects": effects, "srm": srm, "balance": balance,
        "summary": summary, "guardrail": guardrail, "status": status, "final_by": final_by, "verdict": verdict,
    }


BASELINE_REWORK = (0.14, 0.16)  # share of settled board tasks sent back in loop 1, before any intervention
DRIFT_POINTS = 5                # an unknown-share gap past this many percentage points is drift
COMPARED = ("first_edit_ms", "before_edit_read", "calls", "unknown_share")


def _int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def baseline_line(r) -> bool:
    """A line of `python3 -m hamstercule.stream replay` worth reading: a log's counts, not an error line."""
    return (isinstance(r, dict) and isinstance(r.get("program"), str) and _int(r.get("classifier"))
            and _int(r.get("calls")) and r["calls"] >= 0 and isinstance(r.get("kinds"), dict))


LOG_NAME = re.compile(r"[^.]+\.do\.(\d+)(?:\.(\d+))?\.json")
BASELINE_DIFFICULTIES = DIFFICULTIES + ("unlabelled",)
HISTORICAL = "historical, confounded with time"
AA = "A/A (no treatment ran)"


def _log_key(log) -> tuple:
    """Where a saved log sorts among its item's logs: lowest attempt, then lowest index (none is the first); a name
    that does not parse as <item>.do.<attempt>[.<k>].json sorts last."""
    m = LOG_NAME.fullmatch(str(log))
    return (0, int(m.group(1)), int(m.group(2) or 1), str(log)) if m else (1, 0, 0, str(log))


def baseline_units(rows) -> list:
    """One baseline unit per do item: its first log (`_log_key`), sorted by task number."""
    first = {}
    for r in rows:
        if r["item"] not in first or _log_key(r.get("log")) < _log_key(first[r["item"]].get("log")):
            first[r["item"]] = r
    return sorted(first.values(), key=lambda r: _item_key(r["item"]))


def most_first(c) -> dict:
    return dict(sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def baseline(ws, agents=None) -> dict | None:
    """The frozen 'before': replay output of archived logs (`stream replay PROGRAM LOG... >
    .hamstercule/measure/baseline.jsonl`), summed up per program over the logs of `do` tasks only (a log's item is
    its name up to the first '.', its kind the descriptor's), and each live version of a program compared with it
    (`before_after`) when both come from the same classifier, plus an A/A check of the task-number bits on it
    (`aa`). `agents` is `agents()`'s output (its `runs` and `by_program`). None when there is no such file.
    A job on the cluster gets only its task's own files/ folder of the workspace (K039): one that needs the
    baseline must copy it into .hamstercule/board/<id>/files/ and point a workspace there."""
    path = ws.p("measure", "baseline.jsonl")
    if not path.is_file():
        return None
    agents = agents or {}
    raw = ws.read_jsonl(path)
    rows = [r for r in raw if baseline_line(r)]
    skipped = sum(1 for line in path.read_text(errors="replace").splitlines() if line.strip()) - len(rows)
    kinds, by_prog, do_rows = Counter(), {}, []
    for r in rows:
        item = str(r.get("log") or "").split(".")[0]
        kind = task_kind(ws, item + ".do")
        if kind != "do":
            kinds[kind] += 1
            by_prog.setdefault(r["program"], Counter())[kind] += 1
            continue
        diff = (board.descriptor(ws, item) or {}).get("difficulty")
        do_rows.append({**r, "item": item, "difficulty": diff if diff in DIFFICULTIES else "unlabelled"})
    med = lambda xs: statistics.median(xs) if xs else None
    programs, units_of = {}, {}
    for prog in sorted({r["program"] for r in do_rows}):
        mine = [r for r in do_rows if r["program"] == prog]
        # One classifier per program: the newest the file holds. Versions are never pooled.
        cls = max(r["classifier"] for r in mine)
        other = sum(r["classifier"] != cls for r in mine)
        mine = [r for r in mine if r["classifier"] == cls]
        digests = Counter(r.get("rules_digest") for r in mine if isinstance(r.get("rules_digest"), str))
        fe = [r.get("first_edit_ms") for r in mine]
        nums = lambda group, k: [r.get(k) for r in group if _num(r.get(k))]
        by_diff = {}
        for d in BASELINE_DIFFICULTIES:
            grp = [r for r in mine if r["difficulty"] == d]
            by_diff[d] = {"n": len(grp), **{k: {"median": med(nums(grp, k)), "n": len(nums(grp, k))}
                                            for k in ("first_edit_ms", "elapsed_ms", "calls")}}
        units_of[prog] = baseline_units(mine)
        programs[prog] = {
            "classifier": cls, "rules_digest": digests.most_common(1)[0][0] if digests else None,
            "rules_digests": len(digests), "logs": len(mine), "other_classifier_logs": other,
            "skipped_kinds": most_first(by_prog.get(prog, {})),
            "first_edit_ms": med([x for x in fe if _num(x)]),
            "elapsed_ms": med(nums(mine, "elapsed_ms")),
            "before_edit_read": med([r["before_edit"]["read"] for r in mine if isinstance(r.get("before_edit"), dict)
                                     and _num(r["before_edit"].get("read"))]),
            "calls": med([r["calls"] for r in mine]),
            "unknown_share": med([r["kinds"].get("unknown", 0) / r["calls"] for r in mine
                                  if r["calls"] and _num(r["kinds"].get("unknown", 0))]),
            "no_first_edit": sum(not _num(x) for x in fe),
            "by_difficulty": by_diff,
            "units": [r["item"] for r in units_of[prog]],
            "root_sources": Counter(r.get("root_source") if isinstance(r.get("root_source"), str) else "missing"
                                    for r in mine)}
    return {"path": ws.rel(path), "lines": len(rows), "do_logs": len(do_rows), "skipped": skipped,
            "skipped_kinds": most_first(kinds),
            "programs": programs,
            "before_after": before_after(programs, agents.get("by_program") or {}, agents.get("runs") or [],
                                         units_of),
            "aa": {prog: aa(us) for prog, us in units_of.items()}}


def historical(live, base) -> dict:
    """Live units ('on') against baseline units ('off') with `effect`, difficulty strata, for every metric; a metric
    the baseline has no value of is not compared."""
    out = {}
    for m in METRICS:
        b = [(value(r, m), r["difficulty"]) for r in base if value(r, m) is not None]
        if not b:
            out[m] = {"why": "no baseline values"}
            continue
        a = [(value(r, m), r["difficulty"]) for r in live if value(r, m) is not None]
        out[m] = effect([y for y, _ in a + b], [True] * len(a) + [False] * len(b), [s for _, s in a + b])
    return {"label": HISTORICAL, "n": len(live), "n_baseline": len(base), "effects": out}


def aa(base) -> dict:
    """The A/A check: baseline units with a first edit, given the arms board.issue would give their task number
    (bit 0 set: seed off; bit 1 map; bit 2 skill; bit 3 context; bit 4 refocus: ARM_BITS; the feed's
    by feed.hidden), and each factor's effect on log first edit within difficulty strata. No treatment ran, so an interval that excludes 1 says the bits track task size."""
    us = [r for r in base if value(r, "first_edit_ms") is not None]
    num = lambda r: int(re.sub(r"\D", "", r["item"]) or 0)
    out = {"label": AA, "n": len(us)}
    for f in ARMS:
        off = feed.hidden if f == "feed" else lambda n, bit=ARM_BITS[f]: (n >> bit) & 1
        e = effect([value(r, "first_edit_ms") for r in us], [not off(num(r)) for r in us],
                   [r["difficulty"] for r in us])
        e["excludes_1"] = bool(e["ci"]) and (e["ci"][0] > 1 or e["ci"][1] < 1)
        out[f] = e
    return out


def live_versions(p) -> dict:
    """A program's live tallies by version: `by_program[prog]` as split by classifier version ({"v2": tally, ...,
    "versions": ...}), or a plain tally, whose version is then unknown ("v?")."""
    if not isinstance(p, dict):
        return {}
    split = {k: t for k, t in p.items() if k[:1] == "v" and k[1:].isdigit() and isinstance(t, dict)}
    return split or ({"v?": p} if "runs" in p else {})


def live_medians(t) -> dict:
    med = lambda x: x.get("median") if isinstance(x, dict) else x if _num(x) else None
    be = t.get("before_edit")
    return {"first_edit_ms": med(t.get("first_edit_ms")), "calls": med(t.get("calls")),
            "before_edit_read": be.get("read") if isinstance(be, dict) else None,
            "unknown_share": t.get("unknown_share") if _num(t.get("unknown_share")) else None}


def unit_medians(us) -> dict:
    """The four compared medians over live units; the unknown share is pooled over their calls, as in `tally`."""
    med = lambda xs: statistics.median(xs) if xs else None
    return {"first_edit_ms": med([r["first_edit_ms"] for r in us if _num(r.get("first_edit_ms"))]),
            "calls": med([r["calls"] for r in us if _num(r.get("calls"))]),
            "before_edit_read": med([r["before_edit"]["read"] for r in us if isinstance(r.get("before_edit"), dict)
                                     and _num(r["before_edit"].get("read"))]),
            "unknown_share": rate(sum((r.get("kinds") or {}).get("unknown", 0) for r in us),
                                  sum(r.get("calls") or 0 for r in us))}


def before_after(programs, by_program, runs=(), base_units=None) -> dict:
    """For each program, live or in the baseline: not compared when it has no live units (first settled attempts);
    else for each live version, when the baseline's classifier is the runs' version, after minus before of the four
    medians over units, and the 'historical' effects (live units against baseline units, stratified by difficulty,
    confounded with time) for the control cell and for all units. Rework has no 'before' in a replay: the units'
    sent-back rate is given beside loop 1's board rate (BASELINE_REWORK)."""
    base_units = base_units or {}
    out = {}
    progs = set(by_program) | set(programs) | {r.get("program") for r in runs if r.get("kind") == "do"}
    for prog in sorted(p for p in progs if isinstance(p, str)):
        vs = set(live_versions(by_program.get(prog))) | {f"v{r['v']}" for r in runs
                                                         if r.get("program") == prog and r.get("kind") == "do"}
        ver = lambda v: int(v[1:]) if v[1:].isdigit() else None
        live = {v: units(runs, prog, ver(v), need_arms=False)[0] for v in sorted(vs)}
        if not any(live.values()):
            out[prog] = {"compared": False, "why": "no live runs"}
            continue
        b = programs.get(prog)
        for v, us in live.items():
            if b is None:
                out.setdefault(prog, {})[v] = {"compared": False, "why": f"no baseline logs of {prog}"}
                continue
            if v != f"v{b['classifier']}":
                out.setdefault(prog, {})[v] = {"compared": False,
                                               "why": f"baseline is v{b['classifier']}, runs are {v}"}
                continue
            if not us:
                out.setdefault(prog, {})[v] = {"compared": False, "why": "no live runs"}
                continue
            after = unit_medians(us)
            before = {k: b[k] for k in COMPARED}
            control = [r for r in units(runs, prog, ver(v))[0] if _cell_of(r) == "seed_off/map_off"]
            base = base_units.get(prog, [])
            back = sum(r.get("outcome") == "sent_back" for r in us)
            out.setdefault(prog, {})[v] = {
                "compared": True, "before": before, "after": after,
                "delta": {k: None if after[k] is None or before[k] is None else round(after[k] - before[k], 3)
                          for k in COMPARED},
                "n_before": b["logs"], "n_after": len(us),
                "historical": {"label": HISTORICAL, "control": historical(control, base),
                               "all": historical(us, base)},
                "sent_back": back, "rework_rate": rate(back, len(us)), "baseline_rework": BASELINE_REWORK}
    return out


def _week(t) -> str:
    """The ISO week of a Unix time, '2026-W51'; 'unknown' without one."""
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        return "unknown"
    y, w, _ = datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isocalendar()
    return f"{y}-W{w:02d}"


def _cf_cell(rows) -> dict:
    """One cell of the context and focus block: n tasks, precision (items used / handed, over the tasks handed
    any), unused chars per task (chars handed less chars of used items, mean over n) and the off-task share's
    median (over the tasks with placed calls)."""
    handed = sum(r["handed"] for r in rows)
    offs = [r["off_task"] for r in rows if r["off_task"] is not None]
    return {"n": len(rows), "handed": handed, "used": sum(r["used"] for r in rows),
            "precision": round(sum(r["used"] for r in rows) / handed, 3) if handed else None,
            "unused_chars_per_task": round(sum(max(0, r["chars"] - r["used_chars"]) for r in rows) / len(rows))
            if rows else None,
            "off_task_median": round(statistics.median(offs), 3) if offs else None,
            "longest_off_median": statistics.median([r["longest_off"] for r in rows]) if rows else None}


CF_NUMS = ("precision", "unused_chars_per_task", "off_task_median", "longest_off_median")


def context_focus(ev, ended=False) -> dict:
    """The "Context and focus" block (T211): every do task's hand-in as its node scored it (`context_scored`,
    the latest per task and attempt), per ISO week and per A/B arm (context, skill, seed, map, refocus, feed: the event's
    arms, else its task's latest task_open arms before it). While the A/B window is open (not `ended`) every per-arm
    cell's numbers are masked as AMEND-2 masks the A/B blocks; n stays."""
    opened, rows = {}, {}
    for e in ev:
        if e["event"] == "task_open" and isinstance(e.get("arms"), dict):
            opened[e.get("task")] = e["arms"]
        elif e["event"] == "context_scored" and isinstance(e.get("task"), str):
            arms = e.get("arms") if isinstance(e.get("arms"), dict) else opened.get(e["task"]) or {}
            try:
                rows[(e["task"], e.get("attempt"))] = {
                    "week": _week(e.get("t")), "arms": arms, "handed": int(e["handed"]), "used": int(e["used"]),
                    "chars": int(e["chars"]), "used_chars": int(e["used_chars"]),
                    "off_task": None if e.get("off_task") is None else float(e["off_task"]),
                    "longest_off": int(e.get("longest_off") or 0)}
            except (KeyError, TypeError, ValueError):
                continue
    rows = list(rows.values())
    weeks = {}
    for r in rows:
        weeks.setdefault(r["week"], []).append(r)
    by_arm = {}
    for a in ("context", "skill", "seed", "map", "refocus", "feed"):
        cells = {}
        for r in rows:
            v = r["arms"].get(a)
            if isinstance(v, bool):
                cells.setdefault("on" if v else "off", []).append(r)
        if cells:
            by_arm[a] = {v: _cf_cell(cells[v]) for v in ("on", "off") if v in cells}
    if not ended:
        for cells in by_arm.values():
            for c in cells.values():
                c.update({k: MASKED2 for k in CF_NUMS + ("handed", "used")})
    return {"n": len(rows), "all": _cf_cell(rows), "by_week": {w: _cf_cell(weeks[w]) for w in sorted(weeks)},
            "by_arm": by_arm, "masked": not ended}


def context_focus_lines(cf) -> list:
    """The 'Context and focus' lines of `text`."""
    if not cf or not cf.get("n"):
        return ["Context and focus: no do task scored at hand-in yet (context_scored)."]
    f = lambda x: "n/a" if x is None else x if isinstance(x, str) else f"{x:.2f}" if isinstance(x, float) \
        else str(x)     # noqa: E731
    cell = lambda c: (f"precision {f(c['precision'])}, unused chars/task {f(c['unused_chars_per_task'])}, "
                      f"off-task share median {f(c['off_task_median'])}, n={c['n']}")     # noqa: E731
    out = ["Context and focus (each do task scored at hand-in: precision = context items used / handed):",
           f"  all: {cell(cf['all'])}"]
    out += [f"  week {w}: {cell(c)}" for w, c in cf["by_week"].items()]
    for a, cells in cf["by_arm"].items():
        out.append(f"  arm {a}: " + "; ".join(f"{a}={v} " + (f"n={c['n']} ({MASKED2})" if cf["masked"] else cell(c))
                                             for v, c in cells.items()))
    return out


GIVE_BACK_CLASSES = ("out of usage", "quit at once", "output not valid", "failed on the node", "could not be set up",
                     "stopping", "stuck", "refused", "blocked", "no slot", "other", "no reason given")
GIVE_BACK_DAYS = 7


def give_back_class(e) -> str:
    """The reason class of one `lease_released` event (T213): its flags first, then the words of its `why` as
    node.py writes them; a release with no `why` (an older node's) is "no reason given"."""
    why = " ".join(str(e.get("why") or "").split()).lower()
    if e.get("stuck") is True:
        return "stuck"
    if e.get("refused") is True:
        return "refused"
    if e.get("blocked") is True:
        return "blocked"
    if not why:
        return "no reason given"
    for cls, words in (("quit at once", ("quit at once",)),
                       ("out of usage", ("out of usage",)),
                       ("output not valid", ("output was not valid", "could not be handed in")),
                       ("failed on the node", ("failed on this node",)),
                       ("could not be set up", ("could not be set up",)),
                       ("no slot", ("no free slot",)),
                       ("stopping", ("node is stopping",))):
        if any(w in why for w in words):
            return cls
    return "other"


def give_backs(ev, now) -> dict:
    """The "Give-backs" block (T213): `lease_released` per reason class and per node, over the whole run and the
    last GIVE_BACK_DAYS days before `now`, and each node's leases per hand-in."""
    since = now - GIVE_BACK_DAYS * 86400

    def block(evs) -> dict:
        rel = [e for e in evs if e["event"] == "lease_released"]
        by_class = Counter(give_back_class(e) for e in rel)
        nodes = {}
        for e in evs:
            if e["event"] in ("leased", "submitted", "lease_released"):
                c = nodes.setdefault(str(e.get("node") or "unknown"), Counter())
                c[{"leased": "leases", "submitted": "handed_in", "lease_released": "given_back"}[e["event"]]] += 1
        for e in rel:
            nodes[str(e.get("node") or "unknown")]["reasons:" + give_back_class(e)] += 1
        return {"given_back": len(rel), "by_reason": {k: by_class[k] for k in GIVE_BACK_CLASSES if by_class[k]},
                "by_node": {n: {"leases": c["leases"], "handed_in": c["handed_in"], "given_back": c["given_back"],
                                "leases_per_hand_in": rate(c["leases"], c["handed_in"]),
                                "by_reason": {k: c["reasons:" + k] for k in GIVE_BACK_CLASSES if c["reasons:" + k]}}
                            for n, c in sorted(nodes.items())}}
    recent = [e for e in ev if _num(e.get("t")) and e["t"] >= since]
    return {"run": block(ev), "last_days": GIVE_BACK_DAYS, "recent": block(recent)}


def give_back_lines(g) -> list:
    """The 'Give-backs' lines of `text`."""
    if not g:
        return []
    ratio = lambda x: "n/a" if x is None else f"{x:.1f}"     # noqa: E731
    reasons = lambda d: ", ".join(f"{k} {v}" for k, v in d.items()) or "none"     # noqa: E731
    out = ["Give-backs (tasks a node handed back with nothing handed in, by reason; leases per hand-in by node):"]
    for label, b in (("whole run", g["run"]), (f"last {g['last_days']} days", g["recent"])):
        out.append(f"  {label}: {b['given_back']} given back ({reasons(b['by_reason'])})")
        out += [f"    {n}: {c['leases']} leases, {c['handed_in']} handed in, {c['given_back']} given back "
                f"({reasons(c['by_reason'])}); leases per hand-in {ratio(c['leases_per_hand_in'])}"
                for n, c in b["by_node"].items()]
    return out


def flaky_tests(ev) -> dict:
    """Passing checks whose output carried a `FLAKY (n): ...` summary line (`check_flaky`), most-frequent first."""
    counts, by_check, last = Counter(), {}, {}
    events = 0
    for e in ev:
        if e.get("event") != "check_flaky":
            continue
        names = e.get("tests")
        if not isinstance(names, list):
            continue
        events += 1
        cname = messages.terminal(" ".join(str(e.get("name") or "").split()))[:board.FLAKY_MAX_NAME]
        t = e.get("t")
        seen = set()
        for raw in names[:board.FLAKY_MAX_TESTS]:
            name = messages.terminal(" ".join(str(raw).split()))[:board.FLAKY_MAX_NAME]
            if not name or name in seen:
                continue
            seen.add(name)
            counts[name] += 1
            if cname:
                by_check.setdefault(name, Counter())[cname] += 1
            if isinstance(t, (int, float)) and t >= last.get(name, 0):
                last[name] = int(t)
    rows = [{"test": name, "count": n, "checks": sorted(by_check.get(name, {})), "last_t": last.get(name)}
            for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"events": events, "total": sum(counts.values()), "tests": rows}


def flaky_lines(f) -> list:
    """The 'Flaky tests' lines of `text`."""
    if not f or not f.get("tests"):
        return ["Flaky tests: no check has passed with flaky retries yet (check_flaky)."]
    out = [f"Flaky tests ({f['events']} passing check run(s) with retries, most frequent first):"]
    for r in f["tests"][:20]:
        where = f" [{', '.join(messages.terminal(c) for c in r['checks'])}]" if r.get("checks") else ""
        out.append(f"  {r['count']}x {messages.terminal(r['test'])}{where}")
    if len(f["tests"]) > 20:
        out.append(f"  ... and {len(f['tests']) - 20} more")
    return out


def weakened_tests(ev) -> dict:
    """The "Weakened tests" block (T220): changes the hub marked for removing asserts or tests from test files that
    existed before them, or skipping them (`task_weakened`, one per hand-in), how many of those were sent back for
    it (board.weakened = refuse) and how many landed (`task_completed` with `weakened`), per program. A task's
    program is that of the last agent run measured on it by the node that handed it in; "unknown" without one."""
    prog = {}
    for e in ev:
        m = measure(e) if e["event"] == "agent_measure" else measure(e.get("measure")) \
            if e["event"] == "agent_activity" else None
        if m:
            prog[(str(e.get("task")).split(".")[0], e.get("node"))] = m["program"]
    of = lambda task, node: prog.get((str(task).split(".")[0], node), "unknown")     # noqa: E731
    rows = {}
    for e in ev:
        if e["event"] == "task_weakened":
            c = rows.setdefault(of(e.get("task"), e.get("node")), Counter())
            c["marked"] += 1
            c["refused"] += e.get("refused") is True
            c["listed"] += e.get("listed") is True
        elif e["event"] == "task_completed" and e.get("weakened"):
            rows.setdefault(of(e.get("task"), e.get("by")), Counter())["landed"] += 1
    keys = ("marked", "listed", "refused", "landed")
    return {"landed": sum(c["landed"] for c in rows.values()), "marked": sum(c["marked"] for c in rows.values()),
            "by_program": {p: {k: c[k] for k in keys} for p, c in sorted(rows.items())}}


def weakened_lines(w) -> list:
    """The 'Weakened tests' lines of `text`."""
    if not w or not w.get("marked") and not w.get("landed"):
        return ["Weakened tests: no change has removed or skipped tests that existed before it (task_weakened)."]
    out = [f"Weakened tests: {w['landed']} landed change(s) removed or skipped tests that existed before them; "
           f"{w['marked']} hand-in(s) marked:"]
    out += [f"  {p}: {c['marked']} marked, {c['listed']} listed under ## Tests changed, {c['refused']} sent back, "
            f"{c['landed']} landed" for p, c in w["by_program"].items()]
    return out


def termination_lag(ev) -> dict:
    """The "Termination lag" block (T214): per program, the calls and minutes an agent run went on after its task's
    check first passed after its last edit (`check_passed_in_run`, one per run), median and p90 with n, apart for
    runs given the stop note (`note_on`: the node's code has T214 and the program reads messages while it works) and
    runs not given it ([drive] stop_note off, or a program that reads nothing mid-run): the change's after and its
    before, since a node on code before T214 logs no such event."""
    rows = {}
    for e in ev:
        if e["event"] != "check_passed_in_run":
            continue
        try:
            calls = int(e["calls_total_at_end"]) - int(e["call"])
            mins = float(e["seconds_after"]) / 60
        except (KeyError, TypeError, ValueError):
            continue
        rows[(e.get("task"), e.get("attempt"), e.get("run"))] = (str(e.get("program") or "unknown"),
                                                                "with note" if e.get("note_on") is True
                                                                else "without note", max(0, calls), max(0.0, mins))
    out = {}
    for prog, arm, calls, mins in rows.values():
        out.setdefault(prog, {}).setdefault(arm, []).append((calls, mins))
    return {"n": len(rows), "by_program": {
        p: {a: {"calls": spread([c for c, _ in xs]), "minutes": spread([round(m, 2) for _, m in xs]), "n": len(xs)}
            for a, xs in sorted(arms.items())} for p, arms in sorted(out.items())}}


def termination_lag_lines(tl) -> list:
    """The 'Termination lag' lines of `text`."""
    if not tl or not tl.get("n"):
        return ["Termination lag: no agent run has passed its check after its last edit yet (check_passed_in_run)."]
    f = lambda x: "n/a" if x is None else f"{x:.0f}" if float(x).is_integer() else f"{x:.1f}"     # noqa: E731
    out = ["Termination lag (calls and minutes a run went on after its check first passed after its last edit):"]
    for prog, arms in tl["by_program"].items():
        for arm, c in arms.items():
            out.append(f"  {prog}, {arm}: calls median {f(c['calls']['median'])}, p90 {f(c['calls']['p90'])}; "
                       f"minutes median {f(c['minutes']['median'])}, p90 {f(c['minutes']['p90'])}; n={c['n']}")
    return out


RECORD = ("handed_in", "landed", "sent_back", "reverted", "waiting")


def person_of(team, people) -> dict:
    """{agent: the id of its person}: the roster's `person`, or, for an agent that joined before the roster kept one,
    whoever's login or name it gave (as `ham hub people` counts agents). An agent of nobody known is left out."""
    logins, names = ({str(p[k]).lower(): pid for pid, p in reversed(list(people.items())) if p.get(k)}
                     for k in ("login", "name"))
    out = {}
    for agent, m in ((team or {}).get("members") or {}).items():
        pid = m.get("person") or (logins.get(str(m["login"]).lower()) if m.get("login") else
                                  names.get(str(m.get("owner") or agent).lower()))
        if pid in people:
            out[agent] = pid
    return out


def people_record(ws, people) -> dict:
    """What became of each person's code changes (tasks of kind `do`), all their agents together: {person's id:
    {handed_in, landed, sent_back, reverted, waiting}}. It informs the owner; nothing is decided by it.

    A send-back is put down to whoever handed in the change it was about, not to who took the task next. A hand-in
    that came to no commit (done as no change) is not counted. `reverted` counts only what `board.reverted` sees: a
    commit on ham/main with git's own words "This reverts commit". A revert done as a board task has no such words,
    so it is not counted. An event of an agent nobody knows is skipped."""
    out = {pid: dict.fromkeys(RECORD, 0) for pid in people}
    who, last, commits, code = person_of(ws.team(), people), {}, {}, {}

    def count(agent, what, n=1):
        if isinstance(agent, str) and agent in who:
            out[who[agent]][what] += n

    for e in ws.read_jsonl(ws.p("events.jsonl")):
        if not isinstance(e, dict) or e.get("event") not in ("submitted", "task_completed", "task_sent_back"):
            continue
        item, _, part = str(e.get("task")).partition(".")
        if part not in ("", "do"):
            continue
        if item not in code:
            code[item] = (board.descriptor(ws, item) or {}).get("kind") == "do"
        if not code[item]:
            continue
        if e["event"] == "submitted":
            last[item] = e.get("node")
            count(last[item], "handed_in")
        elif e["event"] == "task_sent_back":
            count(last.get(item), "sent_back")
        elif e.get("commit"):
            count(e.get("by"), "landed")
            # A change that was on ham/main already is completed with the commit it found there: another's.
            commits.setdefault(str(e["commit"]), e.get("by"))
        else:
            count(last.pop(item, None), "handed_in", -1)
    gone = tuple(board.reverted(ws))
    for sha, by in commits.items():
        if gone and sha.startswith(gone):
            count(by, "reverted")
    for item, x in board.load(ws)["items"].items():
        if board.is_held(x) and (board.descriptor(ws, item) or {}).get("kind") == "do":
            count(x.get("by"), "waiting")
    return out


def record_text(r) -> str:
    """One person's record, short."""
    return (f"{r['handed_in']} in, {r['landed']} landed, {r['sent_back']} back, {r['reverted']} reverted, "
            f"{r['waiting']} waiting")


def newcomers(ev) -> dict:
    """What holding newcomers' changes for the owner (standing.py) costs, from the events alone and with no names. A
    task canceled or replaced while its change waited waits no more, though no event says its change was let go."""
    n, open_, trusted = Counter(e["event"] for e in ev), set(), set()
    for e in ev:
        k = e["event"]
        if k == "change_held":
            open_.add(e.get("task"))
        elif k in ("change_unheld", "change_dropped", "task_canceled", "task_superseded", "task_completed"):
            open_.discard(e.get("task"))
        elif k == "vouched":
            trusted.add(e.get("who"))
        elif k == "unvouched":
            trusted.discard(e.get("who"))
    waits = [e["seconds"] / 3600 for e in ev if e["event"] == "change_unheld" and _num(e.get("seconds"))]
    return {"held": n["change_held"], "released_one_by_one": n["change_released"], "let_through": n["change_unheld"],
            "dropped": dict(Counter(str(e.get("why")) for e in ev if e["event"] == "change_dropped")),
            "people_vouched_for": len(trusted), "waiting_now": len(open_),
            "wait_hours": {"median": round(statistics.median(waits), 2) if waits else None,
                           "longest": round(max(waits), 2) if waits else None}}


def newcomers_lines(x) -> list:
    """The 'Newcomers' line of `text`; none when nothing was ever held."""
    if not x or not x["held"]:
        return []
    w = x["wait_hours"]
    return [f"Newcomers: {x['held']} change(s) held for the owner, {x['released_one_by_one']} released one by one, "
            f"{x['let_through']} let through"
            + (f" after a median of {w['median']:g} h (longest {w['longest']:g} h)" if w["median"] is not None else "")
            + f", {sum(x['dropped'].values())} dropped"
            + (f" ({', '.join(f'{k} {v}' for k, v in sorted(x['dropped'].items()))})" if x["dropped"] else "")
            + f", {x['waiting_now']} waiting now; {x['people_vouched_for']} people vouched for."]


RESEARCH_ROWS = 10      # groups `text` lists; --json has them all


def _finite(x) -> float | None:
    """A score as a finite float; None for anything else, an integer too large for a float included."""
    try:
        x = float(x) if _num(x) else math.nan
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def research_summary(records) -> list:
    """Attempts per (node, family, model), as the records name them ("unknown" where they do not), sorted: how many
    the gate measured, and how far the claimed scores were from the measured ones. Counts only, no trust score.
    A mean gap too large for a float is given as the largest float, so that the output stays valid JSON."""
    groups = {}
    for e in records or []:
        if not isinstance(e, dict):
            continue
        who = tuple(v.strip() if isinstance(v := e.get(k), str) and v.strip() else "unknown"
                    for k in ("node", "family", "model"))
        c, gaps = groups.setdefault(who, (Counter(), []))
        score = _finite(e.get("gate_score")) if e.get("gate_ok") is True else None
        claimed = _finite(e.get("claimed_score"))
        c["attempts"] += 1
        c["measured"] += score is not None
        c["champions"] += e.get("champion") is True
        c["rejected"] += e.get("status") == "rejected"
        c["sampled"] += e.get("audit_sample") is True
        if score is not None and claimed is not None:
            gaps.append(abs(Fraction(claimed) - Fraction(score)))       # exact: a float difference can overflow
    out = []
    for (node, fam, model), (c, gaps) in sorted(groups.items(), key=lambda kv: kv[0]):
        gap = min(sum(gaps) / len(gaps), Fraction(math.nextafter(math.inf, 0))) if gaps else None
        out.append({"node": node, "family": fam, "model": model,
                    **{k: c[k] for k in ("attempts", "measured", "champions", "rejected", "sampled")},
                    "comparable": len(gaps), "mean_abs_gap": None if gap is None else float(gap)})
    return out


def research_lines(rows) -> list:
    """The 'Research attempts' lines of `text`, at most RESEARCH_ROWS groups; none without attempts."""
    if not rows:
        return []
    name = lambda s: "".join(ch if ch.isprintable() else " " for ch in s[:40])     # noqa: E731
    out = ["Research attempts by node / family / model (gap: mean |claimed - measured score|):"]
    for r in rows[:RESEARCH_ROWS]:
        gap = "n/a" if r["mean_abs_gap"] is None else f"{r['mean_abs_gap']:.4g}"
        out.append(f"  {name(r['node'])} / {name(r['family'])} / {name(r['model'])}: {r['attempts']} attempts, "
                   f"{r['measured']} measured, {r['champions']} champions, {r['rejected']} rejected, "
                   f"{r['sampled']} sampled; gap {gap} (n={r['comparable']})")
    if len(rows) > RESEARCH_ROWS:
        out.append(f"  and {len(rows) - RESEARCH_ROWS} more (--json lists all)")
    return out


def activity_lines(rows) -> list:
    """The 'Activity alerts' lines of `text`: monitor.alerts, for a person to look at. None without alerts."""
    if not rows:
        return []
    safe = lambda s: standing.visible(str(s), "")       # noqa: E731
    return ["Activity alerts (last hour):"] + [f"  {safe(r['source'])}: {safe(r['reason'])}" for r in rows]


def compute(ws) -> dict:
    ev = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict) and isinstance(e.get("event"), str)]
    n = Counter(e["event"] for e in ev)
    team = (ws.team() or {}).get("members", {})
    owner = lambda node: str((team.get(node) or {}).get("owner") or node or "unknown")
    expired = [e for e in ev if e["event"] == "lease_expired"]
    out = {"leases": {"granted": n["leased"], "expired": len(expired),
                      "of_which_silent_node": sum(1 for e in expired if e.get("lapsed")),
                      "of_which_stalled": sum(1 for e in expired if e.get("stalled")),
                      "expiry_rate": rate(len(expired), n["leased"])}}

    # ---- board
    back = [e for e in ev if e["event"] == "task_sent_back"]
    why = Counter(sent_back_why(e) for e in back)
    st = board.load(ws)
    # A change everything of which was on ham/main already lands as itself: completed, with ham/main as it was.
    duplicate = sum(1 for x in st["items"].values() if x["state"] == "completed" and x.get("landed")
                    and x["landed"] == x.get("main_at"))
    attempts = n["task_completed"] + len(back)
    # A task done as no change (T161) completed, but nothing landed: its `task_completed` says `outcome: no change`.
    same = sum(1 for e in ev if e["event"] == "task_completed" and e.get("outcome") == "no change")
    out["board"] = {"posted": n["task_posted"], "completed": n["task_completed"],
                    "landed": n["task_completed"] - same, "no_change": same,
                    "waiting_for_a_person": sum(1 for x in st["items"].values() if x["state"] in ("proposed", "input-required")),
                    "sent_back_by_the_hub": dict(why), "rework_rate": rate(len(back), attempts),
                    "duplicate_work": duplicate}
    # Whether telling agents about each other helped: notes sent, and how often work still came back conflicting.
    out["board"]["agents_told"] = {"of_a_change_landed_on_their_files": n["task_nearby"],
                                   "of_another_agent_changing_their_files": n["task_overlap"],
                                   "of_two_waiting_changes_that_conflict": n["task_clash"],
                                   "changes_outside_their_declared_scope": n["task_outside_scope"]}
    # How each difficulty fared: whether easy tasks land first time and hard ones are worth what they get.
    by_level = {}
    for item_id, x in st["items"].items():
        d = board.descriptor(ws, item_id) or {}
        if d.get("kind") not in board.POSTABLE:
            continue
        c = by_level.setdefault(d.get("difficulty") or "unlabelled", Counter())
        c["tasks"] += 1
        c["completed"] += x["state"] == "completed"
        c["attempts"] += x.get("attempt", 0)
        c["attempts_of_completed"] += x.get("attempt", 0) if x["state"] == "completed" else 0
        c["hot"] += bool(x.get("hot"))
    # attempts per completed task: of the tasks that completed, not every attempt at every task
    out["board"]["by_difficulty"] = {k: {**{f: v for f, v in c.items() if f != "attempts_of_completed"},
                                         "attempts_per_completed": rate(c["attempts_of_completed"], c["completed"])}
                                     for k, c in sorted(by_level.items())}
    # Whether letting agents say a check is wrong pays: how often an agent flagged its check instead of getting
    # round it.
    out["board"]["checks_flagged_as_wrong"] = n["task_flagged"]
    out["board"]["proposals"] = {"replaced_by_a_later_one": n["task_superseded"],
                                 "not_added_as_duplicates": n["task_duplicate"],
                                 "deferred": sum(1 for e in ev if e["event"] == "task_deferred" and e.get("until"))}
    scouts = [x.get("trigger") for i, x in st["items"].items() if (board.descriptor(ws, i) or {}).get("kind") == "scout"]
    out["board"]["scouts"] = {"after_completed_work": scouts.count("work"), "on_the_timer": scouts.count("timer")}
    # How much of what each owner's agents proposed was worth doing, and the quota that earns them.
    acc = board.acceptance(ws, st, owner)          # once: it reads every task on the board
    quotas = {o: board.quota(ws, st, owner, o, acc) for o in acc}
    out["proposers"] = {o: {**c, "quota": {"per_day": quotas[o][0], "open_at_once": quotas[o][1]}}
                        for o, c in sorted(acc.items())}

    # ---- rounds
    rec = ws.record()
    failed = set((ws.read_json(ws.p("state.json")) or {}).get("failed") or [])
    split = drafts = 0
    for slot in sorted(ws.p("rounds").glob("R*/P*")) if ws.p("rounds").exists() else []:
        # Disagreement needs two verdicts to disagree: a draft with one verifier, or with one whose verdict never
        # passed validation, cannot show it, and counting it would only make the rate look lower.
        verdicts = []
        for f in slot.glob("verdict.solo*.json"):
            n_ = f.name[len("verdict.solo"):-len(".json")]
            if f"{slot.parent.name}.verify.{slot.name}{'.v' + n_ if n_ else ''}" in failed:
                continue
            try:
                v = json.loads(f.read_text())
            except (ValueError, OSError):
                continue
            if isinstance(v, dict) and v.get("verdict") in ("accept", "reject"):
                verdicts.append(v["verdict"])
        if len(verdicts) > 1:
            drafts += 1
            split += len(set(verdicts)) > 1
    # How wide the rounds went, and whether starting away from the champion ever paid.
    apart = lambda e: e.get("mode") in ("explore", "combine")
    wins = [e for e in rec if e.get("champion")]
    labelled = [e for e in rec if e.get("approach")]
    per_round = {r: len({family(e) for e in labelled if e["round"] == r}) for r in sorted({e["round"] for e in labelled})}
    out["rounds"] = {"attempts": len(rec), "accepted": sum(1 for e in rec if e.get("status") == "accepted"),
                     "champions": len(wins),
                     "drafts_verified": drafts, "drafts_where_verifiers_disagreed": split,
                     "verifier_disagreement_rate": rate(split, drafts),
                     "method_families": len({family(e) for e in labelled}),
                     "method_families_per_round": per_round,
                     "attempts_repeating_an_earlier_approach": sum(1 for e in rec if e.get("near")),
                     "repeat_rate": rate(sum(1 for e in rec if e.get("near")), len(labelled)),
                     "started_away_from_the_champion": sum(1 for e in rec if apart(e)),
                     "champions_that_started_away": sum(1 for e in wins if apart(e)),
                     "share_of_champions_that_started_away": rate(sum(1 for e in wins if apart(e)), len(wins))}

    from . import signals
    out["research"] = research_summary(rec)
    out["comparisons"] = signals.report(ws, rec)

    # ---- ledger
    led = ws.ledger()
    gone = superseded(led)
    out["ledger"] = {"entries": len(led), "superseded": len(gone),
                     "by_how_known": dict(Counter(e.get("claim_type") or "unlabelled" for e in led if e["id"] not in gone)),
                     "verified_as_a_self_check": sum(1 for e in led if (e.get("verifier") or {}).get("self_check")),
                     "self_check_share": rate(sum(1 for e in led if (e.get("verifier") or {}).get("self_check")),
                                              sum(1 for e in led if e.get("verifier")))}

    # ---- who did what
    who = {}
    for x in st["items"].values():
        if x.get("by") and x["state"] == "completed":
            who.setdefault(owner(x["by"]), Counter())["tasks_landed"] += 1
        for r in x.get("reviews", []):
            who.setdefault(owner(r.get("by")), Counter())["reviews"] += 1
    for e in rec:
        if e.get("node"):
            who.setdefault(owner(e["node"]), Counter())["drafts"] += 1
            who[owner(e["node"])]["drafts_accepted"] += e.get("status") == "accepted"
    for e in ev:
        if e["event"] == "message" and e.get("node"):
            who.setdefault(owner(e["node"]), Counter())["messages"] += 1
        elif e["event"] == "submitted" and e.get("node"):       # everything they did, of whatever kind
            who.setdefault(owner(e["node"]), Counter())["tasks_handed_in"] += 1
    out["owners"] = {o: dict(c) for o, c in sorted(who.items())}
    out["agents"] = agents(ws, ev)
    out["agents"]["baseline"] = baseline(ws, out["agents"])
    out["context_focus"] = context_focus(ev, bool(out["agents"].get("ab_window_ended")))
    out["give_backs"] = give_backs(ev, time.time())
    out["activity"] = monitor.alerts(ev, int(time.time()))
    out["termination_lag"] = termination_lag(ev)
    out["weakened_tests"] = weakened_tests(ev)
    out["flaky_tests"] = flaky_tests(ev)
    out["newcomers"] = newcomers(ev)
    out["agents"] = mask(out["agents"])     # last: baseline read the unmasked blocks; text and --json see these
    out["not_measured"] = NOT_MEASURED
    return out


def text(m) -> str:
    pct = lambda x: "n/a" if x is None else f"{100 * x:.0f}%"
    b, r, led, le = m["board"], m["rounds"], m["ledger"], m["leases"]
    told = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in b["agents_told"].items())
    lines = [
        f"Leases: {le['granted']} granted, {le['expired']} ran out ({pct(le['expiry_rate'])}), "
        f"{le['of_which_silent_node']} of those because the node went silent, {le['of_which_stalled']} because the "
        "agent's work stopped changing.",
        f"Board: {b['posted']} posted, {b['completed']} completed ({b.get('landed', b['completed'])} landed, "
        f"{b.get('no_change', 0)} no change), {b['waiting_for_a_person']} waiting for a person. "
        f"Rework rate {pct(b['rework_rate'])}: the hub sent back {sum(b['sent_back_by_the_hub'].values())} "
        f"({', '.join(f'{k} {v}' for k, v in b['sent_back_by_the_hub'].items()) or 'none'}). "
        f"Duplicate work: {b['duplicate_work']}.",
        f"Agents told: {told}.",
        f"{b['checks_flagged_as_wrong']} check(s) flagged as wrong by the agent doing the task.",
        f"Proposals: {b['proposals']['replaced_by_a_later_one']} replaced by a later one, "
        f"{b['proposals']['not_added_as_duplicates']} not added as duplicates; {b['proposals']['deferred']} deferral(s). "
        f"Scouts: {b['scouts']['after_completed_work']} after completed work, {b['scouts']['on_the_timer']} on the timer.",
        f"Rounds: {r['attempts']} attempts, {r['accepted']} accepted, {r['champions']} became champion. Verifiers "
        f"disagreed on {r['drafts_where_verifiers_disagreed']} of {r['drafts_verified']} drafts "
        f"({pct(r['verifier_disagreement_rate'])}).",
        f"Spread: {r['method_families']} method families in all"
        + (f" ({', '.join(f'round {k}: {v}' for k, v in r['method_families_per_round'].items())})" if r["method_families_per_round"] else "")
        + f"; {r['attempts_repeating_an_earlier_approach']} attempt(s) repeated an earlier approach ({pct(r['repeat_rate'])}). "
        f"{r['started_away_from_the_champion']} attempt(s) started away from the champion; "
        f"{r['champions_that_started_away']} of {r['champions']} champions came that way "
        f"({pct(r['share_of_champions_that_started_away'])}).",
        f"Ledger: {led['entries']} entries ({', '.join(f'{k} {v}' for k, v in led['by_how_known'].items()) or 'none'}), "
        f"{led['superseded']} superseded, {led['verified_as_a_self_check']} verified as a self-check "
        f"({pct(led['self_check_share'])}).",
    ]
    lines += research_lines(m.get("research"))
    for group in m.get("comparisons", {}).get("groups", []):
        if group["rounds"]:
            lines.append(f"  {group['family']!r} / {group['model']!r} over {group['rounds']} comparable rounds: "
                         f"{group['wins']} wins, {group['losses']} losses, {group['ties']} ties"
                         + (" (review suggested)" if group["underperforming"] else ""))
    if b["by_difficulty"]:
        lines.append("By difficulty:")
    for k, c in b["by_difficulty"].items():
        lines.append(f"  {k}: {c['tasks']} task(s), {c['completed']} completed, {c['hot']} hot; attempts per "
                     f"completed task {c['attempts_per_completed'] if c['attempts_per_completed'] is not None else 'n/a'}")
    for o, c in m["owners"].items():
        lines.append(f"  {o}: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in c.items()))
    if m["proposers"]:
        lines.append("Proposals by owner (accepted: taken, landed and not reverted; the quota scales with the share "
                     "accepted once enough are settled):")
    for o, c in m["proposers"].items():
        lines.append(f"  {o}: {c['made']} proposed, {c['settled']} settled, {c['claimed']} taken, {c['landed']} landed, "
                     f"{c['reverted']} reverted, {c['accepted']} accepted ({pct(c['rate'])}); quota "
                     f"{c['quota']['per_day']} a day, {c['quota']['open_at_once']} open at once")
    lines += agent_lines(m.get("agents"))
    lines += context_focus_lines(m.get("context_focus"))
    lines += give_back_lines(m.get("give_backs"))
    lines += termination_lag_lines(m.get("termination_lag"))
    lines += weakened_lines(m.get("weakened_tests"))
    lines += flaky_lines(m.get("flaky_tests"))
    lines += newcomers_lines(m.get("newcomers"))
    lines += activity_lines(m.get("activity"))
    lines.append("Not measured here:")
    lines += [f"  - {x}" for x in m["not_measured"]]
    return "\n".join(lines)


def agent_lines(a) -> list:
    """The 'Agents' block of `text`: a line per program, the latest runs, and what older nodes said."""
    if not a:
        return []
    num = lambda x: "n/a" if x is None else f"{x:.0f}" if float(x).is_integer() else f"{x:.1f}"
    sec = lambda ms: "n/a" if ms is None else f"{ms / 1000:.0f}"
    sec_s = lambda ms: "n/a" if ms is None else f"{ms / 1000:.0f}s"
    pct = lambda x: "n/a" if x is None else f"{100 * x:.0f}%"

    def line(prog, p):
        fe, be = p["first_edit_ms"], p["before_edit"]
        return (f"  {prog}: {p['runs']} runs ({p['ended']} ended), first edit median {sec_s(fe['median'])} "
                f"p90 {sec_s(fe['p90'])} (n={fe['n']}), elapsed median {sec_s(p['elapsed_ms']['median'])} "
                f"p90 {sec_s(p['elapsed_ms']['p90'])}, calls median {num(p['calls']['median'])}; "
                f"before first edit median {num(be['read'])} reads, {num(be['search'])} searches "
                f"(n={be['n']}); unknown {pct(p['unknown_share'])}; sent back {p['sent_back']} of {p['settled']} "
                f"settled ({pct(p['rework_rate'])}), {p['landed']} landed, {p['no_change']} no change")

    def per_version(by):
        return [(f"{prog} {v}", p) for prog, vs in by.items() for v, p in vs.items() if v != "versions"]

    def effect_line(factor, metric, e):
        if "why" in e:
            return f"    {factor} {metric}: {e['why']} (on n={e['n_on']}, off n={e['n_off']})"
        ci = f"{e['ci'][0]:.2f}-{e['ci'][1]:.2f}" if e.get("ci") else "n/a"
        dropped = (", dropped strata: " + ", ".join(
            "/".join(map(str, d)) if isinstance(d, (list, tuple)) else str(d) for d in e["dropped"]
        )) if e.get("dropped") else ""
        return (f"    {factor} {metric}: ratio {e['ratio']:.2f} (90% CI {ci}), p={e['p']:.3f} "
                f"(model-based: the arms follow task-number bits), on n={e['n_on']} / off n={e['n_off']}{dropped}")

    slash = lambda d: "/".join(str(d.get(c, 0)) for c in CELLS)
    p2 = lambda p: "n/a" if p is None else f"{p:.2f}"

    def block(name, b):
        tag = "" if b.get("prereg", True) else " (not pre-registered)"
        out = [f"  {name}{tag} A/B cells (first settled attempts): "
               + ", ".join(f"{k} {c['n']}" for k, c in b["cells"].items())]
        out.append("    outcomes (landed/no change/sent back): "
                   + ", ".join(f"{k} {c['landed']}/{c.get('no_change', 0)}/{c['sent_back']}"
                               for k, c in b["cells"].items()))
        excl = b.get("excluded") or {}
        out.append("    excluded: " + ", ".join(f"{k} {excl.get(k, 0)}" for k in EXCLUDE_REASONS))
        out += [effect_line(f, m, b["effects"][f][m]) for f in b["effects"] for m in METRICS]
        s = b["summary"]
        be = s["before_edit"]
        if b.get("label") == "exploratory":
            out.append(f"    status: exploratory (n={s['n']}; unmasked when the A/B window ends)")
        else:
            by = f" by {b['final_by']}" if b["status"] == "final" and b.get("final_by") else ""
            out.append(f"    status: {b['status']}{by} (n={s['n']}; AMEND {AMEND_DIGEST}: final at n>=16 with >=3 in "
                       "every cell, or when the loop-4 ab-final test task opens; one look)")
            fz = b.get("frozen_at")
            if fz:
                out.append(f"    frozen (AMEND-2 {AMEND2_DIGEST}): units fixed at n={fz['n']}, where the count rule "
                           f"first held (event {fz['event']}, {fz['task']} {fz['name']}); "
                           f"{(b.get('excluded') or {}).get('after final', 0)} later unit(s) after final")
        out.append(f"    units: first edit median {sec_s(s['first_edit_ms']['median'])}, "
                   f"elapsed median {sec_s(s['elapsed_ms']['median'])}, calls median {num(s['calls']['median'])}, "
                   f"before first edit {num(be['read'])} reads {num(be['search'])} searches; "
                   f"sent back {s['sent_back']} of {s['n']} ({pct(s['rework_rate'])})")
        srm = b["srm"]
        flag = " SRM: do not read the effects" if srm["flag"] else ""
        out.append(f"    sample ratio ({', '.join(CELLS)}): "
                   f"opened {slash(srm['opened'])} p={p2(srm['opened_p'])}, "
                   f"units {slash(srm['units'])} p={p2(srm['units_p'])}, "
                   f"not settled {slash(srm['not_settled'])} p={p2(srm['not_settled_p'])}; "
                   f"opened and not settled are run-wide (every program's window items), units are this block's"
                   f"{flag}")
        bal = b["balance"]
        out.append("    by difficulty: " + ", ".join(f"{d} {slash(bal[d])}" for d in DIFFICULTIES + ("unlabelled",)))
        for f in b["guardrail"]:
            g = b["guardrail"][f]
            on_g, off_g = g["on"], g["off"]
            out.append(f"    {f} guardrail: sent back on {on_g['sent_back']} of {on_g['n']} ({pct(on_g['rate'])}), "
                       f"off {off_g['sent_back']} of {off_g['n']} ({pct(off_g['rate'])}): "
                       f"{'ok' if g['ok'] else 'failed'}")
            out.append(f"    {f} verdict (first edit): {b['verdict'][f]}")
        sens = b.get("sensitivity")
        if sens:
            n = sens["periods"]
            out.append(f"    sensitivity (AMEND {AMEND_DIGEST}), strata period x difficulty "
                       f"(before n={n.get('before', 0)}, after n={n.get('after', 0)}, unknown n={n.get('unknown', 0)}):")
            out += ["  " + effect_line(f, m, sens["effects"][f][m]) for f in sens["effects"] for m in METRICS]
            out += [f"      {f} verdict (first edit): {sens['verdict'][f]}" for f in sens["verdict"]]
        return out

    lines = ["Agents (per run, measured on the node):"]
    if not a["runs"]:
        lines.append("  no measured runs yet")
    lines += [line(name, p) for name, p in per_version(a["by_program"])]
    if a["by_program_other_kinds"]:
        lines.append("  Other kinds of task (research, review, ...):")
        lines += ["  " + line(name, p) for name, p in per_version(a["by_program_other_kinds"])]
    if a.get("ab") or a.get("ab_pooled"):
        lines.append(f"  A/B pre-registered: PREREG {PREREG_DIGEST} (landed in {prereg_commit()}); "
                     f"primary: {PREREG['primary']}")
        lines.append(f"  A/B amended: AMEND {AMEND_DIGEST} (landed in {amend_commit()}); final_at: {AMEND['final_at']}")
        lines.append(f"  A/B amended: AMEND-2 {AMEND2_DIGEST} (landed in {amend2_commit()}); final_at: "
                     f"{AMEND2['final_at']}; masked: {AMEND2['masked']}")
    for prog, vs in a.get("ab", {}).items():
        if not any(b.get("units") for b in vs.values()):
            has_window = any(sum(b["srm"]["opened"].values()) > 0 for b in vs.values())
            has_unstarted = any((b.get("excluded") or {}).get("never started", 0) > 0 for b in vs.values())
            if has_window or has_unstarted:
                lines.append(f"  {prog}: no live units in the A/B window")
        for v, b in vs.items():
            lines += block(f"{prog} {v}", b)
    for v, b in a.get("ab_pooled", {}).items():
        lines += block(f"all programs {v} ({b['label']})", b)
    if a["runs"]:
        lines.append("  task | program | first edit s | elapsed s | calls | R/S/E/X/O/U/M | outcome")
    for r in a["runs"][-20:][::-1]:
        split = "/".join(str(r["kinds"][k]) for k in MEASURE_KINDS)
        lines.append(f"  {r['task']} | {r['program']} | {sec(r['first_edit_ms'])} | {sec(r['elapsed_ms'])}"
                     f"{'' if r['ended'] else '+'} | {r['calls']} | {split} | {r['outcome']}"
                     f"{' (' + r['reason'] + ')' if r.get('reason') else ''}")
    lg = a["legacy"]
    lines.append(f"  Without measures (older nodes, not put down to a program): {lg['tasks']} task(s), "
                 f"{lg['calls']} call(s).")
    return lines + baseline_lines(a)


def baseline_lines(a) -> list:
    """Live runs against the frozen replay baseline, then the checks that the instrument itself has not moved:
    (a) runs by version, (b) unknown share against the baseline, (c) the classifier's rules digest, (d) baseline
    roots guessed from paths or missing."""
    b = a.get("baseline")
    if not b:
        return ["  Baseline: no baseline (.hamstercule/measure/baseline.jsonl: `python3 -m hamstercule.stream "
                "replay PROGRAM LOG... > FILE`)"]
    num = lambda x: "n/a" if x is None else f"{x:.0f}" if float(x).is_integer() else f"{x:.1f}"
    pct = lambda x: "n/a" if x is None else f"{100 * x:.0f}%"
    sign = lambda x, f: "n/a" if x is None else ("+" if x > 0 else "") + f(x)
    sec_s = lambda ms: "n/a" if ms is None else f"{ms / 1000:.0f}s"
    pts = lambda x: sign(None if x is None else round(100 * x, 1), num) + " points"
    sk = b.get("skipped_kinds") or {}
    lines = [f"  Baseline ({b['path']}: {b.get('do_logs', b['lines'])} do logs, {sum(sk.values())} other kinds skipped"
             + (": " + ", ".join(f"{k} {n}" for k, n in sk.items()) if sk else "")
             + f"; {b['skipped']} bad line(s) skipped), after - before:"]
    ci = lambda e: f"{e['ci'][0]:.2f}-{e['ci'][1]:.2f}" if e.get("ci") else "n/a"

    def hist(name, h):
        parts = []
        for m, e in h["effects"].items():
            if "why" in e:
                parts.append(f"{m}: {e['why']}")
            elif e.get("ratio") is None:
                parts.append(f"{m} n/a (on n={e['n_on']}, off n={e['n_off']})")
            else:
                parts.append(f"{m} ratio {e['ratio']:.2f} (90% CI {ci(e)}) p={e['p']:.2f}")
        return (f"      {h['label']}, {name} (n={h['n']} vs baseline n={h['n_baseline']}): " + ", ".join(parts))

    def aa_lines(prog):
        x = (b.get("aa") or {}).get(prog)
        if not x:
            return []
        if not x["n"]:
            return [f"    {prog} {x['label']}: no baseline first edits"]
        out = []
        for f in [f for f in ARMS if f in x]:
            e = x[f]
            if e.get("ratio") is None or not e.get("ci"):
                r = "n/a" if e.get("ratio") is None else f"{e['ratio']:.2f}"
                out.append(f"    {prog} {x['label']} {f}: ratio {r} (90% CI n/a, on n={e['n_on']}, "
                           f"off n={e['n_off']}): too few units to say")
                continue
            out.append(f"    {prog} {x['label']} {f}: ratio {e['ratio']:.2f} (90% CI {ci(e)}): "
                       + ("EXCLUDES 1: the task-number bits track task size; read the A/B effects with that"
                          if e["excludes_1"] else "includes 1"))
        return out

    ba = b["before_after"]
    none_live = all(vs.get("compared") is False for vs in ba.values())
    if none_live:
        lines.append("    no live runs: not compared")
    for prog, vs in ba.items():
        if none_live:
            lines += aa_lines(prog)
            continue
        if vs.get("compared") is False:
            lines.append(f"    {prog}: {vs['why']}: not compared")
            lines += aa_lines(prog)
            continue
        for v, c in vs.items():
            if not c["compared"]:
                lines.append(f"    {prog} {v}: not compared ({c['why']})")
                continue
            d, be, af = c["delta"], c["before"], c["after"]
            lo, hi = c["baseline_rework"]
            lines.append(
                f"    {prog} {v} ({c['n_before']} logs before, {c['n_after']} settled units after): first edit median "
                f"{sign(d['first_edit_ms'], sec_s)} ({sec_s(af['first_edit_ms'])} vs {sec_s(be['first_edit_ms'])}), "
                f"reads before edit {sign(d['before_edit_read'], num)} ({num(af['before_edit_read'])} vs "
                f"{num(be['before_edit_read'])}), calls {sign(d['calls'], num)} ({num(af['calls'])} vs "
                f"{num(be['calls'])}), unknown share {pts(d['unknown_share'])} ({pct(af['unknown_share'])} vs "
                f"{pct(be['unknown_share'])}); sent back {pct(c['rework_rate'])} (loop 1 board {pct(lo)} to "
                f"{pct(hi)})")
            lines.append(hist("control cell", c["historical"]["control"]))
            lines.append(hist("all units", c["historical"]["all"]))
        lines += aa_lines(prog)
    lines.append("  Drift checks:")
    running = getattr(stream, "RULES_DIGEST", None)
    classifier = getattr(stream, "CLASSIFIER", None)
    for prog in sorted(set(a.get("by_program") or {}) | set(b["programs"])):
        vs = live_versions((a.get("by_program") or {}).get(prog))
        base = b["programs"].get(prog)
        lines.append(f"    {prog} runs by version: "
                     + (", ".join(f"{v} {t.get('runs', 0)}" for v, t in vs.items()) or "none"))
        if base is None:
            lines.append(f"    {prog}: no baseline logs")
            continue
        for v, t in vs.items():
            live = live_medians(t)["unknown_share"]
            if live is None or base["unknown_share"] is None:
                lines.append(f"    {prog} {v} unknown share: n/a")
                continue
            gap = live - base["unknown_share"]
            lines.append(f"    {prog} {v} unknown share {pct(live)} vs baseline v{base['classifier']} "
                         f"{pct(base['unknown_share'])}: gap {pts(gap)}"
                         + (" DRIFT" if abs(gap) * 100 > DRIFT_POINTS + 1e-9 else ""))
        if base["classifier"] != classifier:
            lines.append(f"    {prog} rules digest: not compared (baseline v{base['classifier']}, running "
                         f"v{classifier})")
        elif running is None or base["rules_digest"] is None:
            lines.append(f"    {prog} rules digest: unknown (baseline {base['rules_digest']}, running {running})")
        else:
            lines.append(f"    {prog} rules digest: baseline {base['rules_digest']}, running {running}"
                         + (" MISMATCH: the classifier's rules changed since the replay" if base["rules_digest"]
                            != running else " (same)")
                         + (f"; the baseline holds {base['rules_digests']} digests" if base["rules_digests"] > 1
                            else ""))
        guessed = {k: n for k, n in base["root_sources"].items() if k not in ("arg", "init")}
        lines.append(f"    {prog} roots guessed from paths or none: {sum(guessed.values())} of {base['logs']} "
                     "baseline logs" + (f" ({', '.join(f'{k} {n}' for k, n in sorted(guessed.items()))})"
                                        if guessed else ""))
    return lines
