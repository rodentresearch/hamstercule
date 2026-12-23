"""Several processes stepping one run at once; a stepper thread beside the scorer; the champion changing at a random moment."""
import collections
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
sys.path.insert(0, "tests")
import kill
import test_ablation_engine as t
from hamstercule import engine, gate
from hamstercule.ws import Workspace

real = gate.run_eval


def slow(rng):
    def run_eval(ws, artifact, cmd=None):
        time.sleep(rng.random() * 0.03)
        out = real(ws, artifact, cmd)
        time.sleep(rng.random() * 0.03)
        return out
    return run_eval


def fresh(src):
    tmp = Path(tempfile.mkdtemp(prefix="race-"))
    shutil.copytree(src, tmp / "run", symlinks=True)
    return tmp


def processes(job):
    src, n, seed = job
    tmp = fresh(src)
    pids = []
    for i in range(n):
        pid = os.fork()
        if not pid:
            rng = random.Random(seed * 100 + i)
            gate.run_eval = slow(rng)
            time.sleep(rng.random() * 0.15)
            code = 0
            try:
                kill.finish(tmp / "run")
            except gate.NoVerdict:
                code = 2
            except BaseException:
                traceback.print_exc()
                sys.stderr.flush()
                code = 3
            os._exit(code)
        pids.append(pid)
    codes = [os.waitstatus_to_exitcode(os.waitpid(p, 0)[1]) for p in pids]
    kill.finish(tmp / "run")
    out = kill.look(tmp / "run")
    ws = Workspace(tmp / "run")
    late = [e["event"] for e in ws.read_jsonl(ws.p("events.jsonl"))]
    at = late.index("round_closed") if "round_closed" in late else len(late)
    out[1]["trial_events_after_the_close"] = sum(e == "ablation_trial" for e in late[at:])
    shutil.rmtree(tmp, ignore_errors=True)
    return codes, out


def threads(job):
    src, _, seed = job
    tmp = fresh(src)
    ws, stop, errs = Workspace(tmp / "run"), threading.Event(), []
    gate.run_eval = slow(random.Random(seed))

    def stepper():
        while not stop.is_set():
            try:
                engine.step(ws, gates=False)
            except Exception as e:
                errs.append(f"{type(e).__name__}: {e}")
            time.sleep(0.001)
    th = threading.Thread(target=stepper)
    th.start()
    try:
        for _ in range(60):
            if ws.state()["round"] > 1:
                break
            if ws.state().get("gates_due"):         # Hub.score
                engine.step(ws)
            time.sleep(0.01)
    finally:
        stop.set()
        th.join()
        gate.run_eval = real
    kill.finish(tmp / "run")
    out = kill.look(tmp / "run")
    shutil.rmtree(tmp, ignore_errors=True)
    return errs[:2], out


def rebased(job):
    """`ham baseline` with a better starting point, at a random moment of the pass."""
    src, step, seed = job
    tmp, rng = fresh(src), random.Random(seed)
    ws = Workspace(tmp / "run")
    (ws.root / "better.py").write_text(t.solver(step=step))
    gate.run_eval = slow(rng)
    err = []

    def base():
        time.sleep(rng.random() * 0.9)
        try:
            engine.set_baseline(Workspace(tmp / "run"), "better.py")
        except Exception as e:
            err.append(f"{type(e).__name__}: {str(e)[:80]}")
    th = threading.Thread(target=base)
    th.start()
    kill.finish(tmp / "run")
    th.join()
    gate.run_eval = real
    st, ws = ws.state(), Workspace(tmp / "run")
    c, e = st["champion"], next(x for x in ws.record() if x["round"] == 1)
    shown = {"source": c["source"], "score": c["score"], "true": real(ws, c["stored"])["score"], "refused": bool(err),
             "adopted": e["ablation"]["adopted"], "why": e["ablation"]["why"][:90], "improved_event": len([
                 x for x in ws.read_jsonl(ws.p("events.jsonl")) if x["event"] == "champion"])}
    shutil.rmtree(tmp, ignore_errors=True)
    return shown


if __name__ == "__main__":
    t0 = time.time()
    s, src = kill.prepare("file")
    ref_dir = fresh(src)
    kill.finish(ref_dir / "run")
    ref, counts = kill.look(ref_dir / "run")
    with ProcessPoolExecutor(max_workers=max(2, (os.cpu_count() or 2))) as ex:
        for name, fn, jobs in (("two processes", processes, [(src, 2, i) for i in range(40)]),
                               ("three processes", processes, [(src, 3, i) for i in range(30)]),
                               ("stepper thread + scorer", threads, [(src, 0, i) for i in range(30)])):
            res, bad, more, codes = list(ex.map(fn, jobs)), collections.Counter(), collections.Counter(), collections.Counter()
            for how, (got, n) in res:
                codes[json.dumps(how)] += 1
                diff = {k: (got.get(k), ref[k]) for k in ref if got.get(k) != ref[k]}
                bad[json.dumps(diff, default=str)[:700]] += 1
                more[json.dumps({k: v - counts.get(k, 0) for k, v in n.items() if v != counts.get(k, 0)})] += 1
            print(f"#### {name}: {len(res)} runs, {time.time() - t0:.0f} s; exits {dict(codes)}")
            print("  end state against one process:", *[f"\n    {n} x {d}" for d, n in bad.most_common(8)])
            print("  extra runs/events:", dict(more.most_common(6)))
        for step in (0.5, 1, 2):
            res = list(ex.map(rebased, [(src, step, i) for i in range(16)]))
            print(f"#### a new baseline of {step} in the middle, {time.time() - t0:.0f} s")
            for d, n in collections.Counter(json.dumps(r) for r in res).most_common(9):
                print(f"    {n} x {d}")
    s.doCleanups()
