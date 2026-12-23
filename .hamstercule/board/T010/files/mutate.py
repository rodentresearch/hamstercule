"""How much of a module do its tests pin down? Change it in one place at a time and name the changes no test notices.

    python3 mutate.py MODULE.py TEST.py [-j 8]

Both are copied into a directory of their own, laid out as in the repository, for each change."""
import argparse, ast, copy, os, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SWAP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
        ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In,
        ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult, ast.Pow: ast.Mult, ast.Mod: ast.Mult,
        ast.And: ast.Or, ast.Or: ast.And}


def changes(tree):
    """(line, what, function that makes the change in a copy of the tree) for each place that can change."""
    nodes = list(ast.walk(tree))
    skip = {id(n) for a in nodes for field in ("annotation", "returns") if getattr(a, field, None)
            for n in ast.walk(getattr(a, field))}
    for k, n in enumerate(nodes):
        if id(n) in skip:
            continue
        line = getattr(n, "lineno", 0)
        if isinstance(n, ast.Compare):
            for j, op in enumerate(n.ops):
                yield line, f"{type(op).__name__} -> {SWAP[type(op)].__name__} in {ast.unparse(n)}", \
                    lambda c, j=j, op=op: c.ops.__setitem__(j, SWAP[type(op)]()), k
        elif isinstance(n, (ast.BinOp, ast.BoolOp)) and type(n.op) in SWAP:
            yield line, f"{type(n.op).__name__} -> {SWAP[type(n.op)].__name__} in {ast.unparse(n)}", \
                lambda c, op=n.op: setattr(c, "op", SWAP[type(op)]()), k
            if isinstance(n, ast.BoolOp):
                for j, e in enumerate(n.values):
                    yield e.lineno, f"left out of the {type(n.op).__name__}: {ast.unparse(e)}", \
                        lambda c, j=j, all_=isinstance(n.op, ast.And): c.values.__setitem__(j, ast.Constant(all_)), k
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            yield line, f"not dropped in {ast.unparse(n)}", lambda c: (setattr(c, "op", ast.UAdd()),
                                                                      setattr(c, "operand", ast.Call(ast.Name("bool", ast.Load()), [c.operand], []))), k
        elif isinstance(n, ast.Constant) and type(n.value) in (int, float):
            yield line, f"{n.value} -> {n.value + 1}", lambda c: setattr(c, "value", c.value + 1), k
        elif isinstance(n, ast.Constant) and type(n.value) is bool:
            yield line, f"{n.value} -> {not n.value}", lambda c: setattr(c, "value", not c.value), k
        elif isinstance(n, ast.IfExp):
            yield line, f"the branches swapped in {ast.unparse(n)}", \
                lambda c: (lambda a, b: (setattr(c, "body", b), setattr(c, "orelse", a)))(c.body, c.orelse), k
        elif isinstance(n, ast.If):
            yield line, f"if {ast.unparse(n.test)} -> never", lambda c: setattr(c, "test", ast.Constant(False)), k
            yield line, f"if {ast.unparse(n.test)} -> always", lambda c: setattr(c, "test", ast.Constant(True)), k
        elif isinstance(n, ast.For) and isinstance(n.iter, ast.Tuple):
            for j, e in enumerate(n.iter.elts):
                yield e.lineno, f"dropped from the loop: {ast.unparse(e)}", lambda c, j=j: c.iter.elts.pop(j), k
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
            yield line, f"dropped: {ast.unparse(n)}", lambda c: setattr(c, "value", ast.Constant(None)), k
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("min", "max"):
            yield line, f"min <-> max in {ast.unparse(n)}", \
                lambda c: setattr(c.func, "id", {"min": "max", "max": "min"}[c.func.id]), k
        elif isinstance(n, (ast.Assign, ast.AugAssign)) and not isinstance(getattr(n, "target", n), ast.Name) and \
                isinstance(n.targets[0] if isinstance(n, ast.Assign) else n.target, (ast.Attribute, ast.Subscript)):
            yield line, f"dropped: {ast.unparse(n)}", \
                lambda c: setattr(c, "value", ast.Constant(0)) if isinstance(c, ast.AugAssign) else \
                setattr(c, "targets", [ast.Name("_dropped", ast.Store())]), k
        elif isinstance(n, ast.comprehension) and n.ifs:
            yield getattr(n.ifs[0], "lineno", 0), f"filter dropped: {ast.unparse(n.ifs[0])}", lambda c: setattr(c, "ifs", []), k


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("module", type=Path), ap.add_argument("test", type=Path), ap.add_argument("-j", type=int, default=8), ap.add_argument("--part", default="0/1")
    a = ap.parse_args()
    source, tree = a.module.read_text(), ast.parse(a.module.read_text())
    part, parts = map(int, a.part.split("/"))
    todo = [None, *list(changes(tree))[part::parts]]

    def run(change):
        """None: noticed; else what the change was."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "hamstercule").mkdir(), (root / "tests").mkdir()
            (root / "hamstercule/__init__.py").write_text("")
            shutil.copy(a.test, root / "tests/test_islands.py")
            if change:
                line, what, make, k = change
                mutant = copy.deepcopy(tree)
                make(list(ast.walk(mutant))[k])
                text = ast.unparse(ast.fix_missing_locations(mutant))
            else:
                text = source
            (root / "hamstercule/islands.py").write_text(text)
            try:
                p = subprocess.run([sys.executable, "-m", "unittest", "-f", "tests/test_islands.py"], cwd=root,
                                   capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                ok = p.returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
        if change is None and not ok:
            print(p.stderr[-3000:]); raise SystemExit("the tests fail without a change")
        return (change[0], change[1]) if ok and change else None

    t = time.time()
    run(None)
    with ThreadPoolExecutor(a.j) as pool:
        left = [x for x in pool.map(run, todo[1:]) if x]
    lines = source.splitlines()
    print(f"{len(todo) - 1} changes, {len(left)} not noticed, {time.time() - t:.0f} s")
    for line, what in sorted(left):
        print(f"  {line}: {what[:170]}\n        {lines[line - 1].strip()[:150] if line else ''}")


main()
