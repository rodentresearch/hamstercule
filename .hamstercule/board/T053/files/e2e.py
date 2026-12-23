"""Real rounds: what the log, the status rows and lineage say of a reduced winner and of a repeat."""
import sys
from types import SimpleNamespace
sys.path[:0] = [".", "tests"]
import test_ablation_engine as A, test_novelty_gate as N
from hamstercule import render
from hamstercule.hub import log_line
from hamstercule.lineage import LineageGraph
def log(ws):
    for e in ws.read_jsonl(ws.p("events.jsonl")):
        if e["event"] in ("ablation_trial", "ablated", "ablation_skipped", "repeat", "champion"):
            print(log_line(e))
t = A.Ablation(); ws = t.start()
e, st = t.round(ws, A.solver(step=1, note="fancy"), 1)
t.round(ws, A.solver(step=2), 2)
log(ws)
g = LineageGraph.from_jsonl(ws.p("record.jsonl"))
print(g.summary_table(list(g.attempts)))
print("champion then:", st["champion"]["score"], st["champion"]["artifact"], "lineage:", g.get("R001/P1").artifact)
assert (g.get("R001/P1").score, g.get("R001/P1").artifact) == (st["champion"]["score"], st["champion"]["artifact"])
C = next(c for c in vars(N).values() if isinstance(c, type) and hasattr(c, "to_gate"))
n = C(); ws = n.start(); n.round(ws, N.ONE); n.round(ws, N.RENAMED); log(ws)
t.doCleanups(); n.doCleanups()
