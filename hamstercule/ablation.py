"""Opt-in post-win ablation (MLE-STAR): which blocks of a winning diff earned the score, and which only came along?

`decompose_diff` cuts the winner's change into blocks, `reconstruct` rebuilds the files with any subset of them, and
`select_pruned_subset` leaves one block out at a time, then drops together those that made no difference. Pure functions
and records: nothing here reads a file, runs an evaluator or looks at a clock, and no run uses it unless its caller does.

Files are `{path: text}`, each text a str or bytes. The work is done on bytes, so line endings survive exactly."""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
from dataclasses import asdict, dataclass, field, replace

GRANULARITIES = ("semantic", "hunk", "file")
MODES = ("max", "min")
CLASSES = ("essential", "beneficial", "neutral_cargo_cult", "harmful", "required_structural", "timeout_kept",
           "coupled_kept", "unablated_kept")
SNIFF = 8 * 1024                # a NUL this early makes a file binary
LARGE = 5 * 1024 * 1024         # a file above this is one block, always kept
JOIN_LINES = 3                  # hunks this few unchanged lines apart are one block
BIG_CLASS = 80                  # a changed class longer than this is cut into its methods
QUICK_DIFF = 2000               # above this many lines, both sides together, difflib may skip very common ones
_CANNOT_PARSE = (SyntaxError, ValueError, RecursionError, MemoryError)


# ---- blocks

@dataclass(frozen=True)
class Edit:
    """Lines [old_lo, old_hi) of the base become `new`, which is lines [new_lo, new_hi) of the candidate."""
    old_lo: int
    old_hi: int
    new_lo: int
    new_hi: int
    new: bytes


@dataclass(frozen=True)
class Block:
    """One part of a diff that is kept or dropped as a whole. Either `edits` (line spans of a text file) or, for the
    kinds in `WHOLE`, the whole file: `content`, None when the candidate deleted it."""
    id: str
    path: str
    kind: str                       # py_symbol | hunk | file | file_add | file_del | binary_file | large_file
    edits: tuple = ()
    symbol: str = ""
    content: bytes | None = None
    added: int = 0
    removed: int = 0
    status: str = "ablatable"       # or unablated_kept: over the cap or too large, so never dropped
    priority: str = "normal"        # or low_drop: imports, tried last
    base_sha: str | None = None     # of the file this was cut from; None when it was not there
    text: bool = True               # the candidate's file was a str

    @property
    def size(self):
        return self.added + self.removed

    def to_dict(self):
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["content"] = _pack(self.content)
        d["edits"] = [{**asdict(e), "new": _pack(e.new)} for e in self.edits]
        return d

    @classmethod
    def from_dict(cls, d):
        d = dict(d)
        d["content"] = _unpack(d.get("content"))
        d["edits"] = tuple(Edit(**{**e, "new": _unpack(e["new"])}) for e in d.get("edits", ()))
        return cls(**d)


WHOLE = ("file_add", "file_del", "binary_file", "large_file")


def _pack(raw):
    """Bytes as JSON: the text itself when it is UTF-8, else hex."""
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"hex": raw.hex()}


def _unpack(v):
    if v is None:
        return None
    return bytes.fromhex(v["hex"]) if isinstance(v, dict) else v.encode("utf-8")


def _raw(v, path):
    if isinstance(v, str):
        return v.encode("utf-8", "surrogatepass")
    if isinstance(v, bytes):
        return v
    raise TypeError(f"{path}: a file must be str or bytes, not {type(v).__name__}")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _binary(raw):
    if b"\0" in raw[:SNIFF]:
        return True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _codes(a, b):
    """difflib's opcodes between two lists, with what both start and end with taken off first."""
    lo, end, tail = 0, min(len(a), len(b)), 0
    while lo < end and a[lo] == b[lo]:
        lo += 1
    while tail < end - lo and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    i, j = len(a) - tail, len(b) - tail
    codes = [("equal", 0, lo, 0, lo)] if lo else []
    if lo < i or lo < j:
        quick = i + j - 2 * lo > QUICK_DIFF
        codes += [(op, i1 + lo, i2 + lo, j1 + lo, j2 + lo) for op, i1, i2, j1, j2 in
                  difflib.SequenceMatcher(None, a[lo:i], b[lo:j], autojunk=quick).get_opcodes()]
    return codes + [("equal", i, len(a), j, len(b))] * bool(tail)


