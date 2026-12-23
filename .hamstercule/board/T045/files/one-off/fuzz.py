"""Cut.write against an independent reference, over random pairs of odd artifacts."""
import sys
sys.path.insert(0, ".")
import collections
import json
import os
import random
import re
import shutil
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

from hamstercule import ablation, engine
from hamstercule.ws import DEFAULTS

ablation.LARGE = 3000
NAMES = ["a.py", "b.txt", "data 1.txt", "\u00fcn\u00ef.md", "ctrl\x01\n.txt", "d/sub/x.py", "d/y.bin", "d", "e/f/g/h.txt", "e/f",
         "-dash", os.fsdecode(b"caf\xe9.txt"), "k/__pycache__/z.pyc", "__pycache__/q.pyc", ".hidden", "big.txt", "big.bin", "s",
         "s/big2.bin", "m/one.txt", "m/two.txt", "run.sh"]
PY = ["import os\n", "import sys\n", "x = 1\n", "y = 2\n", "def f():\n    return 1\n", "def g(a):\n    return a\n",
      "class C:\n    def m(self):\n        return 0\n", "# note\n", "\n", "z = [1,\n     2]\n", "def broken(:\n"]


def text(rng, name):
    kind = rng.random()
    if name.startswith("big") or "big2" in name:
        return bytes(rng.randrange(97, 110) for _ in range(rng.choice([10, 3500, 4000])))
    if name.endswith(".pyc"):
        return bytes(rng.randrange(256) for _ in range(20))
    if name.endswith(".py"):
        out = "".join(rng.choice(PY[:-1] if rng.random() < 0.93 else PY) for _ in range(rng.randrange(0, 12)))
    elif kind < 0.1:
        return b""
    elif kind < 0.2:
        return bytes(rng.randrange(256) for _ in range(30))
    else:
        out = "".join(rng.choice("abcdefgh") + "\n" for _ in range(rng.randrange(1, 25)))
    if rng.random() < 0.25:
        out = out.replace("\n", "\r\n")
    elif rng.random() < 0.1:
        out = out.replace("\n", "\r", 2)
    if rng.random() < 0.3:
        out = out.rstrip("\r\n")
    raw = out.encode()
    return b"\xef\xbb\xbf" + raw if rng.random() < 0.05 else raw


def change(rng, raw, name):
    if rng.random() < 0.2:
        return text(rng, name)
    ls = raw.splitlines(True)
    for _ in range(rng.randrange(1, 5)):
        i = rng.randrange(len(ls) + 1)
        ls[i:i + rng.choice([0, 0, 1, 2])] = [x.encode() for x in rng.choices(PY[:-1] if name.endswith(".py") else ["new\n", "a\n", "b\n", "\n"], k=rng.choice([0, 1, 2]))]
    return b"".join(ls)


def fits(tree, name):
    parts = name.split("/")
    return not any("/".join(parts[:n]) in tree for n in range(1, len(parts))) and not any(k.startswith(name + "/") for k in tree)


def lay(at, tree):
    at.mkdir(parents=True)
    for n, (raw, mode) in tree.items():
        (at / n).parent.mkdir(parents=True, exist_ok=True)
        (at / n).write_bytes(raw)
        (at / n).chmod(mode)


def read(at):
    return {p.relative_to(at).as_posix(): (p.read_bytes(), p.stat().st_mode & 0o7777) for p in at.rglob("*") if p.is_file()}


