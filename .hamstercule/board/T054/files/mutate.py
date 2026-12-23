"""Break one rule of the noise gate at a time, in a copy of the tree: do the tests notice?

    python3 .hamstercule/board/T054/files/mutate.py          # from the repository root

Each mutant runs against the tests named beside it (words of their names); exit 1 when one survives or no longer applies."""
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E, R, W = "hamstercule/engine.py", "hamstercule/render.py", "hamstercule/ws.py"
RECORD = '            if e.get("noise"):\n                out.append(f"- {_noise(e)}")\n'
SUMMARY = '        if e.get("noise"):\n            out.append(f"  - {_noise(e)}")\n'
DIGEST = '            if e.get("noise"):\n                line += f" {_noise(e)}"\n'
MUTANTS = [     # what is broken, the file, its text, what it becomes, words of the names of the tests that must fail
    ("no comparison before the verifiers", E, 'return noise["passed"] if noise.get("champion") == named(champ) else None', "return True", "above_the_noise"),
    ("a comparison with an earlier champion counts", E, 'return noise["passed"] if noise.get("champion") == named(champ) else None', 'return noise.get("passed")', "during_the_round"),
    ("the setting is always on", E, 'return ws.cfg["eval"]["noise_gate"] and ws', "return ws", "setting_off"),
    ("mode satisfy is gated too", E, 'return ws.cfg["eval"]["noise_gate"] and ws.cfg["problem"]["mode"] in ("max", "min")', 'return ws.cfg["eval"]["noise_gate"]', "satisfy_too"),
    ("the round's end promotes without it", E, 'not weighed or (best.get("noise") or {}).get("passed")', "True", "during_an_ablation"),
    ("the runs are taken for paired", E, '{"paired": False,', '{"paired": True,', "above_the_noise"),
    ("a fixed confidence", E, '"confidence": cfg["noise_confidence"]}\n    try', '"confidence": 0.95}\n    try', "config_says"),
    ("a fixed number of samples in the gate", E, 'min_samples=cfg["noise_samples"]', "min_samples=2", "fails_now"),
    ("a fixed number of champion scores", E, 'len(kept["scores"]) < ws.cfg["eval"]["noise_samples"]', 'len(kept["scores"]) < 5', "config_says"),
    ("a negative min_delta refuses everything", E, 'min_delta=max(0.0, cfg["min_delta"])', 'min_delta=cfg["min_delta"]', "config_says"),
    ("the champion's scores are not kept", E, "        ws.write_json(path, kept)\n    return kept", "    return kept", "again_once machinery_lost"),
    ("another evaluator's scores are used", E, '{"champion": named(champ), "evaluator": evaluator}\n', '{"champion": named(champ)}\n', "again_once"),
    ("another champion's scores are used", E, '{"champion": named(champ), "evaluator": evaluator}\n', '{"evaluator": evaluator}\n', "again_once"),
    ("the baseline's own score is thrown away", E, "    if judge and not ws.tampered():", "    if False:", "again_once"),
    ("a reduced champion has its record entry's scores", E, ' and g["artifact"] == gate.artifact_path(ws, champ["artifact"])[0]', "", "ablation_leaves"),
    ("a score by a changed evaluator is kept", E, "if ws.tampered() or replay.evaluator_digest(ws) != evaluator:", "if False:", "two_evaluators"),
    ("a candidate keeps the scores of an old evaluator", E, 'g.get("evaluator_sha256") == replay.evaluator_digest(ws)', "True", "two_evaluators"),
    ("a champion that fails stops the run", E, '            return kept["scores"], f"the champion', '            raise gate.NoVerdict("it fails")\n            _ = f"the champion', "fails_now"),
    ("the champion is scored under the lock", E, '        noise = weigh(ws, champ, g["runs"], g["evaluator_sha256"])\n        with ws.lock():\n',
     '        with ws.lock():\n            noise = weigh(ws, champ, g["runs"], g["evaluator_sha256"])\n', "above_the_noise"),
    ("nothing is compared while verifiers work", E, ' or noisy and st["phase"] == "verify":', ":", "during_the_round"),
    ("nor while the winner is taken apart", E, 'if not todo and (noisy or st["phase"] != "ablate"):', 'if st["phase"] != "ablate":', "during_an_ablation"),
    ("what ablation leaves is not compared", E, "    if noise_gate(ws):\n        noise = weigh(", "    if False:\n        noise = weigh(", "ablation_leaves"),
    ("it is, on one score", E, '(cfg["confirm_pruned"] or noise_gate(ws))', 'cfg["confirm_pruned"]', "ablation_leaves"),
    ("the last evaluation picks the best single score", E, " if stays else out", " if False else out", "last_evaluation"),
    ("an earlier winner replaces a later baseline", E, "    if stays and acc and key(acc[0]) != champ:", "    if False:", "during_an_ablation"),
    ("the record says nothing", R, RECORD, "", "above_the_noise"),
    ("nor the summary", R, SUMMARY, "", "above_the_noise"),
    ("nor the planner's digest", R, DIGEST, "", "above_the_noise"),
    ("nor what provers are told", R, ' + (f". {_noise(e)}" if e.get("noise") else "")', "", "above_the_noise"),
    ("the writer is not told why", R, "    if noise_gate(ws) and rows:", "    if False:", "last_evaluation"),
    ("a setting that can never pass is taken", W, 'and ev["confirm"] < ev["noise_samples"]', "and False", "never_pass"),
    ("one sample is enough", W, '("eval", "noise_samples"): (True, 2, None),', '("eval", "noise_samples"): (True, 1, None),', "never_pass"),
]
NAMES = re.findall(r"    def (test_\w+)", Path("tests/test_promotion_gate.py").read_text())


def one(mutant):
    what, path, old, new, words = mutant
    words = "setting_off" if words == "satisfy_too" else words
    tests = [n for n in NAMES if any(w in n for w in words.split())]
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("hamstercule", "tests"):
            shutil.copytree(d, Path(tmp, d), ignore=shutil.ignore_patterns("__pycache__"))
        f = Path(tmp, path)
        text = f.read_text()
        if text.count(old) != 1 or not tests:
            return False, f"{what}: NOT APPLIED ({text.count(old)} places, {len(tests)} tests)"
        f.write_text(text.replace(old, new))
        compile(f.read_text(), path, "exec")        # a mutant that is no Python would only show that it is none
        p = subprocess.run([sys.executable, "-m", "unittest", *(f"tests.test_promotion_gate.NoiseGate.{t}" for t in tests)],
                           cwd=tmp, capture_output=True, text=True, timeout=300)
        failed = re.findall(r"^(?:FAIL|ERROR): (test_\w+)", p.stderr, re.M)
        last = [ln for ln in p.stderr.splitlines() if re.match(r"\w*(Error|NoVerdict|HamError)\b|hamstercule\.", ln)][-1:]
        return bool(failed), f"{what}: " + (f"noticed ({(last or ['?'])[0][:110]})" if failed else f"SURVIVED {tests}")


with ThreadPoolExecutor(8) as pool:
    got = list(pool.map(one, MUTANTS))
for ok, said in got:
    print(said)
print(f"{sum(ok for ok, _ in got)} of {len(got)} noticed")
sys.exit(not all(ok for ok, _ in got))