def _hunks(a, b):
    """The changed line spans (old_lo, old_hi, new_lo, new_hi) between two lists of lines, with no context."""
    return [tuple(spans) for op, *spans in _codes(a, b) if op != "equal"]


def _edit(span, new_lines):
    return Edit(*span, b"".join(new_lines[span[2]:span[3]]))


# ---- Python: a file as a row of segments, one a statement

@dataclass
class _Segment:
    start: int          # the row covers the file: each segment starts where the one before it ends
    end: int
    kind: str           # def | imports | assign | stmt | tail
    name: str
    text: bytes = b""   # without the blank lines before it and the line ending after it

    @property
    def key(self):
        return self.kind, self.name


def _parse(raw, lines):
    try:
        tree = ast.parse(raw)
    except _CANNOT_PARSE:
        return None
    if tree.body and tree.body[-1].end_lineno > len(lines):
        return None         # an encoding cookie that decodes to other lines than the file has
    return tree


def _first_line(node):
    return min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", ())]) - 1


def _comment(line):
    return line.lstrip().startswith(b"#")


def _named(node, prefix):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return "def", prefix + node.name
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return "imports", prefix + "imports"
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return "assign", prefix + ", ".join(ast.unparse(t) for t in targets)
    return "stmt", f"{prefix}<{type(node).__name__.lower()}>"


def _class_header(node, lines):
    """The line where a class's body starts, its leading comments included; None when it shares one with the header."""
    first = node.body[0]
    at = _first_line(first)
    if at < node.lineno or lines[at][:first.col_offset].strip():
        return None
    while at > node.lineno and (not lines[at - 1].strip() or _comment(lines[at - 1])):
        at -= 1
    return at


def _statements(body, lines, split, prefix=""):
    row = []
    for node in body:
        start, end = _first_line(node), node.end_lineno
        kind, name = _named(node, prefix)
        if row and (start < row[-1].end or (kind, name) == row[-1].key and kind in ("def", "imports")):
            row[-1].end = max(end, row[-1].end)     # `a = 1; b = 2`, a run of imports, a property and its setter
            continue
        while end < len(lines) and _comment(lines[end]) and \
                len(lines[end]) - len(lines[end].lstrip()) > node.col_offset:
            end += 1                                # a comment that closes the body
        if not prefix and name in split and isinstance(node, ast.ClassDef):
            row.append(_Segment(start, _class_header(node, lines), kind, name))
            row += _statements(node.body, lines, (), f"{name}.")
            row[-1].end = max(end, row[-1].end)
        else:
            row.append(_Segment(start, end, kind, name))
    return row


def _segments(tree, lines, split):
    row = _statements(tree.body, lines, split)
    at = 0
    for s in row:
        s.start, at = at, s.end         # comments and blank lines belong to what follows them
    if at < len(lines):
        row.append(_Segment(at, len(lines), "tail", "<end of file>"))
    for s in row:
        body = s.start
        while body < s.end and not lines[body].strip():
            body += 1
        s.text = b"".join(lines[body:s.end]).rstrip(b"\r\n")
    return row


