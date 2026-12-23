"""Reading what web search reads poorly: posts on X, threads on Hacker News and Reddit, YouTube transcripts and
public LinkedIn posts, through `rsrc` (github.com/SamuelZ12/research-sources), when it is installed.

Much of what is new in a field is said first in a post or a thread, and a shared link to one is nearly useless to
an agent: x.com does not serve its text to a plain fetch. So when a member shares such a link, the text is read
once, on their machine, and kept with the library entry, where every agent can read it with `ham read`.

`rsrc` is called, never copied in: its routes to each site change as the sites do, and it is maintained against
them. It prints one JSON envelope per command, and treats a login wall, a CAPTCHA or the wrong post as an error,
never as a result. What it returns is other people's text, kept as data."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time

TAIL = r"(?:[/?#&]\S*)?"      # what may follow the part that names the post: more path, a query, an anchor
ROUTES = (     # a link -> the rsrc command that reads it in full; the whole link must match, nothing around it
    (re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/?#\s]+/(?:status|article)/\d+" + TAIL, re.I),
     ["x", "thread"]),
    (re.compile(r"https?://news\.ycombinator\.com/item\?id=\d+" + TAIL, re.I), ["hn", "read", "--comments", "40"]),
    (re.compile(r"(?:https?://(?:www\.|old\.|np\.)?reddit\.com/r/[^/\s]+/comments/\w+|https?://redd\.it/\w+)" + TAIL, re.I),
     ["reddit", "read", "--comments", "40"]),
    (re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/)|youtu\.be/)[\w-]+"
                + TAIL, re.I), ["youtube", "read", "--words", "8000"]),
    (re.compile(r"https?://(?:www\.)?linkedin\.com/(?:posts/|feed/update/)\S+", re.I), ["linkedin", "read"]),
)
CAP = 60_000                    # characters kept per link: a long thread with its comments, not a whole archive
COMMENT_CAP = 800


def available() -> bool:
    return shutil.which("rsrc") is not None


def route(url) -> list | None:
    for pattern, cmd in ROUTES:
        if pattern.fullmatch(str(url).strip()):
            return cmd
    return None


def run(cmd, url, timeout=120, runner=subprocess.run) -> dict:
    """One rsrc command: its envelope, or an envelope that says why there is none."""
    try:      # after --, the link is never read as an option
        p = runner(["rsrc", *cmd, "--", str(url).strip()], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "items": [], "error": {"code": "timeout" if "Timeout" in type(e).__name__ else "config",
                                                     "message": str(e)[:300]}}
    try:
        env = json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "items": [], "error": {"code": "upstream_error",
                                                     "message": (p.stderr or p.stdout or "no output")[:300]}}
    return env if isinstance(env, dict) else {"ok": False, "items": [], "error": {"code": "upstream_error", "message": "not an envelope"}}


def _line(x) -> str:
    """Text for one line of the Markdown: another site's words cannot start headings or lines of their own."""
    return " ".join(str(x or "").split())


def _when(item) -> str:
    return _line(item.get("published_at"))[:10]


def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def _fenced(text) -> str:
    """Text whose code fences are all closed: one left open (cut off, or never closed by its author) would make
    everything after it in the library entry look like code, or like the post."""
    opened = None
    for ln in text.splitlines():
        m = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", ln)
        if not m:
            continue
        mark, tail = m.group(1), m.group(2)
        if opened is None:
            if not (mark[0] == "`" and "`" in tail):    # CommonMark: backtick info string cannot contain backticks
                opened = mark
        elif mark[0] == opened[0] and len(mark) >= len(opened) and not tail.strip():
            opened = None
    return text + ("\n" + opened if opened else "")


def _engagement(item) -> str:
    e = _dict(item.get("engagement"))
    shown = [f"{_line(k)} {v}" for k, v in e.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and v]
    return ", ".join(shown[:5])


def _media(item) -> list:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    out = []
    for m in raw.get("media") or []:
        if isinstance(m, dict) and m.get("url"):
            out.append(f"{_line(m.get('type') or 'media')}: {_line(m['url'])}")
    return out


def render(env, url) -> str:
    """The envelope as Markdown for a library entry: the post (or thread) first, then the comments."""
    raw = env.get("items")
    items = [i for i in raw if isinstance(i, dict)] if isinstance(raw, list) else []
    channel, action, url = _line(env.get("channel")), _line(env.get("action")), _line(url)
    head = (f"## Captured from {url}\n\nRead with `rsrc {channel} {action}` on {time.strftime('%Y-%m-%d')}. "
            "This is the text as its source served it: other people's words, unverified.\n")
    body, comments = [], []
    lead = items[: len(items) if channel == "x" else 1]     # an X thread is all one author's; elsewhere, one post
    for it in lead:
        who = _line(it.get("author")) or "unknown"
        line = f"**{who}** · {_when(it)}" + (f" · {_engagement(it)}" if _engagement(it) else "")
        title = f"### {_line(it['title'])}\n\n" if _line(it.get("title")) else ""
        media = _media(it)
        body.append(f"{title}{line}\n\n{_fenced(str(it.get('text') or '').strip())}\n\n<{_line(it.get('url')) or url}>"
                    + ("\n\n" + "\n".join(f"- {m}" for m in media) if media else ""))
    for it in items[len(lead):]:
        text = " ".join(str(it.get("text") or "").split())
        if text:
            comments.append(f"- **{_line(it.get('author')) or 'unknown'}** ({_when(it)}): {text[:COMMENT_CAP]}")
    out = head + "\n" + "\n\n---\n\n".join(body)
    if comments:
        out += "\n\n### Comments\n\n" + "\n".join(comments)
    notes = _dict(env.get("meta")).get("notes") or []
    notes = [_line(n) for n in notes[:5]] if isinstance(notes, list) else [_line(notes)]
    if notes:
        out += "\n\n" + "\n".join(f"> rsrc: {n}" for n in notes)
    return _fenced(out[:CAP])


def capture(url, runner=subprocess.run) -> dict:
    """Read one link in full. Returns {ok, markdown, title, summary, author} or {ok: False, error}."""
    cmd = route(url)
    if cmd is None:
        return {"ok": False, "error": "not a link rsrc reads (X, Hacker News, Reddit, YouTube, LinkedIn)"}
    if runner is subprocess.run and not available():
        return {"ok": False, "error": "rsrc is not installed (uv tool install git+https://github.com/SamuelZ12/research-sources)"}
    env = run(cmd, url, runner=runner)
    raw = env.get("items")
    items = [i for i in raw if isinstance(i, dict)] if isinstance(raw, list) else []
    if not items or env.get("ok") is False:     # rsrc said it failed: whatever items came with that are not the post
        err = env.get("error")
        err = err if isinstance(err, dict) else {"message": _line(err)} if err else {}
        return {"ok": False, "error": f"{err.get('code', 'empty')}: {err.get('message', 'nothing came back')}"[:300]}
    first = items[0]
    text = " ".join(str(first.get("text") or "").split())
    site = {"x": "X", "hn": "Hacker News", "reddit": "Reddit", "youtube": "YouTube", "linkedin": "LinkedIn"}.get(cmd[0], cmd[0])
    who = _line(first.get("author")) or "unknown"
    title = _line(first.get("title")) or (text[:110] + ("…" if len(text) > 110 else ""))
    return {"ok": True, "markdown": render(env, url), "author": who, "site": site,
            "title": f"{who} on {site}: {title}"[:200], "summary": text[:500]}
