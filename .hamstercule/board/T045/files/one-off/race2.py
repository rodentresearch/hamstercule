"""race.py again with an evaluator that does not look at the workspace's lock, so that a busy stepper cannot fail it."""
import collections
import json
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
sys.path.insert(0, "tests")
import kill
import race
import test_ablation_engine as t
from hamstercule import engine
from hamstercule.ws import Workspace

FREE = """import pathlib, sys
with open("runs.txt", "a") as f:
    print(sys.argv[1], file=f)
at, ns = pathlib.Path(sys.argv[1]), {}
exec((at / "solver.py" if at.is_dir() else at).read_text(), ns)
"""


def prepare():
    s = kill.T()
    t.SECRET = FREE + f'print("score", {t.HELD} * ns["step"]() + {t.NOTE} * (ns["note"]() == "fancy"))\n'
    ws = s.start(score=FREE + t.PRINT, confirm="2", heldout_cmd='"python3 secret.py {artifact}"', heldout_margin=0.05)
    for _ in range(12):
        engine.step(ws)
        st = ws.state()
        s.hand_in(ws, (t.solver(step=1, note="fancy"), 1))
        if st["phase"] == "verify":
            return s, ws.root
    raise SystemExit("never verified")


def two(job):
    """Two processes; what the closed round's ablation.json says afterwards, next to its record."""
    src, n, seed = job
    codes, (got, more) = race.processes(job)
    return codes, (got, more)


if __name__ == "__main__":
    t0 = time.time()
    s, src = prepare()
    ref_dir = race.fresh(src)
    kill.finish(ref_dir / "run")
    ref, counts = kill.look(ref_dir / "run")
    print("reference:", {k: ref[k] for k in ("score", "adopted", "evals", "outcome", "heldout")}, counts)
    with ProcessPoolExecutor(max_workers=3) as ex:
        for name, fn, jobs in (("stepper thread + scorer", race.threads, [(src, 0, i) for i in range(24)]),
                               ("two processes", two, [(src, 2, i) for i in range(24)]),
                               ("three processes", two, [(src, 3, i) for i in range(16)])):
            if not name.startswith(sys.argv[1]):
                continue
            res, bad, more, codes = list(ex.map(fn, jobs)), collections.Counter(), collections.Counter(), collections.Counter()
            for how, (got, n) in res:
                codes[json.dumps(how)] += 1
                bad[json.dumps({k: (got.get(k), ref[k]) for k in ref if got.get(k) != ref[k]}, default=str)[:900]] += 1
                more[json.dumps({k: v - counts.get(k, 0) for k, v in n.items() if v != counts.get(k, 0)})] += 1
            print(f"#### {name}: {len(res)} runs, {time.time() - t0:.0f} s; exits {dict(codes)}")
            print("  end state against one process:", *[f"\n    {n} x {d}" for d, n in bad.most_common(8)])
            print("  extra runs/events:", dict(more.most_common(6)))
    s.doCleanups()
