"""A task's seed: for a task text, the files it most likely needs, with defs and line numbers, and the notes earlier
tasks on those files left behind. Model-free and stdlib only (T053's recommendation, ported from its seed_eval.py).

Files are ranked by reciprocal rank fusion (k=10) of three lists: files the text names (by path, or by an identifier
they define; weight 2), whole-file BM25 of the text over the tree (weight 1), and the files changed by the most
similar earlier tasks (weight 1). Files named by path then get an additive prior on top of the fused score (Rivet's
code-mention prior, arXiv:2610.34967 section 3.2): more for a file the title names, decaying with its place among the
named files. A task that names no file fuses a fourth list instead, BM25 over each module's docstring and top-level
terms, and weighs history more (T072's measurement). Measure it on landed tasks with

    python3 -m hamstercule.seed replay --repo REPO_OR_BUNDLE --board DIR [--out FILE.json] [--pack BYTES]
        [--after SHA] [--select NAME]

Off by default (`[board] seed_pack = 0`), a seed can also carry a function-level evidence pack: the code of the symbols
the task names first, then of its best word matches, each whole when it is at most 80 lines and else its signature
(Rivet's representation ladder, arXiv:2610.34967 section 3.4; T099's measurement). `replay --pack` scores it offline.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from . import gitio
from .messages import FENCE, label, said

MAIN = "refs/heads/ham/main"        # board.MAIN; board imports this module, so it is not imported here
TEXT_EXT = {".py", ".md", ".toml", ".sh", ".service", ".yml", ".json", ".html", ".js", ".css", ".txt"}
SKIP = (".hamstercule/", "compute-out/")
MAX_BYTES = 200_000
K = 10                              # RRF constant
WEIGHTS = [2, 1, 1]                 # mentions, whole-file BM25, history
PROSE_WEIGHTS = [2.0, 1.0, 1.5, 0.5]    # the same, plus module-summary BM25, when the task names no file by path
PRIOR_TITLE = 0.25                  # added to the fused score of a file the title names by path
PRIOR_BODY = 0.14                   # ... or only the body names
PRIOR_DECAY = 0.5                   # the prior of the rk-th named file is divided by 1 + PRIOR_DECAY * rk
MODULE_SYMS = ("<module>", "<top>", "<file>")
NOTE_CHARS = 240
ANCHORS_MAX = 5                     # anchor lines kept per earlier task (a report's `## Anchors`)
ANCHOR_CHARS = 160                  # each anchor line, on one line, cut to this
ANCHOR = re.compile(r"^\s*(?:[-*+]\s+)?`?(DID|WHERE|VERIFY)\b`?\s*:?\s*(.*\S)")
DEFAULT_PACK_BUDGET = 6000          # bytes of the `## Code to start from` section, when [board] seed_pack turns it on
PACK_CAP_LINES = 80                 # a longer symbol is packed as its signature
PACK_NAMED_MAX = 6                  # symbols the task text names, packed before the word-match order
PACK_CUT = 72                       # replay: tasks after T072 are the held-out slice
PACK_HEADER = ("## Code to start from\n\nCut from ham/main at {head} by word match, not checked; line numbers are where "
               "the code was then.")

# --------------------------------------------------------------------------- words

STOP = set("""a an the and or of to in on for is are be by it its as at with from that this these those not no
was were will would can could should may might do does did done has have had i we you he she they them our your
their there here what which who when where how than then so if else but into out over up down all any each one
two more most some such only own same very just also new old use used using via per like make made get got set
def self cls return none true false import class pass raise try except finally while lambda yield with global
str int dict list bool len print args kwargs f t e x n p d s r k v i j ok""".split())
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PARTS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[A-Z]+|\d+")


def words(text):
    """Lower-case terms: every identifier whole, and its snake/camel parts."""
    out = []
    for w in WORD.findall(text):
        low = w.lower().strip("_")
        if not low:
            continue
        parts = [p.lower() for p in PARTS.findall(w.replace("_", " "))]
        if low not in STOP and len(low) > 1:
            out.append(low)
        if len(parts) > 1:
            out += [p for p in parts if p not in STOP and len(p) > 1 and p != low]
    return out


class BM25:
    def __init__(self, docs, k1=1.2, b=0.75):
        self.bags = [Counter(d) for d in docs]
        self.len = [sum(b_.values()) for b_ in self.bags]
        self.avg = (sum(self.len) / len(self.len)) if self.len else 1
        self.df = Counter(w for b_ in self.bags for w in b_)
        self.n, self.k1, self.b = len(docs), k1, b

    def idf(self, w):
        return math.log(1 + (self.n - self.df[w] + 0.5) / (self.df[w] + 0.5))

    def scores(self, query):
        q = [(w, self.idf(w)) for w in set(query) if self.df[w]]
        res = []
        for bag, ln in zip(self.bags, self.len):
            s = 0.0
            for w, idf in q:
                tf = bag.get(w)
                if tf:
                    s += idf * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * ln / (self.avg or 1)))
            res.append(s)
        return res

# --------------------------------------------------------------------------- symbols


def _sym(q, line, end, terms):
    return {"q": q, "line": line, "end": end, "terms": terms}


def py_symbols(path, text):
    """One symbol per def/class (name x3, docstring x2, body identifiers and strings, path), plus <module>."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [_sym("<module>", 1, text.count("\n") + 1, words(path) + words(text))]
    syms = []

    def body_terms(node):
        t = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                t.append(sub.id)
            elif isinstance(sub, ast.Attribute):
                t.append(sub.attr)
            elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                t.append(sub.value)
            elif isinstance(sub, ast.arg):
                t.append(sub.arg)
        return words(" ".join(t))

    def visit(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}{ch.name}"
                doc = ast.get_docstring(ch) or ""
                syms.append(_sym(q, ch.lineno, ch.end_lineno or ch.lineno,
                                 words(ch.name) * 3 + words(prefix.replace(".", " ")) + words(doc) * 2
                                 + body_terms(ch) + words(path)))
                visit(ch, q + ".")
    try:
        visit(tree, "")
    except RecursionError:
        pass
    t = words(path) * 3 + words(ast.get_docstring(tree) or "") * 2
    for n in tree.body:
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            t += body_terms(n)
    syms.append(_sym("<module>", 1, 1, t))
    return syms


def md_symbols(path, text):
    """Markdown: one symbol per heading section. Any other text file: one symbol for the whole file."""
    lines = text.splitlines()
    heads = [i for i, l in enumerate(lines) if path.endswith(".md") and re.match(r"#{1,4} ", l)]
    if not heads:
        return [_sym("<file>", 1, max(1, len(lines)), words(path) * 3 + words(text))]
    out = []
    if heads[0] > 0:
        out.append(_sym("<top>", 1, heads[0], words(path) * 3 + words("\n".join(lines[:heads[0]]))))
    for a, b in zip(heads, heads[1:] + [len(lines)]):
        title = lines[a].lstrip("#").strip()
        out.append(_sym(title[:60], a + 1, b, words(title) * 3 + words(path) + words("\n".join(lines[a:b]))))
    return out


