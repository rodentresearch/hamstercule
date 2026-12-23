"""What the lock between island and model costs, and which fix removes it."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import itertools
from common import *
version()
FIX = {"as written": ImprovementBandit, "ucb1, ties at random": Shuffled, "models by thompson": ByThompson}

print("\n1. Three islands; only i1 can climb (0.4 with claude, 0.1 with gpt, never with gemini). 300 slots, 20 seeds.")
print("   Mean gains by the order in which the caller lists the models:")
skill = {"claude": .4, "gpt": .1, "gemini": 0.0}
for name, cls in FIX.items():
    out = []
    for order in itertools.permutations(skill):
        g = [run(["i0", "i1", "i2"], list(order), lambda i, m: skill[m] * (i == "i1"), 300, 3, s, None, cls)[1] for s in range(20)]
        out.append(f"{'/'.join(x[:3] for x in order)} {sum(g) / 20:5.1f}")
    print(f"   {name:<22}" + "  ".join(out), flush=True)

print("\n2. Two islands, two models, and only (i0, m1) and (i1, m0) can gain (chance 0.3). 1000 slots, 20 seeds: total gains")
for name, cls in FIX.items():
    for base in (None, .5):
        g = [run(["i0", "i1"], ["m0", "m1"], lambda i, m: .3 * (i[1] != m[1]), 1000, 2, s, base, cls)[1] for s in range(20)]
        print(f"   {name:<22} baseline {base}: mean {sum(g) / 20:.1f}, min {min(g)}", flush=True)

print("\n3. K = M, all pairs gain with chance 0.3: how far from independent is (island, model)? Mean over 20 seeds x 600 slots of")
print("   the share of an island's slots done by its most used model, weighted by slots, against the model's own share overall")
for name, cls in FIX.items():
    for K in (2, 3, 4):
        for base in (None, .5):
            have = want = 0
            for s in range(20):
                pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(K)], lambda i, m: .3, 600, 1, s, base, cls)[0]
                n = sum(pairs.values()); fam = Counter()
                for (i, m), c in pairs.items(): fam[m] += c
                have += sum(max(pairs[f"i{i}", f"m{m}"] for m in range(K)) for i in range(K)) / n / 20
                want += max(fam.values()) / n / 20
            print(f"   {name:<22} K=M={K} baseline {base}: {have:.2f} against {want:.2f}", flush=True)
