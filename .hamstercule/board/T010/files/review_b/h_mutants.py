"""Break the module one line at a time, in a temporary copy, and run its own tests: which breaks do they not notice?  argv: part of parts"""
import sys, os, re, shutil, subprocess, tempfile, time, hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
SRC, TEST = Path("hamstercule/islands.py").read_text(), Path("tests/test_islands.py").read_text()
print("islands.py md5", hashlib.md5(SRC.encode()).hexdigest(), "tests md5", hashlib.md5(TEST.encode()).hexdigest(), flush=True)
M = [
 # bandit
 ("means: no fading", "fade = min(1.0, a.hits / self._weight(a.attempts) / (a.successes / a.attempts))", "fade = 1.0"),
 ("means: fade is the bare recent hit rate", "a.hits / self._weight(a.attempts) / (a.successes / a.attempts))", "a.hits / self._weight(a.attempts))"),
 ("means: fade taken from the first arm, not the fastest", "a = self.arms[first]\n        fade", "a = self.arms[next(iter(v))]\n        fade"),
 ("means: only the leader fades", "return {name: x / v[first] * fade for name, x in v.items()}", "return {name: x / v[first] * (fade if name == first else 1.0) for name, x in v.items()}"),
 ("ucb1: N leaves out the pending", "total = sum(n.values())", "total = sum(self.arms[k].attempts for k in means) or 1"),
 ("ucb1: N counts all arms, not those offered", "total = sum(n.values())", "total = sum(x.attempts for x in self.arms.values()) + sum((pending or {}).values()) or 1"),
 ("ucb1: log2 for ln", "math.log(total) / n[name]", "math.log2(total) / n[name]"),
 ("velocity: per lifetime attempt", "return a.reward / self._weight(a.attempts) if a.attempts else 0.0", "return a.reward / a.attempts if a.attempts else 0.0"),
 ("thompson beta: forgets how many attempts (w = 1)", "rng.betavariate(1 + m * w[name], 1 + (1 - m) * w[name])", "rng.betavariate(1 + m, 2 - m)"),
 ("thompson beta: twice the evidence", "rng.betavariate(1 + m * w[name], 1 + (1 - m) * w[name])", "rng.betavariate(1 + 2 * m * w[name], 1 + 2 * (1 - m) * w[name])"),
 ("thompson beta: no prior on the losses", "1 + (1 - m) * w[name]", "1e-9 + (1 - m) * w[name]"),
 ("thompson normal: starts at 0, not 0.5", "(m * w[name] + 0.5) / (w[name] + 1)", "(m * w[name]) / (w[name] + 1)"),
 ("thompson normal: deviation 3 times", "0.5 / math.sqrt(w[name] + 1)", "1.5 / math.sqrt(w[name] + 1)"),
 ("thompson normal: deviation never shrinks", "0.5 / math.sqrt(w[name] + 1)", "0.5"),
 ("thompson: beta and normal swapped", 'if kind == "beta" else', 'if kind != "beta" else'),
 ("thompson: seed ignores the pending", "sum((pending or {}).values())", "0"),
 ("thompson: seed ignores the attempts", "made = sum(a.attempts for a in self.arms.values()), sum(", "made = 0, sum("),
 ("thompson: lifetime attempts, not what decay remembers", "w = {name: self._weight(a.attempts) for", "w = {name: a.attempts for"),
 ("from_dict: no allowance for rounding", "* (1 + 1e-9)", ""),
 ("from_dict: allowance of 10%", "(1 + 1e-9)", "1.1"),
 ("from_dict: hits not checked against the decay", "min(a.successes, self._weight(a.attempts))", "a.successes"),
 # slot plan
 ("plan: the model's pending are the islands'", "model_bandit.select(strategy, None, families, rng)", "model_bandit.select(strategy, None, busy, rng)"),
 ("plan: the model is chosen without pending", "model_bandit.select(strategy, None, families, rng)", "model_bandit.select(strategy, None, None, rng)"),
 ("plan: the model always by ucb1", "model_bandit.select(strategy, None, families, rng)", 'model_bandit.select("ucb1", None, families, rng)'),
 ("plan: the model from the island's own draw", "family = None if model_bandit is None else model_bandit.select(strategy, None, families, rng)", 'family = None if model_bandit is None else model_bandit.select(strategy, None, families, random.Random(f"{island_bandit.seed}/{archive.step}/{made}"))'),
 ("plan: parents ignore pressure", "archive.sample_parents(island, parents, pressure, rng), []", "archive.sample_parents(island, parents, 1.0, rng), []"),
 ("plan: always the best parents", "archive.sample_parents(island, parents, pressure, rng), []", "archive.sample_parents(island, parents, math.inf, rng), []"),
 ("plan: always the best migrant", "1, pressure, rng)\n    return", "1, math.inf, rng)\n    return"),
 ("plan: always the worst migrant", "migrant = _draw(pools[int(rng.random() * len(pools))], 1, pressure, rng)", "migrant = pools[int(rng.random() * len(pools))][-1:]"),
 ("plan: always the first donor", "pools[int(rng.random() * len(pools))]", "pools[0]"),
 ("plan: always the last donor", "pools[int(rng.random() * len(pools))]", "pools[-1]"),
 ("plan: the donor by turns, in step with the interval", "pools[int(rng.random() * len(pools))]", "pools[nth % len(pools)]"),
 ("plan: the first donor nine times in ten", "pools[int(rng.random() * len(pools))]", "pools[int(rng.random() * len(pools)) if rng.random() < .1 else 0]"),
 ("plan: slots counted without the pending", "attempts + busy[island] + 1", "attempts + 1"),
 ("plan: seed ignores the pending", "made = sum(a.attempts for a in island_bandit.arms.values()), len(pending)", "made = sum(a.attempts for a in island_bandit.arms.values()), 0"),
 ("plan: the bandit's seed is not used", 'f"{island_bandit.seed}/{archive.step}/{made}"', 'f"{archive.step}/{made}"'),
 ("plan: a given rng is ignored", 'rng = rng or random.Random(f"{island_bandit.seed}/{archive.step}', 'rng = random.Random(f"{island_bandit.seed}/{archive.step}'),
 ("migrants: the champion may go", "pool[1:] or pool if", "pool if"),
 ("migrants: filled niches as good as new ones", "return [c for c in pool if c.descriptor not in there.elites] or pool", "return pool"),
]
part, parts = (int(x) for x in sys.argv[1:3]) if len(sys.argv) > 2 else (0, 1)
def trial(m):
    name, old, new = m
    if name and SRC.count(old) != 1: return name, f"?? the text to change occurs {SRC.count(old)} times"
    with tempfile.TemporaryDirectory() as d:
        for sub in ("hamstercule", "tests"): (Path(d) / sub).mkdir()
        (Path(d) / "hamstercule/__init__.py").write_text(""); (Path(d) / "hamstercule/islands.py").write_text(SRC.replace(old, new) if name else SRC)
        (Path(d) / "tests/test_islands.py").write_text(TEST)
        t = time.time()
        r = subprocess.run([sys.executable, "tests/test_islands.py"], cwd=d, capture_output=True, text=True)
        fails = sorted(set(re.findall(r"^(?:FAIL|ERROR): (\w+)", r.stderr, re.M)))
        return name or "(unchanged)", ("NOT NOTICED" if r.returncode == 0 else f"caught by {len(fails)}: {', '.join(fails)[:110]}") + (f"   [{time.time() - t:.1f} s]" if not name else "")
todo = [("", "", "")] + [m for i, m in enumerate(M) if i % parts == part]
with ThreadPoolExecutor(6) as pool:
    for name, what in pool.map(trial, todo): print(f"   {name:<58} {what}", flush=True)
