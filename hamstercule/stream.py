"""What a running agent is doing, read from its program's JSON lines while it works.

Claude Code (`--output-format stream-json`), Antigravity (`agy --output-format stream-json`) and Codex (`exec
--json`) write one JSON object per line as they go: the session's id, each tool call and its result, an API retry,
a refused call, the end of a turn. The node reads those lines as they are written, for four things: a short
account of the agent's work for the hub's event log, the session's id (to resume it after a crash), whether the
agent is repeating itself, and whether the program has read a note the node gave it.

What leaves this module for the hub is a summary: tool names, the command or path a call was given (shortened,
with anything that looks like a credential taken out), file names, counts. Never what a file contains, and never
what a tool printed."""
from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import json
import os
import posixpath
import re
import shlex
import sys
import threading
import time
import uuid
from collections import Counter, deque, namedtuple
from datetime import datetime, timezone
from pathlib import Path

# A call that names something worth showing names it under one of these. Anything else it was given (the text of an
# edit, a file's new contents) is left out.
NAMED = ("command", "cmd", "CommandLine", "file_path", "notebook_path", "path", "AbsolutePath", "TargetFile",
         "pattern", "url", "Url", "query", "Query", "description", "subagent_type", "skill")
EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}          # Claude Code's tools that change a file
SECRET = re.compile(r"(?i)((?<![a-z0-9])(?:token|api[_-]?key|apikey|key|secret|password|passwd|pwd|auth|authorization)[\"']?\s*"
                    r"[=:]\s*[\"']?(?:bearer\s+|basic\s+)?|\b(?:bearer|basic)\s+"
                    # a secret given as the next word of its flag (`--password hunter22`): one with a digit or a
                    # symbol in it, or a long one, so that `--key option` stays as it is
                    r"|(?<![\w-])--?(?:password|passwd|token|api[_-]?key|key|secret|auth)\s+"
                    r"(?=[^\s\"'&]*[0-9_+/=.~-]|[^\s\"'&]{16}))[^\s\"'&]{6,}"
                    r"|(?<=://)[^/\s@:]+:[^/\s@]+(?=@)"           # the user and password of a URL: https://user:pw@host
                    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
                    r"|\bxox[abpr]-[\w-]{10,}|\b(?-i:AKIA|ASIA)[A-Z0-9]{12,}|\bAIza[\w-]{20,}|\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]*"
                    r"|\btskey-[a-z]+-[\w-]{8,}|\bnpm_[A-Za-z0-9]{30,}|\bpypi-[\w-]{30,}|\bhf_[A-Za-z0-9]{30,}")
BRIEF = 100


def flat(e) -> dict:
    """One event with its fields at the top. Antigravity 1.5 writes `{"event": "step_update", "step_update":
    {...}}`: the fields under the event's own name, beside the conversation id."""
    k = e.get("event") or e.get("type")
    inner = e.get(k) if isinstance(k, str) else None
    return {**e, **inner} if isinstance(inner, dict) else e


def redact(text) -> str:
    """One line with what looks like a credential replaced by `…`, at its full length."""
    return SECRET.sub(lambda m: (m.group(1) or "") + "…", " ".join(str(text).split()))


def scrub(text) -> str:
    """One line, shortened, with what looks like a credential replaced by `…`."""
    text = redact(text)
    return text if len(text) <= BRIEF else text[:BRIEF - 1] + "…"


