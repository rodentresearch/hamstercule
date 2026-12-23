"""max_history and results that come late: is a child that merely copies the migrant it was given still worth nothing? The world of
test_copies_of_a_far_better_island..., x alone climbs, a child is its best parent over again, with `out` slots at a time and results in random order."""
import sys; sys.path.insert(0, ".")
import random, statistics as st, time
from collections import Counter
from multiprocessing import Pool
from hamstercule.islands import ImprovementBandit, IslandArchive, select_slot_plan

def job(a):
    keep, S, how, seed = a; r = random.Random(f"{S}/{how}/{seed}"); arch = IslandArchive(["x", "y", "z"], max_history=keep); score, desc = {}, {}
    b, m = ImprovementBandit(arch.islands, seed=seed), ImprovementBandit(["c", "g"], seed=seed)
    for n, s in (("x", 50.), ("y", 10.), ("z", 8.)):
        for k in range(4): arch.add(n, f"{n}{k}", s - k, (n, k)); score[f"{n}{k}"], desc[f"{n}{k}"] = s - k, (n, k)
    out, slots, false, wrong = [], Counter(), 0, 0.
    for i in range(300):
        while len(out) < S: out.append(select_slot_plan(arch, b, m, strategy=how, pending=out))
        p = out.pop(r.randrange(len(out))); best = max(p.parent_ids, key=score.get); climbs = .5 * (p.island == "x" and r.random() < .3)
        s = score[best] + climbs; c = f"s{i}"; score[c], desc[c] = s, desc[best]
        new = arch.add(p.island, c, s, desc[best], p.parent_ids, p.model_family); slots[p.island] += 1
        if not climbs and new.gain: false += 1; wrong += new.gain
        b.update(p.island, new.gain); m.update(p.model_family, new.gain)
    return a[:3], (false, wrong, slots["x"] / 300)
if __name__ == "__main__":
    t0 = time.time(); cells = [(k, S, h) for h in ("ucb1", "thompson_beta") for S in (1, 8, 24) for k in (None, 1, 3, 10, 30)]; got = {}
    with Pool(4) as pool:
        for k, v in pool.imap_unordered(job, [(*c, s) for c in cells for s in range(20)], chunksize=5): got.setdefault(k, []).append(v)
    print("20 seeds of 300 slots: runs with a copy that was credited / copies credited per run / their gains per run / share of slots to x, the only island that climbs")
    for c in cells:
        v = got[c]; print(f"   {c[2]:<14} {c[1]:>2} out, max_history {str(c[0]):<5} {sum(x[0] > 0 for x in v):>3} of 20   {st.mean(x[0] for x in v):.2f}   {st.mean(x[1] for x in v):.2f}   {st.mean(x[2] for x in v):.2f}")
    print(f"{time.time() - t0:.0f} s")
