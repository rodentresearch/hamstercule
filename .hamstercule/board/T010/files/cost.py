"""How long do add, a plan, saving and loading take with a long history? Three islands, eight niches each."""
import sys; sys.path.insert(0, ".")
import json, random, time
from hamstercule.islands import ImprovementBandit, IslandArchive, select_slot_plan
for n in (300, 3000, 10000):
    for keep in (None, 50):
        a, b, rng = IslandArchive(["x", "y", "z"], max_history=keep), ImprovementBandit(["x", "y", "z"]), random.Random(1)
        for i in range(n):
            c = rng.choice("xyz")
            a.add(c, f"c{i}", rng.gauss(0, 1), (rng.randrange(8),), [f"c{max(0, i - 1)}"]); b.update(c, 0.0)
        def ms(f, k):
            t = time.perf_counter()
            for i in range(k): f(i)
            return 1000 * (time.perf_counter() - t) / k
        add, plan = ms(lambda i: a.add("x", f"d{i}", 0.0, (0,)), 100), ms(lambda i: select_slot_plan(a, b), 100)
        text = json.dumps(a.to_dict())
        print(f"{n:>6} candidates, max_history {keep}: add {add:.2f} ms, plan {plan:.2f} ms, load {ms(lambda i: IslandArchive.from_dict(json.loads(text)), 3):.0f} ms, {len(text) / 1e6:.1f} MB", flush=True)