def brief(name, args, root=None) -> str:
    """A tool call as one short line: its name and the command, path, pattern or address it was given."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if isinstance(args, dict):
        for k in NAMED:
            v = args.get(k)
            if v and isinstance(v, (str, list)):
                v = " ".join(map(str, v)) if isinstance(v, list) else v
                return scrub(f"{name}: {relative(v, root)}")
    return scrub(name)


def relative(path, root) -> str:
    if root:
        try:
            return str(Path(path).relative_to(root))
        except (ValueError, TypeError):
            pass
    return str(path)


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ---- What kind of work a call is -------------------------------------------------------------------------------
# Every tool call of Claude Code, Antigravity and Codex sorted, by rules written down here and nothing else, into
# reading, searching, editing, running and the rest, from all it was given (before `brief()` shortens it). A shell
# command is read as words and never executed: what it cannot tell for sure (a substituted command, a loop, a
# program it does not know) is `unknown`, not a guess. Bump CLASSIFIER when a rule changes.
# 2: a Python script given inline (`-c CODE`, or a here-document or here-string fed to `python3 -`) is parsed with
#    ast, never run, and the files it writes by literal paths make it an edit (1: every inline script was unknown).
#    `ssh HOST CMD` is CMD's kinds with no paths; the bodies and conditions of for, while, until and if are read as
#    commands (1: unknown); `cd`/`pushd` move the relative paths after them; `sort -o F` and `uniq IN OUT` edit.
# 3: a `( ... )` subshell group is read as its commands, its `cd` kept inside it (2: unknown, 1: its commands); a
#    `$( ... )` substitution adds its command's kinds and files to the stage it is in (1, 2: unknown); and in
#    inline Python a name assigned only by module-level `NAME = ...` statements is, at each use, the value of the
#    last one before it (2: a name bound more than once was no known path).
CLASSIFIER = 3
KINDS = ("read", "search", "edit", "run", "other")
LABELS = KINDS + ("unknown", "mixed")
CONTAINS = ("read", "search", "edit", "run")
UNKNOWN = frozenset({"unknown"})
Kind = namedtuple("Kind", "kinds rule paths")

_OTHER = ("Task", "Agent", "TodoWrite", "ToolSearch", "Skill", "WebFetch", "WebSearch", "BashOutput", "KillShell",
          "Monitor", "SendMessage", "ExitPlanMode", "ScheduleWakeup")
TOOLS = {
    "claude": {"Read": "read", "NotebookRead": "read", "Grep": "search", "Glob": "search", "LS": "search",
               **dict.fromkeys(EDITS, "edit"), **dict.fromkeys(_OTHER, "other")},
    "agy": {**dict.fromkeys(("read_file", "view_file", "view_file_outline", "view_code_item"), "read"),
            **dict.fromkeys(("list_dir", "grep_search", "find_by_name", "codebase_search"), "search"),
            **dict.fromkeys(("edit_file", "write_file", "write_to_file", "replace_file_content",
                             "multi_replace_file_content"), "edit"),
            **dict.fromkeys(("search_web", "read_url_content", "update_steps", "command_status",
                             "send_command_input"), "other")},
    "codex": {"file_change": "edit", "web_search": "other"},
}
SHELL_TOOLS = {"Bash": ("command",), "run_command": ("CommandLine", "command"), "command_execution": ("command",),
               "shell": ("command", "cmd")}
PATH_KEYS = ("file_path", "notebook_path", "TargetFile", "AbsolutePath", "path", "Path")
SHELL_MAX = 8 << 10            # the shell text, here-document bodies taken out
HEREDOC_MAX = 64 << 10         # each here-document body


def label(kind) -> str:
    """The one kind of a call, 'mixed' when it is several, 'unknown' when it is none or not known."""
    kinds = kind.kinds if isinstance(kind, Kind) else kind
    if not kinds or "unknown" in kinds:
        return "unknown"
    return next(iter(kinds)) if len(kinds) == 1 else "mixed"


def classify(name, args) -> Kind:
    """What kind of work the tool call `name` given `args` is. `args` as the program wrote it: a dict, a JSON
    string, or (a Codex command) a string or a list of words. Never raises."""
    try:
        return _classify(str(name), args)
    except Exception:       # noqa: BLE001 - whatever it was given, a call is counted
        return Kind(UNKNOWN, "error", ())


def _classify(name, args):
    if isinstance(args, str) and args[:1] in ("{", "["):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    if name in SHELL_TOOLS:
        if isinstance(args, dict):
            args = next((args[k] for k in SHELL_TOOLS[name] if args.get(k)), None)
        return shell_kinds(args)
    a = args if isinstance(args, dict) else {}
    for program, table in TOOLS.items():
        k = table.get(name)
        if k:
            paths = ()
            if name == "file_change":
                paths = tuple(c["path"] for c in a.get("changes") or [] if isinstance(c, dict)
                              and isinstance(c.get("path"), str))[:4]
            elif k == "edit":
                paths = tuple(a[p] for p in PATH_KEYS if isinstance(a.get(p), str) and a[p])[:1]
            return Kind(frozenset({k}), f"{program}.{name}", paths)
    if name.startswith("mcp__") or "." in name:          # Claude's mcp__<server>__<tool>, Codex's <server>.<tool>
        tool = (name.split("__", 2)[-1] if name.startswith("mcp__") else name.rsplit(".", 1)[-1]).lower()
        if any(w in tool for w in ("grep", "search", "find")):
            return Kind(frozenset({"search"}), "mcp.search", ())
        if any(w in tool for w in ("read", "get_file", "fetch_file")):
            return Kind(frozenset({"read"}), "mcp.read", ())
        return Kind(UNKNOWN, "mcp.unknown", ())
    return Kind(UNKNOWN, "tool.unknown", ())


# -- shell commands --
_PUNCT = "();<>|&\n"
_HIDE = {c: chr(0xE000 + i) for i, c in enumerate(_PUNCT)}     # an operator character inside quotes, kept as text
_SHOW = str.maketrans({v: k for k, v in _HIDE.items()})
_OPS = sorted(("&&", "||", ";;", ">>", ">&", "&>>", "&>", "<<<", "<<", "<&", ">|", "|&", "|", ";", "&", "(", ")",
               "<", ">", "\n"), key=len, reverse=True)
_SEP, _PIPE = {";", "&&", "||", "&", "\n", ";;", "(", ")"}, {"|", "|&"}
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([^\s'\"<>|&;()]+)\1")
_NOWHERE = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_SUB = re.compile("\ue0fe(\\d+)\ue0ff")      # the n-th `$( ... )` of a command, its text taken out by _scan

_STRUCTURAL = {"cd", "pushd", "popd", "export", "set", "unset", "true", "false", ":", "wait", "exit", "return",
               "shopt", "trap", "umask", "ulimit", "alias", "unalias", "declare", "typeset", "local", "readonly",
               "[", "[[", "test", "hash", "read"}
_CONTROL = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "select",
            "function", "{", "}", "coproc"}
_FLOW = {"for", "while", "until", "if", "then", "elif", "else", "fi", "do", "done"}    # structure, read through
_NAME = re.compile(r"[A-Za-z_]\w*")
_SSH = {"-p", "-i", "-o", "-l", "-F", "-J", "-L", "-R", "-D", "-b", "-c", "-E", "-e", "-m", "-O", "-Q", "-S", "-W",
        "-w"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
_READERS = {"cat", "head", "tail", "nl", "less", "more", "wc", "stat", "file", "bat", "batcat", "tac", "xxd", "od",
            "hexdump", "md5sum", "sha1sum", "sha256sum", "strings", "sort", "uniq", "cut", "column", "fold", "fmt",
            "paste", "rev", "comm", "expand"}
_GREPS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
_AWKS = {"awk", "gawk", "mawk"}
_SEARCHERS = {"ls", "tree", "find", "fd", "fdfind", "locate", "plocate", "exa", "eza", "du"}
_EDITORS = {"tee", "patch", "apply_patch", "mv", "cp", "rm", "rmdir", "mkdir", "touch", "chmod", "chown", "ln",
            "truncate", "unlink", "install", "rsync"}
_RUNNERS = {"pytest", "py.test", "tox", "nox", "make", "gmake", "ninja", "cmake", "ctest", "meson", "npm", "npx",
            "yarn", "pnpm", "cargo", "go", "rustc", "gcc", "g++", "cc", "clang", "clang++", "javac", "java", "mvn",
            "gradle", "gradlew", "uv", "uvx", "pip", "pip3", "poetry", "pipenv", "ruff", "mypy", "pyright", "flake8",
            "pylint", "black", "isort", "eslint", "prettier", "tsc", "jest", "vitest", "docker", "podman", "dotnet",
            "swift", "pve-run"}
_INTERPRETERS = re.compile(r"(python|pypy)[\d.]*|node|nodejs|ruby|php|lua|Rscript|ts-node")
_OTHERS = {"echo", "printf", "sleep", "pwd", "whoami", "which", "type", "hostname", "uname", "date", "id",
           "basename", "dirname", "realpath", "nproc", "clear", "history", "ps", "kill", "pkill", "jobs", "free",
           "uptime", "df", "curl", "wget", "gh", "open", "xdg-open", "seq", "yes", "tput", "printenv", "pgrep"}
_GIT = {**dict.fromkeys(("status", "diff", "show", "log", "blame", "annotate", "shortlog", "reflog", "rev-parse",
                         "describe", "cat-file", "ls-tree", "rev-list", "merge-base", "show-ref", "for-each-ref",
                         "name-rev", "whatchanged", "range-diff", "check-ignore", "count-objects"), "read"),
        **dict.fromkeys(("grep", "ls-files"), "search"),
        **dict.fromkeys(("apply", "rm", "mv", "restore", "clean"), "edit"),
        **dict.fromkeys(("add", "commit", "checkout", "branch", "stash", "fetch", "switch", "worktree", "tag",
                         "config", "remote", "reset", "merge", "rebase", "cherry-pick", "pull", "push", "init",
                         "clone", "notes", "revert", "gc", "prune", "submodule", "bisect", "format-patch",
                         "archive", "help", "version", "--version", "am", "bundle"), "other")}
_HAM = {"read": "read", "notes": "read", "recall": "search", "search": "search"}
# options that take the next word as their value, so that it is no file
_VALUED = {
    "head": {"-n", "-c", "--lines", "--bytes"}, "tail": {"-n", "-c", "--lines", "--bytes", "-s"},
    "sort": {"-k", "-t", "-o", "-S", "-T", "--key", "--field-separator", "--output"},
    "cut": {"-d", "-f", "-c", "-b"},
    "uniq": {"-f", "-s", "-w"}, "column": {"-t", "-s", "-c", "-o"}, "fold": {"-w"}, "fmt": {"-w"},
    "grep": {"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file", "--max-count"},
    "rg": {"-e", "-f", "-g", "-t", "-T", "-m", "-A", "-B", "-C", "-M", "-j", "-r", "-E", "--glob", "--iglob",
           "--type", "--type-not", "--max-count", "--max-depth", "--context", "--after-context",
           "--before-context", "--replace", "--max-filesize", "--sort", "--sortr", "--colors", "--type-add",
           "--threads", "--regexp", "--file"},
    "ag": {"-A", "-B", "-C", "-G", "-m", "-g"}, "ack": {"-A", "-B", "-C", "-m"},
    "awk": {"-F", "-v", "-f"}, "sed": {"-e", "-f", "-l", "--expression", "--file"},
    "jq": {"-f", "--from-file", "--indent", "--arg", "--argjson", "--slurpfile", "--rawfile"},
    "cp": {"-t", "-S", "--target-directory"}, "mv": {"-t", "-S", "--target-directory"},
    "mkdir": {"-m", "--mode"}, "touch": {"-d", "-t", "-r"}, "truncate": {"-s", "--size"}, "ln": {"-t"},
    "install": {"-m", "-o", "-g", "-t"}, "patch": {"-p", "-i", "-o", "-d", "-F", "-B", "-z"}, "tee": set(),
    "xargs": {"-I", "-n", "-P", "-d", "-L", "-s", "-E", "-a", "--arg-file", "--delimiter", "--max-args",
              "--max-procs"},
}
for _a, _b in (("egrep", "grep"), ("fgrep", "grep"), ("gawk", "awk"), ("mawk", "awk")):
    _VALUED[_a] = _VALUED[_b]


def _close(cmd, i):
    """Where the `)` is that closes a `$(` whose command starts at `i`: None when it never closes."""
    depth, q = 0, None
    while i < len(cmd):
        c = cmd[i]
        if q == "'":
            q = None if c == "'" else q
        elif c == "\\":
            i += 1
        elif cmd.startswith("$(", i):
            i = _close(cmd, i + 2)
            if i is None:
                return None
        elif q == '"':
            q = None if c == '"' else q
        elif c in "'\"":
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            if not depth:
                return i
            depth -= 1
        i += 1
    return None


def _scan(cmd):
    """(text, bodies, subs): the command as shlex should see it, comments, line continuations and here-document
    bodies taken out and every operator character inside quotes or after a backslash hidden as text; the bodies,
    one for each `<<` operator in the order they open (None where no body was read); and the commands of its
    `$( ... )` substitutions, each left in the text as a mark _SUB finds. None when it substitutes a command in
    another way (backquotes, `<( ... )`), or does arithmetic `$(( ... ))`."""
    out, i, n, q, heredocs, word_start, bodies, subs = [], 0, len(cmd), None, [], True, [], []
    while i < n:
        c = cmd[i]
        if q == "'":
            q = None if c == "'" else q
            out.append(_HIDE.get(c, c))
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if cmd[i + 1] != "\n":                          # a newline after a backslash only goes on the line
                out += [c, _HIDE.get(cmd[i + 1], cmd[i + 1])]
            i, word_start = i + 2, False
            continue
        if c == "`" or cmd.startswith("$((", i):
            return None
        if cmd.startswith("$(", i):                         # its command is read on its own
            j = _close(cmd, i + 2)
            if j is None:
                return None
            out.append(f"\ue0fe{len(subs)}\ue0ff")
            subs.append(cmd[i + 2:j])
            i, word_start = j + 1, False
            continue
        if q == '"':
            q = None if c == '"' else q
            out.append(_HIDE.get(c, c))
            i += 1
            continue
        if c in "'\"":
            q, word_start = c, False
        elif c in "<>" and cmd.startswith("(", i + 1):        # process substitution
            return None
        elif c == "#" and word_start:                       # a comment, to the end of its line
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        elif cmd.startswith("<<<", i):                      # a here-string: its word is its body, a token of its own
            out.append("<<<")
            i, word_start = i + 3, True
            continue
        elif cmd.startswith("<<", i):
            m = _HEREDOC.match(cmd, i)
            bodies.append(None)
            if m:
                heredocs.append((len(bodies) - 1, m.group(2), cmd.startswith("<<-", i)))
                out.append(f"<< {m.group(2)} ")
                i, word_start = m.end(), False
                continue
        elif c == "\n" and heredocs:                        # the bodies of the here-documents opened on this line
            i += 1
            for slot, delim, tabs in heredocs:
                lines = []
                while i < n:
                    j = cmd.find("\n", i)
                    line, i = cmd[i:n if j < 0 else j], n if j < 0 else j + 1
                    if line.strip() == delim:
                        break
                    lines.append(line.lstrip("\t") if tabs else line)
                bodies[slot] = "".join(x + "\n" for x in lines)
            heredocs, word_start = [], True
            out.append("\n")
            continue
        out.append(c)
        i += 1
        word_start = c in " \t\r\n;&|()<>"
    return "".join(out), bodies, subs


def _tokens(text):
    """(token, is an operator) pairs."""
    lex = shlex.shlex(text, posix=True, punctuation_chars=_PUNCT)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    out = []
    for tok in lex:
        if tok and all(ch in _PUNCT for ch in tok):
            while tok:
                op = next(o for o in _OPS if tok.startswith(o))
                out.append((op, True))
                tok = tok[len(op):]
        else:
            out.append((tok.translate(_SHOW), False))
    return out


def _commands(toks, bodies=()):
    """The command as pipelines of stages, each stage (words, [(redirection, its target)]). The target of a `<<`
    is its body, the next of `bodies` (None when it has none), and of a `<<<` its word as a line. A subshell
    group's `(` and `)` stand between the pipelines as those strings. None when a parenthesis is no group's (a
    function's `f()`, a case's `a)`, one never opened or closed) or there is a case's `;;`."""
    pipes, stages, words, redirs, i, bodies = [], [], [], [], 0, iter(bodies)
    groups, start = 0, True                 # start: no word yet but the keywords for, if, then, do ...
    while i < len(toks):
        tok, op = toks[i]
        i += 1
        if not op:
            words.append(tok)
            start = start and tok in _FLOW
            continue
        if tok in ("(", ")", ";;"):
            if tok == ";;" or (tok == "(" and not (start and not redirs)) or (tok == ")" and not groups):
                return None
            stages.append((words, redirs))
            pipes += [stages, tok]
            stages, words, redirs, start = [], [], [], tok == "("
            groups += 1 if tok == "(" else -1
            continue
        if tok in _PIPE or tok in _SEP:
            stages.append((words, redirs))
            words, redirs, start = [], [], True
            if tok in _SEP:
                pipes.append(stages)
                stages = []
            continue
        start = False
        target = None
        if i < len(toks) and not toks[i][1]:
            target, i = toks[i][0], i + 1
        if words and words[-1].isdigit():                   # 2>err: the number is the stream, not a word
            words.pop()
        if tok == "<<":
            target = next(bodies, None)
        elif tok == "<<<" and target is not None:
            target += "\n"
        redirs.append((tok, target))
    if groups:
        return None
    stages.append((words, redirs))
    pipes.append(stages)
    return [p if isinstance(p, str) else [s for s in p if s[0] or s[1]] for p in pipes
            if isinstance(p, str) or any(s[0] or s[1] for s in p)]


