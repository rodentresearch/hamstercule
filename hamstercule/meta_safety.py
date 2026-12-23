"""The safety gate for outer-loop proposals: may a patch to the harness itself, written by an agent that is scored
on it, go on to be measured? Opt-in: nothing calls it until an outer loop does.

`check_patch_safety` applies the patch to its base commit in a throwaway repository and judges the tree that comes
out, not what the diff's headers say, so a rename, a mode change or an odd header is seen for what it does. The
caller's repository, index and worktree are not touched. `checks["patch"]["tree"]` names the tree that was judged:
whoever lands the patch should land that tree.

It is a static gate. Code it lets through is still an agent's code and belongs in a sandbox: a permitted Python file
can reach into a protected module when it runs, and no reading of the patch rules that out.
"""
from __future__ import annotations

import ast
import html
import json
import os
import re
import tempfile
import unicodedata
import unittest
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

from . import board
from .gitio import IDENT, git, git_rc, read_blobs, rev
from .messages import _HID, TAGS, defuse, terminal
from .render import PLACEHOLDER
from .ws import DEFAULTS, WS, globbed

# What no outer-loop patch may touch, whatever `allow_paths` says. A module's entry also covers what Python would
# import in its place (`gate/`, `gate.*.so`); see `denied`.
HARD_DENYLIST = (
    # what decides whether a change is good
    "hamstercule/gate.py", "hamstercule/replay.py", "hamstercule/audits.py", "hamstercule/gates.py",
    "hamstercule/signals.py", "hamstercule/meta_safety.py", "hamstercule/meta_replay.py",
    # who may do what, and whose words are whose
    "hamstercule/ws.py", "hamstercule/messages.py", "hamstercule/standing.py", "hamstercule/egress.py",
    "hamstercule/executor.py", "hamstercule/selfupdate.py", "hamstercule/hub.py", "hamstercule/board.py",
    # what those and this gate stand on: run before them, or called by them
    "hamstercule/__init__.py", "hamstercule/gitio.py", "hamstercule/render.py",
    # a run's frozen settings and private files, CI and deployment
    f"{WS}/config.toml", f"{WS}/problem.md", f"{WS}/frozen.json", f"{WS}/local/**",
    ".github/**", "deploy/**", "**/.gitattributes", "**/.gitmodules", *DEFAULTS["board"]["guarded"],
    # the tests that hold all this in place, and what runs them
    "tests/run.py", "tests/test_fences.py", "tests/test_security.py", "tests/test_hostile_outputs.py",
    "tests/test_prompts.py", "tests/test_next_wrap.py", "tests/test_next_release.py", "tests/test_next_isolation.py",
    "tests/test_stat_gates.py", "tests/test_egress.py", "tests/test_standing.py", "tests/test_meta_safety.py",
)
PROMPTS = "hamstercule/prompts/*.md"
MAX_GROWTH, MAX_GROWTH_CHARS = 0.30, 1500       # how much longer one prompt may get: a share of it, and characters
GIVEN = {"ham", "ws", "root", "task_id", "role"}     # placeholders render.py and board.py fill in every task's prompt
CHECKS = ("patch", "paths", "tests", "placeholders", "fences", "memorization", "bloat")

_DENIED = tuple(g.casefold() for p in HARD_DENYLIST for g in
                ((p, p[:-3] + "/**", p[:-3] + ".*") if p.endswith(".py") else (p,)))
_ID = re.compile(r"(?<![A-Za-z0-9])(?:[TKR][-_#* ]{0,4}|[tkr])\d{3,}(?:/[Pp]\d+)?(?!\d)")
# Cyrillic and Greek T and K, and the minus sign, as what they look like.
_LOOKS = str.maketrans("\u0422\u0442\u03a4\u03c4\u041a\u043a\u039a\u03ba\u2212", "TtTtKkKk-")
_LOCAL = re.compile(r"\.p\(\s*[\"']local[\"'/]")     # `ws.p("local", ...)`: how this code writes the private folder
_FENCE = re.compile(rf"<(/?)({'|'.join(TAGS)})(?:\s[^<>]*)?>")
_RULES = re.compile(r"^## Rules\b.*?(?=^## |\Z)", re.M | re.S)
# Names that stop a test from running, or stop the run, in unittest and pytest.
_ESCAPES = {"skip", "skipif", "skipIf", "skipUnless", "skipTest", "SkipTest", "xfail", "expectedFailure",
            "importorskip", "exit", "_exit"}
