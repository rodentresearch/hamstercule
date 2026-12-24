"""Run the whole suite in parallel: each test in its own process, several at once.

    python3 tests/run.py            # every test, on min(8, CPUs) workers
    python3 tests/run.py -j 4 test_board test_rounds.Flow

Every test builds its hubs and repositories in a temporary directory and takes ports from the kernel, so tests do
not share anything but the machine. Run one after another, the suite takes about seven and a half minutes; most
of that is processes waiting on git and on each other, which is why it parallelises well."""
import argparse
import os
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Started first, so they do not finish last: the slowest tests of the last full runs (whole runs
# with real hubs and agents), and the classes they are in.
SLOW = ("test_team.Shared.test_three_nodes", "test_team.OneMachine.", "test_team.CommandLine.", "test_team.ServedCode.",
        "test_board.Board.test_standing")
TIMEOUT = 600               # seconds one test may take before it counts as failed (a hang, not a slow test)
RETRY_MAX = 3               # do not retry when more than this many tests failed
RETRY_BUDGET = 90           # max total seconds spent retrying failed tests
RETRY_DEADLINE = 580        # never let retries push a run past the hub's 600s check limit


def ids(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from ids(t)
        else:
            yield t.id()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("only", nargs="*", help="test modules, classes or tests to run (default: all)")
    ap.add_argument("-j", type=int, default=min(8, os.cpu_count() or 2), help="tests at once")
    ap.add_argument("--slowest", type=int, default=5, help="name this many of the slowest tests")
    ap.add_argument("--timeout", type=float, default=TIMEOUT, help="seconds one test may take (default %(default)s)")
    ap.add_argument("--no-retry", action="store_true", help="do not retry failed tests alone")
    a = ap.parse_args()
    sys.path.insert(0, str(HERE))
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromNames(a.only) if a.only else loader.discover(str(HERE))
    names = sorted(ids(suite), key=lambda n: not n.startswith(SLOW))
    failed, t0 = [], time.time()

    took, guard = {}, threading.Lock()
    # An agent the node starts has HAM_ROOT set to its task's worktree, and `ham` would then work on that run, not on
    # the one a test made: the suite gives the same result under an agent as in a terminal.
    env = {k: v for k, v in os.environ.items() if k != "HAM_ROOT"}

    def one(name, timeout=None, budget_limited=False, record=True):
        limit = a.timeout if timeout is None else timeout
        t = time.time()
        timed_out = False
        try:
            p = subprocess.run([sys.executable, "-m", "unittest", name], cwd=HERE, capture_output=True, text=True,
                               timeout=limit, env=env)
            rc, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:      # the child is killed; what it printed so far is kept
            said = lambda b: (b.decode(errors="replace") if isinstance(b, bytes) else b or "")
            note = (f"\n(did not fit in retry budget; stopped after {limit:.1f}s)"
                    if budget_limited else f"\n(timed out after {limit:.0f}s)")
            rc, out, err, timed_out = -1, said(e.stdout), said(e.stderr) + note, True
        if record:
            with guard:
                took[name] = time.time() - t
        return name, rc, out, err, timed_out

    with ThreadPoolExecutor(a.j) as pool:
        for name, rc, out, err, timed_out in pool.map(one, names):
            print("." if rc == 0 else "F", end="", flush=True)
            if rc != 0:
                failed.append((name, out, err, timed_out))
    print(f"\n{len(names)} tests in {time.time() - t0:.0f}s on {a.j} workers; slowest: "
          + ", ".join(f"{n.split('.')[-1][:50]} {s:.0f}s" for n, s in sorted(took.items(), key=lambda x: -x[1])[:a.slowest]))

    flaky, still_failed = [], []
    if not a.no_retry and 0 < len(failed) <= RETRY_MAX:
        to_retry = [f for f in failed if not f[3]]
        deadline = min(time.time() + RETRY_BUDGET, t0 + RETRY_DEADLINE)
        if to_retry:
            print(f"retrying {len(to_retry)} failed test{'s' if len(to_retry) != 1 else ''} alone:")
        for name, out, err, timed_out in failed:
            if timed_out:
                still_failed.append((name, out, err, None))
                continue
            remaining = deadline - time.time()
            if remaining <= 0:
                print(f"  {name} ... skipped (retry budget exhausted)")
                still_failed.append((name, out, err, ("", "(not retried: retry time budget exhausted)")))
                continue
            limit = min(a.timeout, remaining)
            budget_limited = remaining < a.timeout
            _, rc2, out2, err2, timed_out2 = one(name, timeout=limit, budget_limited=budget_limited, record=False)
            if rc2 == 0:
                print(f"  {name} ... passed (FLAKY)")
                flaky.append((name, out, err))
            else:
                why = " (retry budget exhausted)" if timed_out2 and budget_limited else " (timed out)" if timed_out2 else ""
                print(f"  {name} ... failed{why}")
                still_failed.append((name, out, err, (out2, err2)))
    else:
        still_failed = [(name, out, err, None) for name, out, err, _ in failed]

    for name, out, err in flaky:
        print(f"\n==== FLAKY {name} (passed on retry)"
              + (f"\n---- its first output\n{out[-4000:]}" if out.strip() else "")
              + f"\n---- its first error\n{err[-4000:]}")
    for name, out, err, retry in still_failed:
        print(f"\n==== FAILED {name}" + (f"\n---- its output\n{out[-4000:]}" if out.strip() else "")
              + f"\n---- its errors\n{err[-4000:]}")
        if retry is not None:
            out2, err2 = retry
            print((f"---- retry output\n{out2[-4000:]}\n" if out2.strip() else "")
                  + f"---- retry errors\n{err2[-4000:]}")
    if flaky:
        print(f"FLAKY ({len(flaky)}): " + ", ".join(n for n, _, _ in flaky))
    print("OK" if not still_failed else f"FAILED ({len(still_failed)})")
    return 1 if still_failed else 0


if __name__ == "__main__":
    sys.exit(main())
