"""Run test_four_slots_are_much_faster_than_one N times in the tree given; print its two times, and how often it entered
the functions T049 changed. python3 timing.py TREE N LABEL"""
import collections, os, sys, unittest
tree, n, label = sys.argv[1], int(sys.argv[2]), sys.argv[3]
os.chdir(tree)
sys.path[:0] = [tree + "/tests", tree]
from hamstercule import compute, library
import test_parallel_queue as t
calls = collections.Counter()
def count(owner, name):
    real = getattr(owner, name, None)
    if real:
        def f(*a, **k):
            calls[name] += 1
            return real(*a, **k)
        setattr(owner, name, f)
for name in ("put_blob", "charge", "claim", "release", "collect", "referenced"):
    count(library, name)
for name in ("save", "submit", "referenced"):
    count(compute.Broker, name)
cls = next(c for c in vars(t).values() if isinstance(c, type) and "test_four_slots_are_much_faster_than_one" in vars(c))
class T(cls):
    def assertGreater(self, a, b, msg=None):
        print(f"{label} ratio {a:.2f} {'ok  ' if a > b else 'FAIL'} one {msg[1]:.2f}s four {msg[4]:.2f}s", flush=True)
for _ in range(n):
    r = unittest.TestResult()
    T("test_four_slots_are_much_faster_than_one").run(r)
    for _, e in r.errors + r.failures:
        print(label, "ERROR", e[-600:])
print(label, "calls into changed functions:", dict(calls))