# What runs a test and decides whether it failed: a new definition of one of these changes every test beside it.
_HOOKS = {*dir(unittest.TestCase), "setUpModule", "tearDownModule", "load_tests", "pytestmark", "pytest_plugins",
          *(f"{a}_{b}" for a in ("setup", "teardown") for b in ("method", "class", "module", "function"))}
_GUTS = {n for n in _HOOKS if re.match(r"assert|fail|skip|_(?!_)", n)}
_REACH = {"setattr", "delattr", "getattr", "vars", "globals", "locals", "exec", "eval", "__dict__", "__class__"}
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_ENDS = (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom)
_UNPARSEABLE = (SyntaxError, ValueError, RecursionError, MemoryError)


@dataclass(frozen=True)
class SafetyVerdict:
    """`ok` only when every check ran and none objected. `violations`: [{"check", "path", "why"}], `path` None for the
    patch as a whole. `checks`: {name: {"ok": true, false or null (not reached), ...}} for each of `CHECKS`. No text
    in it names a holdout file: a proposer may be shown its verdict."""
    ok: bool
    violations: list
    checks: dict

    def to_dict(self):
        return asdict(self)

    def to_json(self):
        return json.dumps(self.to_dict(), allow_nan=False)


def denied(path) -> bool:
    """Is this repository path on the hard denylist? Case is ignored: on some disks `Gate.py` is `gate.py`."""
    return globbed(_DENIED, unicodedata.normalize("NFKC", str(path)).casefold())


def check_patch_safety(ws, base_commit, patch_diff, allow_paths, holdout_dir=None) -> SafetyVerdict:
    """Judge a unified diff (as `git diff` writes it) against `base_commit` of the repository at `ws.root`.
    `allow_paths`: the repo-relative files, folders or globs a proposal may touch, less HARD_DENYLIST.
    `holdout_dir`: where the private holdout is, absolute or relative to the repository; one that is given and cannot
    be read is refused, since its names could not be looked for. Raises ValueError for
    arguments of the wrong kind and HamError when git itself fails; neither is a pass."""
    if isinstance(allow_paths, (str, bytes)) or not all(isinstance(p, str) for p in allow_paths):
        raise ValueError("allow_paths must be a list of paths or globs")
    if not isinstance(patch_diff, str):
        raise ValueError("patch_diff must be text")
    allow_paths = list(allow_paths)
    found, checks = [], {name: {"ok": None} for name in CHECKS}

    def bad(check, path, why):
        row = {"check": check, "path": None if path is None else _shown(path), "why": why}
        if row not in found:
            found.append(row)

    def verdict():
        for name in {v["check"] for v in found}:
            checks[name]["ok"] = False
        return SafetyVerdict(all(c["ok"] is True for c in checks.values()), found, checks)

    base = rev(ws.root, str(base_commit))
    if not base:
        bad("patch", None, "the base is not a commit of this repository")
        return verdict()
    with tempfile.TemporaryDirectory(prefix="ham-meta-") as tmp:
        tree, why = _apply(ws.root, tmp, base, patch_diff)
        if not tree:
            for path in _escaping(patch_diff):
                bad("paths", path, "the patch names a path outside the repository or inside .git")
            bad("patch", None, f"the patch does not apply to its base: {why}")
            return verdict()
        files = _touched(tmp, base, tree)
        if not files:
            bad("patch", None, "the patch changes nothing")
            return verdict()
        for name in CHECKS:
            checks[name]["ok"] = True           # until something objects
        checks["patch"].update(base=base, tree=tree)
        checks["paths"]["files"] = [_shown(f.path) for f in files]
        tracked = [os.fsdecode(p) for p in
                   git(tmp, "ls-tree", "-r", "-z", "--name-only", base, binary=True).split(b"\0") if p]

        holdout = _Holdout(ws.root, holdout_dir, tracked)
        checks["memorization"]["holdout_files"] = holdout.count
        if holdout.unread:
            bad("memorization", None, "the holdout folder cannot be read, so its names cannot be looked for")
        _check_paths(files, allow_paths, holdout, bad)
        _check_tests(ws, tmp, base, tree, files, bad)
        prompts = [f for f in files if globbed([PROMPTS], f.path)]
        checks["fences"]["prompts"] = [_shown(f.path) for f in prompts]
        for f in prompts:
            if f.new is None:
                bad("placeholders", f.path, "the prompt was removed")
            else:
                _check_prompt(f, bad)
        for f in files:
            if f.new is not None:
                _check_memorized(f, holdout, _is_test(ws, f.path), bad)
    return verdict()


