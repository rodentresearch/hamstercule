"""What a run has tried, as a graph to query, and the raw files behind it, a bounded slice at a time.

`LineageGraph` indexes the attempts of record.jsonl by key (R001/P1) and by what each was built on. Queries give
keys, so that one feeds another: `g.summary_table(g.top_k(5, mode="min"))`. `read_trace` reads part of a log, a
gate.json or a diff under one directory. Both only read."""
from __future__ import annotations

import codecs
import io
import json
import math
import os
import re
import stat
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .render import stands

FAILED = ("rejected", "no_draft", "abandoned")      # statuses of an attempt that came to nothing
TRACE_MODES = ("head", "tail", "literal", "regex")
PIECE = 1 << 20     # bytes of one line held at once in a pattern read; a longer line is searched in such pieces


# ---- the graph --------------------------------------------------------------
@dataclass(frozen=True)
class Attempt:
    key: str
    parent: str | None = None           # what it started from
    also: tuple[str, ...] = ()          # further results it combined or was given
    direction: str | None = None
    status: str = "unknown"
    score: float | None = None          # the gate's score, never the claimed one; of a reduced one, what is left scores
    gate_ok: bool | None = None
    champion: bool = False
    approach: str = ""
    summary: str = ""
    draft: str | None = None            # paths as the record has them, for read_trace
    artifact: str | None = None         # the reduced one, where ablation promoted a smaller change
    reduced: bool = False

    @property
    def parents(self) -> tuple[str, ...]:
        """Everything it was built on, its base first, each once. A key the record lacks is still named here."""
        return tuple(dict.fromkeys(k for k in (self.parent, *self.also) if k and k != self.key))

    @property
    def failed(self) -> bool:
        """Rejected, abandoned, never drafted, or refused by the gate. Scoring worse than its base is no failure."""
        return self.status in FAILED or self.gate_ok is False


def _text(x) -> str | None:
    return x.strip() or None if isinstance(x, str) else None


def _score(x) -> float | None:
    try:
        return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None
    except OverflowError:       # an integer too large for a float
        return None


def _attempt(e) -> Attempt | None:
    """A record row as an attempt; None when nothing in it says which attempt it is."""
    if not isinstance(e, Mapping):
        return None
    n, slot = e.get("round"), _text(e.get("slot"))
    key = f"R{n:03d}/{slot}" if isinstance(n, int) and not isinstance(n, bool) and slot else _text(e.get("key"))
    if not key:
        return None
    also, ok, a = e.get("also"), e.get("gate_ok"), e.get("ablation")
    reduced = isinstance(a, Mapping) and a.get("adopted") is True and "artifact" in a and "after" in a
    artifact, score = stands(e) if reduced else (e.get("artifact"), e["gate_score"] if "gate_score" in e else e.get("score"))
    return Attempt(
        key=key, parent=_text(e.get("parent")) or _text(e.get("base")),
        also=tuple(k for x in also if (k := _text(x))) if isinstance(also, (list, tuple)) else (),
        direction=_text(e.get("direction")), status=_text(e.get("status")) or "unknown",
        score=_score(score),
        gate_ok=ok if isinstance(ok, bool) else None, champion=e.get("champion") is True,
        approach=_text(e.get("approach")) or "", summary=_text(e.get("summary")) or "",
        draft=_text(e.get("draft")), artifact=_text(artifact), reduced=reduced)


def _cell(x, width=80) -> str:
    s = " ".join(str(x).split())
    return (s if len(s) <= width else s[:width - 1] + "…").replace("\\", "\\\\").replace("|", "\\|") or "-"