def _python_script(text):
    return text.startswith("#!") and "python" in text.split("\n", 1)[0]


def symbols(path, text):
    if path.endswith(".py") or (path.startswith("bin/") and _python_script(text)):
        return py_symbols(path, text)
    return md_symbols(path, text)

# --------------------------------------------------------------------------- index

_BLOBS: dict = {}       # (blob sha, path) -> symbols
_TREES: dict = {}       # (repo, commit or tree sha) -> {path: symbols}


def _kept(path):
    if path.startswith(SKIP):
        return False
    return Path(path).suffix in TEXT_EXT or path.startswith("bin/")


def index(repo, sha, cache=None) -> dict:
    """{path: [{"q", "line", "end", "terms"}]} for the text files of the tree at `sha`, read without a checkout.
    `cache` is a directory where each blob's symbols are kept as JSON, so a later index reads only what changed."""
    key = (str(repo), sha)
    if key in _TREES:
        return _TREES[key]
    raw = gitio.git(repo, "ls-tree", "-r", "-l", "-z", "--end-of-options", sha, raw=True)
    want = []                           # (path, blob sha)
    for entry in raw.split("\0"):
        meta, _, path = entry.partition("\t")
        f = meta.split()
        if len(f) < 4 or f[1] != "blob" or f[0] == "120000" or not f[3].isdigit():
            continue
        if int(f[3]) < MAX_BYTES and _kept(path):
            want.append((path, f[2]))
    cdir = Path(cache) if cache else None
    out, missing = {}, []
    for path, blob in want:
        syms = _BLOBS.get((blob, path))
        if syms is None and cdir:
            try:
                syms = json.loads((cdir / f"{blob}.json").read_text()).get(path)
            except (OSError, ValueError, AttributeError):
                syms = None
        if syms is None:
            missing.append((path, blob))
        else:
            _BLOBS[(blob, path)] = out[path] = syms
    data = gitio.read_blobs(repo, [b for _, b in missing]) if missing else {}
    for path, blob in missing:
        b = data.get(blob)
        if b is None or b"\0" in b[:8000]:
            continue
        text = b.decode("utf-8", "replace")
        if Path(path).suffix not in TEXT_EXT and not _python_script(text):     # bin/ scripts: python only
            continue
        syms = symbols(path, text)
        _BLOBS[(blob, path)] = out[path] = syms
        if cdir:
            _store(cdir / f"{blob}.json", path, syms)
    out = {p: out[p] for p, _ in want if p in out}
    if len(_BLOBS) > 50_000:
        _BLOBS.clear()
    if len(_TREES) >= 8:
        _TREES.pop(next(iter(_TREES)))
    _TREES[key] = out
    return out


def _store(f, path, syms):
    """Add one path's symbols to a blob's cache file, written whole and renamed into place."""
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            have = json.loads(f.read_text())
            have = have if isinstance(have, dict) else {}
        except (OSError, ValueError):
            have = {}
        have[path] = syms
        tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(have))
        os.replace(tmp, f)
    except OSError:
        pass

# --------------------------------------------------------------------------- rank

MENTION_PATH = re.compile(r"[\w./-]+\.(?:py|md|toml|sh|service|yml|json|html)\b")
MENTION_SYM = re.compile(r"`([A-Za-z_][\w.]*)(?:\(\))?`|\b([a-z_]+\.[a-z_][a-z0-9_]+)\b|\b([a-z]+_[a-z0-9_]+)\b")


def _rrf_scores(rankings, weights=None, k=K):
    """{file: fused score}, in the order files were first met (which sorting keeps for ties)."""
    s = defaultdict(float)
    for i, r in enumerate(rankings):
        w = (weights or [1] * len(rankings))[i]
        for rank_, f in enumerate(r):
            s[f] += w / (k + rank_ + 1)
    return s


_BM = {}            # one slot: the BM25 indexes of the last `files` ranked, which the hub reuses for one head


def _indexes(files):
    hit = _BM.get("v")
    if hit and hit[0] is files:
        return hit[1:]
    paths = list(files)
    flat = [(f, s) for f in paths for s in files[f]]
    mods = []                           # a file's summary: the terms of its first <module>/<top>/<file> symbol
    for f in paths:
        m = next((s["terms"] for s in files[f] if s["q"] in MODULE_SYMS), None)
        mods.append(m if m is not None else words(f))
    res = (paths, BM25([[w for s in files[f] for w in s["terms"]] for f in paths]),
           flat, BM25([s["terms"] for _, s in flat]), BM25(mods))
    _BM["v"] = (files, *res)
    return res


def _bases(files):
    base = defaultdict(list)
    for f in files:
        base[Path(f).name].append(f)
    return base


def _path_hits(text, files, base):
    """Every file a path in the text resolves to, once per mention, in order of appearance."""
    out = []
    for m in MENTION_PATH.finditer(text):
        p = re.sub(r"^(?:\./)+", "", m.group(0)).lstrip("/")
        out += [p] if p in files else [f for f in files if f.endswith("/" + p)] or base.get(Path(p).name, [])
    return out


def _named_priority(title, body, files):
    """(files named by path in priority order, those of them the title names): the title's in order of appearance,
    then the body-only ones by (-count, first position)."""
    base = _bases(files)
    t_hits = list(dict.fromkeys(_path_hits(title, files, base)))
    every = t_hits + _path_hits(body, files, base)
    counts, first = Counter(every), {}
    for i, f in enumerate(every):
        first.setdefault(f, i)
    in_title = set(t_hits)
    body_only = sorted((f for f in first if f not in in_title), key=lambda f: (-counts[f], first[f]))
    return t_hits + body_only, in_title


def mentions(text, files):
    """Files the text names by path (also by basename), and then files that define an identifier it names."""
    base = _bases(files)
    named = list(dict.fromkeys(_path_hits(text, files, base)))
    mentioned = list(named)
    symnames = defaultdict(set)
    for f, syms in files.items():
        stem = Path(f).stem
        for s in syms:
            if not s["q"].startswith("<"):
                symnames[s["q"].split(".")[-1]].add(f)
                symnames[f"{stem}.{s['q']}"].add(f)
    for m in MENTION_SYM.finditer(text):
        ident = next(g for g in m.groups() if g)
        if "." in ident:
            cands = symnames.get(ident) or symnames.get(ident.split(".")[-1])
        else:
            cands = symnames.get(ident)
        if ident.count(".") == 1 and ident.split(".")[0] + ".py" in base:      # module.func: the module itself
            cands = (cands or set()) | set(base[ident.split(".")[0] + ".py"])
        if cands and len(cands) <= 3:
            mentioned += [c for c in sorted(cands) if c not in mentioned]
    return named, mentioned