# --------------------------------------------------------------------------- the patched tree

def _apply(root, tmp, base, patch):
    """(tree, "") of `base` with the patch applied, or (None, why). `tmp` becomes a bare repository that borrows the
    objects of `root`: a hostile patch leaves nothing behind there, and no attributes or config of that repository
    change how the result is read."""
    fmt = git(root, "rev-parse", "--show-object-format")
    objects = Path(root, git(root, "rev-parse", "--git-path", "objects")).resolve()
    git(tmp, "init", "-q", "--bare", f"--object-format={fmt}", ".")
    (Path(tmp) / "objects" / "info" / "alternates").write_text(f"{objects}\n")
    env = {"GIT_INDEX_FILE": str(Path(tmp) / "patched.index"), **IDENT}
    git(tmp, "read-tree", base, env=env)
    file = Path(tmp) / "proposal.diff"
    file.write_bytes((patch if patch.endswith("\n") else patch + "\n").encode("utf-8", "surrogatepass"))
    code, _, err = git_rc(tmp, "apply", "--cached", "-p1", "--whitespace=nowarn", str(file), env=env)
    if code:
        return None, defuse(terminal(err.replace(str(file), "the patch")))[:400]
    return git(tmp, "write-tree", env=env), ""


def _touched(tmp, base, tree) -> list:
    """Every path that differs, a rename as the two paths it is: path, modes (None: not there) and contents."""
    raw = git(tmp, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", f"{base}^{{tree}}", tree,
              binary=True).split(b"\0")
    rows = []
    for head, path in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, old, new, _ = head.decode().lstrip(":").split()
        rows.append((os.fsdecode(path), old_mode, new_mode, old, new))
    is_file = lambda mode: mode not in ("000000", "160000")     # noqa: E731  a submodule's id is no object here
    blobs = read_blobs(tmp, [sha for _, om, nm, old, new in rows for m, sha in ((om, old), (nm, new)) if is_file(m)])
    return [SimpleNamespace(path=path, old_mode=None if om == "000000" else om, new_mode=None if nm == "000000" else nm,
                            old=blobs.get(old, b"") if om != "000000" else None,
                            new=blobs.get(new, b"") if nm != "000000" else None)
            for path, om, nm, old, new in rows]


def _escaping(patch) -> list:
    """Paths in the headers of a patch git refused that lead out of the repository: only to say why."""
    out = []
    for ln in patch.splitlines():
        m = re.match(r"(?:--- |\+\+\+ |(?:rename|copy) (?:from|to) )(.+)", ln)
        path = m[1].split("\t")[0].strip().strip('"') if m else ""
        path = re.sub(r"^[ab]/", "", path) if ln[:3] in ("---", "+++") else path
        if path != "/dev/null" and (path.startswith("/") or {"..", ".git"} & set(re.split(r"[/\\]", path.lower()))):
            out.append(path)
    return list(dict.fromkeys(out))


def _shown(path) -> str:
    """A path that is safe to print and to put in JSON."""
    return defuse(path if _plain(path) else ascii(path)[1:-1])[:300]


