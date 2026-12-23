"""How long the hub takes to answer a node that asks for work, with [board.dispatch] off and on: 200 open tasks, 30 more
taken, 35 nodes, six hot paths. From the repository root: python3 bench.py"""
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path[:0] = ["tests", "."]
from hamstercule import board, hub as hubmod  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_board import board_project  # noqa: E402

BUSY, FREE, OPEN = 30, 5, 200
FAMILIES = ("claude", "gpt", "gemini")
tmp, now = Path(tempfile.mkdtemp()), 1_000_000
ws, _ = board_project(tmp, board={"hot": [f"src/hot{i}/" for i in range(6)], "seed_files": 0, "codemap": False})
hub = hubmod.init(ws.root, remote="origin")
hub.clock = lambda: now
ws = hub.ws
nodes = [f"n{i:02}" for i in range(BUSY + FREE)]
for n in nodes:
    hub.invite(n, hubmod.WORK_ROLES.split(","))
team = hub.team()
for i, n in enumerate(nodes):
    team["members"][n].update(qualified=True, family=FAMILIES[i % 3], agent="fake", hardware={"cpus": 8, "gpus": []})
    hub.seen(n, now)
hub.save_team(team)
with ws.lock():
    st = board.load(ws)
    for i in range(BUSY + OPEN):
        board.post(ws, st, f"task {i}", now=now, scope=[f"src/a{i}.py", f"src/b{i}.py", f"tests/test_{i}.py"],
                   difficulty=("easy", "medium", "hard")[i % 3])
    board.step(ws, st, now)
    for i, t in enumerate(sorted(st["tasks"])[:BUSY]):
        st["tasks"][t].update(state="leased", node=nodes[i], lease=f"l{i}", until=now + 10 ** 6, leased_at=now)
    board.save(ws, st)


def ask(node, want=1, stale=(), clash=False, age=0, room=1):
    """Seconds for one answer, and how many tasks it gave."""
    hub.node_stale = lambda n, *a, **k: (n in stale, "")
    hub.asking = {n: (now, room) for n in nodes}
    turn = hubmod.Turn(hub)
    for t, r in turn.tasks.items():
        if r["state"] == "open":
            r["opened"] = now - age
    if clash:                       # each names a file that a change in flight has, too
        board.descriptor = lambda ws, i: {**descriptor(ws, i), "scope": [*descriptor(ws, i)["scope"], "src/one.py"]}
    held = sum(r["state"] == "leased" for r in turn.tasks.values())
    t0 = time.perf_counter()
    hub.on_want(turn, node, {"n": want}, now)
    took = time.perf_counter() - t0
    return took, sum(r["state"] == "leased" for r in turn.tasks.values()) - held


claude, gpt = BUSY, BUSY + 1        # two of the free nodes, by family
assert (FAMILIES[claude % 3], FAMILIES[gpt % 3]) == ("claude", "gpt")
descriptor = board.descriptor
print(f"{'':44}{'off':>16}{'on':>16}   (median of 3, in ms; tasks given)")
for name, args in (("a node that has all it asked for", {"node": nodes[0]}),
                   ("a free node that new tasks suit", {"node": nodes[claude]}),
                   ("a free node that they do not suit", {"node": nodes[gpt]}),
                   ("the same, when nothing is kept any more", {"node": nodes[gpt], "age": 100}),
                   ("the same, when all 35 have three places left", {"node": nodes[gpt], "room": 4}),
                   ("a free node that asks for eight", {"node": nodes[claude], "want": 8}),
                   ("a node behind the hub's code, others idle", {"node": nodes[claude], "stale": [nodes[claude]]}),
                   ("a free node, and every open task clashes", {"node": nodes[claude], "clash": True})):
    row = []
    for on in (False, True):
        ws.cfg["board"]["dispatch"].update(enabled=on, bandit=on)
        runs = [ask(**args) for _ in range(3)]
        board.descriptor = descriptor
        row.append(f"{1000 * statistics.median(r[0] for r in runs):>10.1f}  ({runs[0][1]})")
    print(f"{name:44}{row[0]:>16}{row[1]:>16}", flush=True)