@dataclass(frozen=True)
class LineageGraph:
    """Build it with from_records or from_jsonl; it does not change afterwards. A damaged record can name a cycle:
    walks still end, and no attempt is given as its own ancestor or descendant. A key the record lacks has no
    ancestors, but the attempts built on it are found."""
    attempts: Mapping[str, Attempt]                 # in record order
    children: Mapping[str, tuple[str, ...]] = field(repr=False)
    skipped: int = 0                                # rows and lines that were no attempt

    @classmethod
    def from_records(cls, records: Iterable) -> LineageGraph:
        """A later row for the same attempt replaces the earlier one, as everywhere the record is read."""
        attempts, children, skipped = {}, {}, 0
        for e in records or ():
            a = _attempt(e)
            if a is None:
                skipped += 1
            else:
                attempts[a.key] = a
        for a in attempts.values():
            for p in a.parents:
                children.setdefault(p, []).append(a.key)
        return cls(MappingProxyType(attempts), MappingProxyType({k: tuple(v) for k, v in children.items()}), skipped)

    @classmethod
    def from_jsonl(cls, path) -> LineageGraph:
        """A line that is not JSON counts as skipped. No file yet is an empty graph."""
        def rows(f):
            for line in f:
                if line.strip():
                    try:
                        yield json.loads(line)
                    except (ValueError, RecursionError):
                        yield None
        try:
            with open(path, "rb") as f:
                return cls.from_records(rows(f))
        except FileNotFoundError:
            return cls.from_records(())

    def get(self, key) -> Attempt | None:
        return self.attempts.get(key)

    def _walk(self, key, step) -> tuple[str, ...]:
        seen, out, todo = {key}, [], deque([key])
        while todo:
            for k in step(todo.popleft()):
                if k not in seen:
                    seen.add(k)
                    todo.append(k)
                    if k in self.attempts:
                        out.append(k)
        return tuple(out)

    def ancestors(self, key) -> tuple[str, ...]:
        """Every attempt it was built on, directly or not, nearest first."""
        return self._walk(key, lambda k: self.attempts[k].parents if k in self.attempts else ())

    def descendants(self, key) -> tuple[str, ...]:
        """Every attempt built on it, directly or not, nearest first."""
        return self._walk(key, lambda k: self.children.get(k, ()))

    def siblings(self, key) -> tuple[str, ...]:
        """The other attempts built on something it was built on. One that started afresh has none."""
        a = self.attempts.get(key)
        return tuple(dict.fromkeys(k for p in (a.parents if a else ()) for k in self.children[p] if k != key))

    def top_k(self, k, mode="max", direction=None) -> tuple[str, ...]:
        """The k best attempts with a score that did not fail, best first; of equal ones the earlier first."""
        if mode not in ("max", "min"):
            raise ValueError(f"mode must be max or min, not {mode!r}")
        good = [a for a in self.attempts.values() if a.score is not None and not a.failed
                and (direction is None or a.direction == direction)]
        good.sort(key=lambda a: a.score, reverse=mode == "max")
        return tuple(a.key for a in good[:max(0, k)])

    def failures_of(self, parent_key) -> tuple[str, ...]:
        """The attempts built directly on this one that failed, in record order."""
        return tuple(k for k in self.children.get(parent_key, ()) if self.attempts[k].failed)

    def summary_table(self, keys) -> str:
        """These attempts as a Markdown table, in the order given; a key the record lacks says so in its row."""
        out = ["| attempt | built on | direction | status | score | approach |", "|---|---|---|---|---|---|"]
        for k in (keys,) if isinstance(keys, str) else keys:
            a = self.attempts.get(k)
            row = (k, "", "", "not in the record", "", "") if a is None else (
                k, ", ".join(a.parents), a.direction or "", a.status + (" (champion)" if a.champion else "")
                + (" (reduced)" if a.reduced else ""),
                "" if a.score is None else a.score, a.approach or a.summary)
            out.append("| " + " | ".join(map(_cell, row)) + " |")
        return "\n".join(out)


# ---- raw traces -------------------------------------------------------------
class TraceRefused(ValueError):
    """The path leads outside the root, or to something that is not a regular file."""


