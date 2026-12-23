"""Pure stdlib Airlock: which board tasks a fault reaches, and which it leaves alone.

A provenance graph records what each task was built on: the tasks it waited for, the commit it started from, the files
it shares with work that landed before it, and the library entries it cites. When a landed commit is reverted, a check
failure is traced to one, or a library entry is retired, `plan_quarantine` follows the graph from that root and says
which tasks to hold, which landed ones to check again, and which to leave running. `resolve_quarantine` says which held
tasks may go on once a root is repaired. Nothing here reads a file, runs a command or changes a task, and the same
facts give the same answer in whatever order they were recorded.

Edges point from a task (or commit) to what it was built on:

    depends_on     T -> T         the task waited for the other one (`after`)
    based_on       T -> commit    the commit the task started from; commit -> commit is a parent in git
    overlaps_scope T -> T/commit  it touches files an earlier landed task changed. Worked out from the scopes, the
                                  files and the ancestry; one added by hand is taken as a fact
    cited_entry    T -> K         its prompt, context or report cites the library entry

Being built on a reverted commit taints nothing by itself, since on one integration branch every later task is: it
takes a shared file as well. Where the ancestry recorded cannot say whether a task saw the commit (an open task has no
base yet), a shared file gives a `warn` and never a quarantine."""
from __future__ import annotations

import copy
import posixpath
import re
from collections.abc import Mapping
from fnmatch import fnmatchcase

VERSION = 1
EDGE_KINDS = ("depends_on", "based_on", "overlaps_scope", "cited_entry")
DAG_KINDS = ("depends_on", "based_on")              # an edge of these that closes a cycle is refused
ACTIONS = ("quarantine", "warn", "ignore")
DEFAULT_POLICY = {"depends_on": "quarantine", "based_on": "ignore", "overlaps_scope": "quarantine",
                  "cited_entry": "quarantine"}
LIVE = ("proposed", "open", "working", "checking", "review", "integrating", "input-required")
DEAD = ("failed", "canceled")
STATES = (*LIVE, "completed", *DEAD)

_ID = {"task": re.compile(r"T[0-9]+"), "commit": re.compile(r"[0-9a-f]{7,64}"), "entry": re.compile(r"K[0-9]+")}
_ENDS = {"depends_on": (("task",), ("task",)), "based_on": (("task", "commit"), ("commit",)),
         "overlaps_scope": (("task",), ("task", "commit")), "cited_entry": (("task",), ("entry",))}


# --------------------------------------------------------------------------- ids and paths

def node_kind(node) -> str:
    """`task` (T007), `commit` (7 to 64 lower-case hex digits) or `entry` (K013); anything else is a ValueError."""
    if isinstance(node, str):
        for kind, pat in _ID.items():
            if pat.fullmatch(node):
                return kind
    raise ValueError(f"not a task id, commit or library entry id: {node!r}")


def _of(kind, node) -> str:
    if node_kind(node) != kind:
        raise ValueError(f"expected a {kind}, not {node!r}")
    return node


def _key(node) -> tuple:
    """Tasks, then commits, then entries; T9 before T10."""
    kind = node_kind(node)
    return (tuple(_ID).index(kind), 0 if kind == "commit" else int(node[1:]), node)


def _list(x, what) -> list:
    if isinstance(x, (str, bytes, Mapping)) or not hasattr(x, "__iter__"):
        raise ValueError(f"{what}: a list, not {x!r}")
    return list(x)


def _keys(x, allowed, what) -> Mapping:
    if not isinstance(x, Mapping):
        raise ValueError(f"{what}: an object, not {x!r}")
    if set(x) != set(allowed):
        raise ValueError(f"{what}: expected the keys {', '.join(allowed)}, not {', '.join(map(str, x)) or 'none'}")
    return x


def _paths(paths, what) -> tuple:
    out = set()
    for p in _list(paths, what):
        q = posixpath.normpath(p) if isinstance(p, str) and p else "."
        if q == "." or q.startswith("/") or ".." in q.split("/"):
            raise ValueError(f"{what}: a path inside the repository, not {p!r}")
        out.add(q)
    return tuple(sorted(out))


