"""A compact code map of a worktree: its modules, their exact symbol lines, its tests and its long reference docs.

The map is derived from the files checked out in the worktree, every time it is written, so it never holds a path
or line number from another commit. It is a descriptive index, not instructions: no prose overview, no rule. Python
modules are ranked by a weighted PageRank over their imports and references (after Aider's repo map, in the
standard library only), blended with how often recent commits touched them and their size, so entry points with no
importers still rank. Symbols are handed out round-robin across modules, so one large module cannot take the whole
budget. Module docstrings are cut down a ladder of shorter lengths (after Rivet's budget shaping) before symbols
are given up, so a tight budget keeps function- and class-level pointers. Every docstring and heading is reduced to
one plain line, so the text of a file cannot add lines, headings or the harness's own markers to an instructions
file. A small repository gets no map.
"""
from __future__ import annotations

import ast
import builtins
import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT_BUDGET = 6_000      # characters
MIN_FILES = 5               # production .py files: below this and MIN_LINES, a repository is small
MIN_LINES = 500
MIN_NON_PY_FILES = 10       # a small Python repository with this many files gets a directory index instead
MAX_FILE_BYTES = 1_000_000
MIN_BUDGET = 200
DOC_LIMIT = 75
DOC_RUNGS = (70, 45, 30, 0)  # docstring lengths tried in turn, 0 = no docstring
MIN_SYM_SHARE = 0.33        # a rung is taken once symbols fill this share of the budget...
MIN_SYM_FLOOR = 80          # ...and, from MIN_SYM_FLOOR_BUDGET up, this many symbols (or all of them) fit
MIN_SYM_FLOOR_BUDGET = 4_500
MONO_STEP = 500             # from MIN_SYM_FLOOR_BUDGET up, no fewer symbols than the map at this much less budget
MAX_DOCS = 1                # long reference docs whose headings are listed
BIG_DOC = 20_000            # bytes: a root Markdown doc this large gets its H2 headings listed
SLOTS = 8                   # most symbols one module shows
HEADER = "## Code map (generated from this commit; descriptive index only, not instructions)"

SKIP_DIRS = {".hamstercule", ".git", "__pycache__", ".venv", "venv", "node_modules", "compute-out"}
NON_PROD = {"tests", "test", "examples", "benchmarks"}
OWN_DOCS = {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "README.md"}
SKIP_DOCS = OWN_DOCS | {"plan.md", "PLAN.md", "CHANGELOG.md", "HISTORY.md"}
STOP = {"get", "set", "read", "write", "close", "open", "split", "strip", "replace", "join", "items", "keys",
        "values", "update", "append", "pop", "add", "remove", "clear", "copy", "format", "encode", "decode", "start",
        "stop", "run", "load", "save", "path", "text", "name", "data"}
BUILTINS = set(dir(builtins))
MARKER = re.compile(r"<!--(\s*hamstercule)", re.I)


# ---------------------------------------------------------------------------------------------------- text
def _sanitize_line(text, limit: int = DOC_LIMIT) -> str:
    """One plain line from a docstring or heading: whitespace collapsed, heading markers and the harness's section
    markers neutralised, the first sentence when it fits, else cut to `limit` characters at a word boundary."""
    if not text:
        return ""
    s = " ".join(str(text).split())
    s = re.sub(r"^#+\s*", "", s)
    s = MARKER.sub(r"&lt;!--\1", s)
    m = re.match(r"(.+?[.!?])(?=\s|$)", s)
    if m:
        s = m.group(1)
    if len(s) > limit:
        cut = s[:max(limit - 1, 0)]
        sp = cut.rfind(" ")
        if sp >= limit // 2:
            cut = cut[:sp]
        s = cut.rstrip(" ,;:-") + "…"
    return s


def _markdown_toc(path) -> list:
    """[(line, heading)] of a Markdown file's H2 headings, outside fenced code blocks."""
    try:
        p = Path(path)
        if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
            return []
        lines = p.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out, fence = [], None
    for i, line in enumerate(lines, 1):
        s = line.lstrip()
        m = re.match(r"(`{3,}|~{3,})", s)
        if m:
            mark = m.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence) and not s[len(mark):].strip():
                fence = None
            continue
        if fence is None and line.startswith("## "):
            title = _sanitize_line(line[3:].strip().rstrip("#").strip(), DOC_LIMIT)
            if title:
                out.append((i, title))
    return out