def _fuse(mentioned, by_file, hist, by_mod, named, in_title, settings=None):
    """Rank files from the component lists using the six ranking constants (or `settings` overrides)."""
    k = K if settings is None or "k" not in settings else settings["k"]
    weights = WEIGHTS if settings is None or "weights" not in settings else settings["weights"]
    prose_weights = (PROSE_WEIGHTS if settings is None or "prose_weights" not in settings
                     else settings["prose_weights"])
    prior_title = PRIOR_TITLE if settings is None or "prior_title" not in settings else settings["prior_title"]
    prior_body = PRIOR_BODY if settings is None or "prior_body" not in settings else settings["prior_body"]
    prior_decay = PRIOR_DECAY if settings is None or "prior_decay" not in settings else settings["prior_decay"]
    if named:
        in_title_set = set(in_title)
        score = _rrf_scores((mentioned, by_file, hist), weights, k=k)
        for rk, f in enumerate(named):
            score[f] += (prior_title if f in in_title_set else prior_body) / (1 + prior_decay * rk)
    else:
        score = _rrf_scores((mentioned, by_file, hist, by_mod), prose_weights, k=k)
    return [f for f, _ in sorted(score.items(), key=lambda x: -x[1])]


def _rank_signals(title, body, files, earlier):
    """The setting-independent ranking lists used by `_fuse`, plus the metadata `rank` needs."""
    text = f"{title}\n{title}\n{body}"
    q = words(text)
    paths, file_bm, flat, sym_bm, mod_bm = _indexes(files)
    fs = file_bm.scores(q)
    by_file = [paths[i] for i in sorted(range(len(paths)), key=lambda i: -fs[i]) if fs[i] > 0]
    _, mentioned = mentions(text, files)
    named, in_title = _named_priority(title, body, files)
    hist, similar = [], []
    if earlier:
        hs = BM25([words(f"{e['title']} {e['title']} {e.get('body') or ''}") for e in earlier]).scores(q)
        agg = defaultdict(float)
        for i in sorted(range(len(earlier)), key=lambda i: -hs[i])[:5]:
            if hs[i] <= 0:
                continue
            similar.append(i)
            for f in dict.fromkeys(earlier[i].get("changed") or []):
                if f in files:
                    agg[f] += hs[i]
        hist = [f for f, _ in sorted(agg.items(), key=lambda x: -x[1])]
    by_mod = []
    if not named:
        ms = mod_bm.scores(q)
        by_mod = [paths[i] for i in sorted(range(len(paths)), key=lambda i: -ms[i]) if ms[i] > 0]
    signals = {"mentioned": mentioned, "by_file": by_file, "hist": hist, "by_mod": by_mod,
               "named": named, "in_title": sorted(in_title)}
    return text, q, flat, sym_bm, similar, signals


def rank_signals(title, body, files, earlier) -> dict:
    """The setting-independent ranking lists (`mentioned`, `by_file`, `hist`, `by_mod`, `named`, `in_title`)
    that `rank` feeds to `_fuse`, so offline replay can score ranking constants without re-indexing."""
    return _rank_signals(title, body, files, earlier)[-1]


def rank(title, body, files, earlier, n_files=5, n_syms=3, exists=None, *, settings=None) -> dict:
    """The seed for one task: `files` from `index`, `earlier` the landed tasks before it, oldest first, each
    {"id", "title", "body", "changed": [paths], "note", "anchors"}. `exists`: the paths of the task's base tree
    (default: those of `files`); a WHERE anchor to any other path is left out. `settings`: optional mapping overriding
    the ranking constants (k, weights, prose_weights, prior_title, prior_body, prior_decay)."""
    text, q, flat, sym_bm, similar, signals = _rank_signals(title, body, files, earlier)
    mentioned, hist, by_mod, named = signals["mentioned"], signals["hist"], signals["by_mod"], signals["named"]
    ranked = _fuse(mentioned, signals["by_file"], hist, by_mod, named, signals["in_title"], settings=settings)
    chosen = ranked[:max(0, n_files)]
    want = set(chosen)
    ss = sym_bm.scores(q) if chosen else []
    best = defaultdict(list)
    by_sym = []                         # every real symbol of the chosen files that matches at all, best first
    for i in sorted(range(len(flat)), key=lambda i: -ss[i]):
        f, s = flat[i]
        if ss[i] <= 0:
            break
        if f in want and not s["q"].startswith("<"):
            if len(best[f]) < n_syms:
                best[f].append([s["q"], s["line"]])
            by_sym.append([f, s["q"], s["line"], s["end"]])
    order = _named_first(text, chosen, files)
    first = {tuple(x) for x in order}
    order += [x for x in by_sym if tuple(x) not in first]
    out = []
    for f in chosen:
        why = ("named in the task" if f in named else
               "a name in the task is defined here" if f in mentioned else
               "changed by similar tasks" if f in hist[:5] else
               "module summary match" if f in by_mod[:5] else "word match")
        out.append({"path": f, "why": why, "syms": best.get(f, [])})
    notes = []
    for i in similar:
        e = earlier[i]
        touched = [f for f in dict.fromkeys(e.get("changed") or []) if f in want]
        if touched and len(notes) < 3:
            kept = live_anchors(e.get("anchors"), files if exists is None else exists)
            notes.append({"task": e["id"], "title": e.get("title") or "", "files": touched[:3],
                          "note": "" if kept else " ".join((e.get("note") or "").split())[:NOTE_CHARS],
                          "anchors": kept})
    return {"files": out, "notes": notes, "ranked": ranked, "named": named, "order": order}


def _named_first(text, chosen, files):
    """[path, q, line, end] of the symbols of the chosen files the text names (`Node.prepare`, seed.rank, snake_case
    names), in the order the text names them, at most PACK_NAMED_MAX."""
    idents = list(dict.fromkeys(next(g for g in m.groups() if g) for m in MENTION_SYM.finditer(text)))
    out, seen = [], set()
    for ident in idents:
        for f in chosen:
            stem = Path(f).stem
            for s in files.get(f) or []:
                if s["q"].startswith("<"):
                    continue
                last = s["q"].split(".")[-1]
                key = (f, s["q"], s["line"], s["end"])
                if ident in {s["q"], last, f"{stem}.{s['q']}", f"{stem}.{last}"} and key not in seen:
                    seen.add(key)
                    out.append(list(key))
                    if len(out) >= PACK_NAMED_MAX:
                        return out
    return out

# --------------------------------------------------------------------------- the evidence pack


def _nb(s):
    return len(s.encode("utf-8"))


def _lines(text):
    """A file's lines as git and `ast` number them. Not str.splitlines, which also splits at form feeds and other
    separators and would shift every later line number."""
    out = text.split("\n")
    if out and out[-1] == "":
        out.pop()
    return [x[:-1] if x.endswith("\r") else x for x in out]


def _is_func(lines, line):
    """A def (not a class, whose span holds most of its file) starts at `line`."""
    return 1 <= line <= len(lines) and lines[line - 1].lstrip().startswith(("def ", "async def "))


