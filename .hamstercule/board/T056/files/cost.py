"""How long does `engine.starts` take to place a round of three slots after this many attempts? With islands, and without.

    python3 cost.py         # from the repository root"""
import sys
import time

sys.path[:0] = [".", "tests"]
from hamstercule import engine  # noqa: E402
from test_island_rounds import IslandRounds, attempt  # noqa: E402

t = IslandRounds()
try:
    for islands in (4, 0):
        ws = t.repo(islands=islands)
        for n in (100, 1000, 2900):
            rec = [attempt(f"R{i // 3 + 1:03}/P{i % 3 + 1}", -37 + i / n, f"method{i % 20}: v{i}", f"D{i % 7 + 1}") for i in range(n)]
            ws.record, st, t0 = (lambda rec=rec: rec), ws.state(), time.perf_counter()
            engine.starts(ws, st, [{}] * 3)
            print(f"cost: islands = {islands}, {n} attempts: {1000 * (time.perf_counter() - t0):.0f} ms")
finally:
    t.doCleanups()
