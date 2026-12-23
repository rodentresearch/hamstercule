"""An arm added late with add_arm, and arms shut out while a leader keeps gaining."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import math, random, statistics as st
from common import *
version()

def late(strategy, before, leader, slots=400, per_round=4, seed=0):
    """Two models have had `before` attempts each; a third that never gains joins. -> its share of the next 20, 50, 100, `slots`, and its first run"""
    rng = random.Random(seed)
    b = ImprovementBandit(["claude", "gemini"], seed=seed)
    for i in range(2 * before):
        arm = ("claude", "gemini")[i % 2]
        b.update(arm, .01 * (arm == "claude" and rng.random() < leader))
    b.add_arm("gpt")
    got = []
    while len(got) < slots:
        pending = Counter()
        for _ in range(per_round):
            pending[b.select(strategy, pending=pending)] += 1
        for arm, n in pending.items():
            for _ in range(n):
                got.append(arm); b.update(arm, .01 * (arm == "claude" and rng.random() < leader))
    run = next((i for i, x in enumerate(got) if x != "gpt"), slots)
    return [got[:n].count("gpt") / n for n in (20, 50, 100, slots)] + [run]

print("\n1. a model that never gains joins after 2 x `before` slots; rounds of 4. Its share of the next 20 / 50 / 100 / 400 slots, and how many slots in a row at first (mean of 10 seeds)")
for name, leader in (("stall: nobody gains", 0.0), ("claude gains with chance .2", .2), ("claude gains every time", 1.0)):
    print("  ", name)
    for s in STRATEGIES:
        for before in (25, 50, 100, 300):
            r = [late(s, before, leader, seed=k) for k in range(10)]
            print(f"      {s:<16} before={before:<4}" + "  ".join(f"{st.mean(x[i] for x in r):.2f}" for i in range(4)) + f"   in a row {st.mean(x[4] for x in r):.0f}", flush=True)

print("\n2. `steady` gains 0.001 with chance p at each attempt. `sleeper` gains nothing until slot 100, and 0.1 every time from then on.")
print("   Slots after slot 100 until the sleeper is tried again (median of 11 seeds, cap 5000), and its share of slots 100-1100")
for p in (1.0, .7, .5, .3):
    for s in STRATEGIES:
        waits, share = [], []
        for seed in range(11):
            rng, b, wait, n = random.Random(seed), ImprovementBandit(["steady", "sleeper"], seed=seed), None, 0
            for t in range(5100):
                arm = b.select(s)
                if t >= 100 and arm == "sleeper":
                    wait = t - 100 if wait is None else wait
                    n += t < 1100
                elif wait is not None and t >= 1100: break
                b.update(arm, .1 * (t >= 100) if arm == "sleeper" else .001 * (rng.random() < p))
            waits.append(5000 if wait is None else wait); share.append(n / 1000)
        print(f"   p={p} {s:<16} median wait {st.median(waits):>6}  worst {max(waits):>5}  never in 5000: {waits.count(5000)}/11   share {st.mean(share):.2f}", flush=True)

print("\n3. chance per slot that a thompson draw leaves the leader, when it gains every time and the others have had n attempts for nothing (400000 draws)")
for n in (5, 10, 20, 40):
    b = ImprovementBandit(["steady", "o1", "o2"])
    for _ in range(40): b.update("steady", .001)
    for _ in range(n): b.update("o1", 0.0); b.update("o2", 0.0)
    rng = random.Random(1); m = b.means(); w = {k: b._weight(b.arms[k].attempts) for k in m}
    out = {}
    for s in ("beta", "normal"):
        hit = 0
        for _ in range(200000 // (1 if s == "normal" else 2)):
            d = b.thompson(s, rng=rng); hit += max(d, key=d.get) != "steady"
        out[s] = hit / (200000 // (1 if s == "normal" else 2))
    print(f"   n={n}: {out}", flush=True)
