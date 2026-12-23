"""A census of what an agent read and searched before its first project edit, from a saved Claude or agy log.
Offline and stdlib only (ported from T125's research prototype, board/T125/files/census.py).

Every tool call before the first project edit is split into units: a Bash call by shell segment (library K110), any
other tool as one unit. Each read, search or listing unit is given a target class by the paths it names, shared out
evenly over them. The first project edit is found as hamstercule.stream finds it (calls in log order, subagent calls
included, the first that did not fail and that stream.Activity.project_edit says changes the project), and the index
is checked against stream.replay's before_edit.calls for the same log: they must agree.

An agy (Antigravity) log is read as stream.Stream.on_agy reads it: a call is a tool step_update, by its step_index,
taken from its first update that says what it was given (or the one that ends it); its root is --root, else the
longest task worktree path the log names (stream.worktree), and its first edit is the first call to end well that
changes the project, as Activity.finished sees it.

    python3 -m hamstercule.census LOG... [--program claude|agy] [--root DIR] [--repo DIR|BUNDLE] [--state PATH]
                                         [--prompts DIR] [--events PATH]

prints one JSON line per log and a last line with the summary over all of them: units by target class, and how many
pre-edit calls an `answerable` predicate wholly answers (a call counts only when every unit in it is answered).

With the board's inputs it also says whether the hub had already named what was read, and what the reads cost (the
method of board/T125/report.md, 'Data and method'): --prompts gives each task's prompt and so its seed ('## Where to
start'), --events the task_open arms {seed, map} (a task with arms is in the A/B window), --state each task's base
commit and --repo the history holding it. A read is then clamped to its file at the base and costs those lines'
bytes; a search, list, ham or git unit costs its call's result bytes shared over the call's units. Module reads are
checked against the seed and against the code map the task saw, rebuilt at its base with that commit's own
codemap.py. A field whose input was not given is null or absent, never guessed.

--events also adds, per program and from every node's runs, two sections to the last line: `measures_before_edit`,
the counts stream.Activity sent at each run's first edit (agent_measure v2), and `heartbeats`, what the
agent_activity 'recent' lines show of the pre-edit calls. Heartbeats show at most the last 6 calls of each beat, cut
at about 100 characters, and agy's read_file line names no path: every heartbeat figure is a lower bound on what
was read, never a census.

    python3 -m hamstercule.census context LOG... [--root DIR] [--prompts DIR] [--repo DIR|BUNDLE] [--state PATH]
                                                 [--events PATH] [--agents DIR] [--json]

prints, per part of what a do task was handed (task text, seed files and notes, lessons, code map, the rest of
AGENTS.md), its median size, the share of tasks that used it and its characters per used item: CONTEXT_DOC below
says what each part is and the rule for 'used'.

    python3 -m hamstercule.census focus LOG... [--root DIR] [--prompts DIR] [--board DIR] [--repo DIR|BUNDLE]
                                               [--state PATH] [--events PATH] [--by-arm] [--json]

prints, per do task, how much of its tool calls stayed on the task's footprint (scope, seed, final change, picked
context), its longest off-task run, edits outside its scope, output taken in after its last edit and calls before
its first edit, then median and p90 per program: FOCUS_DOC below has the rules.
"""
from __future__ import annotations

import argparse
import collections
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from hamstercule import stream

KINDS = ("read", "search", "list", "ham", "git", "other")
RS = ("read", "search", "list", "ham", "git")        # the kinds the census counts
WHOLE = 10 ** 6                                      # the end of a file, for a read with no end


class CensusError(Exception):
    """The census's first edit and stream.replay's disagree on a log."""

    def __init__(self, log, first, replay_calls):
        super().__init__(f"{Path(log).name}: first project edit at call {first}, stream.replay's before_edit.calls "
                         f"is {replay_calls}")
        self.log, self.first, self.replay_calls = str(log), first, replay_calls


@dataclass(frozen=True)
class Unit:
    """One thing a call read, searched, listed or ran. `paths` root-relative ('<outside>' for ~ paths), `lo`/`hi`
    the line range asked for (0, 0 when none; a negative lo: the last -lo lines), `detail` the tool or program
    ('prog|pattern' for a search)."""
    kind: str
    paths: tuple
    lo: int
    hi: int
    detail: str


# ---------------------------------------------------------------- units of a call
SEP = {";", "&&", "||", "|", "&", ";;"}
VALUED_GREP = {"-e", "-f", "-A", "-B", "-C", "-m", "--max-count", "-g", "--glob", "-t", "--type", "--include",
               "--exclude", "--exclude-dir", "-T"}
HAM_READ = {"notes", "read", "recall", "search", "status", "board", "show", "library", "ledger", "messages",
            "inbox", "tasks", "fetch", "capture"}
GIT_READ = {"log", "show", "blame", "annotate", "shortlog", "reflog", "status", "diff", "rev-parse", "branch",
            "ls-files", "worktree", "remote", "describe", "cat-file", "ls-tree", "merge-base", "rev-list", "config"}
LISTS = {"ls", "find", "tree", "fd", "fdfind", "du", "wc", "stat", "file"}
GREPS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([^\s'\"<>|&;()]+)\1")


def _cut_bodies(cmd):
    """The command with every here-document body (and its end line) taken out."""
    out, ends = [], []
    for line in cmd.split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        out.append(line)
        ends += [m.group(2) for m in HEREDOC.finditer(line)]
    return "\n".join(out)


def segments(cmd):
    """[(words, piped)] of a shell command split on ; && || | & and newlines, redirections dropped; None when it
    does not parse."""
    cmd = re.sub(r"\d?>&\d", " ", _cut_bodies(cmd)).replace("\n", " ; ")
    try:
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=";&|")
        lx.whitespace_split = True
        toks = list(lx)
    except ValueError:
        return None
    segs, cur, piped, skip = [], [], False, False
    for tk in toks:
        if skip:
            skip = False
            continue
        if re.match(r"^\d*[<>]{1,2}$", tk):
            skip = True
            continue
        if re.match(r"^\d*[<>]{1,2}\S", tk):
            continue
        if tk in SEP:
            if cur:
                segs.append((cur, piped))
            piped, cur = tk == "|", []
        else:
            cur.append(tk)
    if cur:
        segs.append((cur, piped))
    return segs


def _resolve(p, cwd, root):
    """`p` relative to the root; '<outside>' for a ~ path or under a cwd that is one."""
    if p.startswith("~") or cwd is None:
        return "<outside>"
    return os.path.relpath(os.path.normpath(os.path.join(cwd, p)), root)


def _chdir(cwd, d, root):
    if cwd is None or d.startswith("~"):
        return None
    return os.path.normpath(os.path.join(cwd, d))


def _heredoc_python(cmd):
    return bool(re.search(r"python[\d.]*\s+(-\s*<<|-c\b|<<)", cmd))


def _int(x, default):
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


def _grep(prog, a, piped, cwd, root):
    pats, files, i = [], [], 0
    while i < len(a):
        w = a[i]
        if w == "--":
            files += a[i + 1:]
            break
        if w in VALUED_GREP and i + 1 < len(a):
            if w == "-e":
                pats.append(a[i + 1])
            i += 2
            continue
        if w.startswith("-") and len(w) > 1:
            if w == "--files":
                pats.append("<files>")
        elif not pats:
            pats.append(w)
        else:
            files.append(w)
        i += 1
    if not files and piped:
        return []                                   # filters a pipe
    paths = tuple(_resolve(f, cwd, root) for f in files) or (_resolve(".", cwd, root),)
    return [Unit("search", paths, 0, 0, f"{prog}|{(pats or [''])[0][:80]}")]


def _sed(a, cwd, root):
    script, files, i, quiet = [], [], 0, False
    while i < len(a):
        w = a[i]
        if w in ("-n", "--quiet"):
            quiet = True
        elif w == "-e" and i + 1 < len(a):
            script.append(a[i + 1])
            i += 1
        elif w.startswith("-i"):
            quiet, script = False, ["<edit>"]
        elif w.startswith("-") and len(w) > 1:
            quiet = quiet or "n" in w
        elif not script:
            script.append(w)
        else:
            files.append(w)
        i += 1
    if not files:
        return []                                   # filters a pipe
    s = ";".join(script)
    rngs = [(int(x), int(y)) for x, y in re.findall(r"(\d+)\s*,\s*(\d+)\s*p", s)]
    rngs += [(int(x), WHOLE) for x in re.findall(r"(\d+)\s*,\s*\$\s*p", s)]
    rngs += [(int(x), int(x)) for x in re.findall(r"(?:^|[;\s])(\d+)\s*p", s)]
    paths = tuple(_resolve(f, cwd, root) for f in files)
    if not quiet or not rngs:
        return [Unit("search" if "/p" in s else "other", paths, 0, 0, "sed" + (f"|{s[:80]}" if "/p" in s else ""))]
    return [Unit("read", (p,), x, y, "sed") for p in paths for x, y in rngs]


def _head_tail(prog, a, cwd, root):
    n, fs, i, plus = 10, [], 0, False
    while i < len(a):
        w = a[i]
        if w in ("-n", "-c") and i + 1 < len(a):
            plus = a[i + 1].startswith("+")
            n = _int(a[i + 1].lstrip("+-") or 10, 10)
            i += 1
        elif re.match(r"^-n?\+?\d+$", w):
            plus, n = "+" in w, int(re.sub(r"\D", "", w))
        elif not w.startswith("-"):
            fs.append(w)
        i += 1
    out = []
    for f in fs:
        rel = (_resolve(f, cwd, root),)
        out.append(Unit("read", rel, 1, n, prog) if prog == "head" else
                   Unit("read", rel, n if plus else -n, WHOLE, prog))
    return out


VAR = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")


def _expand(w, env):
    """`w` with each $NAME or ${NAME} that `env` holds replaced by its value; other $ left as they are."""
    return VAR.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), w)