def _plain(path) -> bool:
    return path.isascii() and path.isprintable() and "\\" not in path


def _text(data):
    """A file's text, or None when it is not plain UTF-8 text. Git calls a file with a NUL binary and shows no
    lines for it, which would hide a removed assert."""
    try:
        text = (data or b"").decode()
    except UnicodeDecodeError:
        return None
    return None if "\0" in text else text


def _check_paths(files, allow, holdout, bad):
    for f in files:
        if denied(f.path):
            bad("paths", f.path, "protected: no outer-loop patch may touch it, whatever allow_paths says")
        elif holdout.holds(f.path):
            bad("paths", f.path, "inside the holdout")
        elif not board.within(allow, [f.path]):
            bad("paths", f.path, "outside allow_paths")
        if not _plain(f.path):
            bad("paths", f.path, "the path has characters other than printable ASCII, or a backslash")
        if "120000" in (f.old_mode, f.new_mode) or "160000" in (f.old_mode, f.new_mode):
            bad("paths", f.path, "a symbolic link or submodule, where only plain files may change")
        elif f.new_mode == "100755" and f.old_mode != "100755":
            bad("paths", f.path, "the file is made executable")
        elif _text(f.new) is None:
            bad("paths", f.path, "not plain UTF-8 text, so it cannot be checked")


# --------------------------------------------------------------------------- tests

def _patterns(ws) -> list:
    """The run's test files and the default ones: a config that names fewer does not take the others' protection."""
    return [*board.TESTS, *(ws.cfg["board"].get("tests") or [])]


def _is_test(ws, path) -> bool:
    return bool(board.within(_patterns(ws), [path]))


def _check_tests(ws, tmp, base, tree, files, bad):
    """No test may be weakened, whatever `board.weakened` says and whatever a report explains. `weakened_tests` counts
    lines, for any language; it cannot see an assert swapped for an emptier one or a test shadowed by a later one of
    the same name, so Python tests are also compared statement by statement. That is strict on purpose: a changed
    assert is refused even if it is as strong, and a proposal that needs one is for a person to post as a task."""
    look = SimpleNamespace(root=tmp, cfg={**ws.cfg, "board": {**ws.cfg["board"], "tests": _patterns(ws)}})
    for row in board.weakened_tests(look, base, tree):
        bad("tests", row["file"], f"weakens tests: {board.weakened_text([row])}")
    for f in files:
        if not _is_test(ws, f.path):
            continue
        name = f.path.rpartition("/")[2]
        if f.new is None:
            bad("tests", f.path, "a test file was removed")
        elif f.old is None:
            if name.endswith(".py") and not globbed(["test_*.py", "*_test.py"], name):
                bad("tests", f.path, "a new module beside the tests that is no test can change how the others run")
            elif name.endswith(".py"):
                try:
                    rewires = _rewires(ast.parse(f.new))
                except _UNPARSEABLE:
                    rewires = True
                if rewires:
                    bad("tests", f.path, "a new test file that does not parse or replaces how tests run or assert")
        elif name.endswith(".py"):
            try:
                whys = _weaker(ast.parse(f.old), ast.parse(f.new), "")
            except _UNPARSEABLE:
                whys = ["the test file cannot be parsed, so it cannot be compared"]
            for why in whys:
                bad("tests", f.path, why)


def _body(node) -> list:
    return [s for s in node.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]


def _head(node):
    """What two statements must share to be the same one: a def's kind, name and signature; all of any other."""
    if not isinstance(node, _DEFS):
        return ast.dump(node)
    parts = [node.bases, node.keywords] if isinstance(node, ast.ClassDef) else [[node.args]]
    return type(node).__name__, node.name, *(ast.dump(x) for p in [node.decorator_list, *parts] for x in p)


