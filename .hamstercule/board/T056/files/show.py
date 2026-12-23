"""What people and agents read in the first round that has a slot with a parent from another island, two islands on.

    python3 show.py         # from the repository root"""
import json
import re
import sys

sys.path[:0] = [".", "tests"]
from hamstercule import engine  # noqa: E402
from test_island_rounds import IslandRounds  # noqa: E402

t = IslandRounds()
try:
    ws = t.repo(islands=2)
    for r, slots in enumerate(t.play(ws, 5), 1):
        s = next((s for s in slots if s["also"]), None)
        if s:
            print(f"==== what the planner of round {r} is told\n")
            print(re.search(r"\*\*Islands place.*", ws.p("prompts", f"R{r:03}.plan.md").read_text()).group(0))
            print(f"\n==== slots.json of round {r}\n")
            print("\n".join(json.dumps({k: v for k, v in x.items() if k not in ("dir", "work", "note")}) for x in slots))
            print(f"\n==== where the prover of {s['slot']} is told to start\n")
            print(re.search(r"This slot \*\*builds on.*?(?=\n#+ )", ws.p("prompts", f"R{r:03}.prove.{s['slot']}.md").read_text(), re.S).group(0))
            print(f"\n==== summary.md of round {r}\n")
            print(ws.p("rounds", f"R{r:03}", "summary.md").read_text().split("## Entered")[0])
            break
finally:
    t.doCleanups()
