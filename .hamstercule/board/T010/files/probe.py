"""Probe suspected defects in hamstercule/islands.py. Prints what happens; asserts nothing."""
import copy, json, random, sys
sys.path.insert(0, ".")
from hamstercule import islands as I
from hamstercule import gate

print("P1 noise floor: is_better / gate.better / normalized_improvement disagree?")
rng, bad = random.Random(1), 0
for _ in range(200000):
    inc = round(rng.uniform(-5, 5), 2); d = rng.choice([0.01, 0.05, 0.1, 0.5]); s = round(inc + rng.choice([-1, 1]) * d, 2)
    for m in ("max", "min"):
        a, g = I.is_better(s, inc, m, d), I.normalized_improvement(s, inc, m, min_delta=d) > 0
        assert a == gate.better(s, inc, m, d)
        bad += a != g
print("   1.1 vs 1.0, 0.1:", I.is_better(1.1, 1.0, "max", 0.1), I.normalized_improvement(1.1, 1.0, "max", min_delta=0.1),
      "| disagreements in 400000:", bad)

print("P2 best outside its niche map")
a = I.IslandArchive(["a"], min_delta=0.1, max_history=1)
for cid, s, d in (("c1", 1.0, (0,)), ("c2", 1.05, (1,)), ("c3", 1.11, (1,)), ("c4", 0.5, (2,))):
    a.add("a", cid, s, d)
print("   best", a.best("a").candidate_id, "elites", [c.candidate_id for c in a.elites("a")],
      "get_candidate(best)", a.get_candidate(a.best("a").candidate_id))

print("P3 stall: one lucky gain at the first pull of arm b, nothing after")
for n in (100, 400):
    b = I.ImprovementBandit(["a", "b", "c", "d"]); picks = dict.fromkeys(b.arm_names, 0)
    for t in range(n):
        x = b.select_ucb1(); picks[x] += 1
        b.update(x, 0.5 if x == "b" and b.stats("b").attempts == 0 else 0.0)
    print("  ", n, picks, "ema_b", b.stats("b").ema_velocity)

print("P4 from_dict on inconsistent bests")
a = I.IslandArchive(["a"]); a.add("a", "c1", 1.0, (0,))
def tried(name, f):
    d = copy.deepcopy(a.to_dict()); f(d)
    try: I.IslandArchive.from_dict(d); print("   accepted:", name)
    except ValueError as e: print("   rejected:", name, "-", e)
def nonich(d): d["islands"][0]["niches"] = []
def zero(d): d["islands"][0].update(niches=[], history=[], evaluations=0); d["step"] = 1
def otherbest(d): d["islands"][0]["best"].update(candidate_id="ghost", descriptor=[7])
def evalsnobest(d): d["islands"][0].update(niches=[], history=[], best=None, evaluations=5); d["step"] = 5
def histnobest(d): d["islands"][0].update(niches=[], best=None)
def stepzero(d): d["islands"][0]["history"][0]["step"] = 0
for n, f in (("best without niches", nonich), ("best with 0 evaluations", zero), ("best is in no niche", otherbest),
             ("evaluations but no best", evalsnobest), ("history but no niches/best", histnobest), ("history step 0", stepzero)):
    tried(n, f)

print("P5 one id in two niches")
a = I.IslandArchive(["a", "b"]); a.add("a", "x", 1.0, (0,)); a.add("a", "x", 2.0, (1,)); a.add("b", "x", 3.0, (5,))
b = I.ImprovementBandit(["a", "b"]); b.update("a", 1.0); b.update("b", 0.0)
print("  ", I.select_slot_plan(a, b, parents_per_slot=2, seed=1), I.select_slot_plan(a, b, slot_index=5, parents_per_slot=2, seed=1))

print("P6 global best drift under min_delta 0.1")
a = I.IslandArchive(["a", "b", "c"], min_delta=0.1)
for isl, cid, s in (("a", "a1", 1.0), ("b", "b1", 1.09), ("c", "c1", 1.18)):
    r = a.add(isl, cid, s, (0,)); print("  ", cid, s, "global_improved", r.global_improved, "prev", r.prev_global_best_score, "best now", a.best().candidate_id)

print("P7 first candidate worse than the baseline")
a = I.IslandArchive(["a"], baseline=10.0); r = a.add("a", "c1", 1.0, (0,))
print("   island_improved", r.island_improved, "global_improved", r.global_improved, "deltas", r.island_delta, r.global_delta)

print("P8 default plan, 30 calls on one state")
a = I.IslandArchive(["a", "b"])
for i in range(6): a.add("a", f"p{i}", float(i), (i,))
b = I.ImprovementBandit(["a", "b"]); b.update("a", 1.0); b.update("b", 0.0)
print("   distinct plans:", len({I.select_slot_plan(a, b) for _ in range(30)}))

print("P9 four slots planned before any result")
b = I.ImprovementBandit(["a", "b", "c", "d"]); a = I.IslandArchive(["a", "b", "c", "d"])
print("   cold:", [I.select_slot_plan(a, b, slot_index=i).island for i in range(4)])