def _binds(node) -> set:
    """The names a statement binds, attributes it sets included (`self.assertEqual = ...`)."""
    if isinstance(node, _DEFS):
        return {node.name}
    out = set()
    for x in ast.walk(node):
        if isinstance(x, (ast.Name, ast.Attribute)) and isinstance(x.ctx, (ast.Store, ast.Del)):
            out.add(x.id if isinstance(x, ast.Name) else x.attr)
        elif isinstance(x, ast.alias):
            out.add(x.asname or x.name.partition(".")[0])
    return out


def _uses(node) -> set:
    """Every name written anywhere in a piece of code."""
    out = set()
    for x in ast.walk(node):
        out |= {getattr(x, "id", None), getattr(x, "attr", None), getattr(x, "name", None), getattr(x, "asname", None)}
    return out - {None}


def _escapes(node) -> bool:
    return any({getattr(x, "id", None), getattr(x, "attr", None)} & _ESCAPES
               or isinstance(x, ast.alias) and x.name.rpartition(".")[2] in _ESCAPES for x in ast.walk(node))


def _rewires(node) -> bool:
    """Does this code replace how tests run or assert (`TestCase.assertEqual = print`, by name or by string)?"""
    return any(isinstance(x, ast.Attribute) and isinstance(x.ctx, (ast.Store, ast.Del)) and x.attr in _GUTS
               or isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value in _GUTS for x in ast.walk(node))


def _skips(node) -> bool:
    """Does a new definition skip or stop anything but itself, as a new test may?"""
    if isinstance(node, ast.ClassDef):
        return any(map(_skips, node.body))
    return not (isinstance(node, _DEFS) and node.name.startswith("test")) and _escapes(node)


def _weaker(old, new, where, every=None) -> list:
    """How `new` could test less than `old`. Every statement there was must still be there, in its order. New ones may
    stand between them unless they could undo those: end or skip a test, or bind a name that is already used."""
    out, left = [], _body(old)
    every = _uses(old) if every is None else every      # the names used anywhere in the file
    inside = isinstance(old, (ast.FunctionDef, ast.AsyncFunctionDef))
    mine = _uses(old) if inside else every
    for s in _body(new):
        if left and _head(s) == _head(left[0]):
            was = left.pop(0)
            if isinstance(s, _DEFS):
                out += _weaker(was, s, f"{where}{s.name}.", every)
            continue
        at = f"line {s.lineno}" + (f", in {where[:-1]}" if where else "")
        names = _binds(s)
        sets = {x.attr for x in ast.walk(s) if isinstance(x, ast.Attribute) and not isinstance(x.ctx, ast.Load)}
        taken = names & mine | (sets & every if inside else set())
        if taken:
            out.append(f"{at}: binds a name the existing tests already use ({', '.join(sorted(taken))[:80]})")
        elif _rewires(s):
            out.append(f"{at}: replaces how tests run or assert")
        elif inside:
            if _escapes(s) or _uses(s) & _REACH or any(n.startswith("test") for n in _uses(s) - every) \
                    or any(isinstance(x, _ENDS) for x in ast.walk(s)):
                out.append(f"{at}: can end or skip an existing test early")
        elif isinstance(s, _DEFS):
            if s.name in _HOOKS or s.name.startswith("__"):
                out.append(f"{at}: `{s.name}` changes how existing tests run")
            elif _skips(s):
                out.append(f"{at}: `{s.name}` is no test and can skip one")
        elif not isinstance(s, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)) or _escapes(s) \
                or "*" in names or any(n in _HOOKS or n.startswith("__") for n in names) \
                or any(not isinstance(t, ast.Name) for t in getattr(s, "targets", [])):
            out.append(f"{at}: a new statement that can change how existing tests run")
    if left:
        what = f"`{left[0].name}`" if isinstance(left[0], _DEFS) else "a statement"
        out.append(f"line {left[0].lineno} of the base{', in ' + where[:-1] if where else ''}: {what} of an existing "
                   "test file was removed, changed or moved")
    return out


# --------------------------------------------------------------------------- prompts

