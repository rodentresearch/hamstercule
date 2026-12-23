# part.sh N OF: every OF-th test id of the whole suite from the N-th (tests/run.py runs each id in its own process anyway).
ids=$(python3 - "$1" "$2" <<'P'
import sys, unittest
n, of = int(sys.argv[1]), int(sys.argv[2])
def ids(s):
    for t in s:
        if isinstance(t, unittest.TestSuite): yield from ids(t)
        else: yield t.id()
a = sorted(ids(unittest.defaultTestLoader.discover("tests")))
print(f"suite {len(a)} tests, part {n} of {of}: {len(a[n::of])}", file=sys.stderr)
print("\n".join(a[n::of]))
P
) || exit 1
python3 tests/run.py -j ${3:-6} $ids; rc=$?; echo "PART $1 exit=$rc"; exit $rc
