"""Novelty: how close a candidate's code or diff is to the ones already tried, scored before an evaluator is paid for.

Pure and opt-in: nothing here reads the workspace, and nothing calls it until a caller does. Two scores in [0, 1]:

- `tokens`: weighted Jaccard over runs of `K` tokens, with comments and whitespace gone. When both sides are Python
  the tokens come from the normalized tree below, so a rename does not hide a copy.
- `ast`: weighted Jaccard over each tree node with its children, for Python only (None when either side is not).
  Variables and arguments are renamed by scope and docstrings dropped. It is 1.0 only for equal normalized trees.

Kept as written, because they are the code's interface or its behaviour: attributes, keyword names at a call, imports,
constants, and the names of module-level functions and classes. A tuned constant in a long file is therefore a near
duplicate: a caller that wants such candidates evaluated should pass a higher threshold.

A unified diff is scored by the lines it adds and removes; line numbers, context and index lines do not count.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import textwrap
import warnings
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field

K = 5                                       # tokens in a shingle
THRESHOLD = 0.95                            # at or above this similarity a candidate is a near duplicate
WEIGHTS = {"tokens": 0.5, "ast": 0.5}

UNPARSEABLE = (SyntaxError, ValueError, RecursionError, MemoryError)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

STRING = r'''"""(?:.*?"""|.*)|\'\'\'(?:.*?\'\'\'|.*)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*\''''
WORD = r"\$?\w+(?:\.\d+)?|[^\w\s]"
COMMENTS = {
    "python": r"#[^\n]*",
    "c": r"//[^\n]*|/\*(?:.*?\*/|.*)|(?<!\S)#(?=[\s!#]|\Z)[^\n]*",
    "text": r"(?<!\S)#[^\n]*",
}
LEXERS = {k: re.compile(f"(?P<comment>{c})|{STRING}|{WORD}", re.S) for k, c in COMMENTS.items()}
PYTHONISH = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class|if|elif|else|for|while|try|except|finally|with)\b.*:"
                       r"[ \t]*(?:#.*)?$", re.M)
C_LIKE = re.compile(r"[;{}][ \t]*(?://.*|/\*.*)?$", re.M)
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
DIFF_START = re.compile(r"\s*(?:diff |--- |@@ -|index |Index: |From |commit )")


@dataclass(frozen=True)
class NoveltyVerdict:
    """`similarity` is to `nearest_id`, whose scores by method are in `method_scores` (None: did not apply)."""
    novel: bool
    similarity: float
    nearest_id: str | int | None
    method_scores: dict = field(default_factory=dict)
    reason: str = ""

    def to_dict(self):
        return {"novel": self.novel, "similarity": self.similarity, "nearest_id": self.nearest_id,
                "method_scores": dict(self.method_scores), "reason": self.reason}


@dataclass(frozen=True)
class Profile:
    """What a text is compared by. Keep an archive's profiles to avoid parsing it again for every candidate."""
    raw: Counter
    normal: Counter | None                  # None, like `tree`, when the text is not all Python
    tree: Counter | None
    fingerprint: str


# ---- Python, with its cosmetic choices removed

class _Scope:
    def __init__(self, parent, kind):
        self.parent, self.kind = parent, kind
        self.depth = parent.depth + 1 if parent else 0
        self.names = {}                     # name -> its placeholder, "" until it is first met, None to keep it
        self.met = 0
        self.outer = {}                     # name -> "global" or "nonlocal"

    def bind(self, name, keep=False):
        if name in self.outer:
            return
        if keep or self.kind == "class":
            self.names[name] = None
        else:
            self.names.setdefault(name, "")

    def lookup(self, name):
        scope = self
        if self.outer.get(name) == "global":
            while scope.parent:
                scope = scope.parent
        elif name in self.outer:
            scope = self.parent
        while scope:
            # A class's names are not seen from the functions inside it.
            if name in scope.names and (scope is self or scope.kind != "class"):
                if scope.names[name] == "":
                    scope.names[name] = f"${scope.depth}_{scope.met}"
                    scope.met += 1
                return scope.names[name] or name
            scope = scope.parent
        return name


class _Normalize(ast.NodeTransformer):
    """Rename each variable and argument by its scope and order of appearance, and drop docstrings."""

    def __init__(self):
        self.scope = None

    def bindings(self, scope, nodes):
        """Enter in `scope` what `nodes` bind there, without going into the scopes they open."""
        stack, found = list(nodes), []
        while stack:
            n = stack.pop()
            found.append(n)
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                scope.outer.update(dict.fromkeys(n.names, type(n).__name__.lower()))
            if isinstance(n, (*FUNCTIONS, ast.ClassDef)):
                # Defaults, decorators and bases run out here; the body does not.
                stack += getattr(n, "decorator_list", [])
                if isinstance(n, ast.ClassDef):
                    stack += n.bases + n.keywords
                else:
                    stack += [d for d in n.args.defaults + n.args.kw_defaults if d]
            elif isinstance(n, COMPREHENSIONS):
                # Of the names inside, only a walrus's belongs to this scope.
                stack += [w.target for w in ast.walk(n) if isinstance(w, ast.NamedExpr)]
                stack.append(n.generators[0].iter)
            else:
                stack += ast.iter_child_nodes(n)
        for n in found:
            if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
                scope.bind(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope.bind(n.name, keep=scope.kind == "module")
            elif isinstance(n, ast.alias):
                scope.bind(n.asname or n.name.split(".")[0], keep=True)
            else:                           # `except E as name` and the captures of a `match`
                name = (n.name if isinstance(n, ast.ExceptHandler) or type(n).__name__ in ("MatchAs", "MatchStar")
                        else n.rest if type(n).__name__ == "MatchMapping" else None)
                if name:
                    scope.bind(name)

    def body(self, stmts):
        """The statements, renamed, without a leading docstring."""
        if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) \
                and isinstance(stmts[0].value.value, str):
            stmts = stmts[1:]
        return [self.visit(s) for s in stmts]

    def visit_Module(self, node):
        self.scope = _Scope(None, "module")
        self.bindings(self.scope, node.body)
        node.body = self.body(node.body)
        return node

    def visit_ClassDef(self, node):
        node.name = self.scope.lookup(node.name)
        for part in ("decorator_list", "bases", "keywords"):
            setattr(node, part, [self.visit(n) for n in getattr(node, part)])
        self.scope = _Scope(self.scope, "class")
        self.bindings(self.scope, node.body)
        node.body = self.body(node.body) or [ast.Pass()]
        self.scope = self.scope.parent
        return node

    def visit_FunctionDef(self, node):
        named = not isinstance(node, ast.Lambda)
        a = node.args
        args = [x for x in (*a.posonlyargs, *a.args, a.vararg, *a.kwonlyargs, a.kwarg) if x]
        if named:
            node.name = self.scope.lookup(node.name)
            node.decorator_list = [self.visit(d) for d in node.decorator_list]
            node.returns = node.returns and self.visit(node.returns)
        a.defaults = [self.visit(d) for d in a.defaults]
        a.kw_defaults = [d and self.visit(d) for d in a.kw_defaults]
        for x in args:
            x.annotation = x.annotation and self.visit(x.annotation)
        self.scope = _Scope(self.scope, "function")
        for x in args:
            self.scope.bind(x.arg)
        self.bindings(self.scope, node.body if named else [node.body])
        for x in args:
            x.arg = self.scope.lookup(x.arg)
        node.body = (self.body(node.body) or [ast.Pass()]) if named else self.visit(node.body)
        self.scope = self.scope.parent
        return node

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_ListComp(self, node):
        first = node.generators[0]
        first.iter = self.visit(first.iter)     # runs in the scope around the comprehension
        self.scope = _Scope(self.scope, "function")
        for g in node.generators:
            for n in ast.walk(g.target):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    self.scope.bind(n.id)
        for g in node.generators:
            g.target = self.visit(g.target)
            if g is not first:
                g.iter = self.visit(g.iter)
            g.ifs = [self.visit(i) for i in g.ifs]
        for part in ("key", "value", "elt"):
            if getattr(node, part, None):
                setattr(node, part, self.visit(getattr(node, part)))
        self.scope = self.scope.parent
        return node

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def visit_Constant(self, node):
        node.kind = None                        # u"x" is "x"
        return node

    def visit_Name(self, node):
        node.id = self.scope.lookup(node.id)
        return node

    def visit_Global(self, node):
        node.names = [self.scope.lookup(n) for n in node.names]
        return node

    visit_Nonlocal = visit_Global

    def visit_ExceptHandler(self, node):
        node.name = node.name and self.scope.lookup(node.name)
        return self.generic_visit(node)

    visit_MatchAs = visit_MatchStar = visit_ExceptHandler

    def visit_MatchMapping(self, node):
        node.rest = node.rest and self.scope.lookup(node.rest)
        return self.generic_visit(node)


def _label(node):
    """A node by itself: its type and plain fields, with every renamed variable alike."""
    if isinstance(node, ast.Constant):
        return f"{type(node.value).__name__}:{node.value!r}"
    out = [type(node).__name__]
    for name, value in ast.iter_fields(node):
        if name == "type_comment" or isinstance(value, ast.AST):
            continue
        for v in value if isinstance(value, list) else [value]:
            if isinstance(v, (str, int)):
                out.append(f"{name}={'$' if isinstance(v, str) and v.startswith('$') else v}")
    return " ".join(out)


def _python(text):
    """(normalized source, tree features) of Python text, or None when it is not Python."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")     # an odd escape in a candidate is not ours to report
            tree = _Normalize().visit(ast.parse(text))
        features = Counter()
        for node in ast.walk(tree):
            if isinstance(node, ast.expr_context):
                continue
            children = tuple((name, _label(c)) for name, value in ast.iter_fields(node)
                             for c in (value if isinstance(value, list) else [value])
                             if isinstance(c, ast.AST) and not isinstance(c, ast.expr_context))
            features[(_label(node), children)] += 1
        if tree.body:
            # Labels do not say which variable is which; the whole tree does.
            features[("whole", ast.dump(tree))] += 1
        return ast.unparse(tree), features
    except UNPARSEABLE:
        return None


# ---- Any text, and diffs

def _tokens(text, lexer):
    return [m.group() for m in LEXERS[lexer].finditer(text) if m.lastgroup != "comment"]


def _shingles(tokens):
    if not tokens:
        return Counter()
    return Counter(tuple(tokens[i:i + K]) for i in range(max(1, len(tokens) - K + 1)))


def _changes(text):
    """A unified diff as [(path, sign, lines)], one for each side of each unbroken run of changed lines."""
    lines = text.split("\n")
    out, run, path, inside = [], {"-": [], "+": []}, "", False

    def flush():
        for sign, changed in run.items():
            if changed:
                out.append((path, sign, "\n".join(changed)))
                run[sign] = []

    for i, line in enumerate(lines):
        after = lines[i + 1] if i + 1 < len(lines) else ""
        # Only a header is followed by "+++" and then a hunk: a removed "-- x" is not taken for one.
        header = (line.startswith("--- ") and after.startswith("+++ ")
                  and (not inside or HUNK.match("\n".join(lines[i + 2:i + 3]))))
        if HUNK.match(line):
            flush()
            inside = True
        elif header or line.startswith("diff ") or line == "-- ":
            flush()
            inside = False
            if header:
                new, old = (re.sub(r"^[ab]/", "", s[4:].split("\t")[0].strip()) for s in (after, line))
                path = old if new == "/dev/null" else new
        elif inside and line[:1] in run and line:
            run[line[0]].append(line[1:])
        elif inside and not line.startswith("\\"):
            flush()
    flush()
    return out


def is_diff(text):
    """Whether a text is a unified diff, and not code that quotes one."""
    return bool(DIFF_START.match(text) and HUNK.search(text))


def profile(text):
    """The `Profile` of a candidate's source or unified diff."""
    if not isinstance(text, str):
        raise TypeError(f"a candidate's code must be text, not {type(text).__name__}")
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    diff = is_diff(text)
    parts = _changes(text) if diff else [("", "+", text)]
    pythons = [_python(textwrap.dedent(source) if diff else source) for _, _, source in parts]
    python = bool(pythons) and all(pythons) # one part that is not Python: every part is compared as written
    whole = "\n".join(source for _, _, source in parts)
    if python or PYTHONISH.search(whole) or any(path.endswith((".py", ".pyi")) for path, _, _ in parts):
        lexer = "python"
    else:
        lexer = "c" if C_LIKE.search(whole) else "text"
    raw, normal, tree = totals = Counter(), Counter(), Counter()
    seen = []
    for path in {path for path, _, _ in parts if path}:
        for total in totals:
            total[("path", path)] = 1
    for (path, sign, source), parsed in zip(parts, pythons):
        plain = _tokens(source, lexer)
        same, features = (_tokens(parsed[0], lexer), parsed[1]) if python else (plain, Counter())
        seen.append([path, sign, same])
        for total, pieces in zip(totals, (_shingles(plain), _shingles(same), features)):
            for piece, n in pieces.items():
                # What is added counts as plain code does, so a diff that creates a file matches that file.
                total[piece if sign == "+" else ("-", piece)] += n
    digest = hashlib.sha256(json.dumps(seen).encode()).hexdigest()
    return Profile(raw, normal if python else None, tree if python else None, digest)


def fingerprint(text):
    """A digest that cosmetic edits do not change, nor a diff's line numbers, context and index lines."""
    return profile(text).fingerprint


# ---- Scores

def _jaccard(a, b):
    """Weighted Jaccard, so repeating a piece counts. Two empty sides are alike."""
    if not a and not b:
        return 1.0
    if len(b) < len(a):
        a, b = b, a
    shared = sum(min(n, b[s]) for s, n in a.items() if s in b)
    return shared / (sum(a.values()) + sum(b.values()) - shared)


def _profiled(x):
    return x if isinstance(x, Profile) else profile(x)


def token_similarity(a, b):
    a, b = _profiled(a), _profiled(b)
    if a.normal is not None and b.normal is not None:
        return _jaccard(a.normal, b.normal)
    return _jaccard(a.raw, b.raw)


def ast_similarity(a, b):
    """None when either side is not Python."""
    a, b = _profiled(a), _profiled(b)
    return None if a.tree is None or b.tree is None else _jaccard(a.tree, b.tree)


def _weights(weights):
    weights = dict(WEIGHTS if weights is None else weights)
    unknown = sorted(set(weights) - set(WEIGHTS), key=str)
    if unknown:
        raise ValueError(f"unknown novelty method {unknown[0]!r}: use {', '.join(WEIGHTS)}")
    if (not all(not isinstance(w, bool) and isinstance(w, (int, float)) and math.isfinite(w) and w >= 0
                for w in weights.values())
            or not 0 < sum(weights.values()) < math.inf):
        raise ValueError("novelty weights must be finite, not negative, and not all zero")
    return weights


def _combine(scores, weights):
    """The weighted mean of the methods that apply; the token score when none with a weight does."""
    used = [(s, weights.get(m, 0)) for m, s in scores.items() if s is not None and weights.get(m, 0)]
    if not used:
        return scores["tokens"]
    return min(1.0, sum(s * w for s, w in used) / sum(w for _, w in used))


def similarity(a, b, weights=None):
    """(combined score, scores by method) of two texts or profiles."""
    a, b, weights = _profiled(a), _profiled(b), _weights(weights)
    scores = {"tokens": token_similarity(a, b), "ast": ast_similarity(a, b)}
    return _combine(scores, weights), scores


def _source(x):
    """The text or profile in a candidate: itself, or a record's `code` or `diff`."""
    if isinstance(x, Mapping):
        for name in ("code", "diff"):
            if x.get(name) is not None:
                return x[name]
        raise ValueError("a candidate record needs `code` or `diff`")
    return x


def _entries(archive):
    if isinstance(archive, Mapping):
        archive = archive.items()
    for e in archive:
        cid, source = (e.get("id"), e) if isinstance(e, Mapping) else e
        if isinstance(cid, bool) or not isinstance(cid, (str, int)):
            raise TypeError(f"an archive entry's id must be text or a whole number, not {cid!r}")
        yield cid, _source(source)


def check_novelty(candidate, archive, threshold=THRESHOLD, weights=None):
    """Whether `candidate` is new enough to evaluate: its similarity to every archive entry is below `threshold`.

    `candidate` is source text, a unified diff, a `Profile`, or a record with one of them as `code` or `diff`.
    `archive` maps ids to those, or lists (id, source) pairs or records with an `id`. `weights` gives each method's
    share; one left out counts for nothing. Of equally near entries the lowest id is named, numbers before text.
    """
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        raise ValueError("the novelty threshold must be from 0 to 1")
    weights = _weights(weights)
    mine = _profiled(_source(candidate))
    best = None
    for cid, source in _entries(archive):
        score, scores = similarity(mine, source, weights)
        rank = (-score, isinstance(cid, str), cid)
        if best is None or rank < best[0]:
            best = rank, cid, score, scores
    if best is None:
        return NoveltyVerdict(True, 0.0, None, dict.fromkeys(WEIGHTS), "the archive is empty")
    _, cid, score, scores = best
    novel = score < threshold
    parts = ", ".join(f"{m} {'n/a' if s is None else format(s, '.3f')}" for m, s in scores.items())
    return NoveltyVerdict(novel, score, cid, scores,
                          f"{'novel' if novel else 'near duplicate'}: similarity {score:.3f} to {cid} is "
                          f"{'below' if novel else 'at or above'} the threshold {threshold:g} ({parts})")