def _read_texts(repo, sha, paths) -> dict:
    """{path: text} of the files at `sha`, from one `git cat-file --batch`; missing or binary files are left out."""
    paths = list(dict.fromkeys(paths))
    if not paths:
        return {}
    data = gitio.read_blobs(repo, [f"{sha}:{p}" for p in paths])
    out = {}
    for p in paths:
        b = data.get(f"{sha}:{p}")
        if b is not None and b"\0" not in b[:8000]:
            out[p] = b.decode("utf-8", "replace")
    return out


def _missing_tests(files, chosen, repo=None, head=None, files_text=None) -> list:
    """[(module, test file)] for each seeded non-test .py whose test file is not among the seed's files: its
    tests/test_<stem>.py, else the test file that names the module most (code2test by convention)."""
    want, texts, read = set(chosen), dict(files_text or {}), False
    tests = sorted(p for p in files if p.startswith("tests/") and p.endswith(".py"))
    out, seen = [], set()
    for f in chosen:
        if not f.endswith(".py") or f.startswith("tests/"):
            continue
        stem = Path(f).stem
        tp = f"tests/test_{stem}.py"
        if tp not in files:
            if not read and repo is not None and head:
                need = [p for p in tests if p not in texts]
                if need:
                    texts.update(_read_texts(repo, head, need))
                read = True
            dot = re.compile(rf"\b{re.escape(stem)}\.")
            imp = re.compile(rf"^\s*(?:from|import)\b.*\b{re.escape(stem)}\b", re.M)
            tp, most = None, 0
            for p in tests:                 # sorted: the first of equals wins
                t = texts.get(p) or ""
                n = len(dot.findall(t)) + len(imp.findall(t))
                if n > most:
                    tp, most = p, n
        if tp and tp not in want and tp not in seen:
            seen.add(tp)
            out.append((f, tp))
    return out


def _code(name) -> str:
    """A file's or a symbol's name between backticks: it came with somebody's change, so it is one line and no more."""
    return f"`{label(name, code=True)}`"


def _fenced(title, lang, body):
    """A code block whose fence is longer than any run of backticks in it."""
    run = max((len(m) for m in re.findall(r"`{3,}", body)), default=2)
    fence = "`" * max(3, run + 1)
    return f"{title}\n{fence}{lang}\n{body}\n{fence}"


def _ends_header(line):
    t = line.rstrip()
    return t.endswith(":") or bool(re.search(r":\s*#[^'\"]*$", t))