def _bash(cmd, root, cwd=None):
    segs = segments(cmd)
    if segs is None:
        return [Unit("other", (), 0, 0, "unparsed")]
    out, cwd, env = [], cwd or root, {}
    for words, piped in segs:
        if words and words[0] == "export":
            words = words[1:]
        bare = all(re.match(r"^[A-Za-z_]\w*=", w) for w in words)
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            if bare:                                # H=.hamstercule; grep x $H/events.jsonl: a later $H is its value
                k, _, v = words[0].partition("=")
                if "$(" in v or "`" in v:           # a command substitution's value is not known
                    env.pop(k, None)
                else:
                    env[k] = _expand(v, env)
            words = words[1:]
        if not words:
            continue
        words = [_expand(w, env) for w in words]    # H=/path/bin/ham; $H notes: the program a variable names
        prog, a = os.path.basename(words[0]), words[1:]
        if prog == "cd":
            cwd = _chdir(cwd, a[0], root) if a else root
        elif prog == "ham":
            subs = [w for w in a if not w.startswith("-")]
            sub = subs[0] if subs else ""
            if sub == "compute":
                sub2 = subs[1] if len(subs) > 1 else ""
                out.append(Unit("ham" if sub2 == "status" else "other", (), 0, 0, f"ham compute {sub2}".strip()))
            else:
                out.append(Unit("ham" if sub in HAM_READ else "other", (), 0, 0, f"ham {sub}".strip()))
        elif prog == "git":
            gcwd, i = cwd, 0
            while i < len(a) and a[i].startswith("-"):      # git -C DIR -c k=v ...
                if a[i] in ("-C", "-c") and i + 1 < len(a):
                    if a[i] == "-C":
                        gcwd = _chdir(gcwd, a[i + 1], root)
                    i += 2
                    continue
                i += 1
            sub = a[i] if i < len(a) else ""
            if sub == "grep":
                out += [Unit("search", u.paths, 0, 0, "git " + u.detail)
                        for u in _grep("grep", a[i + 1:], False, gcwd, root)]
            else:
                out.append(Unit("git" if sub in GIT_READ else "other", (), 0, 0, f"git {sub}".strip()))
        elif prog == "sed":
            out += _sed(a, cwd, root)
        elif prog in ("cat", "nl", "less", "more", "bat", "batcat"):
            out += [Unit("read", (_resolve(f, cwd, root),), 1, WHOLE, prog) for f in a if not f.startswith("-")]
        elif prog in ("head", "tail"):
            out += _head_tail(prog, a, cwd, root)
        elif prog in ("awk", "gawk"):
            # Skip option flags (and valued -F/-v/-f args), then the first positional arg is the program unless -f
            args_it, has_f, prog_arg, fs = iter(a), False, None, []
            for w in args_it:
                if prog_arg is None and w in ("-F", "-v", "-f"):
                    has_f = has_f or w == "-f"
                    next(args_it, None)
                elif prog_arg is None and w.startswith("-"):
                    has_f = has_f or w.startswith("-f")
                elif prog_arg is None and not has_f:
                    prog_arg = w
                elif not w.startswith("-"):
                    fs.append(w)
            if not fs:
                continue
            m = re.search(r"NR\s*>=?\s*(\d+)\s*&&\s*NR\s*<=?\s*(\d+)", " ".join(a))
            if m:
                out += [Unit("read", (_resolve(f, cwd, root),), int(m.group(1)), int(m.group(2)), "awk") for f in fs]
            else:
                out.append(Unit("search", tuple(_resolve(f, cwd, root) for f in fs), 0, 0, f"awk|{(prog_arg or '')[:80]}"))
        elif prog in GREPS:
            out += _grep(prog, a, piped, cwd, root)
        elif prog in LISTS:
            fs = [w for w in a if not w.startswith("-") and not re.match(r"^[(!)]$", w)]
            if prog == "find":
                fs = fs[:1]
            if prog in ("wc", "stat", "file") and not fs:
                continue
            out.append(Unit("list", tuple(_resolve(f, cwd, root) for f in fs) or (_resolve(".", cwd, root),), 0, 0,
                            prog))
        elif re.match(r"(python|pypy)[\d.]*$", prog):
            out.append(Unit("other", (), 0, 0, "python-script" if _heredoc_python(cmd) or "-c" in a else "python"))
        else:
            out.append(Unit("other", (), 0, 0, prog))
    return out


AGY_READ = ("view_file", "read_file")
AGY_SEARCH = ("grep_search", "codebase_search")
AGY_LIST = ("list_dir", "find_by_name")
AGY_PATH = ("AbsolutePath", "path", "file_path", "TargetFile")


def _first(args, keys, default=""):
    """The first of `keys` that `args` gives a non-empty string for, else `default`."""
    for k in keys:
        v = args.get(k)
        if isinstance(v, str) and v:
            return v
    return default


def _agy(name, args, root):
    """The units of an agy tool call; None for a tool that is not one of agy's."""
    if name in AGY_READ:
        lo, hi = _int(args.get("StartLine"), None), _int(args.get("EndLine"), None)
        return [Unit("read", (_resolve(_first(args, AGY_PATH), root, root),), lo if lo is not None else 1,
                     hi if hi is not None else WHOLE, name)]
    if name in AGY_SEARCH:
        return [Unit("search", (_resolve(_first(args, ("SearchPath", "path"), "."), root, root),), 0, 0,
                     f"{name}|{_first(args, ('Query', 'query'))[:80]}")]
    if name in AGY_LIST:
        return [Unit("list", (_resolve(_first(args, ("DirectoryPath", "SearchDirectory", "path", "Path"), "."),
                                       root, root),), 0, 0, name)]
    if name == "run_command":
        cwd = args.get("Cwd")
        return _bash(_first(args, ("CommandLine", "command")), root,
                     cwd if isinstance(cwd, str) and os.path.isabs(cwd) else None)
    return None


def units(name, args, root) -> list:
    """The units of one tool call `name` given `args`, its paths relative to `root`: Claude's tools and agy's."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    args = args if isinstance(args, dict) else {}
    agy = _agy(name, args, root)
    if agy is not None:
        return agy
    if name in ("Read", "NotebookRead"):
        p = str(args.get("file_path") or args.get("notebook_path") or "")
        off = _int(args.get("offset") or 1, 1)
        return [Unit("read", (_resolve(p, root, root),), off, off + _int(args.get("limit") or 2000, 2000) - 1, name)]
    if name == "Grep":
        return [Unit("search", (_resolve(str(args.get("path") or "."), root, root),), 0, 0,
                     f"Grep|{str(args.get('pattern') or '')[:80]}")]
    if name in ("Glob", "LS"):
        return [Unit("list", (_resolve(str(args.get("path") or "."), root, root),), 0, 0, name)]
    if name in ("Task", "Agent"):
        return [Unit("other", (), 0, 0, "subagent")]
    if name != "Bash":
        return [Unit("other", (), 0, 0, str(name))]
    return _bash(str(args.get("command") or ""), root)


# ---------------------------------------------------------------- target classes
CLASSES = ("module", "tests", "docs", "instructions", "board", "ham", "git", "other-project", "repo-wide", "outside")
MODULE = re.compile(r"^hamstercule(/|$)")
TESTS = re.compile(r"^tests(/|$)")
INSTRUCTIONS = re.compile(r"^(AGENTS|CLAUDE|GEMINI)\.md$|^\.hamstercule/(prompts(/|$)|problem\.md$)")
BOARD = re.compile(r"^\.(hamstercule|ham-node)(/|$)")
DOCS = re.compile(r"(^|/)(INFO|README)[^/]*$|^(ONBOARDING|plan|CHANGELOG|CONTRIBUTING)[^/]*$|^docs(/|$)", re.I)


def target(path) -> str:
    """The class of one root-relative path."""
    if path == "<outside>":
        return "outside"
    p = os.path.normpath(path)
    if p.startswith(".."):
        return "outside"
    if p == ".":
        return "repo-wide"
    for cls, rx in (("module", MODULE), ("tests", TESTS), ("instructions", INSTRUCTIONS), ("board", BOARD),
                    ("docs", DOCS)):
        if rx.search(p):
            return cls
    return "other-project"


def targets(unit) -> dict:
    """{class: weight} of a unit: ham and git units their own class, a unit naming n paths 1/n to each path's."""
    if unit.kind in ("ham", "git"):
        return {unit.kind: 1.0}
    if unit.kind == "other" or not unit.paths:
        return {}
    w, c = 1.0 / len(unit.paths), collections.Counter()
    for p in unit.paths:
        c[target(p)] += w
    return dict(c)


# ---------------------------------------------------------------- the calls of a log, and its first edit
def _result_text(b):
    c = b.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(str(x.get("text", "")) for x in c if isinstance(x, dict))
    return ""


def _calls(log):
    """(init cwd or None, calls): every tool_use in log order, as stream.Stream counts them (one id once while it
    is open), with its result's error and size."""
    root, calls, open_ = None, [], {}
    for raw in Path(log).read_bytes().split(b"\n"):
        try:
            e = stream.flat(json.loads(raw))
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(e, dict):
            continue
        t = e.get("type")
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        if t == "system" and e.get("subtype") == "init" and root is None:
            if isinstance(e.get("cwd"), str) and os.path.isabs(e["cwd"]):
                root = e["cwd"]
        elif t == "system" and e.get("subtype") == "permission_denied" and e.get("tool_use_id") in open_:
            open_.pop(e["tool_use_id"])             # refused: it failed
        elif t == "assistant":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str) \
                        and b["id"] not in open_:
                    c = {"id": b["id"], "name": str(b.get("name") or "tool"), "args": b.get("input") or {},
                         "child": e.get("parent_tool_use_id") is not None, "error": True, "out_bytes": 0}
                    calls.append(c)
                    open_[b["id"]] = c
        elif t == "user":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in open_:
                    c = open_.pop(b["tool_use_id"])
                    c["error"], c["out"] = bool(b.get("is_error")), _result_text(b)
                    c["out_bytes"] = len(c["out"].encode())
    return root, calls


def _size(x):
    if x in (None, "", {}, []):
        return 0
    return len((x if isinstance(x, str) else json.dumps(x, default=str)).encode())


def _agy_calls(log):
    """(the longest task worktree path the log names or None, calls): every agy tool step as stream.Stream.on_agy
    counts it, in the order it started. A call is taken from its first step_update that carries parameters, or the
    one that ends it; it failed unless it ended DONE with no error. 'done' is the order the calls ended in."""
    data = Path(log).read_bytes()
    calls, by, ended = [], {}, 0
    for raw in data.split(b"\n"):
        try:
            e = stream.flat(json.loads(raw))
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(e, dict) or (e.get("type") or e.get("event")) != "step_update" \
                or e.get("step_type") != "tool":
            continue
        info = e.get("tool_info") if isinstance(e.get("tool_info"), dict) else {}
        name, args = str(info.get("name") or e.get("tool_name") or "tool"), info.get("parameters") or {}
        idx = e.get("step_index")
        if idx is None or isinstance(idx, (dict, list)):
            idx = str(info.get("id") or stream.digest(name, args))
        state = str(e.get("state")).upper()
        if (info.get("parameters") or state in stream.Stream.AGY_ENDED) and ("s", idx) not in by:
            by[("s", idx)] = c = {"id": idx, "name": name, "args": args, "child": False, "error": True,
                                  "out_bytes": 0, "done": None}
            calls.append(c)
        if state in stream.Stream.AGY_ENDED and ("d", idx) not in by:
            by[("d", idx)] = True
            c = by.get(("s", idx))
            if c is not None:
                c["error"] = not (state == "DONE" and not info.get("error"))
                c["out_bytes"], c["done"], ended = _size(info.get("output")) + _size(info.get("error")), ended, ended + 1
                c["out"] = info["output"] if isinstance(info.get("output"), str) else ""
    return stream.worktree(data), calls


PROGRAMS = ("claude", "agy")


def _pre_edit(log, root=None, program="claude"):
    if program not in PROGRAMS:
        raise ValueError(f"no census of {program} logs: one of {', '.join(PROGRAMS)}")
    found, calls = (_agy_calls if program == "agy" else _calls)(log)
    root = str(root) if root is not None else found
    if root is None:
        return None, calls, None, None
    act = stream.Activity(root)
    edits = [k for k, c in enumerate(calls)
             if not c["error"] and act.project_edit(stream.classify(c["name"], c["args"]))]
    if program == "agy":        # the first edit to end well: steps may end in another order than they started
        edits.sort(key=lambda k: calls[k]["done"])
    first = edits[0] if edits else None
    buf = io.StringIO()
    stream.replay(program, [str(log)], out=buf, root=root)
    said = json.loads(buf.getvalue().strip().split("\n")[-1])
    before = said.get("before_edit")
    said_calls = before.get("calls") if isinstance(before, dict) else None
    if said_calls != first:
        raise CensusError(log, first, said_calls)
    return root, calls, first, before


def pre_edit(log, root=None, program="claude"):
    """(root, calls, first): the log's root (`root`, else Claude's init event's cwd, or the longest task worktree
    path an agy log names), every tool call in log order with its result's error and size, and the index of the
    first project edit (None: none, or no root). Raises CensusError when stream.replay counts another number of
    calls before the first edit."""
    return _pre_edit(log, root, program)[:3]


