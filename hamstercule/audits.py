"""Audits: a random share of the attempts nobody verified, and the dead ends put off, listed for a second look."""
from __future__ import annotations

import math
import secrets

from .render import key

FIELDS = ("reason", "node", "gate_score", "claimed_score", "draft", "commit", "statement", "verifier")


def sample(entries, percent, draw=None):
    """Flag each scored attempt that did not win with `audit_sample`, at `percent` in 100, each on its own draw.
    Changes the entries in place, before they are saved. `draw(n)` gives a number from 0 to n - 1."""
    if not percent:
        return
    draw = draw or secrets.randbelow
    for e in entries:
        if (e.get("status") == "scored" and e.get("gate_ok") and e.get("gate_score") is not None
                and not e.get("champion") and not e.get("audit_sample") and draw(100) < percent):
            e["audit_sample"] = True


def dead_end_hold(members, producer, verifier, entry, verdict, finding):
    """Why an agent's negative finding cannot exclude a direction under the opt-in rule."""
    if entry["status"] != "accepted" or verdict.get("verdict") != "accept":
        return "draft and verdict must both be accepted"
    # A node can supply its own name on an unauthenticated run. Compare verified logins.
    logins = []
    for who in (producer, verifier):
        member = members.get((who or {}).get("node")) or {}
        login = (member.get("login") or "").strip().casefold()
        if not login or not member.get("verified"):
            return "two verified logins required"
        logins.append(login)
    if logins[0] == logins[1] or producer["owner"] == verifier["owner"] or verifier.get("self_check"):
        return "verifier is not independent"
    if any(d != entry.get("direction") for d in finding.get("excludes", [])):
        return "exclusion outside the tested direction"
    if finding.get("basis") != "reran":
        return "verifier did not report a rerun"
    return ""


def flat(v):
    """A value as plain JSON: a member's record becomes its name, a number JSON cannot hold becomes None."""
    if isinstance(v, dict):
        v = v.get("node") or v.get("owner")
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v if v is None or isinstance(v, (str, int, float)) else str(v)


def source(e):
    """How an attempt's record is named (R002/P1), or None for a row that names no attempt."""
    if (isinstance(e, dict) and isinstance(e.get("round"), int) and not isinstance(e["round"], bool)
            and isinstance(e.get("slot"), str) and e["slot"]):
        return key(e)
    return None


def review_rows(records, events) -> list:
    """One flat row per sampled attempt and per `dead_end_deferred` event. What an event does not say about its
    attempt is taken from the attempt's record. Malformed rows are skipped."""
    by = {src: e for e in records if (src := source(e))}
    rows = []
    for src, e in by.items():
        if e.get("audit_sample"):
            said = {**e, "reason": "random audit sample", "statement": e.get("statement") or e.get("summary")}
            rows.append({"kind": "sample", "source": src, **{k: flat(said.get(k)) for k in FIELDS}})
    for ev in events:
        if not isinstance(ev, dict) or ev.get("event") != "dead_end_deferred":
            continue
        src = flat(ev.get("source"))
        e = by.get(str(src).split(":")[0], {})
        rows.append({"kind": "dead_end_deferred", "source": src,
                     **{k: flat(ev[k] if ev.get(k) is not None else e.get(k)) for k in FIELDS}})
    return rows
