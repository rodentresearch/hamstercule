"""Break islands.py in one place at a time and run its tests: a break that they let pass is something they do not test.
`mutants.py I N`: the I-th of N parts, so that each job stays short."""
import sys
sys.path.insert(0, ".")

import concurrent.futures
import pathlib
import subprocess
import tempfile
import time

SRC = pathlib.Path("hamstercule/islands.py").read_text(encoding="utf-8")
TESTS = pathlib.Path("tests/test_islands.py").read_text(encoding="utf-8")
INIT = pathlib.Path("hamstercule/__init__.py").read_text(encoding="utf-8")

M = [
    ("_better max: >=", "score > incumbent + min_delta if", "score >= incumbent + min_delta if"),
    ("_better min: <=", "score < incumbent - min_delta)", "score <= incumbent - min_delta)"),
    ("_better: difference compared", "score > incumbent + min_delta if", "score - incumbent > min_delta if"),
    ("_better min: difference compared", "score < incumbent - min_delta)", "incumbent - score > min_delta)"),
    ("gain: scale without best", "max(abs(score), abs(incumbent), abs(best))", "max(abs(score), abs(incumbent))"),
    ("gain: scale without abs", "max(abs(score), abs(incumbent), abs(best))", "abs(max(score, incumbent, best))"),
    ("gain: difference first", "abs(score / scale - incumbent / scale)", "abs(score - incumbent) / scale"),
    ("add: global ignores min_delta", "global_best = beats(champion)",
     "global_best = champion is None or _better(c.score, champion.score, self.mode, 0.0)"),
    ("add: a global best need not be the island's", "island_best = global_best or beats(here.best)",
     "island_best = beats(here.best)"),
    ("add: an island best need not take its niche", "niche_best = island_best or beats(held)", "niche_best = beats(held)"),
    ("add: niche ignores min_delta", "niche_best = island_best or beats(held)",
     "niche_best = island_best or held is None or _better(c.score, held.score, self.mode, 0.0)"),
    ("add: gain ignores the baseline", "for s in (self.baseline, here.best and here.best.score)",
     "for s in (here.best and here.best.score,)"),
    ("add: gain ignores the island best", "for s in (self.baseline, here.best and here.best.score)",
     "for s in (here.best and here.best.score if self.baseline is None else self.baseline,)"),
    ("add: gain on the island's own scale", "champion and champion.score)", "None)"),
    ("add: a gain from the champion", "bar = (max if", "bar = champion.score if champion else (max if"),
    ("add: no trimming", "del here.history[:-self.max_history]", "pass"),
    ("add: trims to one fewer", "del here.history[:-self.max_history]", "del here.history[:-max(1, self.max_history - 1)]"),
    ("add: stagnation reset by a niche", "0 if island_best else here.stagnation + 1", "0 if niche_best else here.stagnation + 1"),
    ("add: stagnation reset by a global best only", "0 if island_best else here.stagnation + 1",
     "0 if global_best else here.stagnation + 1"),
    ("add: new_niche is niche_best", "AddResult(c, held is None,", "AddResult(c, niche_best,"),
    ("add: ids are not checked", "_require(candidate_id not in here.known()", "_require(True or here.known()"),
    ("add: step before the check", "        _require(candidate_id not in here.known()",
     "        self.step += 1; c = c.__class__(**{**vars(c), 'step': self.step})\n        _require(candidate_id not in here.known()"),
    ("known: history only", "(*self.history, *self.elites.values())}", "self.history}"),
    ("known: elites only", "(*self.history, *self.elites.values())}", "self.elites.values()}"),
    ("elites: best not first", "(c is not here.best, sign * c.score, c.step)", "(sign * c.score, c.step)"),
    ("elites: ties not by age", "(c is not here.best, sign * c.score, c.step)", "(c is not here.best, sign * c.score, -c.step)"),
    ("elites: others by age alone", "(c is not here.best, sign * c.score, c.step)", "(c is not here.best, c.step)"),
    ("draw: the second one uniform", "    return [pool[i] for i in sorted(range(len(pool)), key=wait.__getitem__)[:count]]",
     "    o = sorted(range(len(pool)), key=wait.__getitem__)\n    r = o[1:]\n    rng.shuffle(r)\n"
     "    return [pool[i] for i in (o[:1] + r)[:count]]"),
    ("draw: returned best first", "    return [pool[i] for i in sorted(range(len(pool)), key=wait.__getitem__)[:count]]",
     "    return [pool[i] for i in sorted(sorted(range(len(pool)), key=wait.__getitem__)[:count])]"),
    ("sample: from system entropy", 'rng or random.Random(f"{self.step}/{island}")', "rng or random.Random()"),
    ("sample: always the same seed", 'rng or random.Random(f"{self.step}/{island}")', "rng or random.Random(0)"),
    ("sample: rng ignored", 'rng or random.Random(f"{self.step}/{island}")', 'random.Random(f"{self.step}/{island}")'),
    ("migrants: a lone best stays too", "pool[1:] or pool if", "pool[1:] if"),
    ("migrants: the best may go", "pool[1:] or pool if", "pool if"),
    ("migrants: sends what it has", "if c.candidate_id not in known]", "if known is not None]"),
    ("migrants: no new niches first", "return [c for c in pool if c.descriptor not in there.elites] or pool", "return pool"),
    ("migrants: new niches only", "not in there.elites] or pool", "not in there.elites]"),
    ("migrate: from system entropy", 'rng or random.Random(f"{self.step}/{source}/{target}")', "rng or random.Random()"),
    ("migrate: always the first", '_draw(pool, 1, pressure, rng or random.Random(f"{self.step}/{source}/{target}"))[0]', "pool[0]"),
    ("migrate: pressure ignored", "c = _draw(pool, 1, pressure,", "c = _draw(pool, 1, 1.0,"),
    ("migrate: keeps its gain", "return new._replace(gain=0.0)", "return new"),
    ("migrate: loses the parents", "c.descriptor, c.parent_ids, c.model_family)", "c.descriptor, (), c.model_family)"),
    ("migrate: loses the family", "c.descriptor, c.parent_ids, c.model_family)", "c.descriptor, c.parent_ids, None)"),
    ("migrate: removes it at home", "        return new._replace(gain=0.0)",
     "        self.islands[source].elites.pop(c.descriptor)\n        return new._replace(gain=0.0)"),
    ("load: two elites of a niche", '(len(here.elites) == len(elites), "two', '(True, "two'),
    ("load: elites without evaluations", '(bool(elites) == bool(n), "it', '(True, "it'),
    ("load: history length", '(len(steps) == min(n, self.max_history or n), "its', '(True, "its'),
    ("load: history order", '(steps == sorted(set(steps)), "its', '(True, "its'),
    ("load: stagnation", '(here.stagnation < max(n, 1), "it', '(True, "it'),
    ("load: shared ids", '(len(here.known()) == len({c.step for c in every}), "two', '(True, "two'),
    ("load: step past the last", "(all(c.step <= self.step and at", "(all(at"),
    ("load: one step, two candidates", "and at.setdefault(c.step, c) == c for c in every)", "for c in every)"),
    ("load: champion without a best", "_require((self.champion_island is None) == (top is None) == (self.step == 0),",
     "_require(True,"),
    ("load: an elite beats its island's best", "for b in (i.best, top)),", "for b in (top,) if top),"),
    ("load: an elite beats the best of all", "for b in (i.best, top)),", "for b in (i.best,)),"),
    ("load: keys may be missing or more", "set(data) == set(keys)", "set(data) & set(keys)"),
    ("load: keys may be more", "set(data) == set(keys)", "set(data) >= set(keys)"),
    ("load: any version", '_count(data["version"], "version") == VERSION', '_count(data["version"], "version") >= 0'),
    ("save: elites in no order", '"elites": [c.to_dict() for c in self.elites(name)]',
     '"elites": [c.to_dict() for c in i.elites.values()]'),
    ("number: -0.0 lost", "    return v\n\n\ndef _count", "    return v + 0.0\n\n\ndef _count"),
    ("number: an int stays one", "    try:\n        v = float(v)\n", "    try:\n        float(v)\n"),
    ("count: no upper bound", "low <= v <= 2 ** 53", "low <= v"),
    ("text: blanks allowed", "isinstance(v, str) and v.strip()", "isinstance(v, str) and v"),
    ("descriptor: 1 and '1' alike", "    return tuple(v)\n", "    return tuple(map(str, v))\n"),
    ("init: baseline lost in min", "self.baseline = None if baseline is None else _number(baseline, \"baseline\")",
     "self.baseline = None if baseline is None or mode == 'min' else _number(baseline, \"baseline\")"),
]


