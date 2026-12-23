"""Areas where I expect nothing: independence of the draws, extreme decays, overflow; and ids that two islands share. Also: is the lock gone when the two bandits differ?"""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import json, math, random, time
from common import *
version(); t0 = time.time()

def chi2(table, rows, cols):
    n = sum(table.values()); r = {i: sum(table[i, j] for j in cols) for i in rows}; c = {j: sum(table[i, j] for i in rows) for j in cols}
    return sum((table[i, j] - r[i] * c[j] / n) ** 2 / (r[i] * c[j] / n) for i in rows for j in cols), (len(rows) - 1) * (len(cols) - 1)

print("\n1. independence within a plan and between plans of one round (4000 different states; chi2 should be near its degrees of freedom)")
names, fams = ["x", "y", "z"], ["m0", "m1", "m2"]
for s in ("thompson_beta", "thompson_normal"):
    pair, rank, dono, nxt = Counter(), Counter(), Counter(), Counter()
    a = IslandArchive(names)
    for k in names:
        for j in range(4): a.add(k, f"{k}{j}", 10.0 - j, (k, j))
    for seed in range(4000):
        b, m = ImprovementBandit(names, seed=seed), ImprovementBandit(fams)
        p = select_slot_plan(a, b, m, strategy=s, migration_interval=1); q = select_slot_plan(a, b, m, strategy=s, migration_interval=1, pending=[p])
        pair[p.island, p.model_family] += 1; nxt[p.island, q.island] += 1
        rank[p.model_family, p.parent_ids[0][1:]] += 1; dono[p.parent_ids[0][1:], p.parent_ids[1][1:]] += 1
    print(f"   {s:<16} island x model {chi2(pair, names, fams)[0]:.1f}/4   this slot's island x the next one's {chi2(nxt, names, names)[0]:.1f}/4   model x parent's rank {chi2(rank, fams, '0123')[0]:.1f}/6   parent's rank x migrant's {chi2(dono, '0123', '123')[0]:.1f}/6", flush=True)

print("\n2. decay 0, the smallest and the largest below 1: 300 slots with each strategy, states loaded on the way")
for d in (0, 5e-324, 1e-16, .5, 1 - 1e-16, math.nextafter(1, 0)):
    for s in STRATEGIES:
        rng, b = random.Random(1), ImprovementBandit(["a", "b", "c"], decay=d)
        for t in range(300):
            arm = b.select(s); b.update(arm, {"a": .02, "b": .01, "c": 0.0}[arm] * (rng.random() < .5)); m = b.means()
            assert all(0 <= x <= 1 for x in m.values()); assert ImprovementBandit.from_dict(json.loads(json.dumps(b.to_dict()))).to_dict() == b.to_dict()
        print(f"   decay {d!r:<20} {s:<16} attempts {[a.attempts for a in b.arms.values()]}", flush=True)

print("\n3. sums that overflow")
b = ImprovementBandit(["a"]); b.update("a", 1.7e308); before = b.to_dict()
try: b.update("a", 1.7e308); print("   taken")
except ValueError as e: print("   refused:", e, "| state unchanged:", b.to_dict() == before)

print("\n4. two different candidates with one id on two islands: does the donor's still travel?")
a = IslandArchive(["x", "y"]); a.add("x", "best", 9.0, (0,)); a.add("x", "c1", 5.0, (1,)); a.add("y", "c1", 1.0, (2,))
print("   accepted by add; migrants x -> y:", [c.candidate_id for c in a.migrants("x", "y")], "(x has an elite c1 of score 5.0 in a niche y lacks)")

print("\n5. K = M = 3, but the model bandit has another decay and exploration: slots on the diagonal of 200 (1/3 if independent), 10 seeds")
class Other(ImprovementBandit):
    def __init__(self, arms): super().__init__(arms, decay=.8, exploration=1.0)
for chance in (0.0, .05, .3):
    diag = sum(sum(n for (i, m), n in run(["i0", "i1", "i2"], ["m0", "m1", "m2"], lambda i, m: chance, 200, 1, s, model_bandit=Other)[0].items() if i[1] == m[1]) for s in range(10)) / 2000
    print(f"   every pair gains with chance {chance}: {diag:.2f}", flush=True)
print("\n6. a round of 8 planned with `pending` once one of 4 islands leads (12 attempts each, only a gains): slots to the leader")
b = ImprovementBandit(list("abcd"))
for t in range(48): b.update("abcd"[t % 4], .01 * (t % 4 == 0))
for s in STRATEGIES:
    pending = Counter()
    for _ in range(8): pending[b.select(s, pending=pending)] += 1
    print(f"   {s:<16} {dict(pending)}")
print(f"{time.time() - t0:.0f} s")