def _covers(pat, path) -> bool:
    """Does a scope entry (a file, a folder or a glob) cover this path? As on the board: `*` stays inside one path
    component, `**` spans any number, and what matches a folder covers what is under it."""
    if path == pat or path.startswith(pat + "/"):
        return True
    if not any(c in pat for c in "*?["):
        return False
    want, live = pat.split("/"), {0}
    for part in [*path.split("/"), None]:
        for i in range(len(want)):
            if i in live and want[i] == "**":
                live.add(i + 1)
        if len(want) in live:
            return True
        if part is not None:
            live = {i for i in live if want[i] == "**"} | {i + 1 for i in live if fnmatchcase(part, want[i])}
    return False


def _shared(a, b) -> list:
    """The paths of footprint `a` that `b` touches too. A footprint is (paths, are they patterns): the files of a
    commit are names, so one called `[id].js` is never read as a glob."""
    (pa, ga), (pb, gb) = a, b
    if not ga and not gb:
        return sorted(set(pa) & set(pb))
    return [x for x in pa if any((ga and _covers(x, y)) or (gb and _covers(y, x)) for y in pb)]


# --------------------------------------------------------------------------- the graph

class ProvenanceGraph:
    """What each task was built on. Facts may be recorded in any order: a node named before it is recorded is kept
    as a bare one. Recording a node again replaces the fields given and keeps the others; a refused record changes
    nothing."""

    def __init__(self):
        self._scope: dict = {}          # task -> its declared paths
        self._commits: dict = {}        # sha -> {"task": the task that landed it, "files": its files}, None if unknown
        self._entries: set = set()
        self._out = {k: {} for k in EDGE_KINDS}         # kind -> node -> what it points to
        self._in = {k: {} for k in EDGE_KINDS}          # kind -> node -> what points to it
        self._bulk = False              # a builder is loading: cycles are looked for once, at the end

    def __eq__(self, other):
        return self.to_dict() == other.to_dict() if isinstance(other, ProvenanceGraph) else NotImplemented

    __hash__ = None

    # ---- recording
    def record_task(self, task_id, *, after=None, scope=None, base=None) -> None:
        """A board task: the tasks it waits for, the paths it expects to touch, and the commit it started from."""
        _of("task", task_id)
        after = None if after is None else [_of("task", t) for t in _list(after, f"{task_id} after")]
        scope = None if scope is None else _paths(scope, f"{task_id} scope")
        if base is not None:
            _of("commit", base)
        self._acyclic("depends_on", task_id, after or ())
        self._node(task_id)
        if scope is not None:
            self._scope[task_id] = scope
        if after is not None:
            self._replace("depends_on", task_id, after)
        if base is not None:
            self._replace("based_on", task_id, [base])

    def record_land(self, task_id, sha, *, files=None, parents=None) -> None:
        """A commit on the integration branch, the files it changed and its parents in git. `task_id` is the task it
        landed, or None for a commit no task made (a merge, a person's own): those link the ancestry."""
        _of("commit", sha)
        if task_id is not None:
            _of("task", task_id)
            had = self._commits.get(sha, {}).get("task")
            if had not in (None, task_id):
                raise ValueError(f"commit {sha} is recorded as landed by {had}, not {task_id}")
        files = None if files is None else _paths(files, f"{sha} files")
        parents = None if parents is None else [_of("commit", p) for p in _list(parents, f"{sha} parents")]
        self._acyclic("based_on", sha, parents or ())
        self._node(sha)
        if task_id is not None:
            self._node(task_id)
            self._commits[sha]["task"] = task_id
        if files is not None:
            self._commits[sha]["files"] = files
        if parents is not None:
            self._replace("based_on", sha, parents)

    def record_citation(self, task_id, entry_id) -> None:
        self.add_edge(task_id, entry_id, "cited_entry")

    def add_edge(self, src, dst, kind) -> None:
        """One typed edge, from what was built to what it was built on."""
        if not isinstance(kind, str) or kind not in EDGE_KINDS:
            raise ValueError(f"unknown edge kind {kind!r}: {', '.join(EDGE_KINDS)}")
        ends = node_kind(src), node_kind(dst)
        if ends[0] not in _ENDS[kind][0] or ends[1] not in _ENDS[kind][1]:
            raise ValueError(f"a {kind} edge cannot go from {src} ({ends[0]}) to {dst} ({ends[1]})")
        if src == dst:
            raise ValueError(f"{src} has a {kind} edge to itself")
        if kind == "based_on" and ends[0] == "task" and self._out[kind].get(src, {dst}) != {dst}:
            raise ValueError(f"{src} has a base already: {', '.join(self._out[kind][src])}")
        self._acyclic(kind, src, [dst])
        self._link(kind, src, dst)

    def _node(self, node) -> None:
        kind = node_kind(node)
        if kind == "task":
            self._scope.setdefault(node, ())
        elif kind == "commit":
            self._commits.setdefault(node, {"task": None, "files": None})
        else:
            self._entries.add(node)

    def _link(self, kind, src, dst) -> None:
        self._node(src)
        self._node(dst)
        self._out[kind].setdefault(src, set()).add(dst)
        self._in[kind].setdefault(dst, set()).add(src)

    def _replace(self, kind, src, dsts) -> None:
        for d in self._out[kind].pop(src, ()):
            self._in[kind][d].discard(src)
        for d in dsts:
            self._link(kind, src, d)

    def _acyclic(self, kind, src, dsts) -> None:
        if kind not in DAG_KINDS or self._bulk and src not in dsts:
            return
        for d in dsts:
            if d == src or (self._in[kind].get(src) and src in self._walk(self._out[kind], d)):
                raise ValueError(f"cycle: a {kind} edge from {src} to {d} leads back to {src}")

    def _all_acyclic(self) -> None:
        for kind in DAG_KINDS:
            left = {n: len(to) for n, to in self._out[kind].items() if to}
            ready = [n for n in self._in[kind] if n not in left]
            while ready:
                for n in self._in[kind].get(ready.pop(), ()):
                    left[n] -= 1
                    if not left[n]:
                        del left[n]
                        ready.append(n)
            if left:
                raise ValueError(f"cycle: {kind} edges, found among {', '.join(sorted(left, key=_key)[:10])}")

    @staticmethod
    def _walk(step, start) -> set:
        """Everything reachable from `start` along `step`, itself left out."""
        seen, todo = set(), [start]
        while todo:
            for n in step.get(todo.pop(), ()):
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        return seen

    # ---- reading
    @property
    def tasks(self) -> list:
        return sorted(self._scope, key=_key)

    @property
    def commits(self) -> list:
        return sorted(self._commits)

    @property
    def entries(self) -> list:
        return sorted(self._entries, key=_key)

    def commits_of(self, task_id) -> list:
        """The commits a task landed: more than one when it was reverted and landed again."""
        return sorted(sha for sha, c in self._commits.items() if c["task"] == task_id)

    def edges(self) -> list:
        """Every edge as (src, dst, kind), with the overlaps worked out from scopes, files and ancestry."""
        out = {(s, d, k) for k in EDGE_KINDS for s, to in self._out[k].items() for d in to}
        own = self._landings()
        redone = self._redone(own)
        for sha in self._commits:
            to = self._commits[sha]["task"] or sha
            out |= {(t, to, "overlaps_scope") for t, (_, sure, files) in self._exposed(sha, own, redone).items()
                    if sure and files}
        return sorted(out, key=_edge_key)

    def find(self, node) -> str:
        """The full id of a root: a task or commit must be in the graph (a commit may be shortened, as `git revert`
        may write it), while an entry nobody cited is a root that taints nothing."""
        kind = node_kind(node)
        if kind == "entry" or node in self._scope or node in self._commits:
            return node
        hits = [sha for sha in self._commits if sha.startswith(node)] if kind == "commit" else []
        if len(hits) == 1:
            return hits[0]
        raise ValueError(f"{node} is {'ambiguous' if hits else 'not'} in the provenance graph")

    def _landings(self) -> dict:
        own: dict = {}
        for sha, c in self._commits.items():
            if c["task"]:
                own.setdefault(c["task"], []).append(sha)
        return own

    def _redone(self, own) -> set:
        """The tasks that started again from a commit that holds one they landed."""
        out = set()
        for task, mine in own.items():
            for base in self._out["based_on"].get(task, ()):
                if not {base, *self._walk(self._out["based_on"], base)}.isdisjoint(mine):
                    out.add(task)
        return out

    def _exposed(self, sha, own, redone) -> dict:
        """task -> (was it built on this commit, is every shared file certain, the files shared), for each task that
        saw the commit or may have. `own` is `_landings()`, `redone` is `_redone(own)`."""
        lander = self._commits[sha]["task"]
        after = self._walk(self._in["based_on"], sha) | {sha}       # commits that hold it, and tasks based on them
        before = self._walk(self._out["based_on"], sha)             # commits from before it

        def footprint(c, task):
            files = self._commits[c]["files"] if c else None
            return (files, False) if files is not None else (self._scope.get(task, ()), True)

        changed, out = footprint(sha, lander), {}
        for task in self._scope:
            if task == lander:
                continue
            base = next(iter(self._out["based_on"].get(task, ())), None)
            mine = own.get(task, [])
            # A task that starts again from a commit holding its own landed one is judged on its new base too; for any
            # other landed task the base is only one more thing its commit was built on.
            again = task in redone
            points = [(c in after or (base in after and not again), c in before, footprint(c, task)) for c in mine]
            if not mine or again:
                points.append((base in after, base in before, footprint(None, task)))
            built = any(saw for saw, _, _ in points)
            sure = {f for saw, _, foot in points if saw for f in _shared(changed, foot)}
            maybe = {f for saw, never, foot in points if not saw and not never for f in _shared(changed, foot)}
            if built or maybe:
                out[task] = (built, bool(sure), sorted(sure or maybe))
        return out

    # ---- JSON
    def to_dict(self) -> dict:
        """The recorded facts, sorted. Overlaps that follow from them are not written: `edges()` works them out."""
        return {
            "version": VERSION,
            "tasks": {t: {"scope": list(self._scope[t])} for t in self.tasks},
            "commits": {c: {"task": self._commits[c]["task"], "files": None if self._commits[c]["files"] is None
                            else list(self._commits[c]["files"])} for c in self.commits},
            "entries": self.entries,
            "edges": [{"src": s, "dst": d, "kind": k} for s, d, k in sorted(
                ((s, d, k) for k in EDGE_KINDS for s, to in self._out[k].items() for d in to), key=_edge_key)],
        }

    @classmethod
    def from_dict(cls, data) -> ProvenanceGraph:
        """The graph `to_dict` wrote. Anything malformed is a ValueError: a missing or unknown key, an id that is no
        id, an edge of an unknown kind, between the wrong nodes, given twice or to a node not listed, or a cycle."""
        _keys(data, ("version", "tasks", "commits", "entries", "edges"), "graph")
        if type(data["version"]) is not int or data["version"] != VERSION:
            raise ValueError(f"graph version {data['version']!r} is not {VERSION}")
        if not isinstance(data["tasks"], Mapping) or not isinstance(data["commits"], Mapping):
            raise ValueError("graph: tasks and commits are objects")
        g = cls()
        g._bulk = True
        for t, x in data["tasks"].items():
            g.record_task(t, scope=_keys(x, ("scope",), f"task {t}")["scope"])
        for e in _list(data["entries"], "entries"):
            g._node(_of("entry", e))
        for sha, x in data["commits"].items():
            _keys(x, ("task", "files"), f"commit {sha}")
            if x["task"] is not None and _of("task", x["task"]) not in g._scope:
                raise ValueError(f"commit {sha} was landed by {x['task']}, which is not listed")
            g.record_land(x["task"], sha, files=x["files"])
        seen = set()
        for x in _list(data["edges"], "edges"):
            _keys(x, ("src", "dst", "kind"), "edge")
            for n in (x["src"], x["dst"]):
                node_kind(n)
                if n not in g._scope and n not in g._commits and n not in g._entries:
                    raise ValueError(f"edge {dict(x)} names {n}, which is not listed")
            g.add_edge(x["src"], x["dst"], x["kind"])
            if (edge := (x["src"], x["dst"], x["kind"])) in seen:
                raise ValueError(f"edge {dict(x)} is given twice")
            seen.add(edge)
        g._bulk = False
        g._all_acyclic()
        return g

    @classmethod
    def from_board_state(cls, tasks, commits=None, citations=None) -> ProvenanceGraph:
        """The graph of a board. `tasks` is {id: record}, or a list of records with an `id`; a record is a task's
        descriptor and its state item in one (`{**descriptor, **item}`), read for `deps` or `after`, `waived`,
        `scope`, `base`, `landed` and `main_at`; other keys are left alone. `commits` is {sha: {"task", "files",
        "parents"}}, each key optional, best the whole history of ham/main. `citations` is {task: [entry, ...]}."""
        if not isinstance(tasks, Mapping):
            rows = _list(tasks, "tasks")
            if not all(isinstance(r, Mapping) and isinstance(r.get("id"), str) for r in rows):
                raise ValueError("tasks: each record in a list needs an `id`")
            tasks = {r["id"]: r for r in rows}
            if len(tasks) != len(rows):
                raise ValueError("tasks: an id is given twice")
        g = cls()
        g._bulk = True
        for t, r in tasks.items():
            if not isinstance(r, Mapping):
                raise ValueError(f"task {t}: an object, not {r!r}")
            waived = _list(r.get("waived") or (), f"{t} waived")
            after = [d for d in _list(r.get("deps") or r.get("after") or (), f"{t} after") if d not in waived]
            landed, main = r.get("landed") or None, r.get("main_at") or None
            nothing = landed is not None and landed == main     # all it changes was there already: it made no commit
            g.record_task(t, after=after, scope=r.get("scope") or (), base=landed if nothing else r.get("base") or None)
            if landed is not None and not nothing:
                g.record_land(t, landed, parents=[main] if main else None)
        for x, what in ((commits, "commits"), (citations, "citations")):
            if x is not None and not isinstance(x, Mapping):
                raise ValueError(f"{what}: an object, not {x!r}")
        for sha, c in (commits or {}).items():
            if not isinstance(c, Mapping) or set(c) - {"task", "files", "parents"}:
                raise ValueError(f"commit {sha}: an object with task, files and parents, not {c!r}")
            g.record_land(c.get("task"), sha, files=c.get("files"), parents=c.get("parents"))
        for t, cited in (citations or {}).items():
            for e in _list(cited, f"{t} citations"):
                g.record_citation(t, e)
        g._bulk = False
        g._all_acyclic()
        return g


