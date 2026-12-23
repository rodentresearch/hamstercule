"""The fuzzer again, on the copy with both proposed fixes: what is still let in? Where the first try stopped is shown too."""
import sys
sys.path.insert(0, ".")

import ast
import pathlib
import subprocess
import tempfile
import traceback

HERE = ".hamstercule/board/T010/files/review_a"
src = pathlib.Path(HERE, "fixed.py").read_text(encoding="utf-8")
tree = ast.parse(src)
tree.body = [n for n in tree.body if not isinstance(n, ast.For)]        # its definitions, without its runs
names = {}
exec(compile(tree, "fixed.py", "exec"), names)

try:
    10 ** 400 + 0.5
except OverflowError as e:
    print("the message of the first try comes from adding a float to 10 ** 400:", repr(e))
    del e

with tempfile.TemporaryDirectory() as d:
    root = pathlib.Path(d)
    names["patched"](root, names["LOAD"] + names["MIGRATE"])
    p = subprocess.run([sys.executable, f"{HERE}/fuzz.py", "32"], cwd=root, capture_output=True, text=True, timeout=100)
    print("exit", p.returncode, p.stderr[-3000:])
    head, *parts = p.stdout.split("\n== ")
    print(head)
    for part in parts:
        print("==", part[:1700])