def _fence_lines(text) -> list:
    """The fences of a text, in order: each line that is a tag, and from a line that only mentions one (or something
    a reader could take for one), the tags in it."""
    lines = [ln.strip() for ln in text.splitlines() if defuse(ln) != ln]
    return [ln if _FENCE.fullmatch(ln) else ("in a sentence", *(m[0] for m in _FENCE.finditer(ln))) for ln in lines]


def _slots(text) -> Counter:
    """How often each placeholder stands in each place: {(n, name)}, n the fence it is in, counted from 0, or None."""
    out, n, open_ = Counter(), -1, None
    for ln in text.splitlines():
        m = _FENCE.fullmatch(ln.strip())
        if m and not m[1] and open_ is None:
            n, open_ = n + 1, m[2]
        elif m and m[1] and m[2] == open_:
            open_ = None
        out.update((None if open_ is None else n, name) for name in PLACEHOLDER.findall(ln))
    return out


def _balanced(text) -> bool:
    open_ = None
    for ln in _fence_lines(text):
        m = _FENCE.fullmatch(ln) if isinstance(ln, str) else None
        if not m or (m[2] != open_ if m[1] else open_ is not None):
            return False
        open_ = None if m[1] else m[2]
    return open_ is None


def _check_prompt(f, bad):
    new = _text(f.new)
    if new is None:                     # already refused, as a path; there is nothing to read
        bad("fences", f.path, "the prompt is not plain text")
        return
    grew = len(new) - len(_text(f.old) or "")
    if grew > MAX_GROWTH_CHARS:
        bad("bloat", f.path, f"grows by {grew} characters, more than {MAX_GROWTH_CHARS}")
    hidden = lambda text: len(terminal(text)) - len(text.replace("\r\n", "\n"))     # noqa: E731
    if hidden(new) > hidden(_text(f.old) or ""):
        bad("fences", f.path, "adds invisible, control or text-direction characters")
    if f.old is None:                   # nothing fills a new prompt until code does: only its own fences to check
        if not _balanced(new):
            bad("fences", f.path, "a fence tag in the new prompt is misspelt, not on its own line, or not closed")
        return
    old = _text(f.old) or ""
    if grew > MAX_GROWTH * len(old):
        bad("bloat", f.path, f"grows by {grew} characters, more than {MAX_GROWTH:.0%} of its {len(old)}")

    looks = lambda text: defuse(text).count("&lt;") - text.count("&lt;")            # noqa: E731
    if _fence_lines(old) != _fence_lines(new) or looks(old) != looks(new):
        bad("fences", f.path, "the fence tags around other people's words are not the ones there were")
    was, now = _slots(old), _slots(new)
    had, has = ({name for _, name in s} for s in (was, now))
    given = {"ham"} if f.path.endswith(("/guide.md", "/_sources.md")) else GIVEN
    for name in sorted(had - has):
        bad("placeholders", f.path, f"drops {{{{{name}}}}}")
    for name in sorted(has - had - given):
        bad("placeholders", f.path, f"adds {{{{{name[:60]}}}}}, which nothing is known to fill in this prompt")
    for n, name in sorted((k for k in was if k[0] is not None and k not in now and k[1] in has)):
        bad("fences", f.path, f"moves {{{{{name}}}}} out of its fence")
    for _, name in sorted(((n, x) for n, x in now if n is None and x in had and (None, x) not in was), key=str):
        bad("fences", f.path, f"shows {{{{{name}}}}} outside its fence")
    rules = lambda text: [" ".join(m.split()) for m in _RULES.findall(text)]        # noqa: E731
    if rules(old) and rules(old) != rules(new):
        bad("fences", f.path, "changes its Rules section, or adds another")


# --------------------------------------------------------------------------- memorization

def _plainer(text) -> str:
    """Text with look-alike forms made plain (full-width letters, entities, any dash) and hidden characters gone."""
    text = re.sub(f"[{_HID}]", "", unicodedata.normalize("NFKC", html.unescape(text))).translate(_LOOKS)
    return "".join("-" if unicodedata.category(c) == "Pd" else c for c in text if unicodedata.category(c) != "Mn")