def _edge_key(edge) -> tuple:
    src, dst, kind = edge
    return _key(src), EDGE_KINDS.index(kind), _key(dst)


# --------------------------------------------------------------------------- blast radius

def _policy(policy) -> dict:
    if policy is not None and not isinstance(policy, Mapping):
        raise ValueError(f"policy: an object, not {policy!r}")
    for kind, action in (policy or {}).items():
        if kind not in EDGE_KINDS or action not in ACTIONS:
            raise ValueError(f"policy {kind!r}: {action!r} is not one of {', '.join(EDGE_KINDS)} with "
                             f"one of {', '.join(ACTIONS)}")
    return {**DEFAULT_POLICY, **(policy or {})}


def _roots(graph, roots) -> list:
    out = {graph.find(r) for r in ([roots] if isinstance(roots, str) else _list(roots, "roots"))}
    if not out:
        raise ValueError("roots: give at least one reverted task or commit, or invalidated entry")
    return sorted(out, key=_key)


def compute_blast_radius(graph, roots, *, policy=None, max_depth=None, stop_at=()) -> dict:
    """Every task a fault in `roots` reaches: {task: {"action", "roots", "reasons"}}, whatever state it is in.

    `policy` says for each edge kind whether crossing it is a `quarantine`, a `warn` or nothing (`ignore`), over
    DEFAULT_POLICY. A task's action is `quarantine` when some path of quarantine edges at most `max_depth` long reaches
    it, else `warn`: past a warn edge, or deeper than `max_depth`, the taint is told and holds nothing. Taint reaches
    the tasks in `stop_at` and goes no further.

    A reason is one shortest path: `root`, `depth` (edges crossed), `path` (ids from the root to the task) and `edges`,
    each as in the graph (`src` was built on `dst`), an overlap with its `files` and `commits`. There is one for each
    root and each last edge at that depth, so both sides of a diamond are told. A quarantined task has the
    quarantine reasons only."""
    policy, roots = _policy(policy), _roots(graph, roots)
    if max_depth is not None and (type(max_depth) is not int or max_depth < 1):
        raise ValueError(f"max_depth: a whole number of at least 1, or None, not {max_depth!r}")
    stop, own, known = {_of("task", t) for t in stop_at}, graph._landings(), {}
    redone = graph._redone(own)

    def hops(node, commits):
        """The edges by which tasks were built on this node, as [(task, is it a quarantine, edge)], in order."""
        found: dict = {}

        def add(task, kind, sure, sha=None, files=()):
            h = found.setdefault((task, kind), {"sure": False, "commits": set(), "files": set()})
            if sure and not h["sure"]:          # what is certain replaces what may be
                h.update(sure=True, commits=set(), files=set())
            if sure == h["sure"]:
                h["commits"] |= {sha} if sha else set()
                h["files"].update(files)

        for kind in ("depends_on", "overlaps_scope", "cited_entry"):
            for at in {node, *commits}:
                for task in graph._in[kind].get(at, ()):
                    add(task, kind, True)
        for sha in commits:
            for task, (built, sure, files) in graph._exposed(sha, own, redone).items():
                if files:
                    add(task, "overlaps_scope", sure, sha, files)
                if built:
                    add(task, "based_on", True, sha)
        out = []
        for (task, kind), h in sorted(found.items(), key=lambda x: (_key(x[0][0]), EDGE_KINDS.index(x[0][1]))):
            if policy[kind] != "ignore":
                edge = {"src": task, "dst": node, "kind": kind}
                if h["commits"]:
                    edge["commits"] = sorted(h["commits"])
                if h["files"]:
                    edge["files"] = sorted(h["files"])
                out.append((task, h["sure"] and policy[kind] == "quarantine", edge))
        return out

    def onward(task):
        if task not in known:
            known[task] = [] if task in stop else hops(task, own.get(task, []))
        return known[task]

    def spread(start, first, firm):
        """{task: its reasons as lists of edges, the first in order the one that goes on}, one depth at a time."""
        reached, level, depth = {start: [[]]}, [start], 0
        while level and not (firm and depth == max_depth):
            new: dict = {}
            for node in level:
                for task, strong, edge in first if node == start else onward(node):
                    if task not in reached and (strong or not firm):
                        new.setdefault(task, []).append([*reached[node][0], edge])
            reached.update(new)
            level, depth = sorted(new, key=_key), depth + 1
        del reached[start]
        return reached

    held: dict = {}
    warned: dict = {}
    for root in roots:
        lander = graph._commits[root]["task"] if node_kind(root) == "commit" else None
        start = lander or root
        first = hops(start, [root] if root in graph._commits else own.get(root, []))
        for into, firm in ((held, True), (warned, False)):
            for task, ways in spread(start, first, firm).items():
                into.setdefault(task, []).extend(
                    {"root": root, "depth": len(way), "path": [*([root] if lander else []), start,
                                                              *(e["src"] for e in way)],
                     "edges": copy.deepcopy(way)} for way in ways)
    out = {}
    for task in sorted(warned, key=_key):           # everything held is in here too
        why = held.get(task) or warned[task]
        out[task] = {"action": "quarantine" if task in held else "warn",
                     "roots": sorted({r["root"] for r in why}, key=_key), "reasons": why}
    return out