# ---------------------------------------------------------------------------------------------------- files
def _safe(root: Path, rel: str) -> bool:
    parts = rel.split("/")
    if any(not p or p.startswith(".") or p in SKIP_DIRS for p in parts):
        return False
    p = root / rel
    try:
        if p.is_symlink() or not p.is_file():
            return False
        p.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def _tracked_files(wt) -> list:
    """The worktree's files as sorted relative paths: git's tracked files, or a walk where there is no git. Hidden
    and harness paths, links and anything outside the worktree are left out."""
    try:
        root = Path(wt).resolve()
        if not root.is_dir():
            return []
    except OSError:
        return []
    names = None
    if (root / ".git").exists():
        try:
            p = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, timeout=5)
            if p.returncode == 0:
                names = [n for n in p.stdout.decode("utf-8", "replace").split("\0") if n]
        except (OSError, subprocess.SubprocessError):
            names = None
    if names is None:
        names = []
        try:
            for d, dirs, files in os.walk(root, followlinks=False):
                dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS)
                rel = Path(d).relative_to(root)
                names.extend(str(rel / f).replace(os.sep, "/") if str(rel) != "." else f for f in files)
        except OSError:
            return []
    return sorted({n for n in names if _safe(root, n)})


def _split(files) -> tuple:
    """(production .py files, test files)."""
    py = [f for f in files if f.endswith(".py")]
    tests = [f for f in py if f.startswith("tests/")]
    prod = [f for f in py if not NON_PROD & set(f.split("/")[:-1])]
    if not prod:
        prod = [f for f in py if not {"tests", "test"} & set(f.split("/")[:-1])]
    return prod, tests


def _read(path: Path):
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _count_lines(text) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


