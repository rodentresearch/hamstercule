"""Each proposed fix in a temporary copy of the module: does it remove its defect, and what do the module's own tests say?"""
import sys, re, subprocess, tempfile, hashlib, itertools, json, random, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
HERE = Path(".hamstercule/board/T010/files/review_b")
if len(sys.argv) > 1 and sys.argv[1] == "scenario":             # runs inside the copy
    sys.path.insert(0, "."); sys.path.insert(0, "review_b")
    from common import *
    which = sys.argv[2]
    if which == "lock":
        skill = {"claude": .4, "gpt": .1, "gemini": 0.0}
        g = {o: sum(run(["i0", "i1", "i2"], list(o), lambda i, m: skill[m] * (i == "i1"), 300, 3, s)[1] for s in range(6)) / 6 for o in itertools.permutations(skill)}
        four = [sum(run([f"i{k}" for k in range(4)], o, lambda i, m: .4 * (m == "claude") * (i == "i1"), 300, 3, s)[1] for s in range(6)) / 6 for o in (["claude", "gemini"], ["gemini", "claude"])]
        same = tot = 0
        for s in range(6):
            for (i, m), n in run(["i0", "i1", "i2"], ["m0", "m1", "m2"], lambda i, m: .3, 300, 1, s)[0].items(): tot += n; same += n * (i[1] == m[1])
        print(f"gains in 300 slots by order of 3 models: {min(g.values()):.0f}..{max(g.values()):.0f}; 4 islands and 2 models: {four[0]:.0f} / {four[1]:.0f}; K=M=3 on the diagonal {same / tot:.2f}")
    if which == "load":
        bad = n = 0
        for d in (.99999999, .999999999, .9999999999, 1 - 3e-9, 1 - 7e-9, .9):
            b = ImprovementBandit(["a"], decay=d)
            for _ in range(600):
                b.update("a", .01); n += 1
                try: ImprovementBandit.from_dict(b.to_dict())
                except ValueError: bad += 1
        print(f"reached states refused: {bad} of {n}")
    if which == "credit":
        for strategy in ("ucb1", "thompson_beta"):
            xs, top, cr = 0, 0, Counter()
            for seed in range(10):
                names, rng = ["x", "y", "z"], random.Random(seed); a, b = IslandArchive(names), ImprovementBandit(names, seed=seed); c = {}
                for k, s in zip(names, (50.0, 10.0, 8.0)):
                    for j in range(3): c[f"{k}{j}"] = a.add(k, f"{k}{j}", s - j, (k, j)).candidate
                for t in range(200):
                    q = select_slot_plan(a, b, strategy=strategy); own = c[q.parent_ids[0]]; score = max(c[k].score for k in q.parent_ids)
                    if not q.is_migration: score = own.score
                    if q.island == "x" and rng.random() < .3: score = a.best("x").score + .5 * rng.uniform(.5, 1.5)
                    new = a.add(q.island, f"s{t}", score, own.descriptor, q.parent_ids); c[f"s{t}"] = new.candidate
                    b.update(q.island, new.gain); xs += q.island == "x"; cr[q.island] += new.gain
                top += a.best().score
            print(f"{strategy}: x gets {xs / 2000:.2f} of the slots, best {top / 10:.1f}, credited x/y/z {'/'.join(f'{cr[k] / 10:.2f}' for k in names)};", end=" ")
        print()
    if which == "barren":
        a, b = IslandArchive(["x", "y"]), ImprovementBandit(["x", "y"]); got = Counter()
        for j in range(9): a.add("x", f"x{j}", 50.0 - j, (j,))
        for j in range(8): a.add("y", f"y{j}", 10.0 - j, (j,))
        for t in range(400):
            p = select_slot_plan(a, b, migration_interval=2)
            if p.island == "y" and p.is_migration: got[p.parent_ids[-1]] += 1
            b.update(p.island, 0.0)
        print(f"y lacks one niche, x's worst: migrants in {sum(got.values())} crossovers {dict(got.most_common())}")
    if which == "pending":
        b, out = ImprovementBandit(["a", "b"]), []
        for bad in ({"a": -1}, {"a": True}, {"a": "1"}, {"a": None}):
            try: b.select("thompson_beta", pending=bad); out.append("taken")
            except Exception as e: out.append(type(e).__name__)
        print("pending -1, True, '1', None under thompson_beta:", out)
    sys.exit()

SRC, TEST = Path("hamstercule/islands.py").read_text(), Path("tests/test_islands.py").read_text()
print("islands.py md5", hashlib.md5(SRC.encode()).hexdigest(), flush=True); t0 = time.time()
MODEL = "model_bandit.select(strategy, None, families, rng)"
FIX = [
 ("as written", None, None, ("lock", "load", "credit", "barren", "pending")),
 ("A1 model by thompson when the islands go by ucb1", MODEL, 'model_bandit.select("thompson_beta" if strategy == "ucb1" else strategy, None, families, rng)', ("lock",)),
 ("A2 ucb1 with ties at random", MODEL, "model_bandit.select(strategy, rng.sample(list(model_bandit.arms), len(model_bandit.arms)), families, rng)", ("lock",)),
 ("B1 tolerance 1e-8", "(1 + 1e-9)", "(1 + 1e-8)", ("load",)),
 ("B2 _weight by expm1", "return (1 - self.decay ** attempts) / (1 - self.decay)", "return -math.expm1(attempts * math.log(self.decay)) / (1 - self.decay) if self.decay else float(attempts > 0)", ("load",)),
 ("F  a gain counts from its parents too", "bars = [s for s in (self.baseline, here.best and here.best.score) if s is not None]",
  "from_ = [p.score for i in self.islands.values() for p in i.known().values() if p.candidate_id in c.parent_ids]\n        bars = [s for s in (self.baseline, here.best and here.best.score, *from_) if s is not None]", ("credit",)),
 ("E  new niches first, not only", "return [c for c in pool if c.descriptor not in there.elites] or pool", "return sorted(pool, key=lambda c: c.descriptor in there.elites)", ("barren",)),
 ("G  pending checked for thompson too", "sum((pending or {}).values())", 'sum(_count(n, "pending") for n in (pending or {}).values())', ("pending",)),
]
def trial(job):
    (name, old, new, checks), check = job
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        for sub in ("hamstercule", "tests", "review_b"): (d / sub).mkdir()
        assert old is None or SRC.count(old) == 1, name
        (d / "hamstercule/__init__.py").write_text(""); (d / "hamstercule/islands.py").write_text(SRC.replace(old, new) if old else SRC)
        (d / "tests/test_islands.py").write_text(TEST); (d / "review_b/common.py").write_text((HERE / "common.py").read_text()); (d / "review_b/fixes.py").write_text((HERE / "fixes.py").read_text())
        cmd = [sys.executable, "tests/test_islands.py"] if check == "tests" else [sys.executable, "review_b/fixes.py", "scenario", check]
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True)
        if check == "tests":
            fails = sorted(set(re.findall(r"^(?:FAIL|ERROR): (\w+)", r.stderr, re.M))); return f"   own tests: {'all pass' if not r.returncode else 'fail: ' + ', '.join(fails)}"
        return f"   {check}: " + (r.stdout.strip() or r.stderr.strip()[-600:])
jobs = [(f, c) for f in FIX for c in (*f[3], "tests")]; last = None
with ThreadPoolExecutor(8) as pool:
    for (f, c), line in zip(jobs, pool.map(trial, jobs)):
        if f[0] != last: print(f"\n{f[0]}"); last = f[0]
        print(line, flush=True)
print(f"\n{time.time() - t0:.0f} s")
