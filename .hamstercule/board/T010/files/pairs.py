"""test_every_model_works_on_every_island with other seeds: how far from 50 of 450 do the counts of the nine pairs get by chance?"""
import sys; sys.path.insert(0, ".")
from collections import Counter
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, select_slot_plan
a = IslandArchive(["x", "y", "z"])
for how in STRATEGIES:
    for model_how in ("thompson_beta", "ucb1"):
        for gain in (0.0, 0.1):
            low, high, n = [], [], []
            for start in range(0, 100, 5):
                pairs = Counter()
                for seed in range(start, start + 5):
                    b, m = ImprovementBandit(["x", "y", "z"], seed=seed), ImprovementBandit(["claude", "gemini", "gpt"], seed=seed)
                    for _ in range(90):
                        p = select_slot_plan(a, b, m, strategy=how, model_strategy=model_how)
                        pairs[p.island, p.model_family] += 1
                        b.update(p.island, gain); m.update(p.model_family, gain)
                low.append(min(pairs.values()) if len(pairs) == 9 else 0); high.append(max(pairs.values())); n.append(len(pairs))
            print(f"islands {how:<16} models {model_how:<14} gain {gain}: pairs {min(n)}-{max(n)}, fewest {min(low)}-{max(low)}, most {min(high)}-{max(high)}", flush=True)