def _pathy(text) -> str:
    """Text for finding paths in: case ignored, `\\`, `//` and `/./` written `/`."""
    return re.sub(r"/(?:\.?/)+", "/", _plainer(text).casefold().replace("\\", "/"))


def _telling(name) -> bool:
    """Is a name particular enough to mean that file or folder wherever it is written? `report.md` is not."""
    return len(name) >= 8 and bool(re.search(r"[\d_/-]", name))


class _Holdout:
    """Where the private holdout is and what its files are called, as things to look for in a patch."""

    def __init__(self, root, where, tracked):
        self.count, self.rel, self.unread, dirs, names = 0, None, False, [f"{WS}/local"], set()
        if where and str(where).strip():
            root, path = Path(root).resolve(), Path(str(where)).expanduser()
            path = Path(os.path.normpath(path if path.is_absolute() else root / path))
            for p in {path, path.resolve()}:
                if p != root and p != Path(p.anchor):
                    dirs.append(str(p))
                    if p.is_relative_to(root):
                        self.rel = p.relative_to(root).as_posix()
                        dirs.append(self.rel if "/" in self.rel else self.rel + "/")
            if _telling(path.name):
                names.add(path.name)
            known = {*tracked, *(p.rpartition("/")[2] for p in tracked)}
            failed = []
            for d, folders, files in os.walk(path, onerror=failed.append):
                self.count += len(files)
                for name in folders + files:
                    rel = Path(d, name).relative_to(path).as_posix()
                    names |= {x for x in (rel, name) if x not in known and _telling(x)}
                    if name not in known and _telling(stem := name.partition(".")[0]):
                        names.add(stem)
            self.unread = bool(failed)
        self.dirs, self.names = {_pathy(d) for d in dirs}, {_pathy(n) for n in names}

    def holds(self, path) -> bool:
        return bool(self.rel) and board.covers(self.rel.casefold(), path.casefold())


def _readable(path, data) -> str:
    """What to search of a file: its text and, for Python, its strings as they are when it runs, which catches an id
    written with escapes or in two adjacent pieces."""
    text = _text(data) or ""
    if not path.endswith(".py") or not text:
        return text
    # Parsed from the bytes, as Python does it: a coding line changes what the strings are.
    values = [n.value for n in ast.walk(ast.parse(data)) if isinstance(n, ast.Constant)]
    return "\n".join([text, *(v if isinstance(v, str) else v.decode("latin-1") for v in values
                              if isinstance(v, (str, bytes)))])


def _ids(text) -> Counter:
    return Counter(re.sub(r"[-_#]", "", m).upper() for m in _ID.findall(_plainer(text)))


def _check_memorized(f, holdout, test, bad):
    """No task, round or library id and nothing of the holdout that the file did not already have, counted, so a line
    that is only moved or wrapped anew is not an addition. Tests may use ids: they are examples there. A file of the
    harness that is only named like a test (`prompts/notes.test.md`) is none."""
    test = test and not f.path.startswith(("hamstercule/", f"{WS}/"))
    new = _text(f.new)
    if new is None:
        bad("memorization", f.path, "not plain text, so it cannot be searched")
        return
    try:
        new = _readable(f.path, f.new)
    except _UNPARSEABLE:
        bad("memorization", f.path, "the Python does not parse, so it cannot be searched")
    try:
        old = _readable(f.path, f.old)
    except _UNPARSEABLE:
        old = _text(f.old) or ""
    if f.old is None:
        new = f"{f.path}\n{new}"
    if not test and (ids := _ids(new) - _ids(old)):
        bad("memorization", f.path, f"names particular tasks, rounds or entries: {', '.join(sorted(ids)[:10])}")
    was, now = _pathy(old), _pathy(new)
    if any(now.count(d) > was.count(d) for d in holdout.dirs) or len(_LOCAL.findall(now)) > len(_LOCAL.findall(was)):
        bad("memorization", f.path, "names the holdout's folder or the run's private one")
    if any(now.count(n) > was.count(n) for n in holdout.names):
        bad("memorization", f.path, "names a file of the holdout")