def splice(old, edits):         # written apart from ablation._splice: from the bottom up, then the line ends
    ls = re.findall(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", old)
    assert b"".join(ls) == old
    parts = [[x] for x in ls] + [[]]
    for e in sorted(edits, key=lambda e: (e.old_lo, e.new_lo), reverse=True):
        for i in range(e.old_lo, e.old_hi):
            parts[i] = []
        parts[e.old_lo] = [e.new] + parts[e.old_lo]
    flat = [x for p in parts for x in p if x]
    eol = b"\r\n" if b"\r\n" in old else b"\n"
    return b"".join(x if i == len(flat) - 1 or x[-1:] in b"\r\n" else x + eol for i, x in enumerate(flat))


seen, bad = collections.Counter(), []
tmp = Path(tempfile.mkdtemp())
shard = int(sys.argv[1])
if shard:
    engine.decompose = ablation.decompose_diff
t_end, seed = time.time() + 45, shard * 1000000
while time.time() < t_end:
    seed += 1
    rng = random.Random(seed)
    old, new = {}, {}
    for n in rng.sample(NAMES, rng.randrange(2, 9)):
        if fits(old, n):
            old[n] = (text(rng, n), rng.choice([0o644, 0o644, 0o755, 0o600]))
    for n, (raw, mode) in old.items():
        r = rng.random()
        if r < 0.3:
            new[n] = (raw, mode)
        elif r < 0.8:
            new[n] = (change(rng, raw, n), rng.choice([mode, 0o755, 0o644]))
    for n in rng.sample(NAMES, rng.randrange(0, 5)):
        if n not in new and fits(new, n):
            new[n] = (text(rng, n), rng.choice([0o644, 0o755]))
    if not old or not new:
        continue
    A, B = tmp / f"{seed}" / "old", tmp / f"{seed}" / "new"
    lay(A, old), lay(B, new)
    cfg = {**DEFAULTS["ablation"], "granularity": rng.choice(["semantic", "hunk", "file"]), "max_blocks": rng.choice([1, 2, 3, 8, 8, 64])}
    ws = SimpleNamespace(cfg={"ablation": cfg}, abs=Path)
    clean = lambda tree: {n: v for n, v in tree.items() if "__pycache__" not in n}
    o, w = clean(old), clean(new)
    try:
        sealed = [engine.seal(engine.digests(A, B.name)), engine.seal(engine.digests(B))]
        cut = engine.cut_up(ws, {"champion": {"stored": str(A)}, "artifacts": sealed}, {"artifact": str(B)})
        for b in cut.blocks:
            json.dumps(cut.name(b), ensure_ascii=False).encode()
        ids, fixed = [b.id for b in cut.blocks], [b.id for b in cut.blocks if b.status != "ablatable"]
        free = [i for i in ids if i not in fixed]
        want = [set(ids), set()] + [set(ids) - {i} for i in free] + [set(fixed) | set(rng.sample(free, rng.randrange(len(free) + 1))) for _ in range(3)]
        for k, keep in enumerate(want):
            seen["variants"] += 1
            dst = tmp / f"{seed}" / f"v{k}" / "new"
            cut.write(ablation.reconstruct(cut.old, cut.blocks, keep), dst)
            got, exp = read(dst), {}
            for n in {*o, *w}:
                mine = [b for b in cut.blocks if b.path == n]
                kept = [b for b in mine if b.id in keep]
                if not mine:                                    # the same content on both sides
                    exp[n] = w[n]
                elif len(kept) == len(mine):
                    if n in w:
                        exp[n] = w[n]
                elif not kept:
                    if n in o:
                        exp[n] = o[n]
                else:
                    exp[n] = (splice(o[n][0], [e for b in kept for e in b.edits]), w[n][1])
            if got != exp:
                d = {n: (got.get(n), exp.get(n)) for n in {*got, *exp} if got.get(n) != exp.get(n)}
                bad.append((seed, sorted(keep), d))
                seen["WRONG"] += 1
            dirs = {p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_dir()}
            need = {"/".join(n.split("/")[:i]) for n in exp for i in range(1, n.count("/") + 1)}
            if dirs - need:
                seen["folders left over"] += 1
        seen["pairs"] += 1
        for b in cut.blocks:
            seen[b.kind + ("" if b.status == "ablatable" else " (kept untried)")] += 1
    except Exception as x:
        seen[f"raised {type(x).__name__}"] += 1
        if seen[f"raised {type(x).__name__}"] <= 2:
            print("seed", seed, "old", {n: len(v[0]) for n, v in old.items()}, "new", {n: len(v[0]) for n, v in new.items()})
            traceback.print_exc(limit=-2)
    shutil.rmtree(tmp / f"{seed}", ignore_errors=True)
print(dict(seen))
for x in bad[:4]:
    print(x)