def _open_inside(root, rel_path) -> tuple[int, str]:
    """An open descriptor of the file, and its path under root with every link resolved."""
    root = os.path.realpath(root)
    try:
        real = os.path.realpath(os.path.join(root, rel_path))
    except ValueError as e:         # a NUL in the path
        raise TraceRefused(f"not a path: {rel_path!r}") from e
    if not Path(real).is_relative_to(root):
        raise TraceRefused(f"{str(rel_path)!r} is outside {root}")
    # What was resolved holds no link. Each part is opened without following one, so that a directory swapped for
    # a link since then is refused and not followed. NONBLOCK: opening a pipe does not wait for its writer.
    rel = Path(real).relative_to(root)
    fd = os.open(root, os.O_RDONLY | os.O_NONBLOCK)
    try:
        for part in rel.parts:
            new = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            os.close(fd)
            fd = new
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise TraceRefused(f"{str(rel_path)!r} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd, rel.as_posix()


def _clip(text, cap, end=False) -> str:
    """At most cap bytes of text once encoded, from its start or its end, no character cut in two."""
    data = text.encode()
    return text if len(data) <= cap else (data[-cap:] if end else data[:cap]).decode(errors="ignore")


def _slice(f, size, tail, lines, cap) -> tuple[str, bool]:
    start = max(0, size - cap) if tail else 0
    f.seek(start)
    data = f.read(min(cap, size))
    if tail and start:              # do not begin inside a character
        data = data[next((i for i, b in enumerate(data[:4]) if b & 0xC0 != 0x80), 0):]
    rows = io.BytesIO(data).readlines()
    kept = b"".join(rows[-lines:] if tail else rows[:lines])
    raw = codecs.getincrementaldecoder("utf-8")("replace").decode(kept, final=tail or len(kept) == size)
    text = _clip(raw, cap, end=tail)        # a byte that is not UTF-8 grows to three when it is replaced
    return text, len(kept) < size or text != raw


def _matches(f, size, find, last, lines, cap) -> tuple[str, bool]:
    """The first (or last) lines that match. The whole file may be read, one line in memory at a time."""
    kept, held, cut, left = deque(), 0, False, size     # `left`: a log that is still growing ends where it was
    while left > 0 and (row := f.readline(min(PIECE, left))):
        left -= len(row)
        line = row.decode(errors="replace").rstrip("\r\n")
        m = find(line)
        if not m:
            continue
        if len(line) >= cap:        # show the part of an overlong line that holds the match
            at = max(0, m.start() - cap // 8)
            line, cut = line[at:at + cap], True
        kept.append(line + "\n")
        held += len(kept[-1].encode())
        if last:
            while len(kept) > lines or held > cap and len(kept) > 1:
                held -= len(kept.popleft().encode())
                cut = True
        elif len(kept) > lines:
            kept.pop()
            cut = True
            break
        elif held > cap:
            break
    raw = "".join(kept)
    text = _clip(raw, cap)
    return text, cut or text != raw


def read_trace(ws_root, rel_path, mode="tail", lines=120, pattern=None, max_bytes=65536) -> dict:
    """Part of one file under ws_root: {"path", "truncated", "total_bytes", "text"}.

    mode: "head" and "tail" give the first or last `lines` lines; with a pattern, of the lines that contain it.
    "literal" and "regex" give the first `lines` lines that contain, or match, the pattern. A line ends at a
    newline only. `text`, encoded, never exceeds max_bytes, whatever `lines` says; bytes that are not UTF-8 are
    replaced. `truncated`: the file, or with a pattern its matching lines, holds more than `text` does.

    A path that leads outside ws_root (through "..", as an absolute path, or by a link) raises TraceRefused, as does
    anything but a regular file; a missing file raises FileNotFoundError. Everything inside ws_root can be read,
    so a caller that serves agents must keep private directories out itself. A regex runs without a time limit."""
    if mode not in TRACE_MODES:
        raise ValueError(f"mode must be one of {', '.join(TRACE_MODES)}, not {mode!r}")
    for name, n in (("lines", lines), ("max_bytes", max_bytes)):
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise ValueError(f"{name} must be a positive whole number, not {n!r}")
    if pattern is not None and not isinstance(pattern, str) or not pattern and mode in ("literal", "regex"):
        raise ValueError(f"mode {mode} needs a pattern as text" if not pattern else "pattern must be text")
    find = None
    if pattern:
        try:
            find = re.compile(pattern if mode == "regex" else re.escape(pattern)).search
        except (re.error, OverflowError, RecursionError) as e:
            raise ValueError(f"not a regular expression: {pattern!r}: {e}") from e
    fd, path = _open_inside(ws_root, rel_path)
    with os.fdopen(fd, "rb") as f:
        size = os.fstat(fd).st_size
        text, cut = (_matches(f, size, find, mode == "tail", lines, max_bytes) if find else
                     _slice(f, size, mode == "tail", lines, max_bytes))
    return {"path": path, "truncated": cut, "total_bytes": size, "text": text}
