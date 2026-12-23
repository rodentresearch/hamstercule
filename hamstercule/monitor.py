"""Advisory alerts from the run's event log: repeated trouble in the last hour, per node or member.

alerts(events, now) takes events.jsonl rows in file order and returns rows. It does no I/O and decides nothing: a row
says what the log shows. A compute_job with no compute_done is not a failure; only a nonzero exit is.
"""
import math
from collections import defaultdict

WINDOW = 3600      # seconds: the hour an alert looks back over
LIMIT = 3          # repeats within that hour that make an alert
HUB = "hub"        # the hub's own events are nobody's trouble here


def _row(name, n, what):
    return {"kind": "activity", "source": name, "reason": f"{n} {what} in the last hour", "node": name, "count": n}


def _time(t) -> bool:
    """Whether a row's `t` is a time. NaN compares false with everything, so it would count as within every hour."""
    return isinstance(t, (int, float)) and not isinstance(t, bool) and (isinstance(t, int) or math.isfinite(t))


def alerts(events, now) -> list:
    """Rows for each node with >=LIMIT compute_refused or lease_expired, and each member with >=LIMIT compute_jobs
    whose compute_done exited nonzero. A node's refusals and expiries count only since its last submitted event."""
    cutoff = now - WINDOW
    refused, expired = defaultdict(int), defaultdict(int)
    owner = {}                              # job id -> the member who sent it
    failed = defaultdict(set)               # member -> job ids that exited nonzero within the hour
    for e in events:
        if not isinstance(e, dict) or not _time(e.get("t")) or e["t"] > now:
            continue
        kind, t, name = e.get("event"), e["t"], e.get("node")
        if kind == "submitted":             # a hand-in clears what its node had counted, however old
            if isinstance(name, str):
                refused.pop(name, None)
                expired.pop(name, None)
        elif kind == "compute_job":         # who sent a job is known whenever it was sent
            if isinstance(e.get("job"), str) and isinstance(e.get("by"), str) and e["by"] != HUB:
                owner[e["job"]] = e["by"]
        elif t < cutoff:
            continue
        elif kind == "compute_refused" and isinstance(name, str) and name != HUB:
            refused[name] += 1
        elif kind == "lease_expired" and isinstance(name, str) and name != HUB:
            expired[name] += 1
        elif kind == "compute_done" and isinstance(e.get("job"), str) and isinstance(e.get("exit"), int) \
                and not isinstance(e["exit"], bool) and e["exit"] != 0 and e["job"] in owner:
            failed[owner[e["job"]]].add(e["job"])
    rows = [_row(n, c, "compute_refused") for n, c in sorted(refused.items()) if c >= LIMIT]
    rows += [_row(n, c, "lease_expired") for n, c in sorted(expired.items()) if c >= LIMIT]
    rows += [_row(m, len(j), "compute_job failed (nonzero compute_done exit)") for m, j in sorted(failed.items())
             if len(j) >= LIMIT]
    return rows