def _split_classes(old_tree, new_tree, old, new):
    """The classes to cut into methods: on both sides, and long on one. A class only one side has stays whole."""
    found = []
    for tree, lines in ((old_tree, old), (new_tree, new)):
        names = [n.name for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
        found.append({n.name: n.end_lineno - n.lineno + 1 for n in tree.body
                      if isinstance(n, ast.ClassDef) and names.count(n.name) == 1
                      and _class_header(n, lines) is not None})
    a, b = found
    return {name for name in a if name in b and max(a[name], b[name]) > BIG_CLASS}


def _match(old_row, new_row):
    """Pairs of (old segment or None, new segment or None, old index, new index), in file order. Statements that are
    the same text pair first, then what is left between them by name."""
    for op, i1, i2, j1, j2 in _codes([s.text for s in old_row], [s.text for s in new_row]):
        if op == "equal":
            yield from ((old_row[i], new_row[j], i, j) for i, j in zip(range(i1, i2), range(j1, j2)))
            continue
        for op, p1, p2, q1, q2 in _codes([s.key for s in old_row[i1:i2]], [s.key for s in new_row[j1:j2]]):
            olds, news = range(i1 + p1, i1 + p2), range(j1 + q1, j1 + q2)
            if op == "equal" or len(olds) == len(news) == 1:        # one for one in the same place: a rename
                yield from ((old_row[i], new_row[j], i, j) for i, j in zip(olds, news))
            else:
                yield from ((old_row[i], None, i, news.start) for i in olds)
                yield from ((None, new_row[j], olds.stop, j) for j in news)


def _semantic(path, old_raw, new_raw, old, new):
    """The blocks of a changed Python file, one a function, class, method, import section or statement; None when
    either side cannot be read as Python."""
    old_tree, new_tree = _parse(old_raw, old), _parse(new_raw, new)
    if old_tree is None or new_tree is None:
        return None
    split = _split_classes(old_tree, new_tree, old, new)
    try:
        old_row, new_row = _segments(old_tree, old, split), _segments(new_tree, new, split)
    except RecursionError:      # a target nested deeper than ast.unparse goes
        return None

    def start(row, i, lines):
        return row[i].start if i < len(row) else len(lines)

    groups, order, loose, one_sided = {}, [], [], {}        # order: the group of each edit, None = only blank lines
    for a, b, i, j in _match(old_row, new_row):
        if a and b:
            spans = [(a.start + i1, a.start + i2, b.start + j1, b.start + j2) for i1, i2, j1, j2 in
                     _hunks(old[a.start:a.end], new[b.start:b.end])]
        else:
            at, to = start(old_row, i, old), start(new_row, j, new)
            spans = [(at, a.end if a else at, to, b.end if b else to)]
        if not spans:
            continue
        edits = [_edit(s, new) for s in spans]
        seg = b or a
        if (a.text if a else b"") == (b.text if b else b""):
            loose.append((len(order), edits))
            order.append(None)
            continue
        if seg.kind in ("def", "imports"):
            group = seg.key
        else:
            group = ("at", len(order))
            if not (a and b):       # a statement that moved is one block: a removal and an addition
                token = seg.key if seg.kind == "assign" else ("text", seg.text)
                if (bool(b), token) in one_sided:
                    group = one_sided.pop((bool(b), token))
                else:
                    one_sided[bool(a), token] = group
        order.append(group)
        groups.setdefault(group, (seg, []))[1].extend(edits)
    real = [i for i, g in enumerate(order) if g is not None]
    for i, edits in loose:          # blank lines go with the nearest change
        if real:
            groups[order[min(real, key=lambda r: abs(r - i))]][1].extend(edits)
        else:
            groups.setdefault("blank", (_Segment(0, 0, "stmt", "<blank lines>"), []))[1].extend(edits)
    return [_text_block(path, "py_symbol", edits, seg.name, "low_drop" if seg.kind == "imports" else "normal")
            for seg, edits in groups.values()]


# ---- the diff

def _text_block(path, kind, edits, symbol="", priority="normal"):
    edits = tuple(sorted(edits, key=lambda e: (e.old_lo, e.new_lo)))
    return Block("", path, kind, edits, symbol, None, sum(e.new_hi - e.new_lo for e in edits),
                 sum(e.old_hi - e.old_lo for e in edits), priority=priority)


def _file_blocks(path, old_raw, new_raw, granularity):
    present = [r for r in (old_raw, new_raw) if r is not None]
    large, binary = any(len(r) > LARGE for r in present), any(_binary(r) for r in present)
    if binary or large or len(present) == 1:
        kind = "binary_file" if binary else "file_add" if old_raw is None else "file_del" if new_raw is None else \
            "large_file"
        added, removed = (0 if r is None else 1 if binary else len(r.splitlines()) for r in (new_raw, old_raw))
        return [Block("", path, kind, content=new_raw, added=added, removed=removed,
                      status="unablated_kept" if large else "ablatable")]
    old, new = old_raw.splitlines(True), new_raw.splitlines(True)       # bytes: only \n, \r and \r\n end a line
    if granularity == "semantic" and path.endswith(".py"):
        blocks = _semantic(path, old_raw, new_raw, old, new)
        if blocks is not None:
            return blocks
    edits = [_edit(s, new) for s in _hunks(old, new)]
    if granularity == "file":
        return [_text_block(path, "file", edits)]
    runs = []
    for e in edits:
        if runs and e.old_lo - runs[-1][-1].old_hi <= JOIN_LINES:
            runs[-1].append(e)
        else:
            runs.append([e])
    return [_text_block(path, "hunk", run) for run in runs]


def _place(block):
    return (block.path, block.edits[0].old_lo, block.edits[0].new_lo) if block.edits else (block.path, 0, 0)


def _join(blocks):
    """Neighbours in one file as one block."""
    if len(blocks) == 1:
        return blocks[0]
    symbols = [b.symbol for b in blocks if b.symbol]
    return _text_block(blocks[0].path, blocks[0].kind, [e for b in blocks for e in b.edits], ", ".join(symbols),
                       "low_drop" if all(b.priority == "low_drop" for b in blocks) else "normal")


def _coalesce(blocks, extra):
    """`blocks` (sorted) with up to `extra` fewer: neighbours in one file joined, the closest first."""
    gaps = []
    for i, (a, b) in enumerate(zip(blocks, blocks[1:])):
        if a.path == b.path and a.edits and b.edits:
            gaps.append((max(0, b.edits[0].old_lo - a.edits[-1].old_hi), i))
    joined = {i for _, i in sorted(gaps)[:extra]}
    runs = []
    for i, b in enumerate(blocks):
        if i - 1 in joined:
            runs[-1].append(b)
        else:
            runs.append([b])
    return [_join(run) for run in runs]


def _swapped(gone, added):
    """The paths where a file gave way to a directory or the other way round: neither can be there without the other's
    going, so both changes are kept."""
    out = set()
    for paths, others in ((gone, added), (added, gone)):
        for path in paths:
            above = path.split("/")
            for n in range(1, len(above)):
                if "/".join(above[:n]) in others:
                    out |= {path, "/".join(above[:n])}
    return out


def decompose_diff(base_files, cand_files, granularity="semantic", max_blocks=8):
    """The change from `base_files` to `cand_files` as a list of `Block`s, B01 on, by path and place; the same input
    gives the same blocks, and all of them together are exactly the candidate.

    semantic: one block a changed function, class (a method, in a long one), import section or top-level statement of a
    Python file; other files, and Python that does not parse, by hunk. hunk: every file by hunk. file: one block a file.
    A file that is added, deleted, binary or over `LARGE` is always one block. Above `max_blocks`, the closest blocks of
    a file are joined, and then the smallest are marked `unablated_kept`: they stay in every variant."""
    if granularity not in GRANULARITIES:
        raise ValueError(f"granularity must be one of {', '.join(GRANULARITIES)}, not {granularity!r}")
    _count(max_blocks, "max_blocks")
    found = []
    for path in sorted(set(base_files) | set(cand_files)):
        old = _raw(base_files[path], path) if path in base_files else None
        new = _raw(cand_files[path], path) if path in cand_files else None
        if old == new:
            continue
        sha, text = None if old is None else _sha(old), isinstance(cand_files.get(path, base_files.get(path)), str)
        blocks = _file_blocks(path, old, new, granularity)
        found += [(b, sha, text) for b in blocks]
    swapped = _swapped({b.path for b, _, _ in found if b.path not in cand_files},
                       {b.path for b, _, _ in found if b.path not in base_files})
    found = [(replace(b, status="unablated_kept") if b.path in swapped else b, sha, text) for b, sha, text in found]
    facts = {b.path: (sha, text) for b, sha, text in found}
    pinned = [b for b, _, _ in found if b.status != "ablatable"]
    blocks = sorted((b for b, _, _ in found if b.status == "ablatable"), key=_place)
    if len(blocks) > max_blocks:
        blocks = _coalesce(blocks, len(blocks) - max_blocks)
    if len(blocks) > max_blocks:
        ranked = sorted(range(len(blocks)), key=lambda i: (-blocks[i].size, i))
        for i in ranked[max_blocks:]:
            blocks[i] = replace(blocks[i], status="unablated_kept")
    return [replace(b, id=f"B{n:02d}", base_sha=facts[b.path][0], text=facts[b.path][1])
            for n, b in enumerate(sorted(blocks + pinned, key=_place), 1)]


def reconstruct(base_files, blocks, keep_ids):
    """`base_files` with exactly the blocks in `keep_ids` applied, whatever order either comes in: none gives the base,
    all the candidate. Files no kept block touches are returned as they are. A block not kept is dropped even when its
    status is `unablated_kept`; `AblationPlan` is what holds on to those. ValueError when an id is unknown or a file is
    not the one its blocks were cut from: nothing is ever applied by guess."""
    by_id = {b.id: b for b in blocks}
    keep = set(keep_ids)
    if len(by_id) != len(blocks):
        raise ValueError("two blocks have the same id")
    if keep - set(by_id):
        raise ValueError(f"no such block: {', '.join(sorted(map(str, keep - set(by_id))))}")
    out, touched = dict(base_files), {}
    for b in blocks:
        if b.id in keep:
            touched.setdefault(b.path, []).append(b)
    for path, parts in sorted(touched.items()):
        old = _raw(base_files[path], path) if path in base_files else None
        if any(b.base_sha != (None if old is None else _sha(old)) for b in parts):
            raise ValueError(f"{path} is not the file these blocks were cut from")
        if parts[0].kind in WHOLE:
            new = parts[0].content
        else:
            new = _splice(old, [e for b in parts for e in b.edits], path)
        if new is None:
            out.pop(path, None)
        else:
            out[path] = new.decode("utf-8", "surrogatepass") if parts[0].text else new
    return out


def _splice(old, edits, path):
    lines, pieces, at = old.splitlines(True), [], 0
    for e in sorted(edits, key=lambda e: (e.old_lo, e.new_lo)):
        if not at <= e.old_lo <= e.old_hi <= len(lines):
            raise ValueError(f"{path}: blocks overlap or lie outside the file")
        pieces += lines[at:e.old_lo]
        pieces.append(e.new)
        at = e.old_hi
    pieces = [p for p in pieces + lines[at:] if p]
    eol = b"\r\n" if b"\r\n" in old else b"\n"
    for i, p in enumerate(pieces[:-1]):
        if not p.endswith((b"\n", b"\r")):      # the last line of one side, now with more after it
            pieces[i] = p + eol
    return b"".join(pieces)


def check_python_syntax(files):
    """{path: what is wrong} for each .py file that does not compile; {} when all do. Nothing is executed."""
    bad = {}
    for path in sorted(files):
        if path.endswith(".py"):
            try:
                compile(_raw(files[path], path), path, "exec", dont_inherit=True)
            except SyntaxError as e:
                bad[path] = f"line {e.lineno}: {e.msg}" if e.lineno else str(e.msg)
            except _CANNOT_PARSE as e:
                bad[path] = f"{type(e).__name__}: {e}"
    return bad


# ---- scores

def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < float("inf")      # nan is not


def _count(v, what, low=1):
    if isinstance(v, bool) or not isinstance(v, int) or v < low:
        raise ValueError(f"{what} must be a whole number of at least {low}, not {v!r}")


def _mode(v):
    if v not in MODES:
        raise ValueError(f"mode must be 'max' or 'min', not {v!r}")


def _margin(v, what):
    if not _finite(v) or v < 0:
        raise ValueError(f"{what} must be a finite number of at least 0, not {v!r}")


def oriented_delta(score, reference, mode="max"):
    """How much better `score` is than `reference`: above 0 is better, whichever way the score runs."""
    _mode(mode)
    return score - reference if mode == "max" else reference - score


@dataclass(frozen=True)
class Trial:
    """What came of one variant."""
    status: str                     # scored | failed | timeout | syntax (never evaluated)
    score: float | None = None
    seconds: float = 0.0
    reason: str = ""

    @classmethod
    def of(cls, result):
        """From a score, or from a record like `gate.run_eval`'s: ok, score, seconds, error (and timed_out)."""
        if isinstance(result, cls):
            return result
        if not isinstance(result, dict):
            result = {"ok": True, "score": result}
        score, error = result.get("score"), str(result.get("error") or "")
        seconds = result.get("seconds")
        seconds = seconds if _finite(seconds) and seconds > 0 else 0.0
        if result.get("timed_out") or error.startswith("evaluator timed out"):
            limit = error.partition(" timed out after ")[2].partition("s")[0]
            if not seconds and limit.replace(".", "", 1).isdecimal():
                seconds = float(limit)      # `gate.run_eval` gives a timeout's length only in its message
            return cls("timeout", None, seconds, error or "timed out")
        if not result.get("ok"):
            return cls("failed", None, seconds, error or "the evaluator failed")
        if not _finite(score):
            return cls("failed", None, seconds, error or f"no finite score: {score!r}")
        return cls("scored", score, seconds, error)


def classify_block(result, win_score, incumbent_score=None, mode="max", keep_margin=0.0, min_delta=0.0):
    """What a block did, from the winner scored without it (`result`: a score, a `Trial` or an evaluator record).

    The loss is how much worse that score is than the winner's. Beyond the larger of `keep_margin` and `min_delta` the
    block is `essential` when it is at least half of the win over the incumbent, else `beneficial`; as far the other
    way it is `harmful`; between, `neutral_cargo_cult`. No score: `timeout_kept` or `required_structural`."""
    _margin(keep_margin, "keep_margin")
    _margin(min_delta, "min_delta")
    t = Trial.of(result)
    if t.status != "scored":
        return "timeout_kept" if t.status == "timeout" else "required_structural"
    loss, margin = oriented_delta(win_score, t.score, mode), max(keep_margin, min_delta)
    if loss > margin:
        if incumbent_score is None or loss < 0.5 * oriented_delta(win_score, incumbent_score, mode):
            return "beneficial"
        return "essential"
    return "harmful" if loss < -margin else "neutral_cargo_cult"


# ---- the plan

@dataclass
class AblationPlan:
    """One winner's ablation: its blocks, the limits, and the trials so far. The trials are all the state there is, so
    a plan saved after each one (`to_dict`) and read back goes on where it stopped."""
    blocks: list
    win_score: float
    incumbent_score: float | None = None
    mode: str = "max"
    min_delta: float = 0.0
    keep_margin: float = 0.0
    drop_tolerance: float = 0.0
    prune_harmful: bool = True
    max_evals: int = 12
    max_seconds: float = 1800       # of evaluator time, as the trials report it; 0 = no limit
    min_blocks: int = 2
    trials: dict = field(default_factory=dict)      # {ids kept, in block order: Trial}

    def __post_init__(self):
        self.blocks = list(self.blocks)
        if len({b.id for b in self.blocks}) != len(self.blocks):
            raise ValueError("two blocks have the same id")
        _mode(self.mode)
        if not _finite(self.win_score):
            raise ValueError(f"win_score must be a finite number, not {self.win_score!r}")
        if self.incumbent_score is not None and not _finite(self.incumbent_score):
            raise ValueError(f"incumbent_score must be a finite number or None, not {self.incumbent_score!r}")
        for what in ("min_delta", "keep_margin", "drop_tolerance", "max_seconds"):
            _margin(getattr(self, what), what)
        _count(self.max_evals, "max_evals")
        _count(self.min_blocks, "min_blocks")

    @property
    def ids(self):
        return tuple(b.id for b in self.blocks)

    @property
    def ablatable(self):
        """The ids to leave out in turn, imports last."""
        return [b.id for b in sorted((b for b in self.blocks if b.status == "ablatable"),
                                     key=lambda b: b.priority == "low_drop")]

    @property
    def evals_used(self):
        return sum(t.status != "syntax" for t in self.trials.values())

    @property
    def evals_left(self):
        if self.max_seconds and sum(t.seconds for t in self.trials.values()) >= self.max_seconds:
            return 0
        return max(0, self.max_evals - self.evals_used)

    def subset(self, keep_ids):
        """`keep_ids` in block order, which is how `trials` names a variant."""
        keep = set(keep_ids)
        if keep - set(self.ids):
            raise ValueError(f"no such block: {', '.join(sorted(map(str, keep - set(self.ids))))}")
        return tuple(i for i in self.ids if i in keep)

    def record(self, keep_ids, result):
        """Note what came of the variant with these blocks: a score, a `Trial` or an evaluator record."""
        self.trials[self.subset(keep_ids)] = t = Trial.of(result)
        return t

    def accepts(self, trial):
        """May this variant replace the winner? It still beats the incumbent, and gives up at most `drop_tolerance`."""
        if trial.status != "scored" or oriented_delta(self.win_score, trial.score, self.mode) > self.drop_tolerance:
            return False
        return self.incumbent_score is None or (
            trial.score > self.incumbent_score + self.min_delta if self.mode == "max"
            else trial.score < self.incumbent_score - self.min_delta)       # as `gate.better` compares them

    def to_dict(self):
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["blocks"] = [b.to_dict() for b in self.blocks]
        d["trials"] = [{"keep": list(keep), **asdict(t)} for keep, t in self.trials.items()]
        return d

    @classmethod
    def from_dict(cls, d):
        d = dict(d)
        d["blocks"] = [Block.from_dict(b) for b in d["blocks"]]
        d["trials"] = {tuple(t["keep"]): Trial(**{k: v for k, v in t.items() if k != "keep"})
                       for t in d.get("trials", ())}
        return cls(**d)

    def to_json(self):
        return json.dumps(self.to_dict(), allow_nan=False, sort_keys=True)

    @classmethod
    def from_json(cls, text):
        return cls.from_dict(json.loads(text))


@dataclass(frozen=True)
class Selection:
    """What to promote. Until `done`, only `needs` counts: the blocks of the variant to score next."""
    done: bool
    adopted: bool                   # a smaller patch replaces the winner; else keep the winner as it is
    keep: tuple
    stripped: tuple
    score: float | None
    classes: dict                   # {block id: one of CLASSES}
    contributions: dict             # {block id: how much worse the winner is without it}, for those that were scored
    reason: str
    needs: tuple | None = None

    def to_dict(self):
        return {**asdict(self), "keep": list(self.keep), "stripped": list(self.stripped),
                "needs": None if self.needs is None else list(self.needs)}

    @classmethod
    def from_dict(cls, d):
        return cls(**{**d, "keep": tuple(d["keep"]), "stripped": tuple(d["stripped"]),
                      "needs": None if d.get("needs") is None else tuple(d["needs"])})


class _Needs(Exception):
    pass


def select_pruned_subset(plan, base_files, evaluate=None):
    """Leave each block out in turn, drop together those that made no difference, and when that loses the win, drop them
    one after another instead, each only if the rest still holds.

    `evaluate(files, keep_ids)` scores a variant (anything `Trial.of` reads) and what it returns is recorded in the
    plan; what it raises comes straight out, with nothing recorded for that variant. Without it the result says which
    variant is missing (`needs`): score that, `plan.record` it, and call again. A variant that breaks the syntax of a
    file the winner had right is recorded without being scored. When the limits run out, or nothing smaller is accepted,
    the winner stays as it was; at least one block always does. Confirming the final patch again or on held-out data is the caller's part."""
    full, order = plan.ids, plan.ablatable
    classes, losses = {i: "unablated_kept" for i in full}, {}
    winner = None

    def result(keep, score, reason, needs=None):
        return Selection(needs is None, keep != full, keep, tuple(i for i in full if i not in keep), score,
                         {i: classes[i] for i in full}, dict(losses), reason, needs)

    def broken(files):
        nonlocal winner
        paths = {b.path for b in plan.blocks}
        bad = check_python_syntax({p: v for p, v in files.items() if p in paths})
        if bad and winner is None:
            winner = check_python_syntax({p: v for p, v in reconstruct(base_files, plan.blocks, full).items()
                                          if p in paths})
        return "; ".join(f"{p}: {why}" for p, why in bad.items() if p not in winner)

    def trial(keep, spare=0):
        """The variant's trial; None when the limits leave no more than `spare` evaluations."""
        keep = plan.subset(keep)
        if not keep:
            return Trial("failed", reason="without any block it is the incumbent")      # noise must not promote it
        if keep in plan.trials:
            return plan.trials[keep]
        files = reconstruct(base_files, plan.blocks, keep)
        why = broken(files)
        if why:
            return plan.record(keep, Trial("syntax", reason=why))
        if plan.evals_left <= spare:
            return None
        if evaluate is None:
            raise _Needs(keep)
        return plan.record(keep, evaluate(files, keep))

    def without(keep, *drop):
        return tuple(i for i in keep if i not in drop)

    if len(order) < max(plan.min_blocks, 2 if len(full) == len(order) else 1):
        return result(full, plan.win_score, "too few blocks to ablate")
    try:
        droppable = ("neutral_cargo_cult", "harmful") if plan.prune_harmful else ("neutral_cargo_cult",)
        drop = []
        for i in order:
            # Once two can go, one evaluation is kept back to check what is left without both.
            t = trial(without(full, i), spare=1 if len(drop) > 1 else 0)
            if t is None:
                continue
            classes[i] = classify_block(t, plan.win_score, plan.incumbent_score, plan.mode, plan.keep_margin,
                                        plan.min_delta)
            if t.status == "scored":
                losses[i] = oriented_delta(plan.win_score, t.score, plan.mode)
            if classes[i] in droppable:
                drop.append(i)
        untried = sum(classes[i] == "unablated_kept" for i in order)
        cut_short = f"; the limits left {untried} untried" if untried else ""
        if not drop:
            return result(full, plan.win_score, "no block was found to drop" + cut_short)
        keep = without(full, *drop)
        t = trial(keep)
        if t is not None and plan.accepts(t):
            return result(keep, t.score, f"{len(drop)} of {len(full)} blocks were not needed" + cut_short)
        # Two of them may each do for the other, so that only both together are missed.
        keep, score, ran_out = full, plan.win_score, t is None
        late = {b.id: b.priority == "low_drop" for b in plan.blocks}
        for i in sorted(drop, key=lambda i: (late[i], losses[i], full.index(i))):
            t = trial(without(keep, i))
            if t is None:
                ran_out = True
            elif plan.accepts(t):
                keep, score = without(keep, i), t.score
            else:
                classes[i] = "coupled_kept"
        what = f"dropped one at a time: {len(full) - len(keep)} of {len(drop)} could go" if keep != full else \
            "no smaller patch keeps the win"
        return result(keep, score, what + (" before the limits ran out" if ran_out else "") + cut_short)
    except _Needs as e:
        return result(full, plan.win_score, "a variant is still to be scored", e.args[0])