def _clamp(lo, hi, n):
    """[lo, hi] of a read clamped to a file of n lines; a negative lo counts from the end."""
    return [max(1, n + lo + 1 if lo < 0 else lo), min(n, hi)]


def _line_bytes(lines, lo, hi):
    """The bytes of lines lo..hi (1-based, inclusive) of `lines`, each with its newline."""
    return sum(len(x) + 1 for x in lines[max(1, lo) - 1:max(0, hi)])


def row(task, log, root=None, src=None, program="claude") -> dict:
    """One log's census: its pre-edit calls, its first edit and one dict per unit of every pre-edit call. With
    `src` (a Sources) each read gets its clamped 'lines' and every read/search/list/ham/git unit its 'bytes' at the
    task's base, and each module read what the seed and the code map named (`named`)."""
    root, calls, first, before = _pre_edit(log, root, program)
    pre = calls[:first] if first is not None else calls
    ctx = src.task(task) if src is not None else {}
    base = ctx.get("base")
    out, spans = [], collections.defaultdict(set)
    for ci, c in enumerate(pre if root is not None else []):
        us = units(c["name"], c["args"], root)
        share = c["out_bytes"] / max(1, sum(1 for u in us if u.kind in RS))
        for u in us:
            rec = {"call": ci, "child": c["child"], "tool": c["name"], "kind": u.kind, "detail": u.detail,
                   "paths": list(u.paths), "lo": u.lo, "hi": u.hi, "targets": targets(u)}
            if base and u.kind == "read" and u.paths:
                L = src.repo.file_lines(base, u.paths[0])
                if L is not None:
                    lo, hi = rec["lines"] = _clamp(u.lo, u.hi, len(L))
                    rec["bytes"] = _line_bytes(L, lo, hi)
                    rec["whole"] = lo == 1 and hi == len(L)
                    spans[u.paths[0]].update(range(lo, hi + 1))
                else:                                   # not a file at the base: what the call returned
                    rec["bytes"] = share
            elif base and u.kind in RS:
                rec["bytes"] = share
            if u.kind == "read" and rec["targets"].get("module"):
                rec.update(seed_on=ctx.get("seed_on"), map_on=ctx.get("map_on"),
                           **named(rec, ctx.get("seed_idx"), ctx.get("map_idx")))
            out.append(rec)
    fe = calls[first] if first is not None else None
    paths = []
    if fe is not None:
        paths = [os.path.relpath(os.path.normpath(os.path.join(root, p)), root)
                 for p in stream.classify(fe["name"], fe["args"]).paths if isinstance(p, str)]
    r = {"task": task, "log": Path(log).name, "program": program, "root": root, "calls_total": len(calls), "pre_calls": len(pre),
         "first_edit_call": first, "first_edit_tool": fe["name"] if fe else None, "first_edit_paths": paths,
         "first_edit_file_read_before": bool(paths) and any(u["kind"] == "read" and u["paths"]
                                                             and u["paths"][0] in paths for u in out),
         "replay_before": before, "base": base, "arms": ctx.get("arms"), "window": ctx.get("window"),
         "seed_on": ctx.get("seed_on"), "map_on": ctx.get("map_on"), "units": out}
    if base:
        dist = collections.Counter()
        for p in sorted(spans):
            L = src.repo.file_lines(base, p)
            dist[target(p)] += sum(len(L[i - 1]) + 1 for i in spans[p])
        r["distinct_read_bytes"] = dict(sorted(dist.items()))
    return r


# ---------------------------------------------------------------- what the hub named: seed and code map
ITEM = re.compile(r"^- `([^`]+)`")
SEED_SYM = re.compile(r"`[^`]+` :(\d+)")
MAP_SYM = re.compile(r"(?<![\w.])[A-Za-z_][\w.]*:(\d+)")


def where_to_start(prompt_text) -> str:
    """The body of a prompt's '## Where to start' section (up to the next '## ' heading), stripped; '' if none.
    A '## Where to start' inside <task-text> is the task's own words, not the seed (as _sections reads it)."""
    for head, body in _sections(prompt_text or ""):
        if head == "Where to start":
            return body.split("\n", 1)[1].strip() if "\n" in body else ""
    return ""


def seed_index(prompt_text) -> dict:
    """{path: [lines]} a prompt's seed names, in hamstercule/seed.py text()'s format:
    - `path` (why): `sym` :12, `other` :40"""
    out = {}
    for line in where_to_start(prompt_text).split("\n"):
        m = ITEM.match(line)
        if m:
            out[m.group(1)] = [int(n) for n in SEED_SYM.findall(line[m.end():])]
    return out


def map_index(map_text) -> dict:
    """{path: [lines]} a code map names, in hamstercule/codemap.py build()'s format: a line - `path` (NL) — doc,
    then indented lines of `name:line` items."""
    out, cur = {}, None
    for line in (map_text or "").split("\n"):
        m = ITEM.match(line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None and line.startswith("  "):
            out[cur] += [int(n) for n in MAP_SYM.findall(line)]
        else:
            cur = None
    return out


def named(unit, seed_idx, map_idx) -> dict:
    """For a module read (a census row's unit dict, or a Unit): seed_file / map_file, its path is in the index;
    seed_sym / map_sym, a line the index names for that path falls inside the read's range (its clamped 'lines'
    when it has them). None where the index is not known (None), or the range is not (a read from the end of a
    file whose length is not known)."""
    get = unit.get if isinstance(unit, dict) else (lambda k, d=None: getattr(unit, k, d))
    paths = list(get("paths") or ())
    lo, hi = get("lines") or (get("lo"), get("hi"))
    out = {}
    for name, idx in (("seed", seed_idx), ("map", map_idx)):
        if idx is None or not paths:
            out[f"{name}_file"] = out[f"{name}_sym"] = None
        elif paths[0] not in idx:
            out[f"{name}_file"], out[f"{name}_sym"] = False, False
        else:
            out[f"{name}_file"] = True
            out[f"{name}_sym"] = any(lo <= s <= hi for s in idx[paths[0]]) if lo is not None and lo > 0 else None
    return out


# ---------------------------------------------------------------- inputs: base commits, prompts, events
def _git(repo, *a, **kw):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, **kw)


MAP_CODE = ("import sys; sys.path.insert(0, '.'); from pathlib import Path; from hamstercule import codemap, "
            "instructions as i; sys.stdout.write(codemap.build(Path('.'), getattr(i, 'MAP_BUDGET', None) or 5000))")


class Repo:
    """A git history holding every task's base: a repository, or a bundle cloned into a temporary directory."""

    def __init__(self, path):
        self._tmp = None
        path = Path(path)
        if path.is_file():
            self._tmp = tempfile.mkdtemp(prefix="census-repo-")
            self.path = Path(self._tmp) / "repo.git"
            r = _git(".", "clone", "-q", "--mirror", str(path.resolve()), str(self.path), text=True)
            if r.returncode:
                self.close()
                raise OSError(f"cannot clone {path}: {r.stderr.strip()}")
        else:
            self.path = path
        self._lines, self._maps, self._has = {}, {}, {}

    def close(self):
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    def has(self, base, path=None) -> bool:
        """Is `base` a commit here (and `path` a file in it)?"""
        k = (base, path)
        if k not in self._has:
            spec = f"{base}^{{commit}}" if path is None else f"{base}:{path}"
            r = _git(self.path, "cat-file", "-t", spec, text=True)
            self._has[k] = r.returncode == 0 and r.stdout.strip() == ("commit" if path is None else "blob")
        return self._has[k]

    def file_lines(self, base, path):
        """The lines (bytes, no newline) of `path` at `base` (git show base:path), cached; None for no such file."""
        k = (base, path)
        if k not in self._lines:
            L = None
            if path != "<outside>" and not os.path.normpath(path).startswith("..") and self.has(base, path):
                r = _git(self.path, "show", f"{base}:{path}")
                if r.returncode == 0:
                    L = r.stdout.split(b"\n")
                    if L and L[-1] == b"":
                        L.pop()
            self._lines[k] = L
        return self._lines[k]

    def code_map(self, base):
        """The code map a task at `base` saw, built with that commit's own hamstercule/codemap.py in a detached
        worktree (removed after); None when that commit had no codemap.py or the build failed."""
        if base not in self._maps:
            self._maps[base] = None
            if self.has(base, "hamstercule/codemap.py"):
                tmp = tempfile.mkdtemp(prefix="census-map-")
                wt = Path(tmp) / "wt"
                try:
                    r = _git(self.path, "worktree", "add", "-q", "--detach", str(wt), base, text=True)
                    if r.returncode == 0:
                        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
                        env["PYTHONDONTWRITEBYTECODE"] = "1"
                        b = subprocess.run([sys.executable, "-c", MAP_CODE], cwd=wt, capture_output=True, text=True,
                                           env=env, timeout=600)
                        if b.returncode == 0:
                            self._maps[base] = b.stdout
                        else:
                            print(f"census: code map at {base[:12]} failed: {b.stderr.strip()[-300:]}",
                                  file=sys.stderr)
                finally:
                    _git(self.path, "worktree", "remove", "--force", str(wt))
                    shutil.rmtree(tmp, ignore_errors=True)
                    _git(self.path, "worktree", "prune")
        return self._maps[base]


def load_events(path):
    """(arms, measures, beats) of an events.jsonl: {tid: the task_open's arms}; [every ended agent_measure], in file
    order; {(task, node): [agent_activity events]}, in file order."""
    arms, measures, beats = {}, [], collections.defaultdict(list)
    for raw in Path(path).read_bytes().split(b"\n"):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict) or not isinstance(e.get("task"), str):
            continue
        ev, t = e.get("event"), e["task"]
        if ev == "task_open" and isinstance(e.get("arms"), dict):
            arms[t.split(".")[0]] = e["arms"]
        elif ev == "agent_measure" and e.get("ended"):
            measures.append(e)
        elif ev == "agent_activity":
            beats[(t, e.get("node"))].append(e)
    return arms, measures, dict(beats)


class Sources:
    """What the census knows of each task beyond its log: base commit (--state, --repo), prompt (--prompts) and
    A/B arms (--events). Each is None where its input was not given."""

    def __init__(self, repo=None, state=None, prompts=None, events=None):
        self.repo = Repo(repo) if repo else None
        self.items = None
        if state:
            self.items = (json.loads(Path(state).read_text()) or {}).get("items") or {}
        self.prompts = Path(prompts) if prompts else None
        self.arms = self.measures = self.beats = None
        if events:
            self.arms, self.measures, self.beats = load_events(events)

    def close(self):
        if self.repo:
            self.repo.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def base(self, tid):
        """The task's base commit when --state names it and --repo holds it; else None."""
        if self.items is None or self.repo is None:
            return None
        b = (self.items.get(tid) or {}).get("base")
        if not isinstance(b, str) or not b:
            return None
        if not self.repo.has(b):
            print(f"census: {tid}'s base {b[:12]} is not in the repository", file=sys.stderr)
            return None
        return b

    def task(self, tid) -> dict:
        """{base, arms, window, seed_on, seed_idx, map_on, map_idx} of a task."""
        base, arms = self.base(tid), None
        window = None
        if self.arms is not None:
            arms = self.arms.get(tid)
            window = arms is not None
        seed_on = seed_idx = None
        if self.prompts is not None and (self.prompts / f"{tid}.do.md").is_file():
            text = (self.prompts / f"{tid}.do.md").read_text(errors="replace")
            seed_on, seed_idx = bool(where_to_start(text)), seed_index(text)
        map_on = map_idx = None
        if arms is not None:
            map_on = bool(arms.get("map"))
        elif window is False and base:                  # before the A/B: on wherever codemap.py had landed
            map_on = self.repo.has(base, "hamstercule/codemap.py")
        if map_on is False:
            map_idx = {}
        elif map_on and base:
            cmap = self.repo.code_map(base)
            map_idx = map_index(cmap) if cmap is not None else None
        return {"base": base, "arms": arms, "window": window, "seed_on": seed_on, "seed_idx": seed_idx,
                "map_on": map_on, "map_idx": map_idx}