def pack(order, files_text, budget=DEFAULT_PACK_BUDGET, *, files=None, tests=None) -> list:
    """The evidence pack: for each [path, q, line, end] of `order` not already shown, the whole body when it has at
    most PACK_CAP_LINES lines and fits, else its signature (the def or class lines, the first docstring line, a class's
    methods). [{"path", "q", "line", "end", "shown_end", "mode", "text"}], with one "test" entry per (module, test
    file) of `tests` that fits in a fifth of the budget. Rendered by `pack_text`, never more than `budget` bytes."""
    used = _nb(PACK_HEADER.format(head="0" * 8))
    if budget <= 0 or used > budget:
        return []
    room, reserve, links = min(budget // 5, budget - used), 0, []
    for mod, tp in tests or []:
        line = f"- Tests for {_code(mod)}: {_code(tp)}"
        cost = _nb(line) + (1 if links else 2)      # "\n" between test lines, "\n\n" before the first
        if reserve + cost <= room:
            links.append((tp, line))
            reserve += cost
    out, shown, split, parsed = [], defaultdict(list), {}, {}
    for item in order or []:
        path, q, line, end = item[0], item[1], item[2], item[3]
        t = files_text.get(path)
        if not t:
            continue
        L = split.get(path)
        if L is None:
            L = split[path] = _lines(t)
        lo, hi = max(1, int(line)), min(len(L), int(end))
        if not L or lo > hi:
            continue
        spans = shown[path]
        if all(any(a <= x <= b for a, b in spans) for x in range(lo, hi + 1)):
            continue
        py = path.endswith(".py") or _python_script(t)
        lang = "python" if py else ""
        if hi - lo + 1 <= PACK_CAP_LINES:
            entry = _fenced(f"{_code(path)} {_code(q)} :{lo}-{hi}", lang, "\n".join(L[lo - 1:hi]))
            cost = 2 + _nb(entry)
            if used + cost + reserve <= budget:
                out.append({"path": path, "q": q, "line": lo, "end": hi, "shown_end": hi, "mode": "body",
                            "text": entry})
                spans.append((lo, hi))
                used += cost
                continue
        sig, i = [], lo - 1
        while i < hi and len(sig) < (6 if py else 2):
            sig.append(L[i])
            i += 1
            if _ends_header(sig[-1]):
                break
        if py and i < hi and L[i].lstrip().startswith(('"""', "'''", 'r"""', "r'''")):
            sig.append(L[i])                    # the docstring's first line
            i += 1
        span_end = i
        if py and L[lo - 1].lstrip().startswith("class "):
            syms = (files or {}).get(path)
            if syms is None:
                syms = parsed[path] = parsed.get(path) or symbols(path, t)
            pre = f"{q}."
            ms = [s for s in syms if s["q"].startswith(pre) and "." not in s["q"][len(pre):]
                  and lo <= s["line"] <= hi and _is_func(L, s["line"])][:12]
            if ms:
                sig.append("# methods: " + ", ".join(f"{s['q'][len(pre):]} :{s['line']}" for s in ms))
        entry = _fenced(f"{_code(path)} {_code(q)} :{lo}-{hi} (signature)", lang, "\n".join(sig))
        cost = 2 + _nb(entry)
        if used + cost + reserve <= budget:
            out.append({"path": path, "q": q, "line": lo, "end": hi, "shown_end": span_end, "mode": "signature",
                        "text": entry})
            spans.append((lo, span_end))        # not (lo, hi): a long class's methods can still go in whole
            used += cost
    return out + [{"path": tp, "q": "", "line": 0, "end": 0, "shown_end": 0, "mode": "test", "text": line}
                  for tp, line in links]


def pack_text(seed) -> str:
    """The `## Code to start from` section of a seed's pack, or "" when it has none."""
    if not seed or not seed.get("pack"):
        return ""
    code = [e["text"] for e in seed["pack"] if e.get("mode") != "test"]
    links = [e["text"] for e in seed["pack"] if e.get("mode") == "test"]
    blocks = (["\n\n".join(code)] if code else []) + (["\n".join(links)] if links else [])
    return PACK_HEADER.format(head=str(seed.get("head") or "")[:8]) + "\n\n" + "\n\n".join(blocks)


def _pack_budget(ws) -> int:
    """[board] seed_pack: the pack's budget in bytes; 0, false or anything else that is not a number turns it off."""
    raw = ((getattr(ws, "cfg", None) or {}).get("board") or {}).get("seed_pack", 0)
    try:
        return 0 if isinstance(raw, bool) else int(raw)
    except (TypeError, ValueError):
        return 0

# --------------------------------------------------------------------------- the hub's entry point


def section(md, name):
    m = re.search(rf"^## {re.escape(name)}\s*$(.*?)(?=^## |\Z)", md, re.M | re.S)
    return m.group(1).strip() if m else ""


def worth_knowing(report):
    """The first bullet of a report's `## Worth knowing`, on one line, or ""."""
    wk = section(report or "", "Worth knowing")
    if not wk:
        return ""
    return " ".join(wk.split("\n- ")[0].lstrip("- ").split())[:NOTE_CHARS]


def anchors(report):
    """The `DID ...`, `WHERE <path>:<line> <symbol>` and `VERIFY <command>` lines of a report's `## Anchors`, each on
    one line and at most ANCHOR_CHARS long, at most ANCHORS_MAX of them; [] when it has none."""
    out = []
    for line in section(report or "", "Anchors").splitlines():
        m = ANCHOR.match(line)
        if m and len(out) < ANCHORS_MAX:
            out.append(f"{m.group(1)} {' '.join(m.group(2).split())}"[:ANCHOR_CHARS])
    return out


def where_path(anchor):
    """The path a `WHERE <path>:<line> <symbol>` anchor names, or None for any other anchor."""
    if not anchor.startswith("WHERE "):
        return None
    m = re.match(r"`?([^\s`:]+)", anchor[6:].strip())
    return m.group(1).removeprefix("./") if m else None


def live_anchors(lines, exists):
    """`lines` without the WHERE anchors to a path not in `exists`, at most ANCHORS_MAX."""
    out = []
    for a in lines or []:
        p = where_path(a)
        if p is None or p in exists:
            out.append(a)
    return out[:ANCHORS_MAX]


MOVED = " (may have moved)"             # appended to a WHERE anchor whose symbol is no longer found in its changed file
WHERE_AT = re.compile(r"^WHERE\s+`?([^\s`:]+):(\d+)(?:-(\d+))?`?\s*(.*)$")


def _find(src, ident):
    """The 1-based line of `ident` in `src`: where it is defined (def, class, an assignment, a Markdown heading)
    if anywhere, else its first whole-word occurrence; None when it is not there."""
    w = re.escape(ident)
    for pat in (rf"^[ \t]*(?:async[ \t]+def|def|class)[ \t]+{w}\b", rf"^[ \t]*{w}[ \t]*[:=]", rf"^#+[ \t]+{w}\b",
                rf"\b{w}\b"):
        m = re.search(pat, src, re.M)
        if m:
            return src.count("\n", 0, m.start()) + 1
    return None


def recheck_anchors(repo, since, head, lines):
    """`lines`, an earlier task's anchors written at its landed commit `since`, as they stand at `head`: a WHERE
    anchor to a path that did not change in between is kept as it is; one to a changed path gets its line number
    moved to where its symbol now is, or MOVED appended when the symbol is not found. One diff for the task, one
    file read per changed path; any git failure keeps the anchors unchanged. At most ANCHORS_MAX of ANCHOR_CHARS."""
    lines = list(lines or [])[:ANCHORS_MAX]
    if not since or not head or since == head or not any(where_path(a) for a in lines):
        return lines
    rc, out, _ = gitio.git_rc(repo, "diff", "--name-only", "--no-renames", since, head, "--")
    if rc:
        return lines
    moved = set(out.splitlines())
    texts, res = {}, []
    for a in lines:
        p = where_path(a)
        m = WHERE_AT.match(a)
        if p is None or p not in moved or not m:
            res.append(a)
            continue
        if p not in texts:
            try:
                texts[p] = gitio.git(repo, "show", f"{head}:{p}", raw=True)
            except Exception:
                texts[p] = None
        src = texts[p]
        if src is None:
            res.append(a)
            continue
        sym = m.group(4).split()[0].strip("`()") if m.group(4).split() else ""
        ident = sym.split(".")[-1]
        at = _find(src, ident) if re.fullmatch(r"\w+", ident or "") else None
        if at is None:
            res.append(a[:ANCHOR_CHARS - len(MOVED)].rstrip() + MOVED)
            continue
        start = int(m.group(2))
        span = f"{at}-{at + int(m.group(3)) - start}" if m.group(3) and int(m.group(3)) >= start else str(at)
        res.append(a[:m.start(2)] + span + a[m.end(3) if m.group(3) else m.end(2):])
    return [x[:ANCHOR_CHARS] for x in res]


def _tree_paths(repo, sha):
    """Every path of the tree at `sha`."""
    raw = gitio.git(repo, "ls-tree", "-r", "--name-only", "-z", "--end-of-options", sha, raw=True)
    return {p for p in raw.split("\0") if p}


def changed(repo, sha, parent=None):
    """The paths a commit changed against its first parent (or `parent`), outside the workspace and job outputs.
    A rename counts both names."""
    rc, out, _ = gitio.git_rc(repo, "diff", "--name-only", "--no-renames", parent or f"{sha}^1", sha)
    if rc:
        return []
    return [p for p in out.splitlines() if p and not p.startswith(SKIP)]


_CHANGED_PATHS: dict = {}   # (repo, landed sha) -> changed paths: a commit never changes


def _changed_cached(repo, sha, cdir):
    key = (str(repo), sha)
    if key in _CHANGED_PATHS:
        return _CHANGED_PATHS[key]
    f = cdir / f"diff-{sha}.json"
    try:
        res = json.loads(f.read_text())
    except (OSError, ValueError):
        res = None
    if not isinstance(res, list):
        res = changed(repo, sha)
        try:
            cdir.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(res))
            os.replace(tmp, f)
        except OSError:
            pass
    _CHANGED_PATHS[key] = res
    return res


def _order(kv):
    tid, item = kv
    done = item.get("done")
    num = int(re.sub(r"\D", "", tid) or 0)
    return (done if isinstance(done, (int, float)) else 0, num, tid)


def earlier_tasks(ws, st, cdir):
    out = []
    for tid, item in sorted(((k, v) for k, v in (st.get("items") or {}).items()
                             if isinstance(v, dict) and isinstance(v.get("landed"), str) and v.get("landed")),
                            key=_order):
        d = ws.read_json(ws.p("board", f"{tid}.json")) or {}
        try:
            report = ws.p("board", tid, "report.md").read_text(errors="replace")
        except OSError:
            report = ""
        out.append({"id": tid, "title": d.get("title") or tid, "body": d.get("body") or "",
                    "changed": _changed_cached(ws.root, item["landed"], cdir), "note": worth_knowing(report),
                    "landed": item["landed"],
                    "anchors": anchors(report)})
    return out


