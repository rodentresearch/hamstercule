"""The fixes the review proposes, on a copy in a temporary folder: do the tests still pass, is every reachable state still
loaded, are the impossible ones refused, and does one champion still take every island? Also: the tests the review proposes,
with the fixes and without the two chained rules of `add`."""
import sys
sys.path.insert(0, ".")

import pathlib
import shutil
import subprocess
import tempfile

HERE = ".hamstercule/board/T010/files/review_a"

LOAD = [
    ("            n, every, steps = here.evaluations, [*elites, *here.history], [c.step for c in here.history]\n",
     "            n, every, steps = here.evaluations, [*elites, *here.history], [c.step for c in here.history]\n"
     "            since = sum(c.step > elites[0].step for c in here.history) if elites else 0\n"),
    ('                    (here.stagnation < max(n, 1), "it stagnates for longer than it has run"),\n',
     '                    (here.stagnation == since if since < len(steps) or not n else since <= here.stagnation < n,\n'
     '                     "its stagnation is not the number added since its best"),\n'
     '                    (len(here.known()) <= n, "it has more candidates than evaluations"),\n'
     '                    ({c.step for c in elites if steps and c.step >= steps[0]} <= set(steps),\n'
     '                     "an elite is missing from its history"),\n'),
    ("        for name, i in self.islands.items():\n"
     "            for c in i.elites.values():\n"
     "                _require(not any(_better(c.score, b.score, self.mode, self.min_delta) for b in (i.best, top)),\n"
     '                         f"{c.candidate_id} on island {name} beats what is saved as the best")\n',
     "        _require(self.step == max((i.history[-1].step for i in self.islands.values() if i.history), default=0),\n"
     '                 "the last candidate added is on no island")\n'
     "        for name, i in self.islands.items():\n"
     "            for c in (*i.elites.values(), *i.history):\n"
     "                held = i.elites.get(c.descriptor)\n"
     "                _require(held and not any(_better(c.score, b.score, self.mode, self.min_delta) for b in (held, i.best, top)),\n"
     '                         f"{c.candidate_id} on island {name} beats what is saved as the best, or its niche is empty")\n'),
]
MIGRATE = [
    ("        pool = self.migrants(source, target)\n        if not pool:\n            return None\n",
     "        there, lead = self._island(target).elites, self.best(source)\n"
     "        pool = [c for c in self.migrants(source, target) if c.descriptor not in there\n"
     "                or c is not lead and _better(c.score, there[c.descriptor].score, self.mode, self.min_delta)]\n"
     "        if not pool:\n            return None\n"),
]
UNCHAINED = [
    ("island_best = global_best or beats(here.best)", "island_best = beats(here.best)"),
    ("niche_best = island_best or beats(held)", "niche_best = beats(held)"),
]
NEW_TESTS = '''
import copy, json, sys, unittest
sys.path.insert(0, ".")
from hamstercule.islands import IslandArchive

class Proposed(unittest.TestCase):
    def test_the_best_of_all_leads_its_island_and_its_niche(self):
        for mode, s in (("max", 1), ("min", -1)):
            a = IslandArchive(["x", "y"], mode, min_delta=0.1)
            a.add("x", "champion", 1.0 * s, (0,))
            a.add("y", "ahead by noise", 1.09 * s, (0,))
            new = a.add("y", "better", 1.12 * s, (1,))              # beats the best of all, and not y's by min_delta
            self.assertEqual(new[1:5], (True, True, True, True))
            self.assertIs(a.best(), new.candidate)
            self.assertIs(a.best("y"), new.candidate)

    def test_an_island_best_holds_its_niche(self):
        for mode, s in (("max", 1), ("min", -1)):
            a = IslandArchive(["x"], mode, min_delta=0.1)
            a.add("x", "best", 1.0 * s, (0,))
            a.add("x", "ahead by noise", 1.09 * s, (1,))
            new = a.add("x", "better", 1.12 * s, (1,))              # beats the best, and not the holder by min_delta
            self.assertEqual(new[1:5], (False, True, True, True))
            self.assertIs(a.elites("x")[0], new.candidate)
            self.assertEqual(IslandArchive.from_dict(json.loads(json.dumps(a.to_dict()))).to_dict(), a.to_dict())

    def test_one_champion_does_not_replace_the_only_line_of_every_island(self):
        for mode, s in (("max", 1), ("min", -1)):
            a = IslandArchive(["x", "y", "z"], mode)
            for name, score in (("x", 9.0), ("y", 1.0), ("z", 0.5)):
                a.add(name, name, score * s, ("only",))
            for pair in (("x", "y"), ("y", "z"), ("x", "z")):
                a.migrate(*pair)
            self.assertEqual([a.best(n).candidate_id for n in "xyz"], ["x", "y", "z"])

    def test_a_history_that_does_not_fit_the_elites_is_refused(self):
        a = IslandArchive(["x"])
        a.add("x", "a", 1.0, (0,))
        a.add("x", "b", 2.0, (0,))
        good = a.to_dict()
        for key, bad in (("score", 1e9), ("descriptor", [7])):
            data = copy.deepcopy(good)
            data["islands"][0]["history"][0][key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                IslandArchive.from_dict(data)
        data = copy.deepcopy(good)
        data["islands"][0]["stagnation"] = 1
        with self.assertRaises(ValueError):
            IslandArchive.from_dict(data)

unittest.main()
'''


