"""The other way to fix the lone champion (it stays home, as in ShinkaEvolve), crossovers in an archive of one niche, another
scale for gains whose best is the smallest score, aliasing, and the Pythons there are here."""
import sys
sys.path.insert(0, ".")

import ast
import copy
import glob
import json
import pathlib
import subprocess
import tempfile

HERE = ".hamstercule/board/T010/files/review_a"
tree = ast.parse(pathlib.Path(HERE, "fixed.py").read_text(encoding="utf-8"))
tree.body = [n for n in tree.body if not isinstance(n, ast.For)]
names = {}
exec(compile(tree, "fixed.py", "exec"), names)
patched, run, failed = names["patched"], names["run"], names["failed"]

HOME = [("pool[1:] or pool if", "pool[1:] if")]
SCALE = [("    scale = max(abs(score), abs(incumbent), abs(best))\n",
          "    if abs(score) < abs(incumbent) and min(score * incumbent, score * best) > 0:\n"
          "        low = min(abs(score), abs(best))        # the best is the smallest: shares of it, as of 1 / score\n"
          "        return low / abs(score) - low / abs(incumbent)\n"
          "    scale = max(abs(score), abs(incumbent), abs(best))\n")]

SIM = '''
import sys
sys.path.insert(0, ".")
import collections
from hamstercule import islands
from hamstercule.islands import ImprovementBandit, IslandArchive, normalized_gain, select_slot_plan

print("  crossovers, one niche for all, x far ahead, a child is its best parent over again (the worst case of the tests):")
for strategy in islands.STRATEGIES:
    a, b, line = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"]), {"x": "x", "y": "y", "z": "z"}
    for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
        a.add(name, name, score, ("only",))
    crossed = 0
    for i in range(60):
        p = select_slot_plan(a, b, migration_interval=3, strategy=strategy)
        known = {k: c for i2 in a.islands.values() for k, c in i2.known().items()}
        child = max((known[k] for k in p.parent_ids), key=lambda c: c.score)
        line[f"s{i}"] = line[child.candidate_id]
        b.update(p.island, a.add(p.island, f"s{i}", child.score, child.descriptor, p.parent_ids).gain)
        crossed += p.is_migration
    print(f"    {strategy:<15} {crossed} crossovers of 60 slots; the line that holds each island:",
          {n: sorted({line[c.candidate_id] for c in a.elites(n)}) for n in "xyz"})

print("  slots, the leader gains 1% an attempt and the island 100 times worse 5%:")
for mode in ("max", "min"):
    for strategy in islands.STRATEGIES:
        score = {"leader": 100.0, "weak": 1.0} if mode == "max" else {"leader": 1.0, "weak": 100.0}
        a, b, slots = IslandArchive(list(score), mode), ImprovementBandit(list(score)), collections.Counter()
        for name, s in score.items():
            a.add(name, name, s, (0,))
        for i in range(60):
            name = b.select(strategy)
            step = {"leader": 0.01, "weak": 0.05}[name]
            score[name] *= 1 + step if mode == "max" else 1 - step
            b.update(name, a.add(name, f"s{i}", score[name], (0,)).gain)
            slots[name] += 1
        print(f"    {mode} {strategy:<15} {dict(slots)}")
print("  min, two islands a fifth apart (0.50 and 0.60), each gains 2% an attempt:",
      [round(normalized_gain(s * 0.98, s, "min", best=0.5), 5) for s in (0.5, 0.6)])
'''

print("Pythons here:", sorted(set(glob.glob("/usr/bin/python3*") + glob.glob("/usr/local/bin/python3*"))))

for what, edits in (("as it is", []), ("a lone best stays home: `pool[1:]`", HOME), ("`migrate` guarded", names["MIGRATE"]),
                    ("another scale where the best is the smallest", SCALE)):
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        patched(root, edits)
        (root / "sim.py").write_text(SIM, encoding="utf-8")
        print(f"\n######## {what}", flush=True)
        print("  the suite:", *failed(run(root, "tests/test_islands.py")[2]), sep="\n    ")
        code, out, err = run(root, "sim.py")
        print(out, err[-800:], end="")

print("\n######## aliasing")
from hamstercule.islands import IslandArchive  # noqa: E402

a = IslandArchive(["x", "y"])
niche, parents = [0, "a"], ["p"]
a.add("x", "c", 1.0, niche, parents)
before = json.dumps(a.to_dict())
niche.append(1)
parents.append("q")
print("  the lists given to add, changed later:", json.dumps(a.to_dict()) == before)
data = a.to_dict()
data["islands"][0]["elites"][0]["descriptor"].append(5)
data["islands"][0]["history"].clear()
data["islands"].clear()
print("  what to_dict gave, changed later     :", json.dumps(a.to_dict()) == before)
data = json.loads(before)
b = IslandArchive.from_dict(data)
data["islands"][0]["elites"][0]["descriptor"].append(5)
data["islands"][0]["history"].clear()
data["islands"].clear()
print("  what from_dict was given, changed    :", json.dumps(b.to_dict()) == before)
b.elites("x").clear()
b.sample_parents("x").clear()
b.migrants("x", "y").clear()
b.islands["x"].known().clear()
print("  the lists that queries gave, changed :", json.dumps(b.to_dict()) == before)
c = copy.deepcopy(b)
c.add("x", "later", 9.0, (0,))
print("  a deep copy that goes on             :", json.dumps(b.to_dict()) == before, c.best().candidate_id, b.best().candidate_id)