def plan_quarantine(graph, roots, states=None, *, policy=None, max_depth=None, include_canceled=False) -> dict:
    """What to do about a fault, for every task in the graph, as plain JSON. `states` is {task: board state}; a task it
    leaves out counts as completed if it landed and as open if not. Each task is in exactly one of:

    quarantine   not finished, and tainted: hold it ({task: {"state", "roots", "reasons"}})
    recheck      completed on top of the fault: check it afresh (same shape)
    warn         reached only by a warn edge, past `max_depth`, or by an overlap the ancestry cannot confirm (same)
    unaffected   nothing recorded links it to the fault: leave it running
    faulted      the roots' own tasks, unless another root puts one that is being redone in quarantine
    excluded     failed or canceled. With `include_canceled` a tainted one is in warn and the others in unaffected

    Taint does not pass through a failed or canceled task that never landed, unless `include_canceled`."""
    policy, roots, states = _policy(policy), _roots(graph, roots), {} if states is None else states
    if not isinstance(states, Mapping):
        raise ValueError(f"states: an object, not {states!r}")
    for t, s in states.items():
        if _of("task", t) not in graph._scope:
            raise ValueError(f"states: {t} is not in the provenance graph")
        if s not in STATES:
            raise ValueError(f"states: {t} is {s!r}, which is not one of {', '.join(STATES)}")
    own = graph._landings()
    states = {t: states.get(t) or ("completed" if t in own else "open") for t in graph.tasks}
    dead = {t for t, s in states.items() if s in DEAD and not include_canceled}
    reach = compute_blast_radius(graph, roots, policy=policy, max_depth=max_depth, stop_at=dead - set(own))
    faulty = {r: r if node_kind(r) == "task" else graph._commits[r]["task"] if node_kind(r) == "commit" else None
              for r in roots}
    plan = {"version": VERSION, "roots": [{"id": r, "kind": node_kind(r), "task": faulty[r]} for r in roots],
            "policy": policy, "max_depth": max_depth, "quarantine": {}, "recheck": {}, "warn": {}, "unaffected": [],
            "faulted": [], "excluded": []}
    for t, s in states.items():
        hit = reach.get(t)
        firm = hit is not None and hit["action"] == "quarantine"
        if t in dead:
            plan["excluded"].append(t)
        elif t in faulty.values() and not (firm and s in LIVE):
            plan["faulted"].append(t)
        elif hit is None:
            plan["unaffected"].append(t)
        else:
            where = "warn" if not firm or s in DEAD else "quarantine" if s in LIVE else "recheck"
            plan[where][t] = {"state": s, "roots": hit["roots"], "reasons": hit["reasons"]}
    return plan