def _operands(base, args):
    """The words of a command that are no option nor an option's value."""
    valued, out, i = _VALUED.get(base, ()), [], 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return out + args[i:]
        if a.startswith("-") and len(a) > 1:
            if a in valued:
                i += 1
            continue
        out.append(a)
    return out


def _part(kinds, rule, paths=()):
    return (None if kinds is None else frozenset(kinds), rule, tuple(p for p in paths if p not in ("", "-", "{}")))


def _unknown(rule):
    return _part(None, rule)


def _strip_options(args, valued=()):
    """The words after the options a wrapper takes before its command."""
    i = 0
    while i < len(args) and args[i].startswith("-") and len(args[i]) > 1:
        if args[i] == "--":
            return args[i + 1:]
        i += 2 if args[i] in valued else 1
    return args[i:]


def _program(words, depth, first=True, stdin=False, body=None):
    """One simple command, its redirections taken out: (kinds or None when unknown, rule, edited paths). `body`
    the here-document or here-string on its stdin, None when it has none."""
    if depth > 3:
        return _unknown("shell.too-deep")
    while words and (_ASSIGN.match(words[0]) or words[0] == "!"):
        words = words[1:]
    if not words:
        return _part((), "shell.structural")
    name, args = words[0], words[1:]
    base = name.rsplit("/", 1)[-1]
    rule = f"shell.{base}"
    if base in _CONTROL or base.endswith("()"):
        return _unknown("shell.control-flow")
    if base in ("source", "."):
        rc = args and re.search(r"(rc|profile|activate|env)$", args[0])
        return _part((), "shell.structural") if rc else _part({"run"}, "shell.source")
    if base in _STRUCTURAL:
        return _part((), "shell.structural")
    # wrappers around another command
    if base in _SHELLS:
        i = 0
        while i < len(args) and args[i][:1] in "-+" and len(args[i]) > 1:
            if args[i][0] == "-" and not args[i].startswith("--") and "c" in args[i][1:]:
                if i + 1 >= len(args):
                    return _unknown("shell.inline-script")
                k = shell_kinds(args[i + 1], depth + 1)
                return _part(None if "unknown" in k.kinds else k.kinds, k.rule, k.paths)
            i += 2 if args[i] in ("-o", "+o", "-O", "+O") else 1
        return _part({"run"}, "shell.script") if i < len(args) else _unknown("shell.inline-script")
    if base == "env":
        rest = args
        while rest and (rest[0].startswith("-") or _ASSIGN.match(rest[0])):
            rest = rest[2:] if rest[0] in ("-u", "-C", "--unset", "--chdir") else rest[1:]
        return _program(rest, depth + 1, first, stdin, body) if rest else _part({"other"}, "shell.env")
    if base == "timeout":
        rest = _strip_options(args, {"-s", "-k", "--signal", "--kill-after"})
        return _program(rest[1:], depth + 1, first, stdin, body) if len(rest) > 1 else _unknown("shell.timeout")
    if base in ("nice", "command", "nohup", "exec", "time", "stdbuf"):
        if base == "command" and any(a in ("-v", "-V") for a in args):
            return _part({"other"}, "shell.command-v")
        rest = _strip_options(args, {"-n", "--adjustment"} if base == "nice" else ())
        return _program(rest, depth + 1, first, stdin, body) if rest else _part({"other"}, rule)
    if base in ("ssh", "autossh"):                          # the remote command's kinds; its files are not ours
        rest = _strip_options(args, _SSH | ({"-M"} if base == "autossh" else set()))
        if len(rest) < 2:
            return _part({"other"}, "shell.ssh")
        k = shell_kinds(" ".join(rest[1:]), depth + 1)
        return _part(None if "unknown" in k.kinds else k.kinds, "shell.ssh")
    if base == "xargs":                                     # the command it runs gets its files on stdin
        rest = _strip_options(args, _VALUED["xargs"])
        return _program(rest or ["echo"], depth + 1, first, True)
    # programs
    if base == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
        sub = args[i] if i < len(args) else ""
        k = _GIT.get(sub)
        if k is None:
            return _unknown(f"shell.git-{sub[:20]}" if sub else "shell.git")
        paths = _operands("git", args[i + 1:]) if sub in ("rm", "mv", "restore") else ()
        return _part({k}, f"shell.git-{sub}", paths)
    if base in ("ham", "ham.py"):
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] == "-C" else 1
        sub = args[i] if i < len(args) else ""
        if sub == "compute" and "run" in args[i + 1:i + 2]:
            return _part({"run"}, "shell.ham-compute-run")
        return _part({_HAM.get(sub, "other")}, f"shell.ham-{sub[:20]}" if sub else "shell.ham")
    if base in _GREPS:
        opts = _operands(base, args)
        patterned = any(a in ("-e", "-f", "--regexp", "--file", "--files") or a.startswith(("--regexp=", "--file="))
                        for a in args)
        files = opts if patterned else opts[1:]
        if not first and not files and not stdin:
            return _part((), "shell.filter")
        return _part({"search"}, rule)
    if base in _SEARCHERS:
        if base == "find":
            out = [_part({"search"}, rule)]
            if "-delete" in args:
                out.append(_part({"edit"}, "shell.find-delete"))
            for j, a in enumerate(args):
                if a in ("-exec", "-execdir", "-ok", "-okdir"):
                    inner = args[j + 1:]
                    end = next((x for x, w in enumerate(inner) if w in (";", "+")), len(inner))
                    out.append(_program(inner[:end], depth + 1, True, True))
            return _merge(out)
        return _part({"search"}, rule)
    if base in _AWKS:
        script_file = any(a == "-f" or a.startswith("-f") and len(a) > 2 for a in args)
        opts = [a for a in _operands("awk", args) if not _ASSIGN.match(a)]
        files = opts if script_file else opts[1:]
        if files or stdin:
            return _part({"read"}, rule)
        return _part((), "shell.filter") if not first else _unknown("shell.inline-script")
    if base == "sed":
        inplace = any(a.startswith("--in-place") or (a[:1] == "-" and a[1:2] != "-" and "i" in a[1:])
                      for a in args)
        scripted = any(a in ("-e", "-f", "--expression", "--file") or a.startswith(("--expression=", "--file="))
                       for a in args)
        opts = _operands("sed", args)
        files = opts if scripted else opts[1:]
        if inplace:
            return _part({"edit"}, "shell.sed-i", files)
        if files or stdin:
            return _part({"read"}, rule)
        return _part((), "shell.filter") if not first else _part({"other"}, rule)
    if base == "perl":
        if any(a[:1] == "-" and a[1:2] != "-" and "i" in a[1:].split("e")[0] for a in args if a != "-e"):
            opts = _operands("perl", [a for j, a in enumerate(args) if not (j and args[j - 1] in ("-e", "-E"))])
            return _part({"edit"}, "shell.perl-i", opts)
        if any(a in ("-e", "-E") or (a[:1] == "-" and "e" in a[1:]) for a in args):
            return _unknown("shell.inline-script")
        return _part({"run"}, "shell.perl") if _operands("perl", args) else _unknown("shell.inline-script")
    if base == "jq":
        opts = _operands("jq", args)
        if opts[1:] or stdin:
            return _part({"read"}, rule)
        return _part((), "shell.filter") if not first else _part({"other"}, rule)
    if base == "tr":
        return _part((), "shell.filter") if not first else _part({"other"}, rule)
    if base == "sort":                                      # sort -o F writes F
        out, i = [], 0
        while i < len(args):
            a, i = args[i], i + 1
            if a == "--":
                break
            if a.startswith("--output"):
                out.append(a[9:] if a[8:9] == "=" else args[i] if a == "--output" and i < len(args) else "")
                i += a == "--output"
            elif a.startswith("--"):
                i += a in _VALUED["sort"]
            elif a[:1] == "-":                                  # -o F, -oF, -ro F; -k and -t take the rest
                j = next((j for j, c in enumerate(a) if j and c in "oktST"), None)
                if j is not None:
                    value = a[j + 1:] or (args[i] if i < len(args) else "")
                    i += not a[j + 1:]
                    if a[j] == "o":
                        out.append(value)
        out = [f for f in out if f and f != "-" and f not in _NOWHERE]
        if out:
            return _part({"edit"}, "shell.sort-o", out[-1:])
    if base == "uniq":                                      # uniq IN OUT writes OUT
        opts = _operands(base, args)
        if len(opts) > 1 and opts[1] != "-" and opts[1] not in _NOWHERE:
            return _part({"edit"}, "shell.uniq-out", opts[1:2])
    if base in _READERS:
        if _operands(base, args) or stdin:
            return _part({"read"}, rule)
        return _part((), "shell.filter") if not first else _part({"other"}, rule)
    if base == "tar":                                       # listing an archive reads it; anything else writes
        mode = args[0] if args and not args[0].startswith("--") else ""
        listing = "--list" in args or "-t" in args or ("t" in mode and not set(mode) & set("xcrua"))
        return _part({"read"}, "shell.tar-t") if listing else _part({"edit"}, rule)
    if base in ("diff", "cmp", "colordiff"):
        return _part({"read"}, rule)
    if base in _EDITORS:
        opts = _operands(base, args)
        if base == "tee" and not opts:
            return _part((), "shell.filter")
        if base in ("chmod", "chown"):
            opts = opts[1:]
        elif base in ("cp", "ln", "install", "rsync"):
            opts = opts[-1:]
        elif base == "patch":
            opts = opts[:1]
        return _part({"edit"}, rule, opts)
    if _INTERPRETERS.fullmatch(base):
        if args in (["-V"], ["-v"], ["--version"]):
            return _part({"other"}, rule)
        python, i = base.startswith(("python", "pypy")), 0
        while i < len(args):
            a = args[i]
            if python and a == "-c" and i + 1 < len(args):  # Python given inline: what its syntax tree says
                return _python_effects(args[i + 1])
            if python and a == "-" and body is not None:
                return _python_effects(body)
            if a in ("-c", "-e", "-p", "--eval", "--print", "-"):
                return _unknown("shell.inline-script")
            if a in ("-m",):
                return _part({"run"}, f"{rule}-m")
            if not a.startswith("-"):
                return _part({"run"}, rule)
            i += 2 if a in ("-X", "-W", "--require", "-r") else 1
        return _python_effects(body) if python and body is not None else _unknown("shell.inline-script")
    if base in _RUNNERS:
        return _part({"run"}, rule)
    if base in _OTHERS:
        return _part({"other"}, rule)
    if "/" in name:                                         # ./script, tests/run.py
        return _part({"run"}, "shell.path-exec")
    return _unknown(f"shell.unrecognised:{base[:24]}" if re.fullmatch(r"[\w.+-]+", base) else "shell.unrecognised")