def patched(root, edits):
    shutil.copytree("hamstercule", root / "hamstercule", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree("tests", root / "tests", ignore=shutil.ignore_patterns("__pycache__"))
    (root / HERE).mkdir(parents=True)
    for f in pathlib.Path(HERE).glob("*.py"):
        shutil.copy(f, root / HERE)
    f = root / "hamstercule/islands.py"
    src = f.read_text(encoding="utf-8")
    for old, new in edits:
        assert src.count(old) == 1, (src.count(old), old)
        src = src.replace(old, new)
    f.write_text(src, encoding="utf-8")
    (root / "proposed.py").write_text(NEW_TESTS, encoding="utf-8")


def run(root, *cmd):
    p = subprocess.run([sys.executable, *cmd], cwd=root, capture_output=True, text=True, timeout=100)
    return p.returncode, p.stdout, p.stderr


def failed(err):
    return [x[:150] for x in err.splitlines() if x.startswith(("FAIL:", "ERROR:", "Ran ", "OK", "FAILED"))]


for what, edits in (("as it is", []), ("both fixes", LOAD + MIGRATE), ("without the chained rules", UNCHAINED)):
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        patched(root, edits)
        print(f"\n######## {what}", flush=True)
        print("  the suite   :", *failed(run(root, "tests/test_islands.py")[2]), sep="\n    ")
        print("  the new ones:", *failed(run(root, "proposed.py")[2]), sep="\n    ")
        if what != "both fixes":
            continue
        code, out, err = run(root, f"{HERE}/prop.py", "14")
        print("  property test:", code, err[-500:])
        print("\n".join("    " + x for x in out.split("\n== ")[0].splitlines()))
        code, out, err = run(root, f"{HERE}/fuzz.py", "14")
        print("  fuzzer:", code, err[-500:])
        print("\n".join("    " + x for x in out.split("\n== ")[0].splitlines()))
        for part in out.split("\n== ")[1:]:
            if part.startswith(("GOOD", "NOT A")) or "EVALUATIONS are more" in part[:120] or "only the replay" in part[:120]:
                print("   ==", part[:1500])
        code, out, err = run(root, f"{HERE}/examples.py")
        keep = [s for s in out.split("\n==== ") if s[:2] in ("3.", "4.", "9.")]
        print("  examples:", code, err[-500:])
        print("\n".join("    " + x[:260] for s in keep for x in s.splitlines()))
