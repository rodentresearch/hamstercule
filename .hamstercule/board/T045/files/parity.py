"""Does a run with ablation off leave the same events, states and files as it did before T045?

    python3 parity.py BASE_TREE CHANGED_TREE [a line for the [ablation] section]

Runs scripted rounds (with the helpers of tests/test_rounds.py) on both source trees with the clock stopped, and
compares every view `engine.step` returned and every file and folder left in .hamstercule/. The two trees' config
templates differ in comments, so those are taken out of config.toml first; exit 0 when nothing else differs."""
import json
import random
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCENES = {      # name: (make_repo's arguments, what the scripted agents do)
    "a full run": ({"rounds": 3}, {"prover": {"R001.P3": "negative", "R002.P2": "in_progress"}}),
    "drafts that are rejected": ({"rounds": 1}, {
        "prover": {"R001.P1": "liar", "R001.P2": "invalid", "R001.P3": "regress"},
        "verifier": {"R001.P2": "sloppy", "R001.P3": "sloppy"}}),
    "confirm = 3": ({"rounds": 2, "confirm": 3}, {}),
    "a held-out evaluator": ({"rounds": 2, "heldout_cmd": "python3 score.py {artifact}"}, {}),
    "stalls and a combination": ({"rounds": 4}, {"slots": 3, "prover": {
        **{f"R00{r}.P{p}": "regress" for r in (1, 2, 3) for p in (1, 2, 3)}, "R003.P4": "better"}}),
    "a jump": ({"rounds": 4, "surprise": 1.0}, {"prover": {"R004.P1": "better"}}),
    "satisfy": ({"rounds": 2, "mode": "satisfy"}, {"verifier": {"R001.P1": "sloppy"}}),
}


def one(tree, setting, scene):
    """{file or view: its text} of one scene on one source tree."""
    tree = str(Path(tree).resolve())
    sys.path[:0] = [tree, f"{tree}/tests"]
    time.time = lambda: 1_700_000_000.0
    import test_rounds
    from hamstercule import engine
    from hamstercule.ws import Workspace
    assert engine.__file__.startswith(tree + "/"), engine.__file__
    cfg, scenario = SCENES[scene]
    with tempfile.TemporaryDirectory() as tmp:
        random.seed(0)
        ws = test_rounds.make_repo(tmp, **cfg)
        path = ws.p("config.toml")
        text = "\n".join(ln for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("#")) + "\n"
        path.write_text(text.replace("[ablation]\n", f"[ablation]\n{setting}\n", 1) if setting else text)
        ws = Workspace(ws.root)
        ws.freeze()
        views = []
        for _ in range(200):
            views.append(engine.step(ws))
            if views[-1]["done"]:
                break
            test_rounds.work(ws, scenario)
        files = {p.relative_to(ws.dir).as_posix(): p.read_text() for p in sorted(ws.dir.rglob("*")) if p.is_file()}
        files["(folders)"] = "\n".join(sorted(p.relative_to(ws.dir).as_posix() for p in ws.dir.rglob("*") if p.is_dir()))
        files["(views)"] = json.dumps(views, indent=1, default=str)
        return {k: re.sub(r'("mtime": )\d+', r"\1 0", v.replace(str(ws.root), "ROOT").replace(tree, "TREE"))
                for k, v in files.items()}


def main():
    if sys.argv[1] == "--one":
        json.dump(one(*sys.argv[2:5]), sys.stdout)
        return 0
    trees, setting = sys.argv[1:3], (sys.argv[3:] or [""])[0]

    def left(job):
        out = subprocess.run([sys.executable, __file__, "--one", job[1], setting, job[0]], check=True, stdout=subprocess.PIPE)
        return json.loads(out.stdout)
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(left, [(s, t) for s in SCENES for t in trees]))
    bad = 0
    print(f"[ablation] {setting or '(nothing set)'}")
    for name, a, b in zip(SCENES, got[::2], got[1::2]):
        kinds = [json.loads(ln)["event"] for ln in a["events.jsonl"].splitlines()]
        differ = [f for f in sorted({*a, *b}) if a.get(f) != b.get(f)]
        bad += bool(differ)
        print(f"  {name}: {len(kinds)} events, {kinds.count('champion')} champions, {len(a)} files and lists compared: "
              + (f"DIFFER {differ}" if differ else "the same"))
        for f in differ[:3]:
            x, y = ((t.get(f) or "").splitlines() for t in (a, b))
            print("\n".join(f"     {f}: {p[:200]!r} -> {q[:200]!r}" for p, q in zip(x, y) if p != q)[:900])
    return bad


if __name__ == "__main__":
    sys.exit(main())