# -- Python given inline --
_PY_OPEN = {"open", "io.open", "codecs.open"}
_PY_PATHS = {"Path", "pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "pathlib.PurePosixPath"}
# the functions that change a file, and which of their arguments (0, or 1: the destination) is the one changed
_PY_FS = {**dict.fromkeys(("os.remove", "os.unlink", "os.makedirs", "os.mkdir", "os.rmdir", "os.removedirs",
                           "shutil.rmtree"), 0),
          **dict.fromkeys(("os.rename", "os.renames", "os.replace", "shutil.copy", "shutil.copy2", "shutil.copyfile",
                           "shutil.copytree", "shutil.copymode", "shutil.copystat", "shutil.move"), 1)}
_PY_PATH_WRITE = {"write_text", "write_bytes", "unlink", "touch", "mkdir"}      # a write whatever they are called on
_PY_PATH_MOVE = {"rename", "replace"}                                           # a write only on a Path (str.replace)
_PY_PATH_READ = {"read_text", "read_bytes"}
_PY_PATHISH = {"parent", "with_name", "with_suffix", "with_stem", "resolve", "absolute", "expanduser"}
_PY_OPAQUE = {"os.system", "os.popen", "exec", "eval", "__import__"}            # runs what it cannot read
_PY_OPAQUE_PREFIX = ("subprocess.", "os.exec", "os.spawn", "os.posix_spawn")


def _python_effects(src):
    """What a Python program given inline does to files, read from its syntax tree and never run: (kinds or None
    when unknown, rule, the literal paths it writes). A name is a constant path only when it is bound by
    module-level `NAME = ...` statements alone, of a string, Path(...), os.path.join(...) or a / b of constants:
    bound once, it is that value everywhere; bound by several, it is at each use the value of the last before it,
    and in a function's body (which runs later) not known. Anything else it writes to is a write of no known path.
    A module-level os.chdir(constant) moves the relative paths after it."""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):      # truncated, or not Python
        return _unknown("shell.inline-script")
    alias, bound, env = {}, Counter(), {}
    for node in ast.walk(tree):                             # every binding of a name, wherever it is
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if isinstance(node, ast.ImportFrom) or a.asname:
                    full = f"{node.module}.{a.name}" if isinstance(node, ast.ImportFrom) and node.module else a.name
                    alias[a.asname or a.name] = full
                    bound[a.asname or a.name] += 1
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound[node.id] += 1
        elif isinstance(node, ast.arg):
            bound[node.arg] += 1
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(dict.fromkeys(node.names, 2))
        elif not isinstance(node, ast.alias):              # def, class, except ... as e, match captures
            for attr in ("name", "rest"):
                if isinstance(getattr(node, attr, None), str):
                    bound[getattr(node, attr)] += 1

    def name_of(f):
        parts = []
        while isinstance(f, ast.Attribute):
            parts.append(f.attr)
            f = f.value
        if not isinstance(f, ast.Name):
            return None
        return ".".join([alias.get(f.id, f.id), *reversed(parts)])

    # the names bound more than once, each binding a module-level `NAME = ...`: their value changes as it runs
    assigned = Counter(t.id for s in tree.body if isinstance(s, ast.Assign) for t in s.targets
                       if isinstance(t, ast.Name))
    multi = {x for x, c in assigned.items() if c > 1 and bound[x] == c}

    def const(node, late=False):
        """(the path, whether it is a Path) when `node` is a constant path, else None. `late`: in a function's
        body, where a name bound several times has no one value."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, False
        if isinstance(node, ast.Name):
            return None if late and node.id in multi else env.get(node.id)
        if isinstance(node, ast.Call) and not node.keywords:
            f = name_of(node.func)
            if f in _PY_PATHS or (f == "os.path.join" and node.args):
                parts = [const(a, late) for a in node.args]
                if all(parts):
                    return (posixpath.join(*(p for p, _ in parts)) if parts else "."), f != "os.path.join"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            a, b = const(node.left, late), const(node.right, late)
            if a and b and (a[1] or b[1]):
                return posixpath.join(a[0], b[0]), True
        return None

    def pathish(node, late=False):
        v = const(node, late)
        if v:
            return v[1]
        if isinstance(node, ast.Call):
            f = node.func
            return name_of(f) in _PY_PATHS or (isinstance(f, ast.Attribute) and f.attr in _PY_PATHISH
                                               and pathish(f.value, late))
        if isinstance(node, ast.Attribute):
            return node.attr in _PY_PATHISH and pathish(node.value, late)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return pathish(node.left, late) or pathish(node.right, late)
        return False

    def rebind(stmt):                                       # NAME = ... of a name in `multi`: its value from here
        if isinstance(stmt, ast.Assign):
            v = const(stmt.value)
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id in multi:
                    env[t.id] = v

    for stmt in tree.body:                                  # straight-line module-level constants, in order
        if isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) and bound[t.id] == 1 for t in stmt.targets):
            v = const(stmt.value)
            if v:
                env.update(dict.fromkeys((t.id for t in stmt.targets), v))
        rebind(stmt)
    for x in multi:                                         # known again only from their first assignment on
        env.pop(x, None)

    is_chdir = lambda n: isinstance(n, ast.Call) and name_of(n.func) == "os.chdir"
    moved = any(map(is_chdir, ast.walk(tree)))
    writes, seen = [], {"write": False, "read": False, "opaque": False}
    cwd = ""                                                # where relative paths are: "" the root, None not known

    def wrote(node, deferred):
        seen["write"] = True
        v = const(node, deferred) if node is not None else None
        p = v[0] if v else ""
        if p and not posixpath.isabs(p):
            if cwd is None or (deferred and moved):         # a function's body runs after a chdir, or before
                p = ""
            elif cwd:
                p = posixpath.join(cwd, p)
        if p:
            writes.append(p)

    def visit(node, deferred):
        if isinstance(node, ast.Call):
            f, func = name_of(node.func), node.func
            attr, recv = (func.attr, func.value) if isinstance(func, ast.Attribute) else (None, None)
            arg = lambda k, *names: node.args[k] if len(node.args) > k else next(
                (kw.value for kw in node.keywords if kw.arg in names), None)
            if f in _PY_OPEN or (attr == "open" and pathish(recv, deferred)):
                if f in _PY_OPEN:
                    target, mode = arg(0, "file", "filename"), arg(1, "mode")
                else:                                       # Path(p).open(mode)
                    target, mode = recv, arg(0, "mode")
                m = "r" if mode is None else mode.value if isinstance(mode, ast.Constant) and isinstance(
                    mode.value, str) else "w"                   # a mode not known may write
                if set(m) & set("wax+"):
                    wrote(target, deferred)
                else:
                    seen["read"] = True
            elif f in _PY_FS:
                wrote(arg(1, "dst") if _PY_FS[f] else arg(0, "path", "name"), deferred)
            elif f in _PY_OPAQUE or (f or "").startswith(_PY_OPAQUE_PREFIX):
                seen["opaque"] = True
            elif attr in _PY_PATH_WRITE or (attr in _PY_PATH_MOVE and pathish(recv, deferred)):
                wrote(recv, deferred)
            elif attr in _PY_PATH_READ:
                seen["read"] = True
        deferred = deferred or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for child in ast.iter_child_nodes(node):
            visit(child, deferred)

    try:
        for stmt in tree.body:
            top = isinstance(stmt, ast.Expr) and is_chdir(stmt.value)
            if not top and any(map(is_chdir, ast.walk(stmt))):     # a chdir in a branch, a loop or a function
                cwd = None
            visit(stmt, False)
            rebind(stmt)
            if top:
                v = const(stmt.value.args[0]) if stmt.value.args else None
                known = v and (posixpath.isabs(v[0]) or cwd is not None)
                cwd = posixpath.join(cwd or "", v[0]) if known else None
    except RecursionError:
        return _unknown("shell.inline-script")
    if seen["write"]:
        return _part({"edit"}, "shell.python-inline-edit", list(dict.fromkeys(writes))[:4])
    if seen["opaque"]:
        return _unknown("shell.inline-script")
    if seen["read"]:
        return _part({"read"}, "shell.python-inline-read")
    return _part({"run"}, "shell.python-inline-run")


def _merge(parts):
    """One part for several: the union of their kinds, unknown if any one is. A part that is only `other` (an
    `echo ---` between two reads, a `ham check` after an edit) counts only when no part does real work."""
    for p in parts:
        if p[0] is None:
            return p
    parts = [p for p in parts if p[0] - {"other"}] or parts
    kinds = frozenset().union(*(p[0] for p in parts))
    rules = list(dict.fromkeys(p[1] for p in parts if p[0]))
    rule = "+".join(rules[:3]) + ("+…" if len(rules) > 3 else "") if rules else "shell.structural"
    paths = tuple(dict.fromkeys(x for p in parts if "edit" in p[0] for x in p[2]))[:4]
    return _part(kinds, rule, paths)


def _stage(words, redirs, depth, first):
    """One stage of a pipeline: its program and where its output goes."""
    edits, stdin, body = [], False, None
    for op, target in redirs:
        if op in (">", ">>", ">|", "&>", "&>>") or (op == ">&" and target and not target.isdigit() and target != "-"):
            if target and target not in _NOWHERE:
                edits.append(target)
        elif op in ("<", "<&") and target:
            stdin, body = op == "<", None
        elif op in ("<<", "<<<"):                           # the last redirection of stdin is the one it reads
            body = target
    prog = _program(words, depth, first, stdin, body)
    if prog[0] is None:
        return prog
    if edits:
        own = prog if prog[0] - {"other"} else _part((), prog[1])     # `echo x > f` is an edit and nothing else
        return _merge([own, _part({"edit"}, "shell.redirect", edits)])
    return prog


def _keywords(words, opened, names):
    """The words of a stage after the keywords of the for, while, until and if around it, which open and close
    their structures on the stack `opened`; a `for` adds its loop variable to `names`. None when the keywords do
    not fit together (a `done` with no loop, a `fi` before `then`)."""
    while words and words[0] in _FLOW:
        kw, words = words[0], words[1:]
        top = opened[-1] if opened else None
        if kw == "for":                                     # for NAME [in WORDS]: the words are no command
            if not words or not _NAME.fullmatch(words[0]) or words[1:2] not in ([], ["in"]):
                return None
            names.add(words[0])
            opened.append("for")
            return []
        if kw in ("while", "until", "if"):
            opened.append("while" if kw == "until" else kw)
        elif kw == "do" and top in ("for", "while"):
            opened[-1] = "do"
        elif kw in ("then", "elif", "else") and top == ("if" if kw == "then" else "then"):
            opened[-1] = {"then": "then", "elif": "if", "else": "else"}[kw]
        elif (kw == "done" and top == "do") or (kw == "fi" and top in ("then", "else")):
            opened.pop()
        else:
            return None
    return words


def shell_kinds(command, depth=0) -> Kind:
    """What kind of work a shell command is, read from its words: never run. `command` a string, or a list of
    words (Codex's ['bash', '-lc', '...'])."""
    if depth > 3:
        return Kind(UNKNOWN, "shell.too-deep", ())
    if isinstance(command, (list, tuple)):
        words = [str(w) for w in command]
        if sum(map(len, words)) > SHELL_MAX:
            return Kind(UNKNOWN, "shell.too-long", ())
        pipes, subs = ([[(words, [])]] if words else []), []
    elif isinstance(command, str):
        if len(command) > SHELL_MAX + 4 * HEREDOC_MAX:     # not worth scanning to find out
            return Kind(UNKNOWN, "shell.too-long", ())
        scanned = _scan(command)
        if scanned is None:
            return Kind(UNKNOWN, "shell.substitution", ())
        text, bodies, subs = scanned
        if len(text) > SHELL_MAX or any(b is not None and len(b) > HEREDOC_MAX for b in bodies):
            return Kind(UNKNOWN, "shell.too-long", ())
        try:
            toks = _tokens(text)
        except ValueError:                                  # a quote never closed
            return Kind(UNKNOWN, "shell.parse-error", ())
        pipes = _commands(toks, bodies)
        if pipes is None:                                   # a function, a case, a parenthesis out of place
            return Kind(UNKNOWN, "shell.control-flow", ())
    else:
        return Kind(UNKNOWN, "shell.no-command", ())
    if not pipes:
        return Kind(UNKNOWN, "shell.empty", ())
    # cwd: where relative paths are, "" where it started and None not known; dirs: pushd's stack; names: the
    # variables of loops and `read`, never a known path; opened: the for, while and if the stage is in; groups:
    # for each ( ... ) the stage is in, where it was when the group began, as its `cd` stays inside it
    parts, env, cwd, dirs, names, opened, groups = [], {}, "", [], set(), [], []
    for stages in pipes:
        if stages == "(":
            groups.append((cwd, list(dirs), len(opened)))
            continue
        if stages == ")":
            cwd, dirs, at = groups.pop()
            if at != len(opened):                           # a loop or an if across the group's edge
                return Kind(UNKNOWN, "shell.control-flow", ())
            continue
        for n, (w, r) in enumerate(stages):
            # the $( ... ) the stage runs, its own: a `for` list's too, and not those a $X it names ran before
            marks = dict.fromkeys(_SUB.findall(" ".join(w + [t for _, t in r if t])))
            w = _keywords(w, opened, names)
            if w is None:
                return Kind(UNKNOWN, "shell.control-flow", ())
            if w and all(_ASSIGN.match(x) for x in w):      # H=/x/bin/ham; $H read K1: the program it names
                env.update(x.split("=", 1) for x in w if " " not in x)
            else:
                w = [env.get(x.strip("${}"), x) if x.startswith("$") else x for x in w]
            prog = [x for x in w if not _ASSIGN.match(x)]
            if prog[:1] == ["read"]:                            # read NAME: what it reads, not a known path
                names.update(x for x in prog[1:] if _NAME.fullmatch(x))
            for x in names:
                env.pop(x, None)
            part = _stage(w, r, depth, n == 0)
            if subs and marks and part[0] is not None:          # $( ... ): its command's kinds and files, here
                inner = [shell_kinds(subs[int(k)], depth + 1) for k in marks if int(k) < len(subs)]
                part = _merge([part, *(_unknown("shell.substitution") if "unknown" in k.kinds else k for k in inner)])
                if part[0] is not None:                         # a word it makes is no known path
                    part = _part(part[0], part[1], [p for p in part[2] if "\ue0fe" not in p])
            if names and part[0]:                               # $f of `for f in ...`: no path known
                loop = re.compile(r"\$\{?(%s)(?!\w)" % "|".join(map(re.escape, sorted(names))))
                part = _part(part[0], part[1], [p for p in part[2] if not loop.search(p)])
            if cwd != "" and part[0] and "edit" in part[0]:    # a relative path after `cd DIR` is DIR's
                part = _part(part[0], part[1], [p if p[:1] in "/~$" else posixpath.join(cwd, p) for p in part[2]
                                                if cwd is not None or p[:1] in "/~$"])
            parts.append(part)
            if w[:1] in (["cd"], ["pushd"], ["popd"]) and len(stages) == 1:    # in a pipeline it is a subshell's
                if opened:                                      # in a loop or a branch: run once, more or never
                    cwd = None
                elif w[0] == "popd":
                    cwd = dirs.pop() if dirs else None
                else:
                    to = (_strip_options(w[1:]) or ["~"])[0]    # cd -, cd ~x, cd $X, pushd +1: not known
                    if w[0] == "pushd":
                        dirs.append(cwd)
                    fixed = (to[:1] not in "-+~" and "$" not in to and "\ue0fe" not in to
                             and (cwd is not None or to[:1] == "/"))
                    cwd = posixpath.join(cwd or "", to) if fixed else None
    if opened:                                                  # a loop or an if never closed
        return Kind(UNKNOWN, "shell.control-flow", ())
    kinds, rule, paths = _merge(parts)
    if kinds is None:
        return Kind(UNKNOWN, rule, ())
    return Kind(kinds or frozenset({"other"}), rule, paths)


def _rules_digest() -> str:
    """The first 16 hex characters of a sha256 over the classifier's tables and the source of its functions: any
    change to a rule changes it. Pinned per CLASSIFIER in the tests."""
    tables = [TOOLS, SHELL_TOOLS, PATH_KEYS, SHELL_MAX, sorted(_READERS), _GREPS, _AWKS, _SEARCHERS, _EDITORS,
              _RUNNERS, _OTHERS, _STRUCTURAL, _CONTROL, _SHELLS, _GIT, _HAM, _VALUED, _FLOW, _SSH,
              HEREDOC_MAX, _PY_OPEN, _PY_PATHS, _PY_FS, _PY_PATH_WRITE, _PY_PATH_MOVE, _PY_PATH_READ,
              _PY_PATHISH, _PY_OPAQUE, _PY_OPAQUE_PREFIX]
    names = ["_classify", "_close", "_scan", "_commands", "_program", "_stage", "_merge", "_keywords", "shell_kinds",
             "_python_effects"]
    sources = []
    for name in names:
        try:
            sources.append(inspect.getsource(globals()[name]))
        except (OSError, TypeError, KeyError):
            sources.append("")
    text = json.dumps([tables, sources], sort_keys=True, default=sorted)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


RULES_DIGEST = _rules_digest()


class Activity:
    """What one agent did since the node last told the hub: calls started and how many failed, the last few of
    them, the files it changed, API retries and refused calls. The node takes it with every heartbeat, so the hub
    hears at most one summary per task per beat, whatever the agent does in between.

    Beside that interval it keeps a measure of the whole agent process run, from `begin()` (the Stream that reads
    the process starts it) to `end()` (the Stream is closed when the process has exited): every call by kind, how
    long the run took, and when the agent first changed a file of the project. `measure()` is that snapshot, and
    take() carries one in every summary while there is something to say, and a final one once the run ended."""
    KEEP = 6
    SKIP = (".git", ".hamstercule", ".ham-node")    # where a change is the harness's or git's, not the project's

    def __init__(self, root=None, trace=None, clock=time.monotonic):
        """`trace`: a list to append [line, label, rule] to for every call started (replay), or None. `clock`:
        seconds, monotonic (a replay's may say None: the time is not known yet)."""
        self.root, self.lock, self.trace, self.clock = root, threading.Lock(), trace, clock
        self.run, self.program, self.seq, self.status = None, "", 0, ""        # no run until begin()
        self.t0, self.t_end, self.ended, self.final = None, None, False, False
        self._lifetime()
        self.reset()

    def _lifetime(self):
        # since the run began, never emptied by reset() or take(): calls, a subagent's among them, and by kind
        self.total, self.child, self.failed_total = 0, 0, 0
        self.kinds, self.contains = dict.fromkeys(LABELS, 0), dict.fromkeys(CONTAINS, 0)
        self.first_attempt, self.first_edit, self.before_edit = None, None, None

    def begin(self, program):
        """An agent process run starts: a new run id, its clock at 0, its counts at 0."""
        with self.lock:
            self.run, self.program, self.seq = uuid.uuid4().hex[:12], str(program or ""), 0
            self.t0, self.t_end, self.ended, self.status, self.final = self.clock(), None, False, "", False
            self._lifetime()

    def end(self, status=None):
        """The run is over (its process exited): its time stops, and its last snapshot says so."""
        with self.lock:
            if self.run is not None and not self.ended:
                self.t_end, self.ended = self.clock(), True
                self.status = str(status or "")[:20]

    def reset(self):
        self.calls, self.failed, self.retries, self.retry_error = 0, 0, 0, ""
        self.recent, self.files, self.denied = deque(maxlen=self.KEEP), {}, []

    def _ms(self, now):
        """Milliseconds since the run began, None when either time is not known."""
        return None if now is None or self.t0 is None else max(0, int(round((now - self.t0) * 1000)))

    def project_edit(self, kind) -> bool:
        """A call that tries to change a file of the project: an edit naming a path inside the root, not under
        .git/, .hamstercule/ or .ham-node/ (with no root, any relative path). An edit of unknown paths is not."""
        if not isinstance(kind, Kind) or "edit" not in kind.kinds:
            return False
        for path in kind.paths:
            if not isinstance(path, str) or not path or path[0] in "~$":
                continue
            if self.root is None:
                if os.path.isabs(path):
                    continue
                rel = os.path.normpath(path)
            else:
                root = os.path.normpath(str(self.root))
                rel = os.path.relpath(os.path.normpath(os.path.join(root, path)), root)
            parts = Path(rel).parts
            if parts and parts[0] not in self.SKIP and parts[0] not in ("..", "."):
                return True
        return False

    def started(self, line, kind=None, child=False, timed=True) -> dict:
        """A call started: `kind` what classify() made of it (None: not known), `child` one of a subagent's,
        `timed` False when the program says of a call only once it is over (its start is not this moment). The
        counts of the calls started before it, for finished() to take as `before`."""
        kind = kind if isinstance(kind, Kind) else Kind(UNKNOWN, "none", ())
        name = label(kind)
        edit = timed and self.project_edit(kind)
        with self.lock:
            before = {"calls": self.total, **{k: self.contains[k] for k in ("read", "search", "run")}}
            self.calls += 1
            self.recent.append(line)
            self.total += 1
            self.child += bool(child)
            self.kinds[name] += 1
            for k in CONTAINS:
                self.contains[k] += k in kind.kinds
            if edit and self.first_attempt is None:
                self.first_attempt = self._ms(self.clock())
            if self.trace is not None:
                self.trace.append([line, name, kind.rule])
        return before

    def counts(self) -> dict:
        """Every call since the agent started, by kind: `kinds` one label a call, `contains` each call once for
        every kind it holds (a mixed call counts in several)."""
        with self.lock:
            return {"calls": self.total, "child": self.child, "kinds": dict(self.kinds),
                    "contains": dict(self.contains)}

    def finished(self, ok, kind=None, before=None):
        """A call ended, `ok` or not. `kind` what it was, when a success of it may be the first change to the
        project (None: it is not), and `before` what started() said of the calls before it."""
        edit = ok and self.project_edit(kind)
        with self.lock:
            if not ok:
                self.failed += 1
                self.failed_total += 1
            elif edit and self.before_edit is None:
                self.first_edit = self._ms(self.clock())
                if self.first_attempt is None:      # its start was not seen: it was tried when it was done
                    self.first_attempt = self.first_edit
                b = before if isinstance(before, dict) else {}
                self.before_edit = {k: int(b.get(k) or 0) for k in ("calls", "read", "search", "run")}

    def changed(self, path):
        with self.lock:
            if len(self.files) < 20:
                self.files[scrub(relative(path, self.root))] = None

    def retried(self, error):
        with self.lock:
            self.retries += 1
            self.retry_error = scrub(error or "")[:40]

    def refused(self, line):
        with self.lock:
            if len(self.denied) < 5:
                self.denied.append(scrub(line))

    def _measure(self) -> dict:
        self.seq += 1
        return {"v": CLASSIFIER, "run": self.run, "seq": self.seq, "program": self.program,
                "elapsed_ms": self._ms(self.t_end if self.ended else self.clock()), "ended": self.ended,
                "status": self.status, "calls": self.total, "child": self.child, "failed": self.failed_total,
                "kinds": dict(self.kinds), "contains": dict(self.contains),
                "first_edit_attempt_ms": self.first_attempt, "first_edit_ms": self.first_edit,
                "before_edit": dict(self.before_edit) if self.before_edit is not None else None}

    def measure(self) -> dict:
        """The run so far, cumulative: the snapshot the hub keeps for each agent process run."""
        with self.lock:
            return self._measure()

    def take(self) -> dict | None:
        """The summary so far, emptied, with the run's measure; None when there is nothing to say. A run that
        ended has its final measure said once, and nothing after it."""
        with self.lock:
            out = {k: v for k, v in (("calls", self.calls), ("failed", self.failed), ("recent", list(self.recent)),
                                     ("files", list(self.files)), ("retries", self.retries),
                                     ("retry_error", self.retry_error), ("denied", self.denied)) if v}
            self.reset()
            if self.run is not None and not self.final and (out or self.ended):
                out["measure"] = self._measure()
                self.final = self.ended
        return out or None


# Tools that only wait or ask for the state or output of other work: checking again returns the same result until
# that work finishes, so they do not trip the ordinary `repeats`-in-`window` loop check. A run that repeats them
# without doing anything else is still ended at Stream.WAIT_LIMIT.
WAITING = frozenset({
    # Claude Code
    "ListAgents", "TaskOutput", "BashOutput", "AgentOutputTool", "TaskList", "TaskGet", "ScheduleWakeup",
    # Antigravity
    "command_status", "manage_task", "manage_subagents",
    # Codex (multi-agent; on_codex currently forwards only shell, mcp_tool_call and web_search items to step)
    "wait_agent", "list_agents",
})


class Stream:
    """One run's JSON lines, fed as they are written. `kind` is the program's format: claude, agy or codex.
    `repeats` and `window`: a run whose last `window` tool calls hold one call (the tool, what it was given, what
    it got back) `repeats` times is going round in a circle, and `loop` says so. `repeats` 0 never says it.
    Calls in `WAITING` are checked instead at `max(WAIT_LIMIT, repeats)` repeats with no other call in between.
    What is kept of a call is a digest of what it was given and its one-line summary, never the call itself (a
    Write's whole file), and the calls still open, the events already counted and an unfinished line are capped."""
    MAX_LINE = 32 << 20             # bytes: a longer line than this is no event the node needs, and is skipped
    MAX_OPEN = 1000                 # calls started and not yet finished, and events remembered as counted
    WAIT_LIMIT = 20                 # identical WAITING calls with no other call in between before stopping

    def __init__(self, kind, activity=None, repeats=3, window=5, root=None):
        self.kind, self.activity = kind, activity or Activity(root)
        self.root, self.repeats = root, repeats
        self.steps = deque(maxlen=max(1, window))
        self.waits = {}                 # waiting call key -> count since the last non-waiting call
        self.buf, self.session, self.results, self.status, self.loop = b"", None, 0, None, None
        self.pending, self.seen, self.acked, self.skipping = {}, {}, set(), False
        self.anon = {}                  # Codex items with no id, started and not yet completed, by what they were given
        self.activity.begin(kind)       # made just before the program's process starts: its run starts now

    def feed(self, data: bytes):
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            if self.skipping:           # the rest of a line too long to keep
                self.skipping = False
                continue
            self.line(line)
        if len(self.buf) > self.MAX_LINE:
            self.buf, self.skipping = b"", True

    def close(self):
        """The run is over: what is left without a newline is its last line."""
        if self.buf.strip() and not self.skipping:
            self.line(self.buf)
        self.buf = b""
        self.activity.end(self.status)

    def line(self, raw):
        try:
            e = json.loads(raw)
        except ValueError:
            return
        if isinstance(e, dict):
            try:
                getattr(self, "on_" + self.kind, lambda e: None)(flat(e))
            except (TypeError, ValueError, AttributeError, KeyError):
                pass                    # a field of a kind the program never wrote before: not worth the agent

    def mark(self, key) -> bool:
        """Count an event once: True the first time `key` is seen."""
        if key in self.seen:
            return False
        self.seen[key] = None
        if len(self.seen) > self.MAX_OPEN:
            del self.seen[next(iter(self.seen))]
        return True

    def opened(self, key, name, args, main=True, kind=None, before=None, line=None):
        """A call started: remember what the loop check and a refusal need of it, what kind of call it is and the
        counts of the calls before it (Activity.started), not the call itself."""
        self.pending[key] = (name, digest(args), line or brief(name, args, self.root), main, kind, before)
        if len(self.pending) > self.MAX_OPEN:
            del self.pending[next(iter(self.pending))]

    def step(self, name, args, output, line=None):
        """One finished tool call of the agent's own (not a subagent's). `args` may be the digest of what it was
        given; `line` is its summary when known already."""
        if not self.repeats or self.loop:
            return
        key = digest(name, args, output)
        what = line or brief(name, args, self.root)
        if name in WAITING:
            n = self.waits[key] = self.waits.get(key, 0) + 1
            if len(self.waits) > self.MAX_OPEN:
                del self.waits[next(iter(self.waits))]
            if n >= max(self.WAIT_LIMIT, self.repeats):
                self.loop = (f"it made the same waiting call with the same result {n} times "
                             f"without doing anything else ({what})")
            return
        self.waits.clear()
        self.steps.append((key, what))
        same = [s for s in self.steps if s[0] == key]
        if len(same) >= self.repeats:
            self.loop = (f"it made the same call with the same result {len(same)} times in its last "
                         f"{len(self.steps)} tool calls ({same[-1][1]})")

    # ---- Claude Code -------------------------------------------------------
    def on_claude(self, e):
        t, sub = e.get("type"), e.get("subtype")
        if not self.session and isinstance(e.get("session_id"), str) and e["session_id"]:
            self.session = e["session_id"]
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        main = e.get("parent_tool_use_id") is None
        if t == "assistant":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str) \
                        and b["id"] not in self.pending:
                    name, args = str(b.get("name") or "tool"), b.get("input") or {}
                    kind, line = classify(name, args), brief(name, args, self.root)
                    before = self.activity.started(line, kind, child=not main)
                    self.opened(b["id"], name, args, main, kind, before, line)
                    if name in EDITS and isinstance(args, dict):
                        path = args.get("file_path") or args.get("notebook_path")
                        if path and isinstance(path, str):
                            self.activity.changed(path)
        elif t == "user":
            if e.get("isReplay") and isinstance(e.get("uuid"), str):
                self.acked.add(e["uuid"])
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str) \
                        and b["tool_use_id"] in self.pending:
                    name, args, line, own, kind, before = self.pending.pop(b["tool_use_id"])
                    self.activity.finished(not b.get("is_error"), kind, before)
                    if own:
                        self.step(name, args, b.get("content"), line)
        elif t == "system" and sub == "init":
            cwd = e.get("cwd")      # the worktree the agent works in: a replay's root when it was given none
            if isinstance(cwd, str) and os.path.isabs(cwd) and self.activity.root is None:
                self.activity.root = self.root = cwd
        elif t == "system" and sub == "api_retry":
            self.activity.retried(e.get("error") or e.get("error_status"))
        elif t == "system" and sub == "permission_denied":
            key = e.get("tool_use_id") if isinstance(e.get("tool_use_id"), str) else None
            if key in self.pending:     # refused: no result will finish it
                self.activity.refused(self.pending.pop(key)[2])
                self.activity.finished(False)
            else:
                self.activity.refused(brief(str(e.get("tool_name") or "tool"), {}, self.root))
        elif t == "result":
            self.results += 1
            self.status = e.get("subtype") or self.status

    # ---- Antigravity -------------------------------------------------------
    AGY_ENDED = {"DONE", "ERROR", "FAILED", "CANCELLED", "CANCELED"}

    def on_agy(self, e):
        t = e.get("type") or e.get("event")
        if not self.session and isinstance(e.get("conversation_id"), str) and e["conversation_id"]:
            self.session = e["conversation_id"]
        if t == "step_update" and e.get("step_type") == "tool":
            info = e.get("tool_info") if isinstance(e.get("tool_info"), dict) else {}
            name, args = str(info.get("name") or e.get("tool_name") or "tool"), info.get("parameters") or {}
            idx = e.get("step_index")
            if idx is None or isinstance(idx, (dict, list)):     # no number to tell it by: what it was given
                idx = str(info.get("id") or digest(name, args))
            state = str(e.get("state")).upper()
            # counted and classified once, on the first update that says what it was given (or the last, if none
            # does): a DONE without parameters keeps what its ACTIVE was
            if (info.get("parameters") or state in self.AGY_ENDED) and self.mark(("started", idx)):
                kind, line = classify(name, args), brief(name, args, self.root)
                before = self.activity.started(line, kind)
                self.opened(("agy", idx), name, args, kind=kind, before=before, line=line)
            if state in self.AGY_ENDED and self.mark(("done", idx)):
                was = self.pending.pop(("agy", idx), None)
                self.activity.finished(state == "DONE" and not info.get("error"), *(was[4:6] if was else ()))
                said = [info.get("output"), info.get("error")]
                # Antigravity 1.5 ends a step with neither what it was given nor what came of it: four different
                # edits of one file would look like one call repeated. With no result there is no loop to tell.
                if any(x not in (None, "", {}, []) for x in said):
                    self.step(name, digest(args) if args else (was[1] if was else digest({})), [*said, state],
                              line=was[2] if was else brief(name, args, self.root))
        elif t == "result":
            self.results += 1
            self.status = e.get("status") or self.status
        for d in e.get("denied_actions") if isinstance(e.get("denied_actions"), list) else ():
            if isinstance(d, dict) and self.mark(("denied", digest(d))):    # refused without asking (`auto`)
                name = str(d.get("tool_name") or d.get("action") or d.get("name") or "tool")
                self.activity.refused(brief(name, d.get("parameters") or d.get("args") or {}, self.root))

    # ---- Codex -------------------------------------------------------------
    def on_codex(self, e):
        t = e.get("type")
        if t == "thread.started" and isinstance(e.get("thread_id"), str):
            self.session = self.session or e["thread_id"]
        item = e.get("item") if isinstance(e.get("item"), dict) else {}
        kind, iid = item.get("type"), item.get("id")
        iid = iid if isinstance(iid, (str, int)) else None
        if kind == "command_execution":
            name, args = "shell", {"command": item.get("command")}
        elif kind == "mcp_tool_call":
            name, args = f"{item.get('server')}.{item.get('tool')}", item.get("arguments") or {}
        elif kind == "web_search":
            name, args = "web_search", {"query": item.get("query")}
        elif kind == "file_change":
            # one call however many files it changes, counted when first heard of
            paths = [c["path"] for c in item.get("changes") or []
                     if isinstance(c, dict) and isinstance(c.get("path"), str)]
            line = brief("file_change", {"path": paths[0]} if paths else {}, self.root)
            k = classify("file_change", item)
            if t == "item.started":         # its start is not when it changed anything: timed at its completion
                self.codex_call(t, iid, ("file_change", paths), line, k, timed=False)
            if t == "item.completed" and (iid is None or self.mark(("done", iid))):
                before = self.codex_call(t, iid, ("file_change", paths), line, k, timed=False)
                for p in paths:
                    self.activity.changed(p)
                self.activity.finished(str(item.get("status") or "completed").lower() == "completed", k, before)
            return
        else:
            if t in ("turn.completed", "turn.failed"):
                self.results += 1
                self.status = "failed" if t == "turn.failed" else "completed"
            return
        what = ("command_execution", item.get("command")) if kind == "command_execution" else (name, args)
        line, k = brief(name, args, self.root), classify(*what)
        if t == "item.started":
            self.codex_call(t, iid, what, line, k)
        elif t == "item.completed" and (iid is None or self.mark(("done", iid))):     # once, however often said
            before = self.codex_call(t, iid, what, line, k)     # started here if reported only once it was over
            status = str(item.get("status") or "").lower()
            if status in ("declined", "rejected", "denied"):
                self.activity.refused(line)
            ok = status == "completed" and item.get("exit_code") in (0, None) and not item.get("error")
            # a command changes the project when it ran to the end and said so
            edited = ok and (kind != "command_execution" or item.get("exit_code") == 0)
            self.activity.finished(ok, k if edited else None, before)
            self.step(name, args, [item.get("aggregated_output"), item.get("exit_code"), item.get("result"),
                                   item.get("error")])

    def codex_call(self, t, iid, what, line, kind, timed=True):
        """Codex: count the call of this item event if it is the first heard of it, and give the counts of the
        calls before it (Activity.started) for its completion. An item without an id is told by what it was given:
        its completion pairs with one started before it, else it is a call of its own."""
        done = t == "item.completed"
        if iid is not None:
            if not self.mark(("started", iid)):
                was = self.pending.pop(("codex", iid), None) if done else None
                return was[5] if was else None
            before = self.activity.started(line, kind, timed=timed)
            if not done:
                self.opened(("codex", iid), what[0], what[1], kind=kind, before=before, line=line)
            return before
        key = digest(*what)
        if done and self.anon.get(key):
            before = self.anon[key].pop(0)
            if not self.anon[key]:
                del self.anon[key]
            return before
        before = self.activity.started(line, kind, timed=timed)
        if not done:
            self.anon.setdefault(key, []).append(before)
            if len(self.anon) > self.MAX_OPEN:
                del self.anon[next(iter(self.anon))]
        return before