# ---------------------------------------------------------------- every node's runs, from the events
def measured(measures) -> list:
    """The runs the census of the events counts: agent_measure v2 with a before_edit (the run made a project edit),
    the first in the events for each (task, node)."""
    out, seen = [], set()
    for e in measures:
        k = (e.get("task"), e.get("node"))
        if e.get("v") != 2 or not isinstance(e.get("before_edit"), dict) or k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


def measures_before_edit(measures, arms) -> dict:
    """Per program, the spread of what stream.Activity counted before each run's first edit: calls, and calls that
    read, searched, either (`contains`, a call counted once in each), over all runs and over window tasks (a task
    whose task_open has arms)."""
    by = collections.defaultdict(list)
    for e in measured(measures):
        be = e["before_edit"]
        by[str(e.get("program") or "?")].append({
            "task": e["task"], "node": str(e.get("node") or "")[:16], "window": e["task"].split(".")[0] in arms,
            **{k: _int(be.get(k), 0) for k in ("calls", "read", "search", "run")}})

    def spreads(rr):
        return {"n": len(rr), "calls": spread([x["calls"] for x in rr]), "read": spread([x["read"] for x in rr]),
                "search": spread([x["search"] for x in rr]),
                "read_plus_search": spread([x["read"] + x["search"] for x in rr])}
    return {p: {**spreads(rr), "window": spreads([x for x in rr if x["window"]]), "runs": rr}
            for p, rr in sorted(by.items())}


BRIEF_LINE = re.compile(r"^(\w+): (.*)$", re.S)
SHELLS = ("Bash", "run_command", "command_execution", "shell")
WT_CD = re.compile(r"^cd \S+/wt/T\d+\.\w+(?:\.\d+)?\s*(;|&&)\s*")
WT_PATH = re.compile(r"/\S*/wt/T\d+\.\w+(?:\.\d+)?/?")
BEAT_ROOT = "/r"


def _kind_of(name):
    """What a tool reads by its name alone: read, search, list, or None."""
    if name in ("Read", "NotebookRead") or name in AGY_READ:
        return "read"
    if name == "Grep" or name in AGY_SEARCH:
        return "search"
    if name in ("Glob", "LS") or name in AGY_LIST:
        return "list"
    return None


def beat_units(line):
    """(units, cut) of one heartbeat line, stream.brief's `name: what` (the command, path, pattern or address) or
    the bare name when brief printed none of the call's arguments (agy's read_file, list_dir). An agy search shows its
query, not where it searched: it has no path. Paths are made relative to a
    task worktree a line names; `cut` when brief shortened the line (it ends with an ellipsis)."""
    line = str(line)
    cut = line.endswith("…")
    m = BRIEF_LINE.match(line)
    name, rest = (m.group(1), m.group(2).rstrip("…")) if m else (line.strip().rstrip("…"), "")
    if name in SHELLS:
        rest = WT_PATH.sub("", WT_CD.sub("", rest))
        return _bash(re.sub(r"\S*/bin/ham\b", "ham", rest), BEAT_ROOT), cut
    kind = _kind_of(name)
    if kind is None:
        return [Unit("other", (), 0, 0, name[:40])], cut
    if name in AGY_SEARCH:          # brief prints agy's Query, never its SearchPath
        return [Unit("search", (), 0, 0, f"{name}|{rest.strip()[:80]}")], cut
    path = rest.strip() and (WT_PATH.sub("", rest.strip()).strip() or ".")     # the worktree itself: "."
    paths = (_resolve(path, BEAT_ROOT, BEAT_ROOT),) if path else ()
    return [Unit(kind, paths, 1 if kind == "read" and paths else 0, WHOLE if kind == "read" and paths else 0,
                 name)], cut


def beat_census(run, beats) -> dict:
    """What a measured run's heartbeats show of its calls before its first edit: each beat's 'recent' lines are its
    last calls, placed by its running 'calls' count. Beats of the run's (task, node) that carry another run's
    measure are left out. A lower bound: a beat shows at most its last 6 calls, and the hub keeps a few beats."""
    n_pre = _int((run.get("before_edit") or {}).get("calls"), None)
    seen, vis = 0, []
    for bt in beats:
        m = bt.get("measure") if isinstance(bt.get("measure"), dict) else {}
        if m.get("run") not in (None, run.get("run")):
            continue
        rec = [x for x in bt.get("recent") or [] if isinstance(x, str)]
        n = _int(bt.get("calls"), 0)
        start = seen + n - len(rec)
        vis += [(start + k, x) for k, x in enumerate(rec) if n_pre is None or start + k < n_pre]
        seen += n
    us, cut, pathless = [], 0, 0
    for o, x in vis:
        got, c = beat_units(x)
        cut += c
        for u in got:
            bare = u.kind in ("read", "search") and not u.paths
            pathless += bare
            us.append({"call": o, "kind": u.kind, "detail": u.detail, "targets": targets(u), "pathless": bare})
    return {"task": run.get("task"), "node": str(run.get("node") or "")[:16], "program": run.get("program"),
            "pre_calls": n_pre, "visible_calls": len(vis), "cut_lines": cut, "pathless_reads": pathless,
            "units": us}


HEARTBEAT_VIEW = ("lower bound: agent_activity 'recent' lines, the last 6 calls of each beat the hub kept, cut at "
                  "about 100 characters; agy's read_file names no path. Not a census.")


def heartbeats(measures, beats) -> dict:
    """Per program, over the measured runs: their pre-edit calls, how many the heartbeats show, the lines cut, the
    reads and searches with no path, the units seen by kind and by target class. Every figure a lower bound."""
    by = collections.defaultdict(list)
    for e in measured(measures):
        by[str(e.get("program") or "?")].append(beat_census(e, beats.get((e["task"], e.get("node")), [])))
    out = {"view": HEARTBEAT_VIEW}
    for p, rr in sorted(by.items()):
        kinds, tc = collections.Counter(), collections.Counter()
        for r in rr:
            for u in r["units"]:
                kinds[u["kind"]] += 1
                if u["kind"] in RS:
                    if not u["targets"]:
                        tc["(no path in line)"] += 1
                    for k, w in u["targets"].items():
                        tc[k] += w
        out[p] = {"view": "lower bound", "runs": len(rr), "pre_calls": sum(r["pre_calls"] or 0 for r in rr),
                  "visible_pre_calls_lower_bound": sum(r["visible_calls"] for r in rr),
                  "cut_lines": sum(r["cut_lines"] for r in rr),
                  "pathless_reads": sum(r["pathless_reads"] for r in rr),
                  "unit_kinds_seen": dict(sorted(kinds.items())),
                  "targets_seen": {k: round(v, 2) for k, v in sorted(tc.items())}}
    return out


# ---------------------------------------------------------------- what a hub could answer
HARNESS = ("board", "ham", "git", "docs", "instructions")


def outline(pat) -> bool:
    """A grep for the shape of a file (every def/class), not for one named symbol: once the keywords and regex
    syntax are taken out, no name is left."""
    if not re.search(r"\b(def|class)\b", pat):
        return False
    rest = re.sub(r"\b(async|def|class|test_?|self)\b|\\[|sSwb()]|[\^\s*+?.|()\[\]\\:]", "", pat)
    return not re.search(r"[A-Za-z0-9_]", rest)


def LIGHT(u, cls) -> bool:
    """What a small hub-side prompt addition could answer at most: harness-held classes, a test file's head (a read
    from line 1 ending by line 120) and test outline greps."""
    if cls in HARNESS:
        return True
    if cls != "tests":
        return False
    if u["kind"] == "read":
        lo, hi = u.get("lines") or (u["lo"], u["hi"])
        return lo == 1 and hi <= 120
    return u["kind"] == "search" and outline(u["detail"].split("|", 1)[-1])


# ---------------------------------------------------------------- summaries
def q(xs, p):
    """The p quantile of xs, linear between ranks; None for none."""
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(len(xs) - 1, int(k) + 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 2)


def spread(xs) -> dict:
    return {"n": len(xs), "median": q(xs, .5), "p25": q(xs, .25), "p75": q(xs, .75),
            "min": min(xs) if xs else None, "max": max(xs) if xs else None}


def summary(rows, answerable=LIGHT) -> dict:
    """Pre-edit calls and units over the rows, units by target class, and the pre-edit units and calls that
    `answerable(unit, cls)` answers: a call wholly only when every (unit, class) pair in it is answered (K110)."""
    pooled, shares, single = collections.Counter(), collections.defaultdict(list), collections.Counter()
    au = at = ac = ncalls = 0
    by_class, per_task = collections.Counter(), []
    for r in rows:
        c, bycall, ok = collections.Counter(), collections.defaultdict(collections.Counter), {}
        for u in r["units"]:
            if u["kind"] not in RS:
                continue
            for k, w in u["targets"].items():
                c[k] += w
                bycall[u["call"]][k] += w
                yes = bool(answerable(u, k))
                ok[u["call"]] = ok.get(u["call"], True) and yes
                at += w
                if yes:
                    au += w
                    by_class[k] += w
        tot = sum(c.values()) or 1
        for k in CLASSES:
            shares[k].append(c[k] / tot)
        pooled.update(c)
        for cc in bycall.values():
            top = max(cc, key=cc.get)
            single[top if cc[top] >= sum(cc.values()) - 1e-9 else "(mixed targets)"] += 1
        wholly = sum(ok.values())
        ncalls += len(ok)
        ac += wholly
        rb = r.get("replay_before") or {}
        per_task.append({"task": r["task"], "pre_calls": r["pre_calls"], "units": round(sum(c.values()), 2),
                         "contains_r_s": (rb.get("read") or 0) + (rb.get("search") or 0), "calls_wholly": wholly,
                         **{k: round(c[k], 2) for k in CLASSES if c[k]}})
    tot = sum(pooled.values()) or 1
    seg = sum(1 for r in rows for u in r["units"] if u["kind"] in ("read", "search", "list"))
    con = sum(((r.get("replay_before") or {}).get("read") or 0) + ((r.get("replay_before") or {}).get("search") or 0)
              for r in rows)
    return {"tasks": len(rows),
            "pre_calls": spread([r["pre_calls"] for r in rows]),
            "units": spread([sum(1 for u in r["units"] if u["kind"] in RS) for r in rows]),
            "pooled_units": {k: round(pooled[k], 2) for k in CLASSES},
            "pooled_share": {k: round(pooled[k] / tot, 3) for k in CLASSES},
            "task_median_share": {k: q(shares[k], .5) for k in CLASSES},
            "calls_single_target": dict(sorted(single.items())),
            "answered": {"units": round(au, 2), "of_units": round(at, 2), "calls_wholly": ac, "of_calls": ncalls,
                         "by_class": {k: round(v, 2) for k, v in sorted(by_class.items())}},
            "segment_units_vs_contains": {"segment_units_read_search_list": seg, "contains_read_plus_search": con,
                                          "ratio": round(seg / max(1, con), 2)},
            "first_edit": {"tool": dict(sorted(collections.Counter(str(r.get("first_edit_tool"))
                                                                   for r in rows).items())),
                           "file_read_before": sum(bool(r.get("first_edit_file_read_before")) for r in rows)},
            **_named_summary(rows), **_bytes_summary(rows),
            "per_task": per_task}


def _is(u, k):
    return sum(1 for x in u if x.get(k) is True)


