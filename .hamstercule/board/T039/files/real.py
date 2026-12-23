# Build the graph from this run's own board and time a plan on it, then on a large made-up one.
import json, sys, time
from pathlib import Path
sys.path.insert(0, ".")
from hamstercule.airlock import ProvenanceGraph, plan_quarantine
b = Path(sys.argv[1])
st = json.loads((b / "state.json").read_text())["items"]
tasks = {t: {**json.loads((b / f"{t}.json").read_text()), **x} for t, x in st.items()}
commits = {}
for block in Path(sys.argv[2]).read_text().split("\x01")[1:]:
    head, *files = [l for l in block.splitlines() if l]
    sha, *parents = head.split()
    commits[sha] = {"parents": parents, "files": files}
g = ProvenanceGraph.from_board_state(tasks, commits)
assert ProvenanceGraph.from_dict(json.loads(json.dumps(g.to_dict()))) == g
states = {t: x["state"] for t, x in st.items()}
print(len(g.tasks), "tasks", len(g.commits), "commits", len(g.edges()), "edges")
for t in [t for t in g.tasks if g.commits_of(t)][:6]:
    p = plan_quarantine(g, g.commits_of(t), states)
    print(t, {k: (list(v) if len(v) < 12 else len(v)) for k, v in p.items() if k in ("quarantine", "recheck", "warn", "unaffected", "faulted", "excluded")})
g = ProvenanceGraph(); s = lambda n: f"{n:040x}"
for n in range(1, 1001):
    g.record_task(f"T{n:04d}", after=[f"T{n-7:04d}"] if n > 7 and n % 3 == 0 else [], scope=[f"f{n%20}.py"], base=s(max(0, n - 5)))
    g.record_land(f"T{n:04d}", s(n), files=[f"f{n%20}.py"], parents=[s(n - 1)])
t0 = time.time(); p = plan_quarantine(g, s(1)); print("1000 landed tasks:", round(time.time() - t0, 2), "s,", len(p["recheck"]), "recheck,", len(json.dumps(p)), "bytes")
