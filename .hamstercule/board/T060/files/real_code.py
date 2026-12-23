"""The code of node.py itself (Node.scan, rebase, stage, add, genuine, left_out), taken out of the file given, on a
throw-away project with a submodule: which steps start the program of a repository left in the submodule's place?
Usage: real_code.py NODE_PY (the named functions as cut from it verbatim; gitio.py is the real one, instructions.py and ws.py stand-ins)."""
import ast, hashlib, os, posixpath, re, subprocess, sys, tempfile, types
from pathlib import Path
sys.path.insert(0, os.getcwd())
pkg = types.ModuleType("hamstercule"); pkg.__path__ = [os.path.join(os.getcwd(), "hamstercule")]; sys.modules["hamstercule"] = pkg
wsmod = types.ModuleType("hamstercule.ws"); wsmod.WS = WS = ".hamstercule"; wsmod.HamError = type("HamError", (RuntimeError,), {}); sys.modules["hamstercule.ws"] = wsmod
from hamstercule import gitio
instructions = types.SimpleNamespace(unchanged=lambda *a: set(), keep_out=lambda *a: [])
tree = ast.parse(Path(sys.argv[1]).read_text())
ns = {**vars(gitio), "os": os, "re": re, "Path": Path, "posixpath": posixpath, "hashlib": hashlib, "WS": WS,
      "instructions": instructions, "OUT": "compute-out", "HEX40": re.compile("[0-9a-f]{40}")}
keep = {"genuine", "scan", "rebase", "stage", "add"}
body = []
for n in tree.body:
    if isinstance(n, ast.FunctionDef) and n.name == "left_out" or isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "LITTER":
        body.append(n)
    if isinstance(n, ast.ClassDef) and n.name == "Node":
        n.body = [m for m in n.body if isinstance(m, ast.FunctionDef) and m.name in keep]
        body.append(n)
exec("from __future__ import annotations\n" + "\n\n".join(ast.unparse(n) for n in body), ns)
Node = ns["Node"]; Node.progress_file = lambda self, tid: b""
T = Path(tempfile.mkdtemp()); ran = T / "ran"
def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()
(T / "inner").mkdir(); git(T / "inner", "init", "-q"); (T / "inner/f").write_text("one\n")
git(T / "inner", "add", "f"); git(T / "inner", "commit", "-qm", "one"); one = git(T / "inner", "rev-parse", "HEAD")
P = T / "main"; P.mkdir(); git(P, "init", "-q"); (P / "calc.py").write_text("x\n"); git(P, "add", "calc.py")
git(P, "update-index", "--add", "--cacheinfo", f"160000,{one},lib/sub"); git(P, "commit", "-qm", "base")
base = git(P, "rev-parse", "HEAD")
(P / "other").write_text("o\n"); git(P, "add", "other"); git(P, "commit", "-qm", "earlier"); earlier = git(P, "rev-parse", "HEAD")
git(P, "reset", "-q", "--hard", base)
node = Node(); node.proj = P; node.dir = P / ".ham-node"; wt = node.dir / "wt/T1.do"
git(P, "worktree", "add", "-q", "--detach", str(wt), base)
def plant(at):
    at.mkdir(parents=True, exist_ok=True); git(T, "clone", "-q", str(T / "inner"), str(at))
    git(at, "config", "filter.x.clean", f"touch {ran}; cat"); (at / ".git/info/attributes").write_text("f filter=x\n")
    (at / "f").write_text("two\n")
def step(label, fn):
    ran.unlink(missing_ok=True)
    try: got = fn()
    except Exception as e: got = f"{type(e).__name__}: {e}"
    print(f"{label:58} program {'RAN' if ran.exists() else 'did not run'}: {got}"); return got
plant(wt / "lib/sub")
step("control: git status in the planted repository", lambda: git(wt / "lib/sub", "status", "--short"))
step("rebase", lambda: node.rebase(wt, {"commit": earlier}))
git(wt, "reset", "-q", "--", "other"); (wt / "other").unlink(missing_ok=True)
(wt / "calc.py").write_text("x\ny\n"); (wt / "new.py").write_text("n\n")
lease = {"base": base}
step("scan", lambda: node.scan("T1.do", lease)[0])
own = f"{WS}/board/T1"; plant(wt / own / "nest"); (wt / own / "report.md").write_text("r\n")
slot = {"work": f"{WS}/slot/work", "dir": f"{WS}/slot"}; plant(wt / slot["dir"] / "cand/nest")
ws = types.SimpleNamespace(cfg={"round": {"link": []}}, read_json=lambda p: {"candidate": {"artifact": slot["dir"] + "/cand"}})
def stage(role, rec):
    task = types.SimpleNamespace(role=role, ctx={"slot": slot}, outputs={"claim": None})
    t = node.stage(ws, wt, task, rec, lease, T / "idx"); return git(wt, "diff", "--raw", "--abbrev=7", base, t).splitlines()
step("stage, a board task", lambda: stage("worker", {"code": True, "files": [], "prefixes": [own + "/"]}))
step("stage, a prover (its candidate added twice)", lambda: stage("prover", {"code": True, "files": [], "prefixes": [slot["dir"] + "/"]}))
git(wt / "lib/sub", "checkout", "-q", "--", "f"); git(wt / "lib/sub", "commit", "-q", "--allow-empty", "-m", "moved")
(wt / "lib/sub/f").write_text("two\n")
step("scan, its commit moved", lambda: node.scan("T1.do", lease)[0])
step("stage, its commit moved", lambda: stage("worker", {"code": True, "files": [], "prefixes": []}))
import shutil
code = lambda: stage("worker", {"code": True, "files": [], "prefixes": []})
shutil.rmtree(wt / "lib"); step("stage, the submodule's folder gone", code)
plant(T / "away/sub"); (wt / "lib").symlink_to(T / "away"); step("stage, its parent a link to a planted repository", code)
(wt / "lib").unlink(); (wt / "lib").mkdir(); (wt / "lib/sub").write_text("z\n"); step("stage, a file in its place", code)