# ---------------------------------------------------------------------------------------------------- parsing
def _dotted(f: str) -> str:
    parts = f[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _expr_name(node):
    """'a.b.c' for a chain of names and attributes, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _mul(ident: str, ndef: int) -> float:
    mul = 1.0
    if len(ident) >= 8 and ("_" in ident.strip("_") or (re.search(r"[a-z]", ident) and re.search(r"[A-Z]", ident))):
        mul *= 5.0
    if ndef > 5:
        mul *= 0.1
    return mul


def _parse_python(wt, files) -> tuple:
    """Parse production modules. Returns (modules, edges): modules[f] = {lines, raw_doc, doc, top: [(line, kind,
    name)], methods: [(line, 'Class.method')], class_methods: {class: public method count}}; edges = [(src, dst,
    weight, ident)], ident "" for an import. A bare name matches top-level definitions only; a bare attribute
    (`x.cfg`, owner not an imported module) matches only modules this file imports, so `ws.cfg` or `Path.unlink`
    do not hand rank to an unrelated `Hub.cfg` or `Node.unlink`."""
    root = Path(wt)
    modules, trees = {}, {}
    for f in files:
        text = _read(root / f)
        m = {"lines": _count_lines(text) if text is not None else 0, "raw_doc": "", "doc": "", "top": [],
             "methods": [], "class_methods": {}}
        modules[f] = m
        if text is None:
            continue
        try:
            tree = ast.parse(text, filename=f)
        except (SyntaxError, ValueError, RecursionError):
            continue
        trees[f] = tree
        try:
            m["raw_doc"] = ast.get_docstring(tree) or ""
            m["doc"] = _sanitize_line(m["raw_doc"], DOC_LIMIT)
        except (TypeError, ValueError):
            pass
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                m["top"].append((node.lineno, "def", node.name))
            elif isinstance(node, ast.ClassDef):
                m["top"].append((node.lineno, "class", node.name))
                if node.name.startswith("_"):
                    continue
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("_"):
                        m["methods"].append((item.lineno, f"{node.name}.{item.name}"))
                        m["class_methods"][node.name] = m["class_methods"].get(node.name, 0) + 1

    by_dot = {_dotted(f): f for f in modules}
    stems = defaultdict(list)
    for f in modules:
        stems[Path(f).stem if Path(f).stem != "__init__" else Path(f).parent.name].append(f)

    def resolve(name):
        if not name:
            return None
        if name in by_dot:
            return by_dot[name]
        hits = [f for d, f in by_dot.items() if d.endswith("." + name)]
        if len(hits) == 1:
            return hits[0]
        cands = stems.get(name.rsplit(".", 1)[-1], [])
        return cands[0] if len(cands) == 1 else None

    defines_top = defaultdict(set)      # identifier -> files that define it at top level
    defines_method = defaultdict(set)   # method name -> files with a public class that defines it
    for f, m in modules.items():
        for _, _, name in m["top"]:
            defines_top[name].add(f)
        for _, qual in m["methods"]:
            defines_method[qual.split(".", 1)[1]].add(f)

    edges = []
    for f, tree in trees.items():
        pkg = _dotted(f) if f.endswith("__init__.py") else _dotted(f).rpartition(".")[0]
        alias_map, sym_map, imported = {}, {}, set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    dst = resolve(a.name)
                    if dst:
                        imported.add(dst)
                        alias_map[a.asname or a.name] = dst
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    up = pkg.split(".") if pkg else []
                    up = up[:max(0, len(up) - (node.level - 1))] if node.level > 1 else up
                    base = ".".join(up + ([node.module] if node.module else []))
                    exact = by_dot.get(base) if base else None
                else:
                    base = node.module or ""
                    exact = resolve(base)
                if exact:
                    imported.add(exact)
                for a in node.names:
                    if a.name == "*":
                        continue
                    sub = by_dot.get(f"{base}.{a.name}" if base else a.name)
                    if sub is None and not node.level:
                        sub = by_dot.get(f"{node.module}.{a.name}") if node.module else None
                    if sub:
                        imported.add(sub)
                        alias_map[a.asname or a.name] = sub
                    elif exact:
                        sym_map[a.asname or a.name] = (exact, a.name)
        for dst in imported:
            if dst != f:
                edges.append((f, dst, 2.0, ""))
        qual, bare_name, bare_attr = Counter(), Counter(), Counter()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                owner = _expr_name(node.value)
                if owner in alias_map:
                    qual[(alias_map[owner], node.attr)] += 1
                else:
                    bare_attr[node.attr] += 1
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in sym_map:
                    qual[sym_map[node.id]] += 1
                else:
                    bare_name[node.id] += 1
        for (dst, ident), n in qual.items():
            if dst != f and not ident.startswith("_"):
                ndef = len(defines_top.get(ident, set()) | defines_method.get(ident, set()))
                edges.append((f, dst, 2.0 * _mul(ident, ndef) * math.sqrt(n), ident))
        for ident, n in bare_name.items():
            if ident.startswith("_") or ident in BUILTINS or ident in STOP or ident not in defines_top:
                continue
            w = _mul(ident, len(defines_top[ident])) * math.sqrt(n)
            for dst in defines_top[ident]:
                if dst != f:
                    edges.append((f, dst, w, ident))
        for ident, n in bare_attr.items():
            if ident.startswith("_") or ident in BUILTINS or ident in STOP:
                continue
            if ident in defines_top:
                w = 0.7 * _mul(ident, len(defines_top[ident])) * math.sqrt(n)
                for dst in defines_top[ident]:
                    if dst != f and dst in imported:
                        edges.append((f, dst, w, ident))
            if ident in defines_method and len(ident) >= 5:
                w = 0.5 * _mul(ident, len(defines_method[ident])) * math.sqrt(n)
                for dst in defines_method[ident]:
                    if dst != f and dst in imported:
                        edges.append((f, dst, w, ident))
    return modules, edges


# ---------------------------------------------------------------------------------------------------- ranking
def _rank(nodes, edges, iterations: int = 30, damping: float = 0.85) -> tuple:
    """Weighted PageRank: ({file: rank}, {(file, ident): rank that file's references hand to ident})."""
    nodes = sorted(nodes)
    n = len(nodes)
    if not n:
        return {}, {}
    out_w = defaultdict(float)
    incoming = defaultdict(list)
    for src, dst, w, _ in edges:
        out_w[src] += w
        incoming[dst].append((src, w))
    rank = {x: 1.0 / n for x in nodes}
    for _ in range(iterations):
        dangling = sum(rank[x] for x in nodes if out_w.get(x, 0.0) <= 0)
        new = {}
        for x in nodes:
            s = sum(rank.get(src, 0.0) * w / out_w[src] for src, w in incoming.get(x, ()) if out_w[src] > 0)
            new[x] = (1 - damping) / n + damping * (s + dangling / n)
        rank = new
    sym = defaultdict(float)
    for src, dst, w, ident in edges:
        if ident and out_w[src] > 0:
            sym[(dst, ident)] += rank.get(src, 0.0) * w / out_w[src]
    return rank, dict(sym)


def _git_churn(wt, n: int = 100) -> Counter:
    """How many of the last `n` commits touched each file; empty where git cannot tell."""
    try:
        sh = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=wt, capture_output=True, text=True,
                            timeout=5)
        if sh.returncode or sh.stdout.strip() == "true":
            return Counter()
        p = subprocess.run(["git", "log", "-n", str(n), "--name-only", "--pretty=format:"], cwd=wt,
                           capture_output=True, text=True, timeout=5)
        if p.returncode:
            return Counter()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return Counter()
    return Counter(line.strip() for line in p.stdout.splitlines() if line.strip())


def _order(modules, rank, churn) -> list:
    prod = list(modules)

    def norm(vals):
        top = max((v for v in vals.values() if v > 0), default=0)
        return {k: (v / top if top else 0.0) for k, v in vals.items()}
    pr = norm({f: rank.get(f, 0.0) for f in prod})
    ch = norm({f: float(churn.get(f, 0)) for f in prod})
    ln = norm({f: float(modules[f]["lines"]) for f in prod})
    score = {f: 0.45 * pr[f] + 0.40 * ch[f] + 0.15 * ln[f] for f in prod}
    return sorted(prod, key=lambda f: (-score[f], f))


def _symbols(modules, sym_rank) -> dict:
    """{file: [(line, label)]} best first, capped by the module's size. A public class scores at least as high as
    its best method, plus a boost (larger for a class of three or more public methods), so container classes come
    before single methods; `main` and `cmd_*` get a small boost, so an entry point nothing imports still shows its
    handlers rather than its first helpers."""
    out = {}
    for f, m in modules.items():
        cap = 0 if m["lines"] < 50 else 4 if m["lines"] < 300 else SLOTS
        best = defaultdict(float)
        for _, qual in m["methods"]:
            cname, mname = qual.split(".", 1)
            best[cname] = max(best[cname], sym_rank.get((f, mname), 0.0))
        nmeth = m.get("class_methods", {})
        cands = []
        for ln, kind, name in m["top"]:
            if name.startswith("_"):
                continue
            r = sym_rank.get((f, name), 0.0)
            if kind == "class":
                r = max(r, best.get(name, 0.0)) + (0.05 if nmeth.get(name, 0) >= 3 else 0.005)
            elif name == "main":
                r += 0.02
            elif name.startswith("cmd_"):
                r += 0.01
            cands.append((ln, kind, name, r))
        cands += [(ln, "method", qual, sym_rank.get((f, qual.split(".", 1)[1]), 0.0)) for ln, qual in m["methods"]]
        cands.sort(key=lambda c: (-c[3], c[0]))
        out[f] = [(ln, f"class {name}" if kind == "class" else name) for ln, kind, name, _ in cands[:cap]]
    return out


# ---------------------------------------------------------------------------------------------------- rendering
def _docs(root: Path, files) -> list:
    """[(name, toc)] of at most MAX_DOCS of the root's large reference docs, INFO.md first; the harness's own
    instruction files, plans and changelogs are left out."""
    big = []
    for f in files:
        if "/" in f or not f.endswith(".md") or f in SKIP_DOCS:
            continue
        try:
            if (root / f).stat().st_size > BIG_DOC:
                big.append(f)
        except OSError:
            continue
    big.sort(key=lambda f: (f != "INFO.md", f))
    return [(f, toc) for f in big if (toc := _markdown_toc(root / f))][:MAX_DOCS]


def _toc_lines(docs) -> list:
    out = []
    for name, toc in docs:
        out += ["", f"### `{name}` sections", "; ".join(f"{t} (:{ln})" for ln, t in toc)]
    return out


def _fit(variants, budget):
    for v in variants:
        if len(v) <= budget:
            return v
    return ""


def _index(root: Path, files, docs, budget) -> str:
    """The directory index of a repository with little Python: top-level directories and their file counts."""
    dirs = Counter(f.split("/", 1)[0] for f in files if "/" in f)
    top = sorted(f for f in files if "/" not in f)
    rows = [f"- `{d}/` ({n} files)" for d, n in sorted(dirs.items(), key=lambda x: (-x[1], x[0]))]
    if top:
        rows.append("- root: " + ", ".join(f"`{f}`" for f in top))
    toc = _toc_lines(docs)

    def render(k, with_toc):
        body = rows[:k] + ([f"- … and {len(rows) - k} more"] if k < len(rows) else [])
        return "\n".join([HEADER, ""] + body + (toc if with_toc else []))
    for with_toc in ((True, False) if toc else (False,)):
        for k in range(len(rows), -1, -1):
            text = render(k, with_toc)
            if len(text) <= budget:
                return text
    return ""


def build(wt, budget: int = DEFAULT_BUDGET) -> str:
    """The code map of the worktree `wt`, at most `budget` characters, or "" for a small repository."""
    if budget < MIN_BUDGET:
        return ""
    try:
        root = Path(wt).resolve()
        if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
            return ""
    except OSError:
        return ""
    files = _tracked_files(root)
    if not files:
        return ""
    prod, tests = _split(files)
    if len(prod) < MIN_FILES:
        total = 0
        for f in prod:
            text = _read(root / f)
            total += _count_lines(text) if text else 0
        if total < MIN_LINES:
            if len(files) >= MIN_NON_PY_FILES:
                return _index(root, files, _docs(root, files), budget)
            return ""
    modules, edges = _parse_python(root, prod)
    rank, sym_rank = _rank(modules, edges)
    order = _order(modules, rank, _git_churn(root))
    per_mod = _symbols(modules, sym_rank)
    schedule = [(f, per_mod[f][k]) for k in range(SLOTS) for f in order if k < len(per_mod[f])]
    stems = list(dict.fromkeys(Path(f).stem for f in tests))
    docs = _docs(root, files)

    def render(n, doc_limit=DOC_RUNGS[0], with_tests=True, ndocs=None, keep=None):
        chosen = defaultdict(list)
        for f, sym in schedule[:n]:
            chosen[f].append(sym)
        mods = order if keep is None else order[:keep]
        out = [HEADER, ""]
        for f in mods:
            m = modules[f]
            doc = _sanitize_line(m["raw_doc"], doc_limit) if doc_limit > 0 else ""
            out.append(f"- `{f}` ({m['lines']}L)" + (f" — {doc}" if doc else ""))
            if chosen[f]:
                out.append("  " + ", ".join(f"{label}:{ln}" for ln, label in sorted(chosen[f])))
        if keep is not None and keep < len(order):
            out.append(f"- … and {len(order) - keep} more modules")
        if with_tests and stems:
            out += ["", "### Tests (`tests/`)", ", ".join(f"`{s}`" for s in stems)]
        out += _toc_lines(docs if ndocs is None else docs[:ndocs])
        return "\n".join(out)

    def most(kw, budget=budget):
        """(symbols, text, chars the symbols take) with the most symbols that fit, or None if none fits."""
        base = render(0, **kw)
        if len(base) > budget:
            return None
        lo, hi = 0, len(schedule)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(render(mid, **kw)) <= budget:
                lo = mid
            else:
                hi = mid - 1
        text = render(lo, **kw)
        return lo, text, len(text) - len(base)

    def ladder(budget):
        """(text, symbols shown) at `budget`, or None if not even bare symbols fit.

        Docstrings go down the ladder until symbols get their share of the budget (and, at a budget that can hold
        them, at least MIN_SYM_FLOOR of them); dropping docstrings altogether is the last rung. From
        MIN_SYM_FLOOR_BUDGET up, a rung must also show as many symbols as the map at MONO_STEP less budget, so a
        larger budget never shows fewer symbols than one MONO_STEP smaller (the bare rung always can, since it
        shows at least as many as any rung did there)."""
        floor = min(len(schedule), MIN_SYM_FLOOR)
        if budget - MONO_STEP >= MIN_SYM_FLOOR_BUDGET:
            prev = ladder(budget - MONO_STEP)
            if prev is not None:
                floor = max(floor, prev[1])
        for dl in DOC_RUNGS:
            got = most(dict(doc_limit=dl), budget)
            if got is None:
                continue
            n, text, sym_chars = got
            if n >= len(schedule) or dl == 0 or (sym_chars >= MIN_SYM_SHARE * budget
                                                 and (budget < MIN_SYM_FLOOR_BUDGET or n >= floor)):
                return text, n
        return None

    got = ladder(budget)
    if got is not None:
        return got[0]
    for kw in (dict(doc_limit=0, ndocs=0), dict(doc_limit=0, ndocs=0, with_tests=False)):
        got = most(kw)
        if got is not None:
            return got[1]
    kw = dict(doc_limit=0, ndocs=0, with_tests=False)
    lo, hi = 0, len(order)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(render(0, keep=mid, **kw)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return _fit([render(0, keep=lo, **kw)], budget)
