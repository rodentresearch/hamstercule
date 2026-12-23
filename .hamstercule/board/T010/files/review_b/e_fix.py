"""Migrants: new niches only (as written) against new niches first; and a late arm that counts as if it had joined ten attempts behind."""
import sys; sys.path.insert(0, "."); sys.path.insert(0, ".hamstercule/board/T010/files/review_b")
import random, statistics as st, time
from common import *
version(); t0 = time.time()

class First(IslandArchive):
    def migrants(self, source, target):
        there, pool = self._island(target), self.elites(source); known = there.known()
        pool = [c for c in pool[1:] or pool if c.candidate_id not in known]
        return sorted(pool, key=lambda c: c.descriptor in there.elites)     # stable: each part still best first

def crossings(cls, q, seed, total=160, have=(), pressure=1.0):
    """Donor x: its best and 8 more niches; y: its own niche and those in `have`. -> the niche of each migrant, and y's niches at the end"""
    a, b, rng = cls(["x", "y"]), ImprovementBandit(["x", "y"], seed=seed), random.Random(seed)
    a.add("x", "xbest", 50.0, ("x", 0))
    for j in range(1, 9): a.add("x", f"x{j}", 50.0 - j, ("x", j))
    a.add("y", "y0", 10.0, ("y", 0))
    for j in have: a.add("y", f"y{j}", 10.0 - j, ("x", j))
    out, t = [], 0
    while len(out) < total:
        b.update("x", 0.0); t += 1
        p = select_slot_plan(a, b, migration_interval=1, pressure=pressure)
        if p.island != "y": continue
        j = int(p.parent_ids[-1][1:]); out.append(j)
        a.add("y", f"s{t}", 9.0 - t / 1000, ("x", j) if rng.random() < q[j] else ("y", 0), p.parent_ids); b.update("y", 0.0)
    return out, len(a.islands["y"].elites)

print("\n1. two of x's eight niches are barren for y (no child ever lands there), the others take one crossover in three. Share of crossovers spent on the barren two")
q = {j: 0.0 if j in (4, 8) else .3 for j in range(1, 9)}
for cls, name in ((IslandArchive, "as written"), (First, "new niches first")):
    r = [crossings(cls, q, s) for s in range(15)]
    print(f"   {name:<17} crossovers 1-40 {st.mean(sum(j in (4, 8) for j in o[:40]) / 40 for o, _ in r):.2f}   41-80 {st.mean(sum(j in (4, 8) for j in o[40:80]) / 40 for o, _ in r):.2f}   81-160 {st.mean(sum(j in (4, 8) for j in o[80:]) / 80 for o, _ in r):.2f}   y's niches at the end {st.mean(n for _, n in r):.1f} of 9", flush=True)
print("\n2. y has all of x's niches but the last, x's worst, and no child lands there: different migrants in 100 crossovers, and the commonest one's share")
for cls, name in ((IslandArchive, "as written"), (First, "new niches first")):
    o, _ = crossings(cls, dict.fromkeys(range(1, 9), 0.0), 1, 100, range(1, 8)); c = Counter(o)
    print(f"   {name:<17} {len(c)} different; x{c.most_common(1)[0][0]} in {c.most_common(1)[0][1]} of 100", flush=True)

class Joined(ImprovementBandit):
    start = {}
    def add_arm(self, name):
        low = min(a.attempts for a in self.arms.values()); super().add_arm(name); self.start = {**self.start, name: max(0, low - 10)}
    def ucb1(self, arms=None, pending=None):
        means = self.means(arms); n = {k: self.arms[k].attempts + (pending or {}).get(k, 0) for k in means}
        n = {k: x and x + self.start.get(k, 0) for k, x in n.items()}; total = sum(n.values())
        return {k: m + self.exploration * I.math.sqrt(I.math.log(total) / n[k]) if n[k] else I.math.inf for k, m in means.items()}
print("\n3. a model that never gains joins a stall after 2 x `before` slots, ucb1, rounds of 4: slots in a row to it, share of the next 100; and its first two rounds, planned before it has any result")
for cls in (ImprovementBandit, Joined):
    for before in (25, 50, 100, 300):
        b = cls(["claude", "gemini"])
        for i in range(2 * before): b.update(("claude", "gemini")[i % 2], 0.0)
        b.add_arm("gpt"); got = []
        while len(got) < 400:
            pending = Counter()
            for _ in range(4): pending[b.select(pending=pending)] += 1
            for arm, n in pending.items():
                for _ in range(n): got.append(arm); b.update(arm, 0.0)
        print(f"   {cls.__name__:<18} before={before:<4} in a row {next((i for i, x in enumerate(got) if x != 'gpt'), 400):>3}   share {got[:100].count('gpt') / 100:.2f}   first rounds {got[:4].count('gpt')}/4 {got[4:8].count('gpt')}/4", flush=True)
print(f"{time.time() - t0:.0f} s")