def tried(mutant):
    name, old, new = mutant
    if name != "(none)" and SRC.count(old) != 1:
        return name, f"NOT APPLIED: {SRC.count(old)} places", 0.0
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        (root / "hamstercule").mkdir()
        (root / "tests").mkdir()
        (root / "hamstercule/__init__.py").write_text(INIT, encoding="utf-8")
        (root / "hamstercule/islands.py").write_text(SRC if name == "(none)" else SRC.replace(old, new), encoding="utf-8")
        (root / "tests/test_islands.py").write_text(TESTS, encoding="utf-8")
        t = time.time()
        try:
            p = subprocess.run([sys.executable, "tests/test_islands.py", "-f", "Module", "Archive", "Slots", "Saved"], cwd=root,
                               capture_output=True, text=True, timeout=50)
        except subprocess.TimeoutExpired:
            return name, "killed: ran for over 50 s", 50.0
        if p.returncode == 0:
            return name, "SURVIVED", time.time() - t
        lines = [x for x in p.stderr.splitlines() if x.startswith(("FAIL:", "ERROR:"))]
        return name, "killed by " + (lines[0][:110] if lines else p.stderr[-200:]), time.time() - t


if __name__ == "__main__":
    part, of = int(sys.argv[1]), int(sys.argv[2])
    todo = [("(none)", "", "")] + M[part::of]
    start = time.time()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for name, what, seconds in pool.map(tried, todo):
            print(f"{'!! ' if what.startswith(('SURV', 'NOT')) and name != '(none)' else '   '}{name:<48} {what} ({seconds:.1f}s)", flush=True)
    print(f"{len(todo) - 1} mutants in {time.time() - start:.0f}s")