def choose(ws, st, title, body, n_files=5, n_syms=3) -> dict:
    """The seed for a task the hub is about to issue, over ham/main and the landed tasks in `st`. {} when there is
    none to give or anything goes wrong: a seed never stops a task from being issued."""
    if n_files <= 0:
        return {}
    try:
        head = gitio.rev(ws.root, MAIN)
        if not head:
            return {}
        cdir = ws.p("local", "seed")
        files = index(ws.root, head, cache=cdir)
        earlier = earlier_tasks(ws, st or {}, cdir)
        exists = _tree_paths(ws.root, head) if any(e.get("anchors") for e in earlier) else None
        res = rank(title or "", body or "", files, earlier, n_files, n_syms, exists=exists)
        res["head"] = head
        landed = {e["id"]: e.get("landed") for e in earlier}
        for n in res.get("notes") or []:        # anchors written at their task's commit, re-checked at this base
            if n.get("anchors"):
                n["anchors"] = recheck_anchors(ws.root, landed.get(n["task"]), head, n["anchors"])
        order = res.pop("order", [])        # kept only as the pack: the seed stored with the task stays as it was
        budget = _pack_budget(ws)
        if budget > 0:                      # off by default: no blob is read for it
            try:
                chosen = [f["path"] for f in res["files"]]
                texts = _read_texts(ws.root, head, chosen)
                tests = _missing_tests(files, chosen, repo=ws.root, head=head, files_text=texts)
                res["pack"] = pack(order, texts, budget, files=files, tests=tests)
            except Exception:               # nor does a pack stop the seed from being given
                res.pop("pack", None)
        return res
    except Exception:
        return {}


def text(seed, cap=1500) -> str:
    """The prompt section for a seed, at most `cap` bytes: notes' anchor lines go first, then notes, then files, each
    from the end. An earlier task's anchors are shown under it, else its Worth knowing note; they are its agent's words, so
    that block is fenced (the opening tag before its header, which census.py and context.seed_of read). A seed with a
    pack has its `## Code to start from` section after it, bounded by the pack's own budget, not by `cap`."""
    if not seed or not seed.get("files"):
        return ""
    head = ["## Where to start", "",
            f"Chosen by word match over ham/main at {str(seed.get('head') or '')[:8]} and earlier tasks; "
            "not checked: open them before relying on them."]
    files = []
    for f in seed["files"]:
        syms = ", ".join(f"{_code(q)} :{line}" for q, line in f.get("syms") or [])
        files.append(f"- {_code(f['path'])} ({f['why']})" + (f": {syms}" if syms else ""))
    notes = []
    for n in seed.get("notes") or []:
        title = label(n.get("title"), 60)
        line = f"- {n['task']}" + (f" ({title})" if title else "") + " changed " + \
            ", ".join(_code(p) for p in n.get("files") or [])
        if n.get("anchors"):
            notes.append([line + ":"] + [f"  - {said(a)}" for a in n["anchors"]])
        else:
            notes.append([line + (f". Worth knowing: {said(n['note'])}" if n.get("note") else ".")])
    while files:
        out = "\n".join(head + files + (["", f"<{FENCE}>", "Earlier tasks on these files:"]
                                         + [x for n in notes for x in n] + [f"</{FENCE}>"] if notes else []))
        if len(out.encode()) <= cap:
            return _and_pack(out, seed)
        if notes and len(notes[-1]) > 2:
            notes[-1].pop()                 # an anchor line of the last note; its first one goes with the note
        elif notes:
            notes.pop()
        else:
            files.pop()
    return _and_pack("", seed)


def _and_pack(where, seed):
    if not seed.get("pack"):
        return where                        # no pack: exactly the section it always was
    return "\n\n".join(x for x in (where, pack_text(seed)) if x)

# --------------------------------------------------------------------------- replay


def landed_tasks(repo, board):
    """Every non-merge `Tnnn: ...` commit on HEAD, oldest first, with what it changed and its board record."""
    log = gitio.git(repo, "log", "--reverse", "--format=%H %P\t%s", "HEAD").splitlines()
    tasks = []
    for line in log:
        shas, _, subj = line.partition("\t")
        sha, *parents = shas.split()
        m = re.match(r"(T\d{3,}): ", subj)
        if not m or len(parents) != 1:
            continue
        tid = m.group(1)
        rec = {}
        f = Path(board) / f"{tid}.json"
        try:
            rec = json.loads(f.read_text())
        except (OSError, ValueError):
            pass
        try:
            report = (Path(board) / tid / "report.md").read_text(errors="replace")
        except OSError:
            report = ""
        tasks.append({"id": tid, "sha": sha, "parent": parents[0], "subject": subj,
                      "title": rec.get("title") or subj.split(": ", 1)[1], "body": rec.get("body") or "",
                      "changed": changed(repo, sha, parents[0]), "note": worth_knowing(report),
                      "anchors": anchors(report)})
    return tasks


def metrics(ranked, gold, k=5):
    gold = set(gold)
    if not gold:
        return None
    hit = len(gold & set(ranked[:k]))
    rr = next((1 / (i + 1) for i, f in enumerate(ranked) if f in gold), 0.0)
    return {f"R@{k}": hit / len(gold), f"hit@{k}": 1.0 if hit else 0.0, f"P@{k}": hit / k, "MRR": rr}


def _mean(rows, key):
    return round(sum(r[key] for r in rows) / len(rows), 3) if rows else None


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


def _hunks(repo, parent, sha) -> dict:
    """{path: [(old_start, old_count)]} of the files that existed before a commit and still do after it."""
    out = gitio.git(repo, "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--src-prefix=a/",
                    "--dst-prefix=b/", parent, sha, raw=True)
    res, status, old, cur, header = defaultdict(list), {}, None, None, False
    for line in out.splitlines():
        if line.startswith("diff --git "):
            old = cur = None
            header = True
        elif header and line.startswith("--- "):
            old = None if line[4:] == "/dev/null" else line[6:]
        elif header and line.startswith("+++ "):
            new = None if line[4:] == "/dev/null" else line[6:]
            cur = old or new
            status[cur] = "A" if old is None else ("D" if new is None else "M")
        elif line.startswith("@@"):
            header = False                  # a removed "-- x" line reads "--- x": not a file name past here
            m = HUNK.match(line)
            if m and cur:
                res[cur].append((int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1))
    return {p: v for p, v in res.items() if status.get(p) == "M" and not p.startswith(SKIP)}


def _hunk_in(spans, a, n) -> bool:
    """A hunk of `n` old lines from `a` lies inside the spans; an insertion (n == 0, after line a) next to them."""
    if n == 0:
        return any(lo <= a <= hi or lo <= a + 1 <= hi for lo, hi in spans)
    return all(any(lo <= x <= hi for lo, hi in spans) for x in range(a, a + n))


def _overlaps(lo_s, hi_s, a, n) -> bool:
    lo_h, hi_h = (a, a + n - 1) if n else (a, a + 1)
    return lo_s <= hi_h and lo_h <= hi_s


