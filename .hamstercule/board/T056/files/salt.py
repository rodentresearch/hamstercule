"""Which tests of test_island_rounds hold only for the seeds they were written with? (after T010's salt.py)

    python3 salt.py ROUNDS [WORKERS]        # from the repository root

Runs them with every random.Random(seed) seeded otherwise, and counts the failures. Left out: the test of a restart,
whose other process draws with the seeds as they are."""
import io
import random
import sys
import unittest
from collections import Counter
from multiprocessing import Pool

sys.path[:0] = [".", "tests"]


def once(salt):
    real = random.Random

    class Salted(real):
        def __init__(self, x=None):
            super().__init__(None if x is None else f"{salt}/{x}")
    random.Random = Salted
    import test_island_rounds as T
    names = [n for n in unittest.defaultTestLoader.getTestCaseNames(T.IslandRounds) if "restart" not in n]
    r = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.TestSuite(map(T.IslandRounds, names)))
    return r.testsRun, [(t.id().split(".")[-1], e.strip().splitlines()[-1][:200]) for t, e in (*r.failures, *r.errors)]


if __name__ == "__main__":
    n, bad, why, ran = int(sys.argv[1]), Counter(), {}, 0
    with Pool(int(sys.argv[2]) if len(sys.argv) > 2 else 6, maxtasksperchild=1) as pool:
        for count, got in pool.imap_unordered(once, range(n), chunksize=1):
            ran += count
            bad.update({t for t, _ in got})
            why.update(got)
    print(f"salted: {n} rounds, {ran} tests run, {sum(bad.values())} failed")
    for t, k in bad.most_common():
        print(f"  {k:>3}  {t}\n         {why[t]}")
    sys.exit(bool(bad))
