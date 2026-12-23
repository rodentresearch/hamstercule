"""A run of three rounds without islands, then the setting turned on in config.toml and `freeze`, and three rounds more.

    python3 switch.py       # from the repository root"""
import sys

sys.path[:0] = [".", "tests"]
from hamstercule import engine  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_island_rounds import IslandRounds  # noqa: E402

t = IslandRounds()
try:
    ws = t.repo(islands=0, rounds=8)
    before = t.play(ws, 3)
    at = ws.p("config.toml")
    at.write_text(at.read_text().replace("\n# islands = 0", "\nislands = 2"))
    ws = Workspace(ws.root)
    ws.freeze()
    for r, slots in enumerate(before + t.play(ws, 3), 1):
        print(f"R{r:03}", [(s["slot"], s["mode"], s["base"], s["also"], s.get("island")) for s in slots])
    print("islands of all attempts:", t.islands(ws))
    print(ws.p("rounds", "R004", "summary.md").read_text().split("## Entered")[0])
    print("status:", ws.state()["status"], "round", ws.state()["round"])
finally:
    t.doCleanups()
