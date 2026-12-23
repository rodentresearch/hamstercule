"""A3: the model by ucb1 until each has a recorded attempt, by thompson after that. Does it end the lock and the late arm's monopoly, and pass the tests?"""
import sys, re, subprocess, tempfile, hashlib, itertools, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
HERE = Path(".hamstercule/board/T010/files/review_b")
if len(sys.argv) > 1 and sys.argv[1] == "scenario":
    sys.path.insert(0, "."); sys.path.insert(0, "review_b")
    from common import *
    if sys.argv[2] == "lock":
        skill = {"claude": .4, "gpt": .1, "gemini": 0.0}
        g = [sum(run(["i0", "i1", "i2"], list(o), lambda i, m: skill[m] * (i == "i1"), 300, 3, s)[1] for s in range(8)) / 8 for o in itertools.permutations(skill)]
        print(f"3 islands, 3 models, gains by order of the models {min(g):.0f}..{max(g):.0f}", end="")
        for K in (2, 4):
            f = [sum(run([f"i{k}" for k in range(K)], o, lambda i, m: .4 * (m == "claude") * (i == "i1"), 300, 3, s)[1] for s in range(8)) / 8 for o in (["claude", "gemini"], ["gemini", "claude"])]
            print(f"; {K} islands, 2 models {f[0]:.0f} / {f[1]:.0f}", end="")
        for K, M in ((2, 2), (3, 3), (4, 2)):
            have = want = 0; seen = set(); stall = len(run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(M)], lambda i, m: 0.0, 200, 1, 0)[0])
            for s in range(8):
                pairs = run([f"i{k}" for k in range(K)], [f"m{k}" for k in range(M)], lambda i, m: .3, 300, 1, s)[0]; fam = Counter()
                for (i, m), c in pairs.items(): fam[m] += c
                have += sum(max(pairs[f"i{i}", f"m{m}"] for m in range(M)) for i in range(K)) / 2400; want += max(fam.values()) / 2400
            print(f"; K={K} M={M} most used model's share of an island {have:.2f}, overall {want:.2f}, pairs in a stall {stall}/{K * M}", end="")
        print()
    if sys.argv[2] == "late":
        for before in (50, 100):
            names = ["x", "y", "z"]; a, b, m = IslandArchive(names), ImprovementBandit(names), ImprovementBandit(["claude", "gemini"]); got = []
            for k in names: a.add(k, k, 1.0, (0,))
            for t in range(2 * before): b.update(names[t % 3], 0.0); m.update(("claude", "gemini")[t % 2], 0.0)
            m.add_arm("gpt")
            while len(got) < 200:
                plans = []
                for _ in range(4): plans.append(select_slot_plan(a, b, m, pending=plans))
                for p in plans: got.append(p.model_family); b.update(p.island, 0.0); m.update(p.model_family, 0.0)
            print(f"gpt joins a stall after {2 * before} slots: {next((i for i, x in enumerate(got) if x != 'gpt'), 200)} slots in a row, {got[:100].count('gpt')} of the next 100;", end=" ")
        print()
    sys.exit()
SRC, TEST = Path("hamstercule/islands.py").read_text(), Path("tests/test_islands.py").read_text()
print("islands.py md5", hashlib.md5(SRC.encode()).hexdigest(), flush=True); t0 = time.time()
MODEL = "    family = None if model_bandit is None else model_bandit.select(strategy, None, families, rng)\n"
FIX = [("as written", None, None),
       ("A3 model by thompson once each has a result", MODEL, '    how = "thompson_beta" if strategy == "ucb1" and model_bandit and all(m.attempts for m in model_bandit.arms.values()) else strategy\n    family = None if model_bandit is None else model_bandit.select(how, None, families, rng)\n')]
def trial(job):
    (name, old, new), check = job
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        for sub in ("hamstercule", "tests", "review_b"): (d / sub).mkdir()
        assert old is None or SRC.count(old) == 1, name
        (d / "hamstercule/__init__.py").write_text(""); (d / "hamstercule/islands.py").write_text(SRC.replace(old, new) if old else SRC); (d / "tests/test_islands.py").write_text(TEST)
        for f in ("common.py", "fixes2.py"): (d / "review_b" / f).write_text((HERE / f).read_text())
        r = subprocess.run([sys.executable, "tests/test_islands.py"] if check == "tests" else [sys.executable, "review_b/fixes2.py", "scenario", check], cwd=d, capture_output=True, text=True)
        if check == "tests": return "   own tests: " + ("all pass" if not r.returncode else "fail: " + ", ".join(sorted(set(re.findall(r"^(?:FAIL|ERROR): (\w+)", r.stderr, re.M)))))
        return f"   {check}: " + (r.stdout.strip() or r.stderr.strip()[-600:])
jobs = [(f, c) for f in FIX for c in ("lock", "late", "tests")]
with ThreadPoolExecutor(6) as pool:
    for (f, c), line in zip(jobs, pool.map(trial, jobs)): print((f"\n{f[0]}\n" if c == "lock" else "") + line, flush=True)
print(f"\n{time.time() - t0:.0f} s")
