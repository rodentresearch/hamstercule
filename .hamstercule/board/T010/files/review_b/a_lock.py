"""Is the model family of a slot independent of its island? Default strategy (ucb1) for both bandits."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import itertools
from common import *
version()

print("\n1. stall (nobody gains), 600 slots: (island, model) pairs ever worked, of K*M", flush=True)
print("   K islands \\ M models" + "".join(f"{M:>9}" for M in (2, 3, 4, 5)))
for K in (2, 3, 4, 5, 6):
    row = []
    for M in (2, 3, 4, 5):
        pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(M)], lambda i, m: 0.0, 600)[0]
        row.append(f"{len(pairs)}/{K * M}")
    print(f"   K={K:<21}" + "".join(f"{x:>9}" for x in row), flush=True)

print("\n2. K = M, every pair gains with chance 0.3 (random sizes): slots where island number != model number, 20 seeds x 1000 slots")
for K in (2, 3, 4, 5):
    for per_round in (1, 4):
        for base in (None, .5):
            off = tot = 0
            for seed in range(20):
                pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(K)], lambda i, m: .3, 1000, per_round, seed, base)[0]
                off += sum(n for (i, m), n in pairs.items() if i[1:] != m[1:]); tot += sum(pairs.values())
            print(f"   K=M={K} slots a round {per_round} baseline {base}: {off} of {tot}", flush=True)

print("\n3. K != M, chance 0.3 for all: share of an island's slots done by its most used model (1/M if independent), and pairs worked; 20 seeds x 300 slots")
for K, M in ((3, 2), (4, 2), (5, 2), (6, 2), (6, 3), (4, 3), (5, 3)):
    tops, seen = [], []
    for seed in range(20):
        pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(M)], lambda i, m: .3, 300, 1, seed)[0]
        for k in range(K):
            mine = [pairs[f"i{k}", f"m{j}"] for j in range(M)]
            tops.append(max(mine) / sum(mine))
        seen.append(len(pairs))
    print(f"   K={K} M={M}: mean top share {sum(tops) / len(tops):.2f} (1/M = {1 / M:.2f}), worst {max(tops):.2f}; pairs {min(seen)}-{max(seen)} of {K * M}", flush=True)
