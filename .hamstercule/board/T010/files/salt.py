"""Which tests hold only for the seeds they were written with? Run them all with every random.Random(seed) seeded otherwise, and count failures.
    python3 salt.py ROUNDS [WORKERS]"""
import io, random, sys, unittest
from collections import Counter
from multiprocessing import Pool
sys.path.insert(0, ".")

def once(salt):
    real = random.Random
    class Salted(real):
        def __init__(self, x=None): super().__init__(None if x is None else f"{salt}/{x}")
    random.Random = Salted
    import tests.test_islands as T
    r = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromModule(T))
    return [(t.id().removeprefix("tests.test_islands."), e.strip().splitlines()[-1][:110]) for t, e in (*r.failures, *r.errors)]

if __name__ == "__main__":
    n, bad, why = int(sys.argv[1]), Counter(), {}
    with Pool(int(sys.argv[2]) if len(sys.argv) > 2 else 6, maxtasksperchild=1) as pool:
        for got in pool.imap_unordered(once, range(n), chunksize=1):
            bad.update({t for t, _ in got}); why.update(got)
    print(f"{n} rounds; tests that failed in some:")
    for t, k in bad.most_common(): print(f"  {k:>3}  {t}\n         {why[t]}")