def user_message(text, uuid=None) -> bytes:
    """A user message as Claude Code reads it on stdin with `--input-format stream-json`."""
    msg = {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None}
    if uuid:
        msg["uuid"] = uuid
    return (json.dumps(msg) + "\n").encode()


def when(e):
    """An event's own time, in seconds since the epoch: its `timestamp`, ISO-8601 (Claude's stream-json) or epoch
    seconds. None when it has none."""
    ts = e.get("timestamp") if isinstance(e, dict) else None
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts) if abs(ts) < 1e11 else None        # not NaN, not infinite, not in milliseconds
    if isinstance(ts, str) and ts:
        try:
            d = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts)
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return None


WORKTREE = re.compile(r"(/[^\"\s\\]*?/\.ham-node/wt/T\d+\.\w+(?:\.\d+)?)")


def worktree(data: bytes):
    """The longest task worktree path a log's text names, or None."""
    found = WORKTREE.findall(data.decode("utf-8", "replace"))
    return max(found, key=len) if found else None


def replay(program, logs, calls=False, out=sys.stdout, root=None):
    """Each saved log of `program` read again as the node read it: one JSON line of its call counts and its run's
    measure. The clock is the latest `timestamp` of the events read so far: the times are the log's own, from its
    first timestamped event, and unknown (null) in a log without them. The root that tells an edit of the project
    from any other is `root` when given ("arg"), else Claude's init event's `cwd` ("init"), else the longest task
    worktree path the log names ("path"), else none, and then an absolute path is no project edit ("none")."""
    for log in logs:
        try:
            data = Path(log).read_bytes()
        except OSError as e:
            print(json.dumps({"log": Path(log).name, "error": str(e)}), file=out)
            continue
        now = [None]
        found, source = (str(root), "arg") if root is not None else (None, None)
        if found is None and program == "claude":
            for raw in data.split(b"\n"):
                if b'"init"' not in raw:
                    continue
                try:
                    e = flat(json.loads(raw))
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(e, dict) and e.get("type") == "system" and e.get("subtype") == "init":
                    if isinstance(e.get("cwd"), str) and os.path.isabs(e["cwd"]):
                        source = "init"     # Stream.on_claude sets it from that event itself
                    break
        if found is None and source is None:
            found = worktree(data)
            source = "path" if found else "none"
        act = Activity(root=found, trace=[] if calls else None, clock=lambda: now[0])
        s = Stream(program, act, repeats=0, root=found)
        for raw in data.split(b"\n"):
            try:
                ts = when(json.loads(raw))
            except ValueError:
                ts = None
            if ts is not None:
                now[0] = ts if now[0] is None else max(now[0], ts)
                if act.t0 is None:
                    act.t0 = ts
            s.feed(raw + b"\n")
        s.close()
        if source == "init" and act.root is None:       # the init event came too late or was never read
            source = "none"
        said = {"log": Path(log).name, "program": program, "classifier": CLASSIFIER, "root": act.root,
                "root_source": source, "rules_digest": RULES_DIGEST, **act.counts(), **act.measure()}
        said["run"] = hashlib.sha256(data).hexdigest()[:12]     # the log's own, so two replays print the same bytes
        if calls:
            said["trace"] = act.trace
        print(json.dumps(said), file=out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m hamstercule.stream", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="count the calls of saved node logs by kind, and time each run by its "
                                      "events' own timestamps")
    r.add_argument("program", choices=("claude", "agy", "codex"))
    r.add_argument("logs", nargs="+", metavar="LOG")
    r.add_argument("--calls", action="store_true", help="add each call: its line, label and rule")
    r.add_argument("--root", metavar="DIR", help="the worktree every log ran in (default: each log's own, from "
                                                 "Claude's init event or a task worktree path it names)")
    a = p.parse_args(argv)
    replay(a.program, a.logs, a.calls, out=sys.stdout, root=a.root)
    return 0


if __name__ == "__main__":
    from .messages import Terminal
    sys.stdout, sys.stderr = Terminal(sys.stdout), Terminal(sys.stderr)
    sys.exit(main())
