"""A noisy evaluator with eval.confirm = 3: how often the ablation promotes less than the winner is worth.
The engine's own take_apart, with gate.run_eval replaced by one that adds noise to the true score."""
import random
import statistics
import sys
import time
sys.path.insert(0, "tests")
import test_ablation_engine as t
from hamstercule import ablation, engine, gate, replay

N = 6                       # small helpful changes beside the one big one


class T(t.Ablation):
    def runTest(self):
        pass


def solver(vals):
    return "\n\n".join(f"def f{i}():\n    return {v}\n" for i, v in enumerate(vals))


TRUE = """import sys
ns = {}
exec(open(sys.argv[1]).read(), ns)
print("score", 0.5 if False else ns["f0"]() * 1.0)
"""


def true(path, c):
    ns = {}
    exec(path.read_text(), ns)
    v = [ns[f"f{i}"]() for i in range(N + 1)]
    return v[0] + c * sum(v[1:])


def study(confirm, sigma, c, margin, tolerance, reps=250):
    s = T()
    ws = s.start(base=solver([0] * (N + 1)), score=TRUE, ablation="enabled = false", confirm=str(confirm))
    e, _ = s.round(ws, solver([1] * (N + 1)), 1)
    champ = {"score": 0.0, "artifact": "solver.py", "source": "baseline"}
    with ws.lock():
        st = ws.state()
        st["champion"] = champ
        ws.save_state(st)
    engine.decompose = ablation.decompose_diff
    a, b = engine.sides(ws, champ, e)
    saved = {"source": "R001/P1", "slot": "P1", "champion": champ, "evaluator": replay.evaluator_digest(ws), "entries": [e], "verdicts": [],
             "artifacts": [engine.seal(engine.digests(a, b.name)), engine.seal(engine.digests(b))]}
    short = 0
    ws.cfg["ablation"].update(enabled=True, keep_margin=margin, drop_tolerance=tolerance, max_evals=24)
    rnd, real = random.Random(5), gate.run_eval

    def noisy(w, art, cmd=None):
        return {"ok": True, "score": true(w.root / art, c) + rnd.gauss(0, sigma), "seconds": 0.0}
    gate.run_eval = noisy
    whole, worse, losses, fresh_ok, bias = 1 + N * c, 0, [], 0, []
    adopted = 0
    try:
        for k in range(reps):
            w = [noisy(ws, e["artifact"])["score"] for _ in range(confirm)]
            e["gate_score"] = statistics.fmean(w)
            path = ws.p("rounds", "R001", "ablation.json")
            ws.write_json(path, saved)
            out = engine.take_apart(ws, e, path)
            short += "blocks" not in out
            if not out.get("adopted"):
                losses.append(0)
                continue
            adopted += 1
            kept = [b["kept"] for b in out["blocks"]]
            worth = (1 if kept[0] else 0) + c * sum(kept[1:])
            losses.append(whole - worth)
            worse += worth < whole - 1e-9
            bias.append(out["after"] - worth)
            again = (ws.read_json(path) or {}).get("again", {}).get("scores") or []
            if again and statistics.fmean(again) >= e["gate_score"] - tolerance:
                fresh_ok += 1
    finally:
        gate.run_eval = real
    print(f"confirm={confirm} noise={sigma} each small block is worth {c}, keep_margin={margin}, drop_tolerance={tolerance}: "
          f"not tried, since the whole scored lower the second time {short}/{reps}, reduced {adopted}/{reps}, truly worse than the winner {worse}/{reps}, mean true loss when reduced "
          f"{statistics.fmean([x for x in losses if x] or [0]):.3f} (the winner is worth {whole:.3f}); "
          f"recorded score above its true worth by {statistics.fmean(bias or [0]):+.3f}; "
          f"still accepted if only the repeats counted: {fresh_ok}", flush=True)
    s.doCleanups()


t0 = time.time()
for args in ((1, .05, .025, 0.0, 0.0), (3, .05, .025, 0.0, 0.0), (3, .05, .025, .05, 0.0), (3, .05, .025, .1, .05))[int(sys.argv[1])::2]:
    study(*args)
    if time.time() - t0 > 100:
        break
print(round(time.time() - t0), "s")
