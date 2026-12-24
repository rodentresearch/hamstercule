"""Which tests of test_family_rounds hold only for the seeds they were written with? (after T056's salt.py)

    python3 salt.py ROUNDS [WORDS]      # from the repository root; WORDS: only the tests with these in their names

Runs them with every random.Random(seed) seeded otherwise, and counts the failures. Left out: the test of a restart,
whose other process draws with the seeds as they are."""
import io
import random
import sys
import unittest
from collections import Counter
from multiprocessing import Pool

sys.path[:0] = [".", "tests"]


def once(job):
    salt, name = job
    real = random.Random

    class Salted(real):
        def __init__(self, x=None):
            super().__init__(None if x is None else f"{salt}/{x}")
    random.Random = Salted
    import test_family_rounds as T
    r = unittest.TextTestRunner(stream=io.StringIO()).run(T.FamilyRounds(name))
    return r.testsRun, [(t.id().split(".")[-1], e.strip().splitlines()[-1][:200]) for t, e in (*r.failures, *r.errors)]


if __name__ == "__main__":
    import test_family_rounds
    names = [n for n in unittest.defaultTestLoader.getTestCaseNames(test_family_rounds.FamilyRounds)
             if "restart" not in n and all(w in n for w in sys.argv[2:])]
    n, bad, why, ran = int(sys.argv[1]), Counter(), {}, 0
    with Pool(8, maxtasksperchild=1) as pool:
        for count, got in pool.imap_unordered(once, [(s, t) for s in range(n) for t in names], chunksize=1):
            ran += count
            bad.update({t for t, _ in got})
            why.update(got)
    print(f"salted: {n} rounds, {ran} tests run, {sum(bad.values())} failed")
    for t, k in bad.most_common():
        print(f"  {k:>3}  {t}\n         {why[t]}")
    sys.exit(bool(bad))
