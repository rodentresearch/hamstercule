"""Run in the hub workspace's copy: the context arm counts (context.ab) and the spread of log first-edit times
of first settled do attempts, per program, to size the A/B."""
import json, math, statistics, sys
sys.path.insert(0, sys.argv[1])
from hamstercule import context, metrics
from hamstercule.ws import Workspace
ws = Workspace(sys.argv[2])
print("context_ab", json.dumps(context.ab(ws)))
ev = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if isinstance(e, dict) and isinstance(e.get("event"), str)]
runs = metrics.agents(ws, ev)["runs"]
seen, by = set(), {}
for r in runs:
    if r.get("kind") != "do" or not r.get("started") or r.get("attempt", 1) > 1 or r.get("outcome") not in ("landed", "sent_back"):
        continue
    if (r["program"], r["item"]) in seen:
        continue
    seen.add((r["program"], r["item"]))
    for k in ("first_edit_ms", "elapsed_ms"):
        v = r.get(k)
        if isinstance(v, (int, float)) and v > 0:
            by.setdefault((r["program"], k), []).append(math.log(v))
for (p, k), xs in sorted(by.items()):
    if len(xs) > 2:
        sd = statistics.stdev(xs)
        # units per arm for a 25% change in the median at alpha .05 two-sided, power .8, log-normal
        n = math.ceil(2 * (1.96 + 0.84) ** 2 * sd ** 2 / math.log(1 / 0.75) ** 2)
        print(p, k, "n", len(xs), "median_s", round(math.exp(statistics.median(xs)) / 1000), "sd_log", round(sd, 2),
              "per_arm_for_25pct", n)
