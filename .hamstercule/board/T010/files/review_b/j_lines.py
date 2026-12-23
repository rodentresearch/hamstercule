"""Do the lines of the other islands survive a leader far ahead? The scenario of test_one_champion_does_not_end_the_other_lines, with the
niches named after their island (as in the test) and with one descriptor space for all islands (as a descriptor of 'how it is built' gives)."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st
from common import *
version()

def lines(strategy, shared, interval, niches, take, slots, seed, climb=0.0):
    names = ["x", "y", "z"]
    a, b, rng = IslandArchive(names), ImprovementBandit(names, seed=seed), random.Random(seed)
    line, cand, n, gone, own_draws = {}, {}, Counter(), {}, Counter()
    def add(island, cid, score, desc, parents, of):
        r = a.add(island, cid, score, desc, parents); line[cid] = of; cand[cid] = r.candidate; return r.gain
    for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
        for k in range(niches): add(name, f"{name}{k}", score - k / 2, (k,) if shared else (name, k), (), name)
    for i in range(slots):
        p = select_slot_plan(a, b, migration_interval=interval, strategy=strategy)
        n[p.island] += 1; own_draws[p.island] += line[p.parent_ids[0]] == p.island
        base = cand[p.parent_ids[0]]
        if p.is_migration and rng.random() < take: base = max((cand[k] for k in p.parent_ids), key=lambda c: c.score)
        up = .5 if rng.random() < climb else 0.0
        b.update(p.island, add(p.island, f"s{i}", base.score + up, base.descriptor, p.parent_ids, line[base.candidate_id]))
        for y in "yz":
            if y not in gone and not any(line[c.candidate_id] == y for c in a.elites(y)): gone[y] = n[y]
    left = {y: sum(line[c.candidate_id] == y for c in a.elites(y)) for y in "yz"}
    return gone, left, n, own_draws

print("\nx 50, y 10, z 8; a crossover child is its better parent over again with chance `take`; 200 slots, 20 seeds.")
print("islands (of y and z) whose own line is extinct at the end; after how many slots of its own (median); niches of its own line left (mean); slots of y and z that start from their own line")
for shared in (False, True):
    for interval, niches, take, climb in ((3, 3, 1.0, 0.0), (5, 3, 1.0, 0.0), (5, 3, .5, 0.0), (5, 3, .5, .3), (5, 6, .5, .3), (10, 3, .5, .3)):
        for s in STRATEGIES if (interval, take) == (5, 1.0) else ("ucb1",):
            dead, when, left, share = 0, [], [], []
            for seed in range(20):
                g, l, n, own = lines(s, shared, interval, niches, take, 200, seed, climb)
                dead += len(g); when += g.values(); left += l.values(); share.append((own["y"] + own["z"]) / max(1, n["y"] + n["z"]))
            print(f"   {'one descriptor space ' if shared else 'island in the niche  '} interval {interval:<2} niches {niches} take {take} climb {climb} {s:<16} extinct {dead:>2}/40" +
                  (f" after {st.median(when):.0f}" if when else "        ") + f"   own niches left {st.mean(left):.1f} of {niches}   own starts {st.mean(share):.2f}", flush=True)
