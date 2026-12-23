"""Signals: how each (family, model) fared against the others on the same direction in the same round, and which
attempts deserve a second look. Advisory only: nothing here ranks, routes or rejects work."""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import Counter

from .render import key


def _finite(x) -> float | None:
    """A score as a finite float; None for anything else, an integer too large for a float included."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        x = float(x)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def _who(e) -> tuple | None:
    """The attempt's (family, model), or None unless both are named."""
    who = tuple(v.strip() if isinstance(v := e.get(k), str) else "" for k in ("family", "model"))
    return who if all(who) else None


def _outcomes(cell):
    """(who, source, wins, losses, ties) of each attempt in one round and direction, against every attempt there with
    another label. `cell` holds (value, who, source), a higher value being better. Sorted, so not pair by pair."""
    values, own = sorted(v for v, _, _ in cell), {}
    for v, who, _ in cell:
        own.setdefault(who, []).append(v)
    if len(own) < 2:
        return
    for vs in own.values():
        vs.sort()
    for v, who, src in cell:
        mine = own[who]
        below = bisect_left(values, v) - bisect_left(mine, v)
        above = len(values) - bisect_right(values, v) - (len(mine) - bisect_right(mine, v))
        yield who, src, below, above, len(values) - len(mine) - below - above


def report(ws, records):
    cfg = ws.cfg["round"]
    return inspect_records(records, ws.cfg["problem"]["mode"], cfg.get("min_comparisons", 5), cfg.get("gap_limit", 0))


def inspect_records(records, mode, min_samples, gap_limit) -> dict:
    """{"groups": one row per (family, model), "investigate": sources such as R001/P1, in the order of the record}.

    Only scores the gate measured are compared, and only in mode min or max. A group lost a round when its attempts
    lost more comparisons than they won there. It is `underperforming` when it lost every one of its latest
    `min_samples` comparable rounds; the attempts that lost those rounds are listed. An attempt whose claimed score is
    more than `gap_limit` from the measured one is listed too, labelled or not; 0 turns that off."""
    need, limit = max(1, min_samples), max(0.0, _finite(gap_limit) or 0.0)
    sign = {"max": 1, "min": -1}.get(mode)
    rows = {}
    for e in records or []:
        if (isinstance(e, dict) and isinstance(e.get("round"), int) and not isinstance(e["round"], bool)
                and isinstance(e.get("slot"), str) and e["slot"]):
            rows[key(e)] = e
    counts, peers, cells, listed = {}, {}, {}, set()
    for src, e in rows.items():
        who = _who(e)
        c = counts.setdefault(who, Counter())
        c["attempts"] += 1
        score = _finite(e.get("gate_score")) if e.get("gate_ok") is True else None
        if score is None:
            continue
        c["measured"] += 1
        claimed = _finite(e.get("claimed_score"))
        if claimed is not None:
            c["reported"] += 1
            if limit and abs(claimed - score) > limit:      # an overflow gives inf, which is past any limit
                c["gaps"] += 1
                listed.add(src)
        if sign and who and isinstance(e.get("direction"), str) and e["direction"]:
            cells.setdefault((e["round"], e["direction"]), []).append((sign * score, who, src))

    rounds = {}         # who -> round -> [wins - losses, the sources that lost more than they won]
    for (r, _), cell in cells.items():
        there = {who for _, who, _ in cell}
        for who, src, won, lost, tied in _outcomes(cell):
            counts[who].update(compared=1, wins=won, losses=lost, ties=tied)
            at = rounds.setdefault(who, {}).setdefault(r, [0, []])
            at[0] += won - lost
            if lost > won:
                at[1].append(src)
        if len(there) > 1:
            for who in there:
                peers.setdefault(who, set()).update(there)

    groups = []
    for who in sorted(w for w in counts if w):
        c, mine = counts[who], rounds.get(who, {})
        latest = [mine[r] for r in sorted(mine)[-need:]]
        under = len(latest) == need and all(net < 0 for net, _ in latest)
        if under:
            listed.update(src for _, lost in latest for src in lost)
        groups.append({"family": who[0], "model": who[1],
                       **{k: c[k] for k in ("attempts", "measured", "compared", "wins", "losses", "ties")},
                       "peers": len(peers.get(who, {who})) - 1, "rounds": len(mine),
                       "rounds_lost": sum(net < 0 for net, _ in mine.values()),
                       "reported": c["reported"], "gaps": c["gaps"], "underperforming": under})
    return {"groups": groups, "investigate": [src for src in rows if src in listed]}