def _named_summary(rows) -> dict:
    """Module reads against what the seed and the code map named: a count only of reads where it is known (True);
    `unknown_seed` / `unknown_map` count the reads where it is not (an input was not given)."""
    mods = [u for r in rows for u in r["units"] if u["kind"] == "read" and u["targets"].get("module")]
    seeded = [u for r in rows if r.get("seed_on") is True for u in r["units"]
              if u["kind"] == "read" and u["targets"].get("module")]
    return {"module_reads": {
                "n": len(mods), "in_seeded_task": _is(mods, "seed_on"), "seed_named_file": _is(mods, "seed_file"),
                "seed_named_symbol_in_range": _is(mods, "seed_sym"), "in_map_task": _is(mods, "map_on"),
                "map_named_file": _is(mods, "map_file"), "map_named_symbol_in_range": _is(mods, "map_sym"),
                "neither_named_file": sum(1 for u in mods if u.get("seed_file") is False
                                          and u.get("map_file") is False),
                "unknown_seed": sum(1 for u in mods if u.get("seed_file") is None),
                "unknown_map": sum(1 for u in mods if u.get("map_file") is None)},
            "module_reads_seeded_tasks": {"n": len(seeded), "seed_file": _is(seeded, "seed_file"),
                                          "seed_symbol_in_range": _is(seeded, "seed_sym")}}


def _bytes_summary(rows) -> dict:
    """What the reads cost, over the rows read at their base commit (the others have no bytes)."""
    rows = [r for r in rows if r.get("base")]
    per = {k: [] for k in CLASSES}
    harness = []
    for r in rows:
        b = collections.Counter()
        for u in r["units"]:
            if u["kind"] in RS:
                for k, w in u["targets"].items():
                    b[k] += w * float(u.get("bytes") or 0)
        for k in CLASSES:
            per[k].append(round(b[k]))
        harness.append(round(sum(b[k] for k in HARNESS)))
    out = {"tasks_at_base": len(rows),
           "bytes_per_task": {k: spread(per[k]) for k in CLASSES},
           "harness_bytes_per_task": spread(harness),
           "distinct_read_bytes_per_task": {k: spread([(r.get("distinct_read_bytes") or {}).get(k, 0) for r in rows])
                                            for k in ("module", "tests")}}
    for cls in ("module", "tests"):
        rr = [u for r in rows for u in r["units"] if u["kind"] == "read" and u.get("lines") and target(u["paths"][0])
              == cls]
        files = [len({u["paths"][0] for u in r["units"] if u["kind"] == "read" and u["paths"]
                      and target(u["paths"][0]) == cls}) for r in rows]
        out[f"{cls}_read_shape"] = {
            "n": len(rr), "whole_file": sum(1 for u in rr if u.get("whole")),
            "from_line_1_partial": sum(1 for u in rr if u["lines"][0] == 1 and not u.get("whole")),
            "range_lines": spread([max(0, u["lines"][1] - u["lines"][0] + 1) for u in rr]),
            "distinct_files_per_task": spread(files)}
    return out


# ---------------------------------------------------------------- context: what a task was handed, what it used
CONTEXT_DOC = """The context census (`python3 -m hamstercule.census context LOG...`): per part of what a do task
was handed, its size and whether the agent used it.

Parts and their sizes, in characters (a section counts its heading line; one line counts its newline):
- task: the prompt's '## The task' section (title, task text, behaviours).
- seed_files: '## Where to start' up to 'Earlier tasks on these files:' (heading, its one-line preamble, file lines).
- seed_notes: the earlier-task note lines after it (the 'Worth knowing: ...' notes).
- seed_pack: '## Code to start from' (seed.pack_text), where there is one.
- prompt_lessons: '## Lessons from earlier tasks' (library entries matched to the task).
- context: '## Context picked for this task' (context.section, the T184 selector), where there is one.
- prompt_other: the rest of the prompt (rules, compute, scope, output files...): size only, never 'used'.
- map: the code map in AGENTS.md (codemap.build).
- agents_library: AGENTS.md's library entries (confirmed, and checked without a person): the run's lessons there.
- agents_ledger, agents_skills: AGENTS.md's verified results and approved skills.
- agents_other: the rest of the harness's AGENTS.md section (its title and preamble): size only.
A '## ' heading inside <task-text> is the task's own words, not a section.

Where AGENTS.md comes from, in order: --agents DIR (a node's logs folder: <log stem>.AGENTS.md or
<tid>.do.<attempt>.AGENTS.md, kept beside the log as the agent started, then DIR/<tid>.do.AGENTS.md,
DIR/<tid>.AGENTS.md or DIR/<tid>/AGENTS.md: the file as the task had it); else the harness's section as a read of the root's AGENTS.md,
CLAUDE.md or GEMINI.md in the log returned it; else only the map, rebuilt at the task's base with that commit's
codemap.py (--repo and --state, Repo.code_map) when the task's arms say map on or, with no arms, the base has
codemap.py. Then
the other AGENTS.md parts are unknown (null). A rebuilt map is what the base builds at MAP_BUDGET: a node on older
code, or trusted records that left less room, may have handed a smaller one or none.

Items and the rule for 'used' (every tool call of the log counts, before and after the first edit, subagents too;
paths are root-relative; 'read' is a read unit of census.units, 'touched' a read, a search naming the path, or an
edit stream.classify says names it):
- task: each file path the section names; used when touched.
- seed_files, seed_pack, map: each file the part names (a map's tests line: tests/<name>.py; a map's '`F` sections'
  line: F); used when read.
- seed_notes: each note, and each anchor's WHERE path under a note (its path and symbol); used when one of its
  files (every backticked path) is touched, or a search pattern holds one of its other backticked names (a symbol).
- context: each item line's leading id (K###, T###, a note's thread#n) and every path the lines name; an id is used
  when a `ham` call's command or output names it (ham read, ham recall, ham task show; a note also by `ham notes`
  on its thread), a path when touched.
- prompt_lessons, agents_library, agents_ledger: each entry id (K012, L3...); used when a `ham` call's command or
  output names it (ham read K012, a ham recall that printed it).
- agents_skills: each SKILL.md path; used when read.
A part with no items has used null. The rule asks only whether the agent touched what a part names, not whether it
would have without it: an agent reads the file it edits whatever it was handed.

Summary per part, over the tasks whose prompt is known (AGENTS.md parts: whose AGENTS.md part is known): `handed`,
tasks where the part has any characters; `median_chars` over those; `used_share`, of the handed tasks whose part
names items, those where at least one was used; `chars_per_used_item`, the handed parts' characters summed over the
used items summed (null for none used).

--by-arm (with --events, default .hamstercule/events.jsonl): the same per part table split by each key of the
tasks' task_open arms (seed, map, skill, context, whatever it holds), one column group per value (on, off; '-' for
a task with no such arm), each cell's n its handed/known tasks."""

CTX_PARTS = ("task", "seed_files", "seed_notes", "seed_pack", "prompt_lessons", "context", "prompt_other", "map",
             "agents_library", "agents_ledger", "agents_skills", "agents_other")
CTX_SIZE_ONLY = ("prompt_other", "agents_other")
CTX_AGENTS = ("map", "agents_library", "agents_ledger", "agents_skills", "agents_other")
PROMPT_PART = {"The task": "task", "Where to start": "seed", "Code to start from": "seed_pack",
               "Lessons from earlier tasks": "prompt_lessons", "Context picked for this task": "context"}
AGENTS_PART = {"Code map": "map", "Library entries a person confirmed": "agents_library",
               "Library entries checked without a person": "agents_library",
               "Verified results (the ledger)": "agents_ledger",
               "Skills a person approved for this run": "agents_skills"}
AGENTS_BEGIN = "<!-- hamstercule: begin"
AGENTS_END = "<!-- hamstercule: end -->"
BACKTICK = re.compile(r"`([^`\n]+)`")
FILE_EXT = r"(?:py|md|json|jsonl|toml|sh|txt|yml|yaml|cfg|ini|js|ts|html|css)"
PATH_WORD = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w-][\w.-]*\." + FILE_EXT + r")(?![\w/])")
IS_PATH = re.compile(r"^(?:[\w.-]+/)*[\w-][\w.-]*\." + FILE_EXT + r"$")
ENTRY_ID = re.compile(r"(?<![\w-])(K\d{3,})(?!\w)")
LEDGER_ID = re.compile(r"^- (\S+) \[", re.M)
SYMBOL = re.compile(r"^[A-Za-z_][\w.]*$")
CONTEXT_ID = re.compile(r"^- (K\d{3,}|T\d+(?:#\d+)?|[^\s#()]+#\d+)(?![\w#])")
SEED_WHERE = re.compile(r"^\s+- WHERE `?([^\s`:]+)(?:`?:\S*)?\s*`?([A-Za-z_][\w.]*)?")


def _sections(text, guard=True):
    """[(heading or None, text)] of a markdown text split at its '## ' lines; with `guard`, none inside
    <task-text>...</task-text>. Each text holds its heading line, each line its newline."""
    out, cur, inside = [], [None, []], False
    lines = (text or "").split("\n")
    if lines[-1] == "":
        lines.pop()
    for line in lines:
        if guard and "<task-text>" in line:
            inside = True
        if not inside and line.startswith("## "):
            out.append(cur)
            cur = [line[3:].strip(), []]
        cur[1].append(line)
        if guard and "</task-text>" in line:
            inside = False
    out.append(cur)
    return [(h, "\n".join(ls) + "\n") for h, ls in out if ls]


def _paths_in(text, backticked=False):
    """The file paths a text names: in backticks only, or any path-like word."""
    if backticked:
        return [w.strip() for w in BACKTICK.findall(text) if IS_PATH.match(w.strip())]
    return PATH_WORD.findall(text)


def _uniq(xs):
    return list(dict.fromkeys(xs))


def _part(chars=0, items=()):
    return {"chars": chars, "items": _uniq(items)}


def prompt_parts(text) -> dict:
    """{part: {chars, items}} of a task's prompt (CONTEXT_DOC's prompt parts); each item a path, a note dict
    {files, names} or an entry id."""
    parts = {k: _part() for k in CTX_PARTS if k not in CTX_AGENTS}
    for head, body in _sections(text):
        key = PROMPT_PART.get(head) if head else None
        if key == "seed":
            files, notes, in_notes = [], [], False
            fc = nc = 0
            for line in body.split("\n")[:-1]:
                if line.strip() == "Earlier tasks on these files:":
                    in_notes = True
                if in_notes:
                    nc += len(line) + 1
                    wh = SEED_WHERE.match(line)
                    if line.startswith("- "):
                        bt = [w.strip() for w in BACKTICK.findall(line)]
                        notes.append({"line": line[2:60], "files": [w for w in bt if IS_PATH.match(w)],
                                      "names": [w for w in bt if not IS_PATH.match(w) and SYMBOL.match(w)]})
                    elif wh:    # an earlier task's WHERE anchor (seed.text): its path is an item of its own
                        path = wh.group(1).removeprefix("./")
                        notes.append({"line": line.strip()[2:60], "files": [path],
                                      "names": [wh.group(2)] if wh.group(2) else []})
                else:
                    fc += len(line) + 1
                    m = ITEM.match(line)
                    if m:
                        files.append(m.group(1))
            parts["seed_files"]["chars"] += fc
            parts["seed_files"]["items"] = _uniq(parts["seed_files"]["items"] + files)
            parts["seed_notes"]["chars"] += nc
            parts["seed_notes"]["items"] += notes
        elif key:
            items = (_paths_in(body) if key == "task" else context_items(body) if key == "context" else
                     _paths_in(body, backticked=True) if key == "seed_pack" else ENTRY_ID.findall(body))
            parts[key]["chars"] += len(body)
            parts[key]["items"] = _uniq(parts[key]["items"] + items)
        else:
            parts["prompt_other"]["chars"] += len(body)
    return parts


