"""Kill the process at each line of the ablation's flow (first and last time it runs), restart from disk, compare."""
import collections
import json
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
sys.path.insert(0, "tests")
import test_ablation_engine as t
from hamstercule import engine
from hamstercule.ws import Workspace

FUNCS = {"exit_verify", "decide", "close_round", "artifact_files", "digests", "seal", "sealed", "times", "sides", "write", "name", "decompose", "cut_up",
         "left_whole", "stale", "pending_ablation", "run_ablation", "whole", "take_apart", "spot", "laid_out", "without", "save", "told", "void",
         "score", "evaluate", "allow", "end", "late", "exit_ablate", "unfit", "combined", "swap_heldout", "ablated", "ablation_facts", "step",
         "_step_locked", "score_heldout", "heldout_confirms"}


class T(t.Ablation):
    def runTest(self):
        pass


def prepare(kind):
    """A run whose next step decides its first round."""
    s = T()
    if kind == "folder":
        base = {"solver.py": t.solver(), "old.txt": "old\n"}
        art = {"solver.py": t.solver(step=1, note="fancy"), "new/x.txt": "useless\n"}
    else:
        base, art = None, t.solver(step=1, note="fancy")
    ws = s.start(base=base, confirm="2", heldout_cmd='"python3 secret.py {artifact}"', heldout_margin=0.05)
    for _ in range(12):
        engine.step(ws)
        st = ws.state()
        s.hand_in(ws, (art, 1))
        if st["phase"] == "verify":
            return s, ws.root
    raise SystemExit("never verified")


def finish(root):
    ws = Workspace(root)
    for _ in range(12):
        if ws.state()["round"] > 1 and ws.state()["phase"] == "plan":
            break
        engine.step(ws)
    return ws


def look(root):
    ws = Workspace(root)
    st, s = ws.state(), T()
    rec = [e for e in ws.record() if e["round"] == 1]
    a = (rec[0].get("ablation") or {}) if rec else {}
    c = st["champion"]
    ev = collections.Counter(e["event"] for e in ws.read_jsonl(ws.p("events.jsonl")))
    runs = (ws.root / "runs.txt").read_text().split()
    return {"champion": json.dumps(t.got(ws.root / c["artifact"]), sort_keys=True), "stored": json.dumps(t.got(ws.root / c["stored"]), sort_keys=True),
            "score": c["score"], "source": c["source"], "previous": c["previous"], "from": c.get("reduced_from"),
            "gains": st.get("gains"), "stall": st["stall"], "round": st["round"], "phase": st["phase"], "due": st.get("gates_due"),
            "records": len(rec), "why": a.get("why"), "adopted": a.get("adopted"), "evals": a.get("evals"), "after": a.get("after"),
            "blocks": [(b["id"], b["class"], b["kept"], b["without"]) for b in a.get("blocks") or []],
            "ledger": sorted(x["statement"] for x in ws.ledger()), "ledger_lines": len(ws.read_jsonl(ws.p("ledger.jsonl"))),
            "heldout": (ws.read_json(ws.p("local", "heldout", "R001-P1.json")) or {}).get("score"),
            "wt": len(list(ws.p("wt").glob("*"))) if ws.p("wt").exists() else 0,
            "outcome": (ws.read_json(ws.p("rounds", "R001", "ablation.json")) or {}).get("outcome", {}).get("adopted"),
            }, {"trial_runs": len([r for r in runs if "/wt/" in r]), "champion_events": ev["champion"], "closed": ev["round_closed"]}


def child(root, target, nth, log=None):
    seen = collections.Counter()

    def local(frame, event, arg):
        if event == "line":
            k = f"{frame.f_code.co_name}:{frame.f_lineno}"
            seen[k] += 1
            if k == target and seen[k] == nth:
                os._exit(9)
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code.co_filename.endswith("hamstercule/engine.py") and frame.f_code.co_name in FUNCS else None
    sys.settrace(tracer)
    try:
        finish(root)
    finally:
        sys.settrace(None)
    if log:
        Path(log).write_text(json.dumps(seen))


def one(job):
    src, target, nth = job
    tmp = Path(tempfile.mkdtemp(prefix="kill-"))
    root = tmp / "run"
    shutil.copytree(src, root, symlinks=True)
    pid = os.fork()
    if not pid:
        try:
            child(root, target, nth)
        except BaseException as e:
            print("child:", type(e).__name__, e, flush=True)
            os._exit(3)
        os._exit(0)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    try:
        finish(root)
        out = look(root)
    except Exception as e:
        out = {"error": f"{type(e).__name__}: {e}"}, {}
    shutil.rmtree(tmp, ignore_errors=True)
    return target, nth, code, out


if __name__ == "__main__":
    t0 = time.time()
    for kind in sys.argv[1:2]:
        s, src = prepare(kind)
        tmp = Path(tempfile.mkdtemp(prefix="ref-"))
        shutil.copytree(src, tmp / "run", symlinks=True)
        pid = os.fork()
        if not pid:
            child(tmp / "run", None, 0, tmp / "log")
            os._exit(0)
        os.waitpid(pid, 0)
        seen, (ref, counts) = json.loads((tmp / "log").read_text()), look(tmp / "run")
        print(f"#### {kind}: reference {json.dumps(ref)[:1200]}\n     {counts}")
        jobs = [(src, k, (1, c)[i % 2]) for i, (k, c) in enumerate(sorted(seen.items()))][int(sys.argv[2])::int(sys.argv[3])]
        with ProcessPoolExecutor(max_workers=4) as ex:
            res = list(ex.map(one, jobs, chunksize=4))
        codes, bad, more = collections.Counter(r[2] for r in res), collections.defaultdict(list), collections.defaultdict(list)
        for target, nth, code, (got, n) in res:
            diff = {k: (got.get(k), ref[k]) for k in ref if got.get(k) != ref[k]} if "error" not in got else got
            if diff:
                bad[json.dumps(diff, default=str)[:600]].append(f"{target}#{nth}")
            extra = {k: n.get(k) - counts[k] for k in counts if n and n.get(k) != counts[k]}
            if extra:
                more[json.dumps(extra)].append(f"{target}#{nth}")
        print(f"{len(jobs)} kill points, exits {dict(codes)}, {time.time() - t0:.0f} s")
        print("DIFFERENT END STATE:", "none" if not bad else "")
        for d, at in bad.items():
            print("  ", d, "\n      at", len(at), at[:12])
        print("extra runs / events after the restart:")
        for d, at in more.items():
            print("  ", d, "at", len(at), at[:6])
        s.doCleanups()