def resolve_quarantine(plan, resolved) -> dict:
    """Which tasks a plan holds may go on, now that the roots in `resolved` are repaired (a fix landed, an entry was
    superseded). Give every root resolved so far, by its id in the plan; a commit may be shortened. A task is released
    only when all of its roots are resolved:

    {"release": [task, ...], "held": {task: {"state", "roots" and "reasons" still standing}},
     "resolved": [root, ...], "unresolved": [root, ...], "unknown": [ids that are no root of this plan]}"""
    try:
        roots = [r["id"] for r in plan["roots"]]
        held = {_of("task", t): (x["state"], set(x["roots"]), [(r["root"], r) for r in x["reasons"]])
                for t, x in plan["quarantine"].items()}
        for r in roots:
            node_kind(r)
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"not a plan from plan_quarantine: {e!r}") from None
    for t, (_, of, why) in held.items():
        if not of or not of <= set(roots) or {r for r, _ in why} != of:
            raise ValueError(f"not a plan from plan_quarantine: the roots of {t} do not match its reasons")
    done, unknown = set(), set()
    for x in [resolved] if isinstance(resolved, str) else _list(resolved, "resolved"):
        hits = [x] if x in roots else [r for r in roots if r.startswith(x)] if node_kind(x) == "commit" else []
        (done if len(hits) == 1 else unknown).add(hits[0] if len(hits) == 1 else x)
    out = {"release": [], "held": {}, "resolved": sorted(done, key=_key),
           "unresolved": sorted(set(roots) - done, key=_key), "unknown": sorted(unknown, key=_key)}
    for t in sorted(held, key=_key):
        state, of, why = held[t]
        if of <= done:
            out["release"].append(t)
        else:
            out["held"][t] = {"state": state, "roots": sorted(of - done, key=_key),
                              "reasons": [copy.deepcopy(r) for root, r in why if root not in done]}
    return out