def context_items(body) -> list:
    """The items of a '## Context picked for this task' section (context.section): every id an item line names
    (K###, T###, a note's thread#n), then every path the lines name. Its heading and preamble name no item; an id
    named only inside an item's quoted words is not one the selector picked."""
    lines = [ln for ln in body.split("\n") if ln.startswith("- ")]
    ids = [m.group(1) for m in map(CONTEXT_ID.match, lines) if m]
    return _uniq(ids + [p for ln in lines for p in _paths_in(ln)])


def map_items(map_text) -> list:
    """The files a code map names: its module lines, its tests line (tests/<name>.py) and its docs' sections lines."""
    items = list(map_index(map_text))
    tests = False
    for line in (map_text or "").split("\n"):
        if line.startswith("### Tests"):
            tests = True
            continue
        if line.startswith("### "):
            tests = False
            m = re.match(r"^### `([^`]+)` sections", line)
            if m:
                items.append(m.group(1))
        elif tests and line.strip():
            items += [f"tests/{w}.py" for w in BACKTICK.findall(line) if SYMBOL.match(w)]
    return _uniq(items)


def agents_section(text):
    """The harness's section of an AGENTS.md (between its markers, which are left out), or None when it has none.
    A Read tool's line numbers ('    12\\t') are taken off first."""
    if not text or AGENTS_BEGIN not in text:
        return None
    if re.search(r"^\s*\d+\t", text, re.M):
        text = re.sub(r"^\s*\d+\t", "", text, flags=re.M)
    body = text[text.index(AGENTS_BEGIN):]
    body = body.split("\n", 1)[1] if "\n" in body else ""
    return body.split(AGENTS_END, 1)[0] if AGENTS_END in body else None


def agents_parts(section) -> dict:
    """{part: {chars, items}} of the harness's AGENTS.md section (CONTEXT_DOC's AGENTS.md parts)."""
    parts = {k: _part() for k in CTX_AGENTS}
    for head, body in _sections(section, guard=False):
        key = next((v for k, v in AGENTS_PART.items() if head and head.startswith(k)), None)
        if key is None:
            parts["agents_other"]["chars"] += len(body)
            continue
        items = (map_items(body) if key == "map" else ENTRY_ID.findall(body) if key == "agents_library" else
                 LEDGER_ID.findall(body) if key == "agents_ledger" else
                 [p for p in BACKTICK.findall(body) if p.endswith("SKILL.md")])
        parts[key]["chars"] += len(body)
        parts[key]["items"] = _uniq(parts[key]["items"] + items)
    return parts


def touched(calls, root) -> dict:
    """What a log's calls did with the project: {read, searched, edited: path sets; patterns: search patterns;
    ham: the text of every ham call, its command and output}."""
    out = {"read": set(), "searched": set(), "edited": set(), "patterns": [], "ham": []}
    for c in calls:
        for u in units(c["name"], c["args"], root):
            if u.kind == "read":
                out["read"].update(u.paths)
            elif u.kind == "search":
                out["searched"].update(u.paths)
                out["patterns"].append(u.detail.split("|", 1)[-1])
            if u.detail.startswith("ham"):
                out["ham"].append(json.dumps(c["args"]) + "\n" + str(c.get("out") or ""))
        k = stream.classify(c["name"], c["args"])
        if "edit" in k.kinds and not c.get("error"):
            out["edited"].update(os.path.relpath(os.path.normpath(os.path.join(root, p)), root)
                                 for p in k.paths if isinstance(p, str) and p and p[0] not in "~$")
    out["ham"] = "\n".join(out["ham"])
    return out


def _has(paths, item):
    """Is `item` (a root-relative path, or a bare file name) among `paths`?"""
    return item in paths or ("/" not in item and any(p.endswith("/" + item) for p in paths))


def used(part, item, t) -> bool:
    """CONTEXT_DOC's rule: did the agent, by what `t` (touched()) holds, use `item` of `part`?"""
    if part in ("prompt_lessons", "agents_library", "agents_ledger"):
        return bool(re.search(r"(?<![\w-])" + re.escape(item) + r"(?!\w)", t["ham"]))
    if part == "seed_notes":
        every = t["read"] | t["searched"] | t["edited"]
        return any(_has(every, f) for f in item["files"]) or any(
            re.search(r"(?<!\w)" + re.escape(n.split(".")[-1]) + r"(?!\w)", p) for n in item["names"]
            for p in t["patterns"])
    if part == "task" or (part == "context" and IS_PATH.match(item)):
        return _has(t["read"] | t["searched"] | t["edited"], item)
    if part == "context":     # an id: a ham call (read, recall, task show) names it; a note, or `ham notes` its thread
        ham = t["ham"]
        if re.search(r"(?<![\w#-])" + re.escape(item) + r"(?![\w#])", ham):
            return True
        thread = item.rpartition("#")[0]
        return bool(thread) and bool(re.search(r"\bnotes\b[^\n]*?(?<![\w-])" + re.escape(thread) + r"(?![\w#])", ham))
    return _has(t["read"], item)


NOTE_TASK = re.compile(r"^(T\d+)(?!\w)")


def used_ids(log, root, prompt=None, agents=None, program="claude"):
    """(shown, used) of one attempt: the ids of the library entries, lessons, earlier tasks' anchors and notes its
    prompt and AGENTS.md section showed, and those of them its agent used by CONTEXT_DOC's rule (`used`). An
    earlier task's seed note and the WHERE anchors under it count as that task's id. Paths are not ids."""
    _, calls = (_agy_calls if program == "agy" else _calls)(log)
    t = touched(calls, str(root))
    parts = dict(prompt_parts(prompt)) if prompt else {}
    sec = agents_section(agents)
    if sec is not None:
        parts.update(agents_parts(sec))
    shown, got = [], []
    for k in ("prompt_lessons", "agents_library", "context", "seed_notes"):
        cur = None
        for x in (parts.get(k) or {}).get("items") or []:
            if k == "seed_notes":
                m = NOTE_TASK.match(x["line"])
                cur = m.group(1) if m else cur if x["line"].startswith("WHERE") else None
                i = cur
            else:
                i = None if k == "context" and IS_PATH.match(x) else x
            if not i:
                continue
            shown.append(i)
            if used(k, x, t):
                got.append(i)
    return _uniq(shown), _uniq(got)


INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")


def _handed(log, task, agents_dir, kind):
    """The file in --agents DIR a node kept beside this log (drive.keep_handed): <log stem>.<kind>, else
    <task>.do.<attempt>.<kind> by the attempt in the log's name; None when there is none."""
    if not agents_dir:
        return None
    name = Path(log).name
    stem = name[:-len(".json")] if name.endswith(".json") else name
    m = re.match(r"(T\d+)(?:\.do)?\.(\d+)(?:\.\d+)?$", stem)
    names = [f"{stem}.{kind}"] + ([f"{m.group(1)}.do.{m.group(2)}.{kind}"] if m and m.group(1) == task else [])
    return next((Path(agents_dir) / n for n in names if (Path(agents_dir) / n).is_file()), None)


def _agents_text(task, agents_dir, calls, root, log=None):
    """(source, section text) of a task's AGENTS.md section: from --agents (the file kept beside this log, else
    the task's), else from a tool result in the log."""
    if agents_dir:
        kept = _handed(log, task, agents_dir, "AGENTS.md") if log is not None else None
        candidates = ([kept] if kept else []) + [Path(agents_dir) / n for n in (
            f"{task}.do.AGENTS.md", f"{task}.AGENTS.md", f"{task}/AGENTS.md")]
        for f in candidates:
            if f.is_file():
                sec = agents_section(f.read_text(errors="replace"))
                return "file", sec if sec is not None else ""
    for c in calls if root is not None else []:
        if c.get("error") or not any(u.kind == "read" and u.paths and u.paths[0] in INSTRUCTION_FILES
                                     for u in units(c["name"], c["args"], root)):
            continue
        sec = agents_section(c.get("out"))
        if sec:
            return "log", sec
    return None, None


def context_row(task, log, root=None, src=None, program="claude", agents_dir=None) -> dict:
    """One task's context census: per part its chars (None: not known), the items it names and those the agent
    used. Without the task's prompt (src.prompts/<tid>.do.md, else the one kept beside the log in agents_dir) the
    prompt parts are unknown."""
    found, calls = (_agy_calls if program == "agy" else _calls)(log)
    root = str(root) if root is not None else found
    t = touched(calls, root) if root is not None else None
    prompt = None
    if src is not None and src.prompts is not None and (src.prompts / f"{task}.do.md").is_file():
        prompt = (src.prompts / f"{task}.do.md").read_text(errors="replace")
    kept = _handed(log, task, agents_dir, "prompt.md") if prompt is None else None
    if kept is not None:
        prompt = kept.read_text(errors="replace")
    parts = {k: {"chars": None, "items": []} for k in CTX_PARTS}
    if prompt is not None:
        parts.update(prompt_parts(prompt))
    source, sec = _agents_text(task, agents_dir, calls, root, log)
    base = None
    if sec is not None:
        parts.update(agents_parts(sec))
    elif src is not None and src.repo is not None:
        ctx = src.task(task)
        base = ctx.get("base")
        on = ctx.get("map_on")
        if base and on is None:
            on = src.repo.has(base, "hamstercule/codemap.py")
        if on is False:
            source, parts["map"] = "base", _part()
        elif on and base:
            cmap = src.repo.code_map(base)
            if cmap is not None:
                source, parts["map"] = "base", _part(len(cmap) + 1 if cmap else 0, map_items(cmap))
    out = {}
    for k, p in parts.items():
        known = p["chars"] is not None
        if k in CTX_SIZE_ONLY or not known or t is None:
            us = None
        else:
            us = [x for x in p["items"] if used(k, x, t)]
        out[k] = {"chars": p["chars"], "items": len(p["items"]) if known else None,
                  "used": None if us is None or not p["items"] else len(us),
                  "used_items": None if us is None else [x["line"] if isinstance(x, dict) else x for x in us]}
    arms = src.arms.get(task) if src is not None and src.arms is not None else None
    return {"task": task, "log": Path(log).name, "program": program, "root": root, "calls": len(calls),
            "prompt": prompt is not None, "agents_source": source, "base": base, "arms": arms, "parts": out}


def context_summary(rows) -> dict:
    """Per part over the rows: CONTEXT_DOC's summary."""
    out = {}
    for k in CTX_PARTS:
        known = [r["parts"][k] for r in rows if r["parts"][k]["chars"] is not None]
        handed = [p for p in known if p["chars"]]
        with_items = [p for p in handed if p["used"] is not None]
        used_items = sum(p["used"] for p in with_items)
        chars = sum(p["chars"] for p in handed)
        out[k] = {"known": len(known), "handed": len(handed),
                  "median_chars": q([p["chars"] for p in handed], .5),
                  "items": sum(p["items"] or 0 for p in handed), "used_items": used_items,
                  "used_tasks": sum(1 for p in with_items if p["used"]), "of_tasks": len(with_items),
                  "used_share": round(sum(1 for p in with_items if p["used"]) / len(with_items), 3)
                  if with_items else None,
                  "chars_per_used_item": round(chars / used_items) if used_items else None}
    return out


