"""The set of fixes the review recommends, together: the suite, the property test, the fuzzer, where the best of all is found,
and how many migrations place nothing, before and after."""
import sys
sys.path.insert(0, ".")

import ast
import pathlib
import tempfile

HERE = ".hamstercule/board/T010/files/review_a"
tree = ast.parse(pathlib.Path(HERE, "fixed.py").read_text(encoding="utf-8"))
tree.body = [n for n in tree.body if not isinstance(n, ast.For)]
names = {}
exec(compile(tree, "fixed.py", "exec"), names)
patched, run, failed = names["patched"], names["run"], names["failed"]

HOME = [("pool[1:] or pool if", "pool[1:] if")]
WINS = [("        pool = self.migrants(source, target)\n        if not pool:\n",
         "        there = self._island(target).elites\n"
         "        pool = [c for c in self.migrants(source, target) if c.descriptor not in there\n"
         "                or _better(c.score, there[c.descriptor].score, self.mode, self.min_delta)]\n"
         "        if not pool:\n")]

SIM = '''
import sys
sys.path.insert(0, ".")
import collections
import random
from hamstercule.islands import IslandArchive

away = steps = 0
for seed in range(600):
    rng = random.Random(seed)
    a = IslandArchive(["x", "y", "z"], rng.choice(("max", "min")), rng.choice((0.0, 0.3)), None, rng.choice((None, 1, 5)))
    for i in range(60):
        if rng.random() < 0.3:
            a.migrate(*rng.sample("xyz", 2))
        else:
            a.add(rng.choice("xyz"), f"c{i}", rng.gauss(0, 1), (rng.randrange(1 + seed % 4),))
        steps += 1
        if a.step:
            top = a.best().candidate_id
            away += any(c.candidate_id == top for n, h in a.islands.items() if n != a.champion_island for c in h.elites.values())
print(f"  states in which the best of all is an elite of another island too: {away} of {steps}")
for keep in (None, 10, 3):
    got = collections.Counter()
    for seed in range(200):
        rng, a = random.Random(seed), IslandArchive(["x", "y", "z"], max_history=keep)
        for i in range(100):
            a.add(rng.choice("xyz"), f"c{i}", rng.gauss(0, 1), (rng.randrange(4),))
            if i % 5 == 4:
                new = a.migrate(*rng.sample("xyz", 2))
                got["none to send" if new is None else "took a niche" if new.niche_best else "placed nothing"] += 1
    print(f"  max_history={keep}: of 4000 migrations, one every 5 adds:", dict(got))
'''

for what, edits in (("as it is", []), ("recommended: a lone best stays home, only winners move, strict load", HOME + WINS + names["LOAD"])):
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        patched(root, edits)
        (root / "sim2.py").write_text(SIM, encoding="utf-8")
        print(f"\n######## {what}", flush=True)
        print("  the suite   :", *failed(run(root, "tests/test_islands.py")[2]), sep="\n    ")
        print("  the new ones:", *failed(run(root, "proposed.py")[2]), sep="\n    ")
        code, out, err = run(root, "sim2.py")
        print(out, err[-800:], end="", flush=True)
        if edits:
            for script in ("prop.py", "fuzz.py"):
                code, out, err = run(root, f"{HERE}/{script}", "15")
                print(f"  {script}: exit {code}", err[-900:])
                print("\n".join("    " + x for x in out.split("\n== ")[0].splitlines()), flush=True)