def _pack_inputs(repo, t, sd, files):
    """What every pack of one task is cut from and scored against: the seed's chosen files' texts at the parent, the
    test files to link, and the (path, old_start, old_count) hunks the task changed."""
    chosen = [f["path"] for f in sd["files"]]
    texts = _read_texts(repo, t["parent"], chosen)
    tests = _missing_tests(files, chosen, repo=repo, head=t["parent"], files_text=texts)
    hk = {p: v for p, v in _hunks(repo, t["parent"], t["sha"]).items() if p in files}
    return texts, tests, [(p, a, n) for p, v in hk.items() for a, n in v]


def _pack_row(t, order, files, budget, texts, tests, allh) -> dict:
    """The pack cut from `order` that a task would have been given, and how much of what it then changed it showed."""
    entries = pack(order, texts, budget, files=files, tests=tests)
    pbytes = len(pack_text({"head": t["parent"], "pack": entries}).encode())
    shown = defaultdict(list)
    for e in entries:
        if e["line"] > 0:
            shown[e["path"]].append((e["line"], e.get("shown_end", e["end"])))
    cov = sum(_hunk_in(shown.get(p, []), a, n) for p, a, n in allh)
    split = {p: _lines(x) for p, x in texts.items()}
    func_order = [item for item in order if _is_func(split.get(item[0], []), item[2])]

    def hit(k):
        return any(p == item[0] and _overlaps(item[2], item[3], a, n) for item in func_order[:k] for p, a, n in allh)
    modes = Counter(e["mode"] for e in entries)
    return {"bytes": pbytes, "hunks": len(allh), "hunks_covered": cov,
            "hunk_coverage": round(cov / len(allh), 3) if allh else None, "func_hit_at_1": hit(1),
            "func_hit_at_3": hit(3), "full": modes["body"], "sig": modes["signature"], "tests": modes["test"],
            "top": [f"{p}:{q}" for p, q, *_ in func_order[:3]]}


def _pack_slice(packs) -> dict:
    """The summary of a slice's pack rows (`row["pack"]`, or its `["cand"]`); rows with no hunks are left out."""
    rs = [p for p in packs if p["hunks"] > 0]
    n, hunks, cov = len(rs), sum(r["hunks"] for r in rs), sum(r["hunks_covered"] for r in rs)
    h1, h3 = sum(r["func_hit_at_1"] for r in rs), sum(r["func_hit_at_3"] for r in rs)
    return {"n": n, "hunks": hunks, "hunks_covered": cov,
            "pooled_hunk_coverage": round(cov / hunks, 3) if hunks else None,
            "mean_pack_bytes": round(sum(r["bytes"] for r in rs) / n, 1) if n else None,
            "max_pack_bytes": max((r["bytes"] for r in rs), default=0),
            "func_hit_at_1": h1, "func_hit_at_1_rate": round(h1 / n, 3) if n else None,
            "func_hit_at_3": h3, "func_hit_at_3_rate": round(h3 / n, 3) if n else None}


def _paired(rows) -> dict:
    """Per-task deltas of the candidate pack against today's (`pack` against `pack["cand"]`), in commit order, so
    that one large task cannot hide behind a pooled number."""
    rs = [r for r in rows if r["pack"]["hunks"] > 0]
    d = [r["pack"]["cand"]["hunks_covered"] - r["pack"]["hunks_covered"] for r in rs]
    net = sum(d)
    gain = max(range(len(rs)), key=lambda i: (d[i], -i), default=None)
    big = max(range(len(rs)), key=lambda i: (rs[i]["pack"]["hunks"], -i), default=None)
    rest = [r for i, r in enumerate(rs) if i != big]
    hunks = sum(r["pack"]["hunks"] for r in rest)

    def pooled(get):
        return round(sum(get(r)["hunks_covered"] for r in rest) / hunks, 3) if hunks else None
    return {"n": len(rs), "up": sum(x > 0 for x in d), "down": sum(x < 0 for x in d), "net_hunks": net,
            "largest_gain_task": rs[gain]["id"] if rs else None,
            "net_without_largest_gain": net - max(max(d, default=0), 0),
            "largest_task": rs[big]["id"] if rs else None,
            "net_without_largest_task": net - (d[big] if rs else 0),
            "base_pooled_without_largest_task": pooled(lambda r: r["pack"]),
            "cand_pooled_without_largest_task": pooled(lambda r: r["pack"]["cand"])}


def _sel_bm25(ctx):
    """Today's order: the named symbols, then the chosen files' symbols by BM25 over the task text."""
    return list(ctx["seed"]["order"])


_CHANGED: dict = {}         # (repo, sha) -> _changed_syms of that commit


def _changed_syms(repo, parent, sha, files) -> list:
    """Sorted (path, q) of the innermost real symbols at `parent` that hold an old-side line of a hunk of the commit
    (at most 400 lines a hunk; an insertion counts the lines either side of it); a line outside every symbol gives
    (path, "<module>"). `files` is the index at `parent`."""
    key = (str(repo), sha)
    if key in _CHANGED:
        return _CHANGED[key]
    out = set()
    for p, hs in _hunks(repo, parent, sha).items():
        if p not in files:
            continue
        spans = [(s["end"] - s["line"], s["line"], s["end"], s["q"]) for s in files[p] if not s["q"].startswith("<")]
        for a, n in hs:
            for x in (range(a, a + n) if n else (a, a + 1))[:400]:
                best = min((sp for sp in spans if sp[1] <= x <= sp[2]), default=None)
                out.add((p, best[3] if best else "<module>"))
    _CHANGED[key] = res = sorted(out)
    return res


def _sel_simtask(ctx):
    """The functions the most similar earlier tasks changed (rank()'s history list, at function level), fused by RRF
    with today's order after the named symbols. T126 measured it on development tasks: 142 vs 130 of 985 hunks at
    4500 B. Ties go by (path, line), so the order does not depend on hash seed."""
    order, named, earlier, t = ctx["seed"]["order"], ctx["named"], ctx["earlier"], ctx["task"]
    files, texts, repo = ctx["files"], ctx["texts"], ctx["repo"]
    score = defaultdict(float)
    if earlier:
        q = words(f"{t['title']}\n{t['title']}\n{t['body']}")
        hs = BM25([words(f"{e['title']} {e['title']} {e.get('body') or ''}") for e in earlier]).scores(q)
        hs = [round(h, 9) for h in hs]      # BM25 sums its terms in set order: the last bits follow the hash seed
        for i in sorted(range(len(earlier)), key=lambda i: -hs[i])[:5]:
            if hs[i] <= 0:
                continue
            e = earlier[i]
            ch = _CHANGED.get((str(repo), e["sha"]))
            if ch is None:
                ch = _changed_syms(repo, e["parent"], e["sha"], index(repo, e["parent"]))
            for k in ch:
                score[k] += hs[i]
    chosen = {f["path"] for f in ctx["seed"]["files"]}
    split, cands = {}, []
    for (p, qq), v in score.items():
        if p not in chosen:
            continue
        s = next((s for s in files.get(p) or [] if s["q"] == qq), None)
        if s is None:
            continue
        if p not in split:
            split[p] = _lines(texts.get(p) or "")
        if _is_func(split[p], s["line"]) and s["end"] - s["line"] + 1 <= PACK_CAP_LINES:
            cands.append((-v, p, s["line"], [p, qq, s["line"], s["end"]]))
    if not cands:
        return list(order)
    cands = [x[-1] for x in sorted(cands, key=lambda x: x[:3])]
    fused, first = defaultdict(float), {}
    for lst in (order[len(named):], cands):
        for r, x in enumerate(lst):
            k = (x[0], x[1])
            fused[k] += 1 / (K + r + 1)
            first.setdefault(k, list(x))
    have = {(x[0], x[1]) for x in named}
    rest = sorted((k for k in fused if k not in have), key=lambda k: (-fused[k], k[0], first[k][2]))
    return [list(x) for x in named] + [first[k] for k in rest]