def context_table(summary, n) -> str:
    """The summary as a text table, one row per part."""
    head = ("part", "handed/known", "median chars", "used share", "items", "used items", "chars/used item")
    rows = [head]
    for k in CTX_PARTS:
        s = summary[k]
        fmt = lambda x: "-" if x is None else str(round(x)) if isinstance(x, float) else str(x)
        share = "-" if s["used_share"] is None else f"{s['used_share']:.2f} ({s['used_tasks']}/{s['of_tasks']})"
        rows.append((k, f"{s['handed']}/{s['known']}", fmt(s["median_chars"]), share, str(s["items"]),
                     str(s["used_items"]), fmt(s["chars_per_used_item"])))
    w = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = [f"context census over {n} task(s)"]
    lines += ["  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(r)) for r in rows]
    return "\n".join(lines)


def arm_value(arms, key) -> str:
    """A task's arm `key` as a cell name: on / off for a bool, its value otherwise, '-' where the task has no arms
    (no --events, or opened before the A/B window) or its task_open recorded no such key."""
    v = (arms or {}).get(key)
    return "-" if v is None else ("on" if v else "off") if isinstance(v, bool) else str(v)


def context_by_arm(rows) -> dict:
    """{arm key: {value: {"n": tasks, "summary": context_summary}}} for every key any row's task_open arms hold."""
    keys = _uniq(k for r in rows for k in (r.get("arms") or {}))
    out = {}
    for k in keys:
        cells = collections.defaultdict(list)
        for r in rows:
            cells[arm_value(r.get("arms"), k)].append(r)
        out[k] = {v: {"n": len(rs), "summary": context_summary(rs)} for v, rs in sorted(cells.items())}
    return out


def context_arm_table(key, cells) -> str:
    """One arm key's split: a row per part, per value its handed/known tasks (n per cell), median chars and used
    share."""
    vals = list(cells)
    head = ["part"] + [f"{key}={v} {c}" for v in vals for c in ("n", "median", "used")]
    rows = [head]
    for k in CTX_PARTS:
        row = [k]
        for v in vals:
            s = cells[v]["summary"][k]
            row += [f"{s['handed']}/{s['known']}", "-" if s["median_chars"] is None else str(round(s["median_chars"])),
                    "-" if s["used_share"] is None else f"{s['used_share']:.2f}({s['used_tasks']}/{s['of_tasks']})"]
        rows.append(row)
    w = [max(len(r[i]) for r in rows) for i in range(len(head))]
    lines = [f"by arm {key}: " + ", ".join(f"{key}={v} {cells[v]['n']} task(s)" for v in vals)]
    lines += ["  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(r)) for r in rows]
    return "\n".join(lines)


def context_main(argv=None, out=sys.stdout) -> int:
    p = argparse.ArgumentParser(prog="python3 -m hamstercule.census context", description=CONTEXT_DOC.split("\n")[0])
    p.add_argument("logs", nargs="+", metavar="LOG", help="saved Claude stream-json or agy logs (task id: the "
                                                         "name's T<n>)")
    p.add_argument("--program", choices=PROGRAMS, default="claude")
    p.add_argument("--root", metavar="DIR", help="the worktree every log ran in (default: each log's own)")
    p.add_argument("--repo", metavar="DIR", help="a git repository or bundle holding every task's base")
    p.add_argument("--state", metavar="PATH", help="a board state.json (default .hamstercule/board/state.json "
                                                   "when it exists)")
    p.add_argument("--prompts", metavar="DIR", help="the tasks' prompts, DIR/<tid>.do.md (default "
                                                    ".hamstercule/prompts when it exists)")
    p.add_argument("--events", metavar="PATH", help="an events.jsonl: the task_open arms (map on or off)")
    p.add_argument("--agents", metavar="DIR", help="each task's AGENTS.md as handed: a node's logs folder "
                                                  "(<tid>.do.<attempt>.AGENTS.md) or DIR/<tid>.do.AGENTS.md")
    p.add_argument("--json", action="store_true", help="one JSON line per task and one of the summary, not a table")
    p.add_argument("--by-arm", action="store_true", help="also the per-part table split by each arm key of the "
                                                         "tasks' task_open (--events), with n per cell")
    a = p.parse_args(argv)
    if a.events is None and a.by_arm and Path(".hamstercule/events.jsonl").is_file():
        a.events = ".hamstercule/events.jsonl"
    if a.prompts is None and Path(".hamstercule/prompts").is_dir():
        a.prompts = ".hamstercule/prompts"
    if a.state is None and Path(".hamstercule/board/state.json").is_file():
        a.state = ".hamstercule/board/state.json"
    with Sources(a.repo, a.state, a.prompts, a.events) as src:
        rows, skipped = [], []
        for log in a.logs:
            m = re.match(r"T\d+", Path(log).name)
            task = m.group(0) if m else Path(log).name
            try:
                r = context_row(task, log, a.root, src, a.program, a.agents)
            except OSError as e:
                skipped.append({"task": task, "why": f"unreadable: {e.strerror or e}"})
                continue
            if not r["prompt"]:
                skipped.append({"task": task, "why": "no prompt"})
                continue
            rows.append(r)
            if a.json:
                _say(r, out)
        s = context_summary(rows)
        by = context_by_arm(rows) if a.by_arm else None
        if a.json:
            last = {"context_summary": s, "tasks": [r["task"] for r in rows], "skipped": skipped}
            if by is not None:
                last["by_arm"] = by
            _say(last, out)
        else:
            print(context_table(s, len(rows)), file=out)
            for k, cells in (by or {}).items():
                print("\n" + context_arm_table(k, cells), file=out)
            if by is not None and not by:
                print("\nby arm: no task has task_open arms (give --events)", file=out)
            if skipped:
                print("skipped: " + ", ".join(f"{x['task']} ({x['why']})" for x in skipped), file=out)
    return 0


# ---------------------------------------------------------------- focus: how much of a task's work stayed on it
FOCUS_DOC = """The focus census (`python3 -m hamstercule.census focus LOG...`): per do task, how much of the
agent's work stayed on its task.

The task's footprint (root-relative paths):
- scope: its declared scope, from --board DIR/<tid>.json's 'scope' (default .hamstercule/board), else the prompt's
  'Keep the change to ...' rule line.
- seed: the files '## Where to start' names (prompt, --prompts).
- change: the files its final change touched: `git diff --name-only C^1 C` of the state item's 'landed', else its
  'cand' (--state, --repo); without them, the file paths (census IS_PATH) the log's own project edits named.
- context: the file paths the '## Context picked for this task' item lines name.
The harness's own files (.hamstercule/, .ham-node/, AGENTS.md, CLAUDE.md, GEMINI.md: the task's prompt, workspace
and report) are always on the task.

A call's targets: the paths of its read, search and list units (census.units, so a Bash call's segments) and the
paths stream.classify gives an edit. Every call of the log counts, subagents' too. A path is on the task when it
is a footprint path, under a footprint directory (a scope 'tests/'), a directory holding one ('.' included: a
repo-wide search), or a bare file name of one; a path
outside the root is off it. A call is placed when it names a target; it is off-task when every target it names is
off the footprint. ham, git, run and other calls name none: they are neither on nor off.

Per task:
- calls: every tool call; rse_calls: those stream.classify labels read, search or edit; placed: calls with a
  target; off_task: placed calls that are off-task; off_share: off_task / placed (null for none placed).
- longest_off_run: the longest run of consecutive off-task calls among the placed calls (unplaced calls in between
  neither break nor extend it).
- edits_outside_scope: project edit calls (stream.Activity.project_edit, not failed) none of whose paths is in the
  declared scope (a scope path, or under a scope directory) or the harness's files; null when the scope is unknown.
  'None of' and not 'any': stream.classify can take a sed script for a path, and such a call edits a scope file.
- chars_after_last_edit: characters of tool output of every call after the last project edit (all calls when
  there is none).
- calls_before_first_edit: the calls before the first project edit (all calls when there is none).

Summary per program: n tasks and the median and p90 of each number. --by-arm (with --events, default
.hamstercule/events.jsonl): the same per program split by each key of the tasks' task_open arms, one cell per value
(on, off; '-' for a task with no such arm), with n per cell. --json: one JSON line per task, then the summary."""

FOCUS_NUMS = ("calls", "off_share", "longest_off_run", "edits_outside_scope", "chars_after_last_edit",
              "calls_before_first_edit")
HARNESS_PATH = re.compile(r"^\.(hamstercule|ham-node)(/|$)|^(AGENTS|CLAUDE|GEMINI)\.md$")
SCOPE_LINE = re.compile(r"^- Keep the change to (.+?)\. \(task", re.M)


def _norm(p):
    p = os.path.normpath(str(p)).removeprefix("./")
    return p


def on_footprint(path, footprint) -> bool:
    """FOCUS_DOC's rule for one root-relative path."""
    if path == "<outside>":
        return False
    p = _norm(path)
    if p.startswith(".."):
        return False
    if p == "." or HARNESS_PATH.search(p):
        return True
    return any(f == p or f.startswith(p + "/") or p.startswith(f + "/") or ("/" not in p and f.endswith("/" + p)) for f in footprint)


def in_scope(path, scope) -> bool:
    from hamstercule.ws import globbed
    p = _norm(path)
    return any(p == s or p.startswith(s.rstrip("/") + "/") or globbed([s, s.rstrip("/") + "/**"], p)
               for s in map(_norm, scope))


def declared_scope(task, prompt=None, board=None):
    """The task's declared scope: its board descriptor's, else the prompt's rule line; None when neither says."""
    if board is not None and (Path(board) / f"{task}.json").is_file():
        try:
            sc = json.loads((Path(board) / f"{task}.json").read_text()).get("scope")
        except ValueError:
            sc = None
        if isinstance(sc, list) and sc:
            return [str(x) for x in sc]
    m = SCOPE_LINE.search(prompt or "")
    return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else None


def change_files(src, task):
    """The files the task's final change (state item 'landed', else 'cand') touched, or None."""
    if src is None or src.items is None or src.repo is None:
        return None
    it = src.items.get(task) or {}
    for k in ("landed", "cand"):
        c = it.get(k)
        if isinstance(c, str) and c and src.repo.has(c):
            r = _git(src.repo.path, "diff", "--name-only", f"{c}^1", c, text=True)
            if r.returncode == 0:
                return [ln for ln in r.stdout.split("\n") if ln]
    return None


def _call_targets(c, root):
    """(read/search/list paths, edit paths) of one call, root-relative."""
    seen = [p for u in units(c["name"], c["args"], root) if u.kind in ("read", "search", "list") for p in u.paths]
    k = stream.classify(c["name"], c["args"])
    edits = []
    if "edit" in k.kinds:
        edits = [os.path.relpath(os.path.normpath(os.path.join(root, p)), root)
                 for p in k.paths if isinstance(p, str) and p and p[0] not in "~$"]
    return seen, edits, k


def focus_row(task, log, root=None, src=None, program="claude", board=None) -> dict:
    """One task's focus census (FOCUS_DOC)."""
    found, calls = (_agy_calls if program == "agy" else _calls)(log)
    root = str(root) if root is not None else found
    prompt = None
    if src is not None and src.prompts is not None and (src.prompts / f"{task}.do.md").is_file():
        prompt = (src.prompts / f"{task}.do.md").read_text(errors="replace")
    scope = declared_scope(task, prompt, board)
    seed = list(seed_index(prompt)) if prompt else []
    ctx = [x for x in prompt_parts(prompt)["context"]["items"] if IS_PATH.match(x)] if prompt else []
    act = stream.Activity(root) if root is not None else None
    per = []        # (seen, edits, kind, project edit?) per call
    for c in calls:
        if root is None:
            per.append(([], [], stream.classify(c["name"], c["args"]), False))
            continue
        seen, edits, k = _call_targets(c, root)
        per.append((seen, edits, k, not c["error"] and act.project_edit(k)))
    change, change_source = change_files(src, task), "state"
    if change is None:
        change_source = "log"
        change = [p for s, e, k, pe in per if pe for p in e if IS_PATH.match(_norm(p))]
    footprint = _uniq([_norm(p) for p in (scope or []) + seed + change + ctx])
    placed = off = run = longest = rse = 0
    off_calls = []
    for i, (seen, edits, k, pe) in enumerate(per):
        if set(k.kinds) & {"read", "search", "edit"}:
            rse += 1
        targets_ = seen + edits
        if not targets_:
            continue
        placed += 1
        if any(on_footprint(p, footprint) for p in targets_):
            run = 0
            continue
        off += 1
        run += 1
        longest = max(longest, run)
        off_calls.append(i)
    outside = None
    if scope is not None:
        outside = [i for i, (s, e, k, pe) in enumerate(per) if pe and not any(
            HARNESS_PATH.search(_norm(p)) or in_scope(p, scope) for p in e)]
    edits_at = [i for i, x in enumerate(per) if x[3]]
    first = edits_at[0] if edits_at else len(calls)
    after = calls[edits_at[-1] + 1:] if edits_at else calls
    arms = src.arms.get(task) if src is not None and src.arms is not None else None
    return {"task": task, "log": Path(log).name, "program": program, "root": root, "arms": arms,
            "footprint": {"scope": scope, "seed": seed, "change": change, "change_source": change_source,
                          "context": ctx},
            "calls": len(calls), "rse_calls": rse, "placed": placed, "off_task": off,
            "off_share": round(off / placed, 4) if placed else None, "longest_off_run": longest,
            "off_task_calls": off_calls,
            "edits_outside_scope": None if outside is None else len(outside), "edits_outside_scope_calls": outside,
            "chars_after_last_edit": sum(len(str(c.get("out") or "")) for c in after),
            "calls_before_first_edit": first}


def focus_summary(rows) -> dict:
    """{program: {n, number: {median, p90, n}}} over the rows (a number's n: the rows where it is known)."""
    by = collections.defaultdict(list)
    for r in rows:
        by[r["program"]].append(r)
    out = {}
    for prog, rs in sorted(by.items()):
        out[prog] = {"n": len(rs)}
        for k in FOCUS_NUMS:
            xs = [r[k] for r in rs if r[k] is not None]
            out[prog][k] = {"n": len(xs), "median": q(xs, .5), "p90": q(xs, .9)}
    return out


def focus_by_arm(rows) -> dict:
    """{arm key: {value: {"n": tasks, "summary": focus_summary}}} for every key any row's task_open arms hold."""
    out = {}
    for k in _uniq(k for r in rows for k in (r.get("arms") or {})):
        cells = collections.defaultdict(list)
        for r in rows:
            cells[arm_value(r.get("arms"), k)].append(r)
        out[k] = {v: {"n": len(rs), "summary": focus_summary(rs)} for v, rs in sorted(cells.items())}
    return out


def _cells(rows):
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(r)) for r in rows]