# replay --select NAME: fn(ctx) -> [[path, q, line, end], ...], which starts with exactly ctx["named"]. ctx holds
# "repo", "task", "earlier" (the landed tasks before it), "seed" (rank()'s result), "files" (the index at the task's
# parent), "texts" ({path: text} of the seed's chosen files there) and "named" (_named_first's prefix).
SELECTORS = {"bm25": _sel_bm25, "simtask": _sel_simtask}


def _after(repo, sha):
    """The full sha of `sha` and the set of commits it contains (itself and its ancestors)."""
    rc, full, _ = gitio.git_rc(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    if rc or not full:
        raise ValueError(f"--after {sha}: no such commit in {repo}")
    return full, set(gitio.git(repo, "rev-list", full).split())


def replay(repo, board, pack_budget=0, after=None, select=None):
    """Rank every landed task from what was known before it, and score the ranking against what it changed. With a
    `pack_budget`, also cut each task's pack and score it against the hunks the task changed. `after` (a commit) adds
    an "eval" slice of the tasks whose commit it does not contain; `select` (a SELECTORS name, needs a pack) cuts a
    second, candidate pack per task from the selector's order and pairs it with today's."""
    if select is not None:
        if pack_budget <= 0:
            raise ValueError("--select needs --pack BYTES")
        if select not in SELECTORS:
            raise ValueError(f"--select {select}: not one of {', '.join(sorted(SELECTORS))}")
    if after is not None:
        after, before = _after(repo, after)
    tasks = landed_tasks(repo, board)
    rows, biggest, evals = [], 0, []
    for i, t in enumerate(tasks):
        files = index(repo, t["parent"])
        gold = [p for p in t["changed"] if p in files]
        if not gold:
            continue
        seed = rank(t["title"], t["body"], files, tasks[:i])
        seed["head"] = t["parent"]
        biggest = max(biggest, len(text(seed).encode()))       # today's section alone, never the pack
        rows.append({"id": t["id"], "gold": gold, "top5": seed["ranked"][:5], "named": seed["named"],
                     "fused": metrics(seed["ranked"], gold), "baseline": metrics(seed["named"], gold)})
        if after is not None and t["sha"] not in before:
            evals.append(rows[-1])
        if pack_budget > 0:
            texts, tests, allh = _pack_inputs(repo, t, seed, files)
            rows[-1]["pack"] = _pack_row(t, seed["order"], files, pack_budget, texts, tests, allh)
            if select is not None:
                chosen = [f["path"] for f in seed["files"]]
                ctx = {"repo": repo, "task": t, "earlier": tasks[:i], "seed": seed, "files": files, "texts": texts,
                       "named": _named_first(f"{t['title']}\n{t['title']}\n{t['body']}", chosen, files)}
                order = SELECTORS[select](ctx)
                if [list(x) for x in order[:len(ctx["named"])]] != ctx["named"]:
                    raise ValueError(f"selector {select} dropped the named prefix on {t['id']}")
                rows[-1]["pack"]["cand"] = _pack_row(t, order, files, pack_budget, texts, tests, allh)
    keys = ("R@5", "hit@5", "P@5", "MRR")
    res = {"n": len(rows),
           "fused": {k: _mean([r["fused"] for r in rows], k) for k in keys},
           "named": {k: _mean([r["baseline"] for r in rows], k) for k in keys},
           "max_text_bytes": biggest, "tasks": rows}
    if after is not None:
        res["after"] = after
        res["eval_ids"] = [r["id"] for r in evals]
        res["eval"] = {"n": len(evals), "fused": {k: _mean([r["fused"] for r in evals], k) for k in keys},
                       "named": {k: _mean([r["baseline"] for r in evals], k) for k in keys}}
    if pack_budget > 0:
        def num(r):
            return int(re.sub(r"\D", "", r["id"]) or 0)
        slices = {"all": rows, "held_out": [r for r in rows if num(r) > PACK_CUT],
                  "post_t089": [r for r in rows if num(r) > 89]}
        if after is not None:
            slices["eval"] = evals
        res["pack"] = {"budget": pack_budget, **{s: _pack_slice(r["pack"] for r in rs) for s, rs in slices.items()}}
        if select is not None:
            res["pack"]["select"] = select
            res["pack"]["cand"] = {s: _pack_slice(r["pack"]["cand"] for r in rs) for s, rs in slices.items()}
            res["pack"]["paired"] = {s: _paired(rs) for s, rs in slices.items()}
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m hamstercule.seed", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="score the seed on the landed tasks of a repository's history")
    r.add_argument("--repo", required=True, help="a repository directory or a git bundle")
    r.add_argument("--board", required=True, help="the directory holding Tnnn.json and Tnnn/report.md")
    r.add_argument("--out", help="write the result here as JSON too")
    r.add_argument("--pack", type=int, default=0,
                   help="score a function-level evidence pack at this byte budget (e.g. 6000)")
    r.add_argument("--after", metavar="SHA",
                   help="also score an \"eval\" slice: the landed tasks whose commit SHA does not contain")
    r.add_argument("--select", metavar="NAME", choices=sorted(SELECTORS),
                   help="pair today's pack with one cut from this selector's order (needs --pack)")
    a = ap.parse_args(argv)
    if a.select is not None and a.pack <= 0:
        r.error("--select needs --pack BYTES")
    tmp = None
    try:
        repo = Path(a.repo)
        if repo.is_file():
            tmp = tempfile.mkdtemp(prefix="seed_replay_")
            subprocess.run(["git", "clone", "-q", str(repo), str(Path(tmp) / "r")], check=True)
            repo = Path(tmp) / "r"
        try:
            res = replay(repo, a.board, pack_budget=a.pack, after=a.after, select=a.select)
        except ValueError as e:
            r.error(str(e))
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    summary = {k: v for k, v in res.items() if k != "tasks"}
    print(json.dumps(summary, indent=1))
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