def _fmt(x):
    return "-" if x is None else f"{x:.2f}" if isinstance(x, float) and not x.is_integer() else str(round(x))


def focus_table(rows, summ) -> str:
    """One row per task, then per program the median and p90 of each number."""
    head = ("task", "program", "calls", "off share", "longest off run", "edits outside scope", "chars after last edit",
            "calls before first edit")
    lines = [f"focus census over {len(rows)} task(s)"]
    lines += _cells([head] + [(r["task"], r["program"]) + tuple(_fmt(r[k]) for k in FOCUS_NUMS) for r in rows])
    lines.append("")
    lines += _cells([("program", "n", "number", "median", "p90")] + [
        (p, str(s["n"]), k, _fmt(s[k]["median"]), _fmt(s[k]["p90"])) for p, s in summ.items() for k in FOCUS_NUMS])
    return "\n".join(lines)


def focus_arm_table(key, cells) -> str:
    """One arm key's split: per program and number, each value's n, median and p90."""
    vals = list(cells)
    head = ["program", "number"] + [f"{key}={v} {c}" for v in vals for c in ("n", "median", "p90")]
    progs = _uniq(p for v in vals for p in cells[v]["summary"])
    rows = [head]
    for p in progs:
        for k in FOCUS_NUMS:
            r = [p, k]
            for v in vals:
                s = cells[v]["summary"].get(p)
                r += ["0", "-", "-"] if s is None else [str(s["n"]), _fmt(s[k]["median"]), _fmt(s[k]["p90"])]
            rows.append(r)
    return "\n".join([f"by arm {key}: " + ", ".join(f"{key}={v} {cells[v]['n']} task(s)" for v in vals)]
                     + _cells(rows))


def focus_main(argv=None, out=sys.stdout) -> int:
    p = argparse.ArgumentParser(prog="python3 -m hamstercule.census focus", description=FOCUS_DOC.split("\n")[0])
    p.add_argument("logs", nargs="+", metavar="LOG", help="saved Claude stream-json or agy logs (task id: the "
                                                         "name's T<n>)")
    p.add_argument("--program", choices=PROGRAMS, default="claude")
    p.add_argument("--root", metavar="DIR", help="the worktree every log ran in (default: each log's own)")
    p.add_argument("--repo", metavar="DIR", help="a git repository or bundle holding every task's landed change")
    p.add_argument("--state", metavar="PATH", help="a board state.json (default .hamstercule/board/state.json "
                                                   "when it exists)")
    p.add_argument("--prompts", metavar="DIR", help="the tasks' prompts, DIR/<tid>.do.md (default "
                                                    ".hamstercule/prompts when it exists)")
    p.add_argument("--board", metavar="DIR", help="the board's task descriptors, DIR/<tid>.json: the declared scope "
                                                  "(default .hamstercule/board when it exists)")
    p.add_argument("--events", metavar="PATH", help="an events.jsonl: the task_open arms")
    p.add_argument("--json", action="store_true", help="one JSON line per task and one of the summary, not a table")
    p.add_argument("--by-arm", action="store_true", help="also the summary split by each arm key of the tasks' "
                                                         "task_open (--events), with n per cell")
    a = p.parse_args(argv)
    if a.events is None and a.by_arm and Path(".hamstercule/events.jsonl").is_file():
        a.events = ".hamstercule/events.jsonl"
    if a.prompts is None and Path(".hamstercule/prompts").is_dir():
        a.prompts = ".hamstercule/prompts"
    if a.state is None and Path(".hamstercule/board/state.json").is_file():
        a.state = ".hamstercule/board/state.json"
    if a.board is None and Path(".hamstercule/board").is_dir():
        a.board = ".hamstercule/board"
    with Sources(a.repo, a.state, a.prompts, a.events) as src:
        rows, skipped = [], []
        for log in a.logs:
            m = re.match(r"T\d+", Path(log).name)
            task = m.group(0) if m else Path(log).name
            try:
                r = focus_row(task, log, a.root, src, a.program, a.board)
            except OSError as e:
                skipped.append({"task": task, "why": f"unreadable: {e.strerror or e}"})
                continue
            if r["root"] is None:
                skipped.append({"task": task, "why": "no root"})
                continue
            rows.append(r)
            if a.json:
                _say(r, out)
        s = focus_summary(rows)
        by = focus_by_arm(rows) if a.by_arm else None
        if a.json:
            last = {"focus_summary": s, "tasks": [r["task"] for r in rows], "skipped": skipped}
            if by is not None:
                last["by_arm"] = by
            _say(last, out)
        else:
            print(focus_table(rows, s), file=out)
            for k, cells in (by or {}).items():
                print("\n" + focus_arm_table(k, cells), file=out)
            if by is not None and not by:
                print("\nby arm: no task has task_open arms (give --events)", file=out)
            if skipped:
                print("skipped: " + ", ".join(f"{x['task']} ({x['why']})" for x in skipped), file=out)
    return 0


# ---------------------------------------------------------------- command line
def _rounded(x):
    if isinstance(x, float):
        return round(x, 4)
    if isinstance(x, dict):
        return {k: _rounded(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_rounded(v) for v in x]
    return x


def _say(obj, out):
    print(json.dumps(_rounded(obj), sort_keys=True), file=out)


def main(argv=None, out=sys.stdout) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["context"]:
        return context_main(argv[1:], out)
    if argv[:1] == ["focus"]:
        return focus_main(argv[1:], out)
    p = argparse.ArgumentParser(prog="python3 -m hamstercule.census", description=__doc__.split("\n")[0])
    p.add_argument("logs", nargs="+", metavar="LOG", help="saved Claude stream-json or agy logs (task id: the "
                                                         "name's T<n>)")
    p.add_argument("--program", choices=PROGRAMS, default="claude", help="the program that wrote the logs")
    p.add_argument("--root", metavar="DIR", help="the worktree every log ran in (default: each log's init cwd, or "
                                                 "for agy the longest task worktree path it names)")
    p.add_argument("--repo", metavar="DIR", help="a git repository, or a bundle file, holding every task's base")
    p.add_argument("--state", metavar="PATH", help="a board state.json: items[tid]['base'] is the task's base")
    p.add_argument("--prompts", metavar="DIR", help="the tasks' prompts, DIR/<tid>.do.md")
    p.add_argument("--events", metavar="PATH", help="an events.jsonl: the task_open events' arms, and per program "
                                                   "every node's before_edit counts and heartbeats")
    a = p.parse_args(argv)
    with Sources(a.repo, a.state, a.prompts, a.events) as src:
        return _main(a, src, out)


def _main(a, src, out) -> int:
    rows, skipped, differ = [], [], []
    for log in a.logs:
        m = re.match(r"T\d+", Path(log).name)
        task = m.group(0) if m else Path(log).name
        try:
            r = row(task, log, a.root, src, getattr(a, "program", "claude"))
        except CensusError as e:
            differ.append({"task": task, "log": Path(log).name, "pre_calls": e.first, "replay_calls": e.replay_calls})
            _say({"task": task, "log": Path(log).name, "error": str(e)}, out)
            continue
        except OSError as e:
            skipped.append({"task": task, "why": f"unreadable: {e.strerror or e}"})
            continue
        if r["root"] is None:
            skipped.append({"task": task, "why": "no init cwd" if r["program"] == "claude" else "no worktree path"})
        elif r["first_edit_call"] is None:
            skipped.append({"task": task, "why": "no project edit"})
        else:
            rows.append(r)
            _say(r, out)
    splits = {"all": rows, "window": [r for r in rows if r.get("window") is True],
              "prewindow": [r for r in rows if r.get("window") is False]}
    for k in ("seed", "map"):
        splits[f"{k}_on"] = [r for r in rows if r.get(f"{k}_on") is True]
        splits[f"{k}_off"] = [r for r in rows if r.get(f"{k}_on") is False]
    last = {"summary": summary(rows), "skipped": skipped, "splits": {k: summary(v) for k, v in splits.items()},
            "replay_agreement": {"same": len(rows), "n": len(rows) + len(differ), "differ": differ}}
    if getattr(src, "measures", None) is not None:
        last["measures_before_edit"] = measures_before_edit(src.measures, src.arms)
        last["heartbeats"] = heartbeats(src.measures, src.beats)
    _say(last, out)
    if differ:
        print(f"census: first edit differs from stream.replay on {', '.join(d['log'] for d in differ)}",
              file=sys.stderr)
    return 1 if differ else 0


if __name__ == "__main__":
    from .messages import Terminal
    sys.stdout, sys.stderr = Terminal(sys.stdout), Terminal(sys.stderr)
    sys.exit(main(out=sys.stdout))
