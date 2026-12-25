"""The hub's HTTP front door: envelopes from nodes, MCP for agents without a clone, and a status page.

Standard library only. It binds to localhost by default; put it behind a private network (a tailnet, a VPN, a
reverse proxy with TLS) rather than on the open internet. Every API call needs a member's bearer token.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import shutil
import subprocess
import tempfile
import threading
import math
import re
import shlex
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import board, compute, engine, invites, library, mcp, messages, metrics, peers, render, selfupdate, standing
from .hub import CODE, known_agents, log_line
from .ws import HamError


INSTALL_SH = "https://raw.githubusercontent.com/rodentresearch/hamstercule/main/install.sh"
JOIN_SH = """#!/bin/sh
# Join the Hamstercule run served at {url}: installs (or updates) Hamstercule with its install.sh, which keeps it in
# ~/hamstercule and links `ham` into ~/.local/bin, then runs `ham join`, which logs in (with your invite code, the
# run's password, or neither once you are in), gets the project from the hub and sets up your agent program.
#   curl -fsS {url}/join.sh | sh -s -- --invite <code>
# HAM_INSTALL_URL fetches install.sh from elsewhere (a mirror, or a file:// path); HAM_HOME and HAM_BIN_DIR are its own.
set -e
from="${{HAM_INSTALL_URL:-{install}}}"
installer=$(curl -fsSL "$from") || {{ echo "could not fetch Hamstercule's install.sh from $from" >&2; exit 1; }}
printf '%s\\n' "$installer" | sh -s -- --quiet     # downloaded whole first: a cut-off download never runs
exec "${{HAM_HOME:-$HOME/hamstercule}}/bin/ham" join {quoted} "$@"
"""
# The address /join.sh puts in the script it serves, in a shell line: nothing in it a shell would read as code.
SAFE_BASE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9_.~-]+)*/?")
JOIN_PATH = re.compile(r"(/[A-Za-z0-9_.~-]+)*/join\.sh")      # at the root, or under the path a proxy serves it at
INVITE_PATH = re.compile(r"(/[A-Za-z0-9_.~-]+)*/join/?")      # the page an invite link opens (invites.page)
# Theme variables, toggle button and small script shared by the hub's status page and the multi-run index page.
# The script is allowed by its exact SHA-256 hash in Content-Security-Policy rather than 'unsafe-inline'.
_DARK_VARS = (
    "color-scheme:dark;--bg:#0d1117;--card:#161b22;--fg:#e6edf3;--muted:#8b949e;--surface:#1c2129;"
    "--surface-hover:#262c36;--border:#30363d;--rule:#21262d;--link:#58a6ff;--accent:#6a8cff;"
    "--note-bg:#6a8cff1f;--code-bg:#262c36;--busy:#3fb950;--idle:#d29922;--bad:#f85149;--shadow:none"
)
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
# The look every page here shares: a light and a dark palette, cards, tables, state pills and number tiles.
THEME_CSS = (
    ":root{color-scheme:light;--bg:#f4f6f8;--card:#fff;--fg:#1f2328;--muted:#59636e;--surface:#f6f8fa;"
    "--surface-hover:#eaeef2;--border:#d8dee4;--rule:#eaeef2;--link:#0969da;--accent:#4c6ef5;"
    "--note-bg:#4c6ef512;--code-bg:#eff1f3;--busy:#1a7f37;--idle:#9a6700;--bad:#cf222e;"
    "--shadow:0 1px 2px #1f23280f}"
    f":root[data-theme=dark]{{{_DARK_VARS}}}"
    f"@media (prefers-color-scheme:dark){{:root:not([data-theme=light]){{{_DARK_VARS}}}}}"
    "*{box-sizing:border-box}"
    "html,body{background:var(--bg);color:var(--fg)}"
    "body{font:14px/1.5 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;max-width:1240px;margin:0 auto;"
    "padding:1.4em 1.25em 3em}"
    "a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}"
    f"code,.mono{{font-family:{MONO};font-size:.92em}}"
    "code{background:var(--code-bg);padding:.1em .35em;border-radius:4px}"
    ".top{display:flex;align-items:center;justify-content:space-between;gap:1em;flex-wrap:wrap;margin-bottom:.9em}"
    ".top h1{margin:0;font-size:1.55em;font-weight:650;letter-spacing:-.01em}"
    ".sub{color:var(--muted);font-size:.9em;margin:.2em 0 0}"
    ".theme-toggle{font:inherit;font-size:.85em;line-height:1.2;padding:.4em .8em;border-radius:999px;"
    "border:1px solid var(--border);background:var(--card);color:var(--fg);cursor:pointer}"
    ".theme-toggle:hover{background:var(--surface-hover)}"
    ".theme-toggle:focus-visible{outline:2px solid var(--link);outline-offset:2px}"
    ".card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:1em 1.15em;"
    "margin:0 0 1.1em;box-shadow:var(--shadow);min-width:0}.card>p:first-child{margin-top:0}"
    ".card>p:last-child{margin-bottom:0}"
    ".head{display:flex;align-items:center;gap:.55em;margin:0 0 .7em}"
    ".head h2,.card>h2{margin:0;font-size:1.02em;font-weight:650}"
    ".count{color:var(--muted);font-size:.8em;font-weight:600;background:var(--surface);border:1px solid var(--border);"
    "border-radius:999px;padding:0 .6em}"
    ".scroll{overflow-x:auto}"
    "table{border-collapse:collapse;width:100%}"
    "td,th{padding:.45em .7em;text-align:left;vertical-align:top;border-bottom:1px solid var(--rule)}"
    "th{color:var(--muted);font-weight:600;font-size:.76em;text-transform:uppercase;letter-spacing:.04em;"
    "white-space:nowrap;border-bottom-color:var(--border)}"
    "tr:last-child td{border-bottom:0}tr:hover td{background:var(--surface)}"
    ".num{text-align:right;font-variant-numeric:tabular-nums}"
    ".pill{display:inline-block;padding:0 .6em;border-radius:999px;font-size:.8em;font-weight:600;line-height:1.7;"
    "white-space:nowrap;color:var(--muted);background:var(--surface);border:1px solid var(--border)}"
    + "".join(f".p-{k}{{color:var(--{v});background:color-mix(in srgb,var(--{v}) 12%,transparent);"
              f"border-color:color-mix(in srgb,var(--{v}) 35%,transparent)}}"
              for k, v in (("ok", "busy"), ("warn", "idle"), ("bad", "bad"), ("info", "link")))
    + ".p-mute{opacity:.75}"
    ".dot{display:inline-block;width:.55em;height:.55em;border-radius:50%;background:var(--border);"
    "margin-right:.4em;vertical-align:.05em}.dot.ok{background:var(--busy)}.dot.warn{background:var(--idle)}"
    ".dim{color:var(--muted);font-size:.9em}.empty{color:var(--muted);margin:0}"
    ".stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:.75em;margin:0 0 1.1em}"
    ".stat{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:.7em 1em;"
    "box-shadow:var(--shadow)}"
    ".stat b{display:block;font-size:1.55em;font-weight:650;line-height:1.25;font-variant-numeric:tabular-nums}"
    ".stat span{color:var(--muted);font-size:.8em;text-transform:uppercase;letter-spacing:.04em}"
    ".stat.ok b{color:var(--busy)}.stat.warn b{color:var(--idle)}.stat.bad b{color:var(--bad)}"
    ".banner{border:1px solid color-mix(in srgb,var(--idle) 40%,transparent);"
    "background:color-mix(in srgb,var(--idle) 10%,transparent);border-radius:8px;padding:.6em .9em;margin:0 0 1.1em}"
)
THEME_JS = (
    '(function(){var k="ham_theme",r=document.documentElement,'
    'mq=window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)");'
    'function get(){try{var v=localStorage.getItem(k);if(v==="dark"||v==="light")return v}catch(e){}return null}'
    'function current(){var v=r.dataset.theme||get();return v==="dark"||v==="light"?v:(mq&&mq.matches?"dark":"light")}'
    'function apply(v){if(v)r.dataset.theme=v;else delete r.dataset.theme}'
    'function paint(){var b=document.getElementById("theme-toggle");if(!b)return;var d=current()==="dark";'
    'b.textContent=d?"Light mode":"Dark mode";b.setAttribute("aria-pressed",d?"true":"false");'
    'b.title=d?"Switch to light mode":"Switch to dark mode"}'
    'apply(get());'
    'document.addEventListener("DOMContentLoaded",function(){paint();var b=document.getElementById("theme-toggle");'
    'if(b)b.addEventListener("click",function(){var n=current()==="dark"?"light":"dark";'
    'try{localStorage.setItem(k,n)}catch(e){}apply(n);paint()})});'
    'if(mq&&mq.addEventListener)mq.addEventListener("change",paint);'
    'window.addEventListener("storage",function(e){if(e.key===k||e.key===null){apply(get());paint()}})})();'
)
THEME_SCRIPT = f"<script>{THEME_JS}</script>"
THEME_SCRIPT_HASH = base64.b64encode(hashlib.sha256(THEME_JS.encode()).digest()).decode("ascii")
THEME_TOGGLE = '<button type=button id=theme-toggle class=theme-toggle aria-pressed=false>Dark mode</button>'

# Sent with every answer: no page here is framed, sniffed, or told where the browser came from (a ?token= link).
SECURITY_HEADERS = (("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                    ("Referrer-Policy", "no-referrer"),
                    ("Content-Security-Policy", f"default-src 'none'; style-src 'unsafe-inline'; "
                                                f"script-src 'sha256-{THEME_SCRIPT_HASH}' "
                                                f"'sha256-{invites.PAGE_JS_HASH}'; "
                                                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"))

MAX_BODY = 1_000_000
MAX_PUSH = 2 * 1024 ** 3        # one push of commits to the hub's repository, with team.max_push_mb at 0
LOOPBACK = ("127.0.0.1", "::1", "localhost")
# The roles a task can have, as the status page's Models section lists them: the board's, then the rounds'.
MODEL_ROLES = ("worker", "board_reviewer", "steward", "scout", "intake", "orchestrator", "brainstormer", "architect",
               "analyst", "planner", "reviewer", "prover", "verifier", "writer", "final_auditor")
FINISHED_SHOWN = 10         # finished board tasks the status page lists in full; older ones fold away under them


def board_split(items, keep=FINISHED_SHOWN) -> tuple:
    """The board's rows as the status page shows them: every task still in play and the `keep` that finished last,
    in board order; then the older finished ones, newest first, which the page folds away so it stays short."""
    done = sorted((r for r in items if r.get("state") in board.SETTLED),
                  key=lambda r: (r.get("ended") or 0, r["id"]), reverse=True)
    old = {r["id"] for r in done[keep:]}
    return [r for r in items if r["id"] not in old], done[keep:]


class TooBig(HamError):
    """A request body over its limit: answered 413."""


def roots(hub) -> list:
    """The first commits of the project's history, so a member can check that their clone is a copy of it. They
    never change, so they are looked up once."""
    if getattr(hub, "_roots", None) is None:
        from .gitio import git
        hub._roots = git(hub.root, "rev-list", "--max-parents=0", board.MAIN, check=False).split()[:8]
    return hub._roots


def models_asked(cfg, role) -> dict:
    """What [models] asks for the role: {"models": {program: its name for the model}, "effort", "default": the entry
    for every role not named is the one that counts}. Empty names and no effort when it says nothing."""
    own = cfg.get(role)
    hint = own or cfg.get("default")
    hint = hint if isinstance(hint, dict) else {}
    names = {"claude" if k == "model" else k[:-len("_model")]: str(v) for k, v in hint.items()
             if v and (k == "model" or k.endswith("_model"))}
    return {"models": names, "effort": str(hint["effort"]) if hint.get("effort") else None,
            "default": bool(hint) and not own}


def models_now(hub, team, now) -> tuple:
    """The exact models that ran each role, as the agents' own programs reported them (Hub.node_models): by member,
    {node: {role: {model, program, effort, minutes}}}, and one row per role, with what [models] asks for."""
    cfg, said = hub.ws.cfg.get("models"), hub.node_models()
    cfg = cfg if isinstance(cfg, dict) else {}
    by = {n: {role: {**{k: r[k] for k in ("model", "program", "effort")}, "minutes": max(0, (now - r["t"]) // 60)}
              for role, r in sorted(said.get(n, {}).items())} for n in team["members"]}
    roles = dict.fromkeys([*MODEL_ROLES, *(r for r in cfg if r != "default"), *(r for m in by.values() for r in m)])
    return by, [{"role": role, "asked": models_asked(cfg, role),
                 "ran": sorted(({"node": n, **m[role]} for n, m in by.items() if role in m),
                               key=lambda r: (r["minutes"], r["node"]))} for role in roles]


def format_agents(programs, fallback=None) -> str:
    """Format a node's ordered known programs for display (e.g. 'agy, then claude'), or fallback when none."""
    progs = known_agents(programs)
    return ", then ".join(progs) if progs else (fallback or "")


def _is_online(a) -> bool:
    """Heard from within ONLINE_MINUTES, and not stopped on purpose since."""
    return (not a.get("stopped") and a["last_seen_minutes"] is not None
            and a["last_seen_minutes"] <= ONLINE_MINUTES)


def status_json(hub) -> dict:
    ws = hub.ws
    st, team, seen = ws.state(), hub.team(), hub.seen()
    now = hub.clock()
    # The roster keeps history; the dashboard shows agents whose keys still work, as the hub index does.
    active = {r.get("member") for r in hub.tokens().values() if not r.get("expires") or r["expires"] >= now}
    team = {**team, "members": {n: m for n, m in team["members"].items() if n in active}}
    models, model_rows = models_now(hub, team, now)
    presence = {n: hub.presence_view(n, seen.get(n)) for n in team["members"]}
    credit = {}
    for e in ws.record():
        if e.get("node"):
            c = credit.setdefault(e["node"], {"drafts": 0, "accepted": 0, "champions": 0})
            c["drafts"] += 1
            c["accepted"] += e["status"] == "accepted"
            c["champions"] += bool(e.get("champion"))
    return {"name": ws.cfg["problem"]["name"], "status": st["status"], "round": st["round"], "phase": st["phase"],
            "budget": engine.budget(ws, st), "calls": st["calls"], "champion": st.get("champion"),
            "baseline": st.get("baseline"),
            "note": " ".join(x for x in (st.get("halt_reason", ""), hub.push_error and
                                         f"The hub cannot push to the shared remote: {hub.push_error}",
                                         getattr(hub, "mirror_error", "") and
                                         f"The hub is not publishing to GitHub: {hub.mirror_error}") if x),
            "tasks": [{"id": t, "role": r["role"], "state": r["state"], "node": r.get("node"),
                       "minutes_left": max(0, (r["until"] - now) // 60) if r["state"] == "leased" else None}
                      for t, r in sorted(st.get("tasks", {}).items()) if "item" not in r],
            "members": {n: {"roles": m["roles"], "owner": m.get("owner") or n, "qualified": m.get("qualified", False),
                            "agent": m.get("agent"), "family": m.get("family"),
                            "agents": presence[n]["programs"],
                            "stopped": presence[n]["stopped"],
                            "last_seen_minutes": (now - presence[n]["heard"]) // 60 if presence[n]["heard"] else None,
                            "code": hub.code_view(n, seen, now), "models": models[n], **credit.get(n, {})}
                        for n, m in team["members"].items()},
            "roots": roots(hub),
            "board": board.rows(ws, board.load(ws)),
            "directions": list(ws.directions().values()), "ledger": len(ws.ledger()),
            "library": [{**e, "from": library.author(e), "trust": library.tier(e)}
                        for e in library.entries(ws) if e["status"] == "open" and e["id"] not in standing.withheld(ws)][-20:],
            "attempts": [{**{k: e.get(k) for k in ("round", "slot", "direction", "status", "gate_score", "node", "champion")},
                          **({"gate_score": render.stands(e)[1], "reduced": True}
                             if (e.get("ablation") or {}).get("adopted") else {})}
                         for e in ws.record()[-30:]],
            "loop": loop_line(ws),
            "cluster": hub.compute.panel() if compute.inventory_path(ws) else [],
            "code": {**selfupdate.status(hub), "floor": hub.code_floor_view()},
            "flaky": [{**r, "last_minutes": (now - r["last_t"]) // 60 if r.get("last_t") is not None else None}
                      for r in metrics.flaky_tests(ws.read_jsonl(ws.p("events.jsonl")))["tests"][:20]],
            "models": model_rows, **agents_now(hub, team, seen, now, models)}


def recent_events(ws, n=300, size=1 << 19) -> list:
    """The last `n` events of the run's log, read from its end: the log only grows."""
    try:
        with open(ws.p("events.jsonl"), "rb") as f:
            end = f.seek(0, 2)
            f.seek(max(0, end - size))
            lines = f.read().splitlines()[1 if end > size else 0:]     # the first may be cut in two
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def said_of(e) -> str | None:
    """An event in the hub log's words, without the log's own time (the page gives its own)."""
    line = log_line(e)
    return re.sub(r"^\d\d:\d\d:\d\d ", "", line) if line else None


def agents_now(hub, team, seen, now, models) -> dict:
    """What each agent is doing: the tasks it holds, with the latest note, tool calls and files its node reported,
    or, when it holds none, the last thing it did. And the run's recent events, as the hub's log says them."""
    ws, events = hub.ws, recent_events(hub.ws)
    tasks, live = board.load(ws)["tasks"], hub.live()
    taken, acts, said, last = {}, {}, {}, {}
    for e in events:
        n, k, t = e.get("node"), e.get("event"), e.get("task")
        if k == "leased":
            taken[(n, t)] = e.get("t")
        elif k == "agent_activity":
            acts[(n, t)] = e
        elif k == "progress":
            said[(n, t)] = e
        if n and k in ("submitted", "lease_released", "lease_expired", "task_failed", "task_asked"):
            last[n] = e
    ago = lambda t: (now - t) // 60 if isinstance(t, (int, float)) else None
    agents = []
    for name, m in team["members"].items():
        doing = []
        for tid, r in sorted(tasks.items()):
            if r.get("state") != "leased" or r.get("node") != name:
                continue
            beat, act, prog = live.get(tid) or {}, acts.get((name, tid)) or {}, said.get((name, tid)) or {}
            doing.append({"task": tid, "role": r.get("role"), "attempt": r.get("attempt"),
                          "model": beat.get("model") if beat.get("lease") == r.get("lease") else None,   # exact, or None
                          "title": (board.descriptor(ws, r["item"]) or {}).get("title", "") if r.get("item") else "",
                          "held_minutes": ago(taken.get((name, tid))),
                          "minutes_left": max(0, (r["until"] - now) // 60) if r.get("until") else None,
                          "note": prog.get("text") or beat.get("note") or "",
                          "note_minutes": ago(prog.get("t") or beat.get("t")),
                          "beat_minutes": ago(beat.get("t")),
                          "calls": act.get("calls", 0), "failed": act.get("failed", 0),
                          "recent": act.get("recent", []), "denied": act.get("denied", []),
                          "activity_minutes": ago(act.get("t")),
                          "files": (beat.get("files") or act.get("files") or [])[:10]})
        done = last.get(name)
        pres = hub.presence_view(name, seen.get(name))
        agents.append({"name": name, "agent": m.get("agent"), "agents": pres["programs"],
                       "stopped": pres["stopped"], "owner": m.get("owner") or name,
                       "last_seen_minutes": ago(pres["heard"]), "doing": doing, "code": hub.code_view(name, seen, now),
                       "models": models[name],
                       "last": said_of(done) if done else None, "last_minutes": ago((done or {}).get("t"))})
    feed = [{"minutes": ago(e.get("t")), "time": time.strftime("%H:%M:%S", time.localtime(e["t"])),
             "text": line}
            for e in reversed(events) if isinstance(e.get("t"), (int, float)) for line in [said_of(e)] if line][:40]
    return {"agents": agents, "feed": feed}


def loop_line(ws) -> str:
    """The run's R&D loop in one line, or "" when it has none."""
    from . import loop
    return loop.line(board.load(ws))


# What the status page adds to the shared look: section links, agent cards, the event feed.
STATUS_CSS = (
    "nav.jump{display:flex;flex-wrap:wrap;gap:.4em;margin:0 0 1.1em}"
    "nav.jump a{font-size:.85em;padding:.25em .8em;border-radius:999px;border:1px solid var(--border);"
    "background:var(--card);color:var(--fg)}nav.jump a:hover{background:var(--surface-hover);text-decoration:none}"
    "section{scroll-margin-top:1em}"
    ".agents{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:.8em}"
    ".agent{background:var(--surface);border:1px solid var(--border);border-left:4px solid var(--idle);"
    "border-radius:8px;padding:.7em .9em;min-width:0;overflow-wrap:anywhere}.agent.on{border-left-color:var(--busy)}"
    ".agent.off{border-left-color:var(--border);opacity:.8}"
    ".agent h3{margin:0 0 .45em;font-size:1em;display:flex;align-items:baseline;flex-wrap:wrap;gap:.2em .5em}"
    ".agent h3 .dim{font-weight:400}.agent>div{margin:.25em 0}.ttl{font-weight:600}"
    ".note{padding:.35em .6em;border-left:3px solid var(--accent);background:var(--note-bg);border-radius:0 6px 6px 0}"
    f".calls{{margin:.35em 0 0;padding:.4em .6em .4em 1.7em;font:12px/1.45 {MONO};background:var(--code-bg);"
    "border-radius:6px}"
    ".busy{color:var(--busy);font-weight:600}.idle{color:var(--idle);font-weight:600}.bad{color:var(--bad)}"
    ".feedbox{max-height:30em;overflow-y:auto}"
    f".feed td:first-child{{white-space:nowrap;color:var(--muted);font:12px/1.8 {MONO}}}"
    f".id{{font-family:{MONO};font-size:.88em;white-space:nowrap}}"
    ".clamp{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}"
    "details>summary{cursor:pointer;margin-top:.8em}"
)
ONLINE_MINUTES = 10         # a member heard from this recently shows as online


def esc(x) -> str:
    return html.escape(messages.terminal(x if x is not None else ""))


def ago(m, what="") -> str:
    """Minutes ago, in words: "just now", "5 min ago", "3 h ago", "2 d ago"; "" when never."""
    if m is None:
        return ""
    if m <= 0:
        return f"{what}just now"
    return f"{what}{m} min ago" if m < 60 else f"{what}{m // 60} h ago" if m < 1440 else f"{what}{m // 1440} d ago"


def tone(state) -> str:
    """The colour a state is shown in: ok, warn, bad, info, mute, or "" for none."""
    s = str(state or "")
    if s in ("completed", "done", "accepted", "confirmed", "verified", "online"):
        return "ok"
    if s in ("failed", "rejected", "offline", "expired"):
        return "bad"
    if s in ("leased", "checking", "running", "working"):
        return "info"
    if s == "input-required" or s.startswith(("rework", "waiting on", "deferred")):
        return "warn"
    return "mute" if s in ("canceled", "superseded", "withdrawn") else ""


def pill(state, stage="") -> str:
    """A state as a coloured label. `stage`: what the hub does with a handed-in change now (board.progress)."""
    if state is None or state == "":
        return ""
    t = {"overdue": "warn", "queued": "", "running": "info"}.get(stage, tone(state))
    return f"<span class='pill{' p-' + t if t else ''}'>{esc(state)}{': ' + esc(stage) if stage else ''}</span>"


def grid(items, cols, cls="") -> str:
    """A table. `cols` are (heading, cell) or (heading, cell, numeric): `cell` is a key of each item, shown escaped,
    or a function of the item giving its HTML."""
    num = lambda c: " class=num" if len(c) > 2 and c[2] else ""
    cell = lambda i, c: c[1](i) if callable(c[1]) else esc(i.get(c[1]))
    th = "".join(f"<th{num(c)}>{esc(c[0])}</th>" for c in cols)
    trs = "".join("<tr>" + "".join(f"<td{num(c)}>{cell(i, c)}</td>" for c in cols) + "</tr>" for i in items)
    return f"<div class=scroll><table{' class=' + cls if cls else ''}><tr>{th}</tr>{trs}</table></div>"


def section(sid, title, body, count=None) -> str:
    n = f"<span class=count>{esc(count)}</span>" if count is not None else ""
    return f"<section class=card id={sid}><div class=head><h2>{title}</h2>{n}</div>{body}</section>"


def board_counts(items) -> dict:
    """The board's tasks by where they stand, for the tiles at the top of the status page."""
    c = {"open": 0, "working": 0, "input": 0, "done": 0, "failed": 0}
    for r in items:
        s = str(r.get("state") or "")
        k = ("done" if s == "completed" else "failed" if s == "failed" else None if s == "canceled"
             else "working" if s in ("leased", "checking") else "input" if s == "input-required" else "open")
        if k:
            c[k] += 1
    return c


def status_html(hub) -> str:
    s = status_json(hub)
    champ = s["champion"] or {}
    rounds_on = s["status"] != "off"
    shown, older = board_split(s["board"])
    agents = sorted(s["agents"], key=lambda a: (not _is_online(a), not a["doing"], a["last_seen_minutes"] is None,
                                                 a["last_seen_minutes"] or 0))
    there = [a for a in agents if _is_online(a)]
    busy, n = sum(1 for a in there if a["doing"]), board_counts(s["board"])
    title = f"{esc(s['name'])}: round {s['round']}" if rounds_on else esc(s["name"])

    tiles = [(f"{busy}/{len(there)}", "agents working", "ok" if busy else ""),
             (n["open"], "open tasks", ""), (n["working"], "in progress", ""),
             (n["input"], "need input", "warn" if n["input"] else ""), (n["done"], "done", "")]
    if n["failed"]:
        tiles.append((n["failed"], "failed", "bad"))
    if rounds_on:
        tiles += [(f"{s['round']}/{s['budget']['rounds']}", f"round, {s['phase']}", ""),
                  (f"{s['calls']}/{s['budget']['calls']}", "agent calls", ""),
                  (champ.get("score") if champ.get("score") is not None else "none", "champion", "ok"),
                  (s["baseline"] if s["baseline"] is not None else "none", "baseline", ""),
                  (s["ledger"], "ledger entries", "")]
    stats = "<div class=stats>" + "".join(f"<div class='stat {c}'><b>{esc(v)}</b><span>{esc(label)}</span></div>"
                                          for v, label, c in tiles) + "</div>"

    sub = [code_line(s["code"])]
    stale = [(k, m["code"]["stale_why"]) for k, m in s["members"].items() if (m.get("code") or {}).get("stale")
             and _is_online(m)]
    if stale:
        sub.append("<p class=sub><span class=bad>Online members running stale code: "
                   + esc("; ".join(f"{k} ({why})" for k, why in stale)) + "</span></p>")
    if rounds_on:
        sub.append(f"<p class=sub>{esc(s['status'])}; champion from {esc(champ.get('source') or 'none yet')}"
                   + (f" by {esc(champ['node'])}" if champ.get("node") else "") + "</p>")
    if s["loop"]:
        sub.append(f"<p class=sub>{esc(s['loop'])}</p>")
    sub.append(f"<p class=sub>Updated {time.strftime('%H:%M:%S')}; the page refreshes every 10 seconds.</p>")

    cards = []
    cards.append(section("agents", "Agents now",
                         "<div class=agents>" + "".join(map(agent_card, agents)) + "</div>" if agents
                         else "<p class=empty>No members yet.</p>", f"{busy} working of {len(there)} online"))
    feed = "".join(f"<tr><td>{esc(f['time'])} <span class=dim>{esc(ago(f['minutes']))}</span></td>"
                   f"<td>{esc(f['text'])}</td></tr>" for f in s["feed"][:25])
    cards.append(section("feed", "What happened",
                         f"<div class=feedbox><table class=feed>{feed}</table></div>" if feed
                         else "<p class=empty>Nothing yet.</p>"))
    board_cols = [("task", lambda r: f"<span class=id>{esc(r['id'])}</span>"),
                  ("kind", lambda r: f"<span class=pill>{esc(r['kind'])}</span>" if r.get("kind") else ""),
                  ("state", lambda r: pill(r.get("state"), r.get("stage"))),
                  ("title", lambda r: esc(r.get("title"))
                   + (f"<div class=dim>{esc(r['flags'])}</div>" if r.get("flags") else "")),
                  ("agent", lambda r: f"<span class='dot ok'></span>{esc(r['holder'])}" if r.get("holder")
                   else esc(r.get("by"))),
                  ("try", "attempt", True)]
    board_body = (grid(shown, board_cols) if shown else "<p class=empty>No tasks on the board.</p>") + (
        f"<details><summary class=dim>{len(older)} older finished task{'s' * (len(older) != 1)}</summary>"
        + grid(older, board_cols) + "</details>" if older else "")
    cards.append(section("board", "Board", board_body, f"{len(s['board'])} tasks"))
    if s["flaky"]:
        cards.append(section("flaky", "Flaky tests", grid(s["flaky"], [
            ("test", lambda r: f"<code>{esc(r['test'])}</code>"),
            ("check", lambda r: esc(", ".join(r.get("checks") or []))),
            ("count", "count", True),
            ("last", lambda r: esc(ago(r.get("last_minutes")) or ""))]),
            len(s["flaky"])))
    if s["cluster"]:
        cards.append(section("cluster", "Compute cluster", grid(s["cluster"], [
            ("executor", lambda e: f"<b>{esc(e['executor'])}</b>"), ("host", "host"),
            ("online", lambda e: pill("online" if e.get("online") else "offline")), ("GPUs", "gpus"),
            ("load", "load", True), ("free RAM (GB)", "free_ram_gb", True), ("jobs", "jobs"),
            ("code", lambda e: f"<span class=id>{esc(e.get('code'))}</span>")]),
            f"{sum(1 for e in s['cluster'] if e.get('online'))} of {len(s['cluster'])} online"))
    if rounds_on or s["tasks"]:
        cards.append(section("rounds", "Round tasks in this phase", grid(s["tasks"], [
            ("task", lambda t: f"<span class=id>{esc(t['id'])}</span>"), ("role", "role"),
            ("state", lambda t: pill(t.get("state"))), ("node", "node"), ("minutes left", "minutes_left", True)])
            if s["tasks"] else "<p class=empty>None in this phase.</p>"))
    if rounds_on or s["attempts"]:
        cards.append(section("attempts", "Recent attempts", grid(reversed(s["attempts"]), [
            ("round", "round", True), ("slot", "slot"), ("direction", "direction"),
            ("status", lambda e: pill(e.get("status"))), ("gate score", "gate_score", True), ("node", "node"),
            ("", lambda e: ("<span class='pill p-ok'>champion</span>" if e.get("champion") else "")
             + (" <span class=pill>reduced</span>" if e.get("reduced") else ""))])
            if s["attempts"] else "<p class=empty>None yet.</p>"))
    if rounds_on or s["directions"]:
        cards.append(section("directions", "Directions", grid(s["directions"], [
            ("id", lambda d: f"<span class=id>{esc(d.get('id'))}</span>"), ("status", lambda d: pill(d.get("status"))),
            ("title", "title"), ("claim", "claim"), ("source", "source")])
            if s["directions"] else "<p class=empty>None yet.</p>", len(s["directions"])))
    members = [{"name": k, **m, "roles": ", ".join(m["roles"])} for k, m in s["members"].items()]
    online = _is_online
    cards.append(section("members", "Members", grid(members, [
        ("node", lambda m: f"<span class='dot{' ok' if online(m) else ''}'></span><b>{esc(m['name'])}</b>"),
        ("owner", "owner"), ("roles", "roles"), ("agent", lambda m: esc(format_agents(m["agents"], m["agent"]))), ("model family", "family"),
        ("last seen", lambda m: esc(ago(m["last_seen_minutes"]) or "never")),
        ("qualified", lambda m: "yes" if m.get("qualified") else "<span class=dim>no</span>"),
        ("code", lambda m: member_code(m.get("code"))),
        ("drafts", "drafts", True), ("accepted", "accepted", True), ("champions", "champions", True)]),
        f"{sum(map(online, members))} online of {len(members)}"))
    cards.append(section("models", "Models", grid(s["models"], [
        ("role", lambda r: f"<b>{esc(r['role'])}</b>"), ("asked for in [models]", lambda r: asked_cell(r["asked"])),
        ("exact model that last ran it", lambda r: ran_cell(r["ran"]))])))
    cards.append(section("library", "Library", grid(reversed(s["library"]), [
        ("id", lambda e: f"<span class=id>{esc(e.get('id'))}</span>"), ("from", "from"),
        ("trust", lambda e: pill(e.get("trust"))), ("kind", lambda e: f"<span class=pill>{esc(e.get('kind'))}</span>"),
        ("entry", lambda e: f"<div class=ttl>{esc(e.get('title'))}</div>"
                            f"<div class='dim clamp'>{esc(e.get('summary'))}</div>")])
        if s["library"] else "<p class=empty>Nothing shared yet.</p>", len(s["library"])))
    nav = "<nav class=jump>" + "".join(f"<a href=#{sid}>{label}</a>" for sid, label in re.findall(
        r"<section class=card id=(\w+)><div class=head><h2>([^<]*)</h2>", "".join(cards))) + "</nav>"

    return "".join([
        "<!doctype html><meta charset=utf-8><meta name=color-scheme content='light dark'>"
        "<meta name=viewport content='width=device-width,initial-scale=1'><meta http-equiv=refresh content=10>",
        f"<title>{title}</title>",
        f"<style>{THEME_CSS}{STATUS_CSS}</style>",
        THEME_SCRIPT,
        f"<header class=top><div><h1>{esc(s['name'])}</h1>{''.join(sub)}</div>{THEME_TOGGLE}</header>",
        f"<div class=banner>{esc(s['note'])}</div>" if s["note"] else "",
        stats, nav, *cards])


def code_line(c) -> str:
    """Which commit of Hamstercule the hub runs, and, on the run that develops it, whether landed work reaches it."""
    out = [f"<p class=sub>Hub code <b class=id>{esc((c.get('commit') or '')[:10] or 'not a git clone')}</b> "
           f"<span class=dim>({esc(c.get('dir'))})</span>"]
    if c.get("follows"):
        out.append(" follows ham/main" + (f"; restarts onto {esc(c['ready'][:10])} once no check is running"
                                          if c.get("ready") else ""))
    elif c.get("ready"):
        out.append(f"; its clone was moved to {esc(c['ready'][:10])}, and it restarts onto that once no check "
                   "is running")
    failed = c.get("failed")
    if failed:
        out.append(f". <span class=bad>Could not take {esc(failed['commit'][:10])}, so it keeps running "
                   f"{esc((c.get('commit') or '')[:10])}: {esc(failed.get('why'))}</span>")
    out.append("</p>")
    floor = c.get("floor")
    if floor:
        out.append(f"<p class=sub>Code floor <b class=id>{esc((floor.get('commit') or 'unknown')[:10])}</b>"
                   + (" (the hub's code)" if floor.get("set") == "hub" else "")
                   + ": nodes on older code take no new task (<span class=id>ham hub require-code off</span> lifts it)</p>")
    return "".join(out)


def code_warnings(c) -> list:
    """What is wrong with the code a member runs, in a few words each: stale, draining, dirty, update failed."""
    c, out = c or {}, []
    if c.get("stale"):
        out.append("stale")
    if c.get("draining"):
        out.append("draining")
    if c.get("unmovable"):
        out.append(f"dirty: {c['unmovable']}")
    f = c.get("failed")
    if isinstance(f, dict):
        out.append(f"update failed {str(f.get('commit') or '?')[:10]}: {f.get('why') or ''}")
    return out


def member_code(c) -> str:
    """The Members table's code column: the short sha a member reported, or unknown, with what is wrong with it."""
    c = c or {}
    out = f"<span class=id>{esc(c.get('short') or 'unknown')}</span>"
    for w in code_warnings(c):
        title = c.get("stale_why") if w == "stale" else w
        out += f" <span class='pill p-warn' title='{esc(title)}'>{esc(w if len(w) <= 80 else w[:79] + '…')}</span>"
    return out


def asked_cell(a) -> str:
    """The Models table: what [models] asks for a role, each program's name for it, or that it is their default."""
    names = "; ".join(f"{program}: {name}" for program, name in a["models"].items()) or "the program's default"
    return esc(names + (f"; effort {a['effort']}" if a["effort"] else "")) + (
        " <span class=dim>(from default)</span>" if a["default"] else "")


def ran_cell(ran) -> str:
    """The Models table: each exact model that last ran a role, with the agents it ran it for, the latest first."""
    by = {}
    for r in ran:
        about = ", ".join(x for x in (r["program"], r["effort"] and f"effort {r['effort']}", ago(r["minutes"])) if x)
        by.setdefault(r["model"], []).append(f"{esc(r['node'])} <span class=dim>({esc(about)})</span>")
    return "".join(f"<div><span class=id>{esc(model)}</span> {', '.join(who)}</div>" for model, who in by.items()) \
        or "<span class=dim>not reported</span>"


def agent_card(a) -> str:
    """One agent on the status page: what it holds and what its node last said about it, or its status."""
    programs = format_agents(a.get("agents"), a.get("agent"))
    said = ", ".join(x for x in (programs, ago(a["last_seen_minutes"], "seen ") or "never seen") if x)
    c = a.get("code") or {}
    badge = next((w for w in ("stale", "draining") if c.get(w)), "update failed" if c.get("failed") else "")
    badge = (f" <span class='pill p-warn' title='{esc(c.get('stale_why') or '; '.join(code_warnings(c)))}'>"
             f"{esc(badge)} code</span>") if badge else ""
    there = _is_online(a)
    cls = " off" if not there else " on" if a["doing"] else ""
    out = [f"<div class='agent{cls}'><h3>{esc(a['name'])} <span class=dim>{esc(said)}</span>"
           f"{badge}</h3>"]
    if not there:
        out.append(f"<div><span class='pill p-mute'>{'stopped' if a.get('stopped') else 'offline'}</span> <span class=dim>"
                   + esc(ago(a["last_seen_minutes"], "last seen ") or "never seen") + "</span></div>")
    for d in a["doing"]:
        out.append(f"<div><span class='pill {'p-info' if there else 'p-mute'}'>{'working' if there else 'holds'}</span> <span class=id>{esc(d['task'])}</span> "
                   f"<span class=dim>{esc(d['role'])}"
                   + (f", try {esc(d['attempt'])}" if (d.get("attempt") or 1) > 1 else "") + "</span></div>")
        if d["model"]:
            out.append(f"<div class=dim>model: <span class=id>{esc(d['model'])}</span></div>")
        if d["title"]:
            out.append(f"<div class=ttl>{esc(d['title'])}</div>")
        out.append("<div class=dim>" + ", ".join(x for x in (
            d["held_minutes"] is not None and f"for {d['held_minutes']} min",
            d["minutes_left"] is not None and f"{d['minutes_left']} min left on its lease",
            d["beat_minutes"] is not None and f"last heartbeat {ago(d['beat_minutes'])}") if x) + "</div>")
        if d["note"]:
            out.append(f"<div class=note>{esc(d['note'])} <span class=dim>{esc(ago(d['note_minutes']))}</span></div>")
        if d["recent"]:
            out.append(f"<div class=dim>{esc(d['calls'])} tool calls"
                       + (f", <span class=bad>{esc(d['failed'])} failed</span>" if d["failed"] else "")
                       + f"; latest {esc(ago(d['activity_minutes']))}:</div><ul class=calls>"
                       + "".join(f"<li>{esc(c)}</li>" for c in d["recent"]) + "</ul>")
        if d["denied"]:
            out.append("<div class=bad>refused: " + esc("; ".join(d["denied"])) + "</div>")
        if d["files"]:
            out.append("<div class=dim>files: " + esc(", ".join(d["files"])) + "</div>")
    if not a["doing"]:
        if there:
            out.append("<div><span class='pill p-warn'>idle</span> <span class=dim>waiting for a task it can take</span></div>")
        if a["last"]:
            out.append(f"<div class=dim>last: {esc(a['last'])} ({esc(ago(a['last_minutes']))})</div>")
    if not a["doing"] or not all(d["model"] for d in a["doing"]):       # else its tasks' own models say it
        out.append("<div class=dim>" + ("latest models: " + ", ".join(
            f"{esc(role)} <span class=id>{esc(r['model'])}</span>" for role, r in a["models"].items())
            if a["models"] else "model: not reported") + "</div>")
    return "".join(out) + "</div>"


TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_.~-]{1,256}")


def number(q, key, default, cast=int, lo=None, hi=None):
    """A query value as a finite number, clamped to [lo, hi]; a bad one is the caller's error, not a hung thread
    (`wait=nan` never reaches a deadline) or a dropped connection."""
    raw = q.get(key, [None])[0]
    try:
        v = cast(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        raise HamError(f"{key}={raw!r} is not a number") from None
    if isinstance(v, float) and not math.isfinite(v):
        raise HamError(f"{key}={raw!r} is not a number")
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def make_handler(hub):
    busy, busy_lock = {}, threading.Lock()      # {member: requests being answered}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 120           # a silent or idle connection gives its thread back; long polls wait at most 55 s

        def log_message(self, *a):
            pass

        def end_headers(self):
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)
            super().end_headers()

        def reply(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else \
                json.dumps(body).encode()
            self.send_response(code)
            unread = self.command == "POST" and not getattr(self, "_read", False) and (
                self.chunked() or self.headers.get("Content-Length", "0").strip() not in ("", "0"))
            if code >= 400 or unread:       # a body left unread is never parsed as the next request on this
                self.close_connection = True    # connection: `tailscale serve` sends other agents' requests on it
                self.send_header("Connection", "close")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def caller_login(self) -> str:
            """Who Tailscale says is calling: set by `tailscale serve`, which strips any copy a client sends. Only
            believed when the hub was told it sits behind `tailscale serve` (`--trust-tailscale-headers`, or
            team.trust_tailscale_headers), and only from Tailscale itself: any program on the machine can reach a
            loopback port and send the header, so on Linux the connection must come from tailscaled's user
            (peers.from_tailscale)."""
            if not hub.trust_identity:
                return ""
            login = self.headers.get("Tailscale-User-Login", "").strip()
            if login and getattr(self, "_proxied", None) is None:      # one look per connection
                self._proxied = peers.from_tailscale(self.client_address, self.server.server_address)
            return login if login and self._proxied else ""

        def from_internet(self) -> bool:
            """A request Tailscale Funnel brought in from the public internet: never served. Serve marks them."""
            return bool(self.headers.get("Tailscale-Funnel-Request"))

        def node(self):
            """The member this request speaks for, or None after answering 401."""
            if self.from_internet():
                self.reply(403, {"error": "this hub is not served on the public internet"})
                return None
            auth = self.headers.get("Authorization", "")
            member, why = hub.token_member(auth[7:] if auth.startswith("Bearer ") else "")
            login = self.caller_login()
            if member and login and (hub.login_of(member) or "").lower() not in ("", login.lower()):  # a key carried to another
                member, why = None, (f"this agent's key belongs to {hub.login_of(member)}, and the caller is "  # person
                                     f"{login}: each person logs their own agents in")
            if member is not None and not self.hold(member):
                return None
            if member is None:                  # the body, if any, is left unread: never parse it as a request
                data = json.dumps({"error": why}).encode()
                self.close_connection = True
                self.send_response(401)
                self.send_header("WWW-Authenticate", "Bearer")
                self.send_header("Connection", "close")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            return member

        def hold(self, member) -> bool:
            """Count this request against its agent's `team.max_requests` open at once, until it is answered
            (handle_one_request lets go). Over it: 429, so that one agent cannot take every thread of the hub."""
            limit = hub.cfg("max_requests")
            with busy_lock:
                if limit and busy.get(member, 0) >= limit:
                    refused = True
                else:
                    busy[member] = busy.get(member, 0) + 1
                    self._held = member
                    refused = False
            if refused:
                self.close_connection = True
                self.reply(429, {"error": f"{member} has {limit} requests open at the hub already "
                                          "(team.max_requests): wait for one to finish"})
            return not refused

        def handle_one_request(self):
            self._held, self._read = None, False
            try:
                super().handle_one_request()
            finally:
                if self._held is not None:
                    with busy_lock:
                        busy[self._held] -= 1
                        if busy[self._held] <= 0:
                            del busy[self._held]
                    self._held = None

        def api(self):
            """The API path, whatever prefix a reverse proxy mounted the hub under; None for the status page."""
            path = urlparse(self.path).path
            for mark in (r"/v1/", r"/mcp(?=/|$)", r"/git/"):     # /mcp whole: a run may be called /mcp-tools
                m = re.search(mark, path)
                if m:
                    return path[m.start():]
            return None

        def page(self, url):
            """The status page: for members, unless the run's config makes it public. A browser signs in once by
            opening the page with ?token=…; the token then lives in a cookie, not in the address."""
            if self.from_internet():
                return self.reply(403, "not on the public internet", "text/plain; charset=utf-8")
            given = parse_qs(url.query).get("token", [""])[0]
            cookie = dict(p.strip().split("=", 1) for p in self.headers.get("Cookie", "").split(";") if "=" in p)
            auth = self.headers.get("Authorization", "")
            token = given or (auth[7:] if auth.startswith("Bearer ") else "") or cookie.get("ham_token", "")
            member, login = hub.token_member(token)[0], self.caller_login()
            if member and login and (hub.login_of(member) or "").lower() not in ("", login.lower()):  # carried to another person
                member = None
            if not (hub.cfg("public_status") or member or hub.admits(login)[0]):
                return self.reply(401, "<!doctype html><meta charset=utf-8><meta name=color-scheme content='light dark'>"
                                       "<meta name=viewport content='width=device-width,initial-scale=1'>"
                                       f"<title>Hamstercule</title><style>{THEME_CSS}body{{max-width:720px}}</style>"
                                       f"{THEME_SCRIPT}<header class=top><h1>Hamstercule</h1>{THEME_TOGGLE}</header>"
                                       "<div class=card><p>This page is for members of the run. "
                                       "Open it once as <code>…/?token=YOUR_TOKEN</code>.</p></div>",
                                  "text/html; charset=utf-8")
            if given and member and TOKEN_SHAPE.fullmatch(given):
                here = "/" + url.path.lstrip("/\\")   # never //host or /\host: a browser goes to another site
                mount = here.rstrip("/") if re.fullmatch(r"[A-Za-z0-9_.~/-]+", here) else ""
                https = (self.headers.get("X-Forwarded-Proto", "").lower() == "https"
                         or str((hub.team() or {}).get("url") or "").startswith("https://"))
                self.send_response(303)        # the cookie stays with this run's path, and off plain http
                self.send_header("Set-Cookie", f"ham_token={given}; HttpOnly; SameSite=Strict; Path={mount or '/'}"
                                               + ("; Secure" if https else ""))
                self.send_header("Location", here)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self.reply(200, status_html(hub), "text/html; charset=utf-8")

        def chunked(self) -> bool:
            return "chunked" in self.headers.get("Transfer-Encoding", "").lower()

        def line(self) -> bytes:
            """One line of a chunked body's framing. A line cut off, or longer than any honest one, ends the
            request: it is never taken for a zero."""
            got = self.rfile.readline(8192)
            if not got.endswith(b"\n"):
                raise HamError("the request ended in the middle of its body")
            return got

        def body_file(self, limit, what="a push"):
            """The request body in a temporary file: by length, or in chunks, as git sends a large push."""
            out = tempfile.TemporaryFile()
            n, self._read = 0, True                 # read whole, or the connection is closed below
            try:
                if self.chunked():
                    while True:
                        head = self.line().split(b";")[0].strip()
                        if not re.fullmatch(rb"[0-9A-Fa-f]{1,15}", head):    # no sign, no empty size: a negative
                            raise HamError("a chunk's size is not a hex number")    # one would undercount the body
                        size = int(head, 16)
                        if size == 0:
                            while self.line().strip():      # trailers, up to the blank line
                                pass
                            break
                        n += size
                        if n > limit:
                            raise TooBig(f"{what} is at most {limit // 1024 ** 2 or 1} MB")
                        while size > 0:                 # in pieces: a chunk may claim to be gigabytes
                            piece = self.rfile.read(min(size, 1 << 16))
                            if not piece:
                                raise HamError("the request ended in the middle of a chunk")
                            out.write(piece)
                            size -= len(piece)
                        if self.line().strip():
                            raise HamError("a chunk is longer than its size says")
                else:
                    left = int(self.headers.get("Content-Length") or 0)
                    if left < 0:
                        raise HamError("Content-Length is not a size")
                    if left > limit:
                        raise TooBig(f"{what} is at most {limit // 1024 ** 2 or 1} MB")
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 16))
                        if not chunk:
                            raise HamError("the request ended before its Content-Length")
                        out.write(chunk)
                        left -= len(chunk)
                        n += len(chunk)
                out.seek(0)
                return out, n
            except BaseException:
                self.close_connection = True        # where the next request would start is unknown now
                out.close()
                raise

        def body(self, limit) -> bytes:
            """A request body of at most `limit` bytes, sent by length or in chunks. An over-long one by length is
            read a little way, so the sender sees the answer, not a reset; beyond that the connection is dropped."""
            self._read = True
            if self.chunked():
                f, _ = self.body_file(limit, "a request")
                with f:
                    return f.read()
            size = int(self.headers.get("Content-Length") or 0)
            if size < 0:
                raise HamError("Content-Length is not a size")
            if size > limit:
                left = size if size <= 8 * MAX_BODY else 0
                while left > 0:
                    left -= len(self.rfile.read(min(left, 65536)) or b"x" * left)
                self.close_connection = True
                raise TooBig(f"a request is at most {limit} bytes")
            return self.rfile.read(size)

        def git(self, node):
            """The run's repository, to members over the same address and key as everything else: clone and fetch
            it, and push to it, where its guard lets each agent write only its own submissions."""
            path = (self.api() or "")[len("/git"):]
            if not path.startswith(f"/{CODE}/") or ".." in path:
                return self.reply(404, {"error": "not found"})
            root = hub.ws.p("local", "git")
            if not (root / CODE / "HEAD").exists():
                return self.reply(404, {"error": "this hub does not serve its code: clone it from the project's remote"})
            body, n = self.body_file(hub.cfg("max_push_mb") * 1024 * 1024 or MAX_PUSH) if self.command == "POST" \
                else (None, 0)
            p, done = None, False
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_PROJECT_ROOT": str(root),
                   "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path, "QUERY_STRING": urlparse(self.path).query,
                   "REQUEST_METHOD": self.command, "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                   "CONTENT_LENGTH": str(n), "REMOTE_USER": node, "REMOTE_ADDR": self.client_address[0],
                   "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""), "HOME": str(root),
                   "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", "")}
            try:
                p = subprocess.Popen(["git", "http-backend"], stdin=body or subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env)
                status, headers = 200, []
                while True:                                 # the CGI's headers, then its body, streamed through
                    line = p.stdout.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                    k, _, v = line.decode("latin-1").rstrip("\r\n").partition(":")
                    if k.lower() == "status":
                        status = int(v.strip().split()[0])
                    else:
                        headers.append((k, v.strip()))
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                shutil.copyfileobj(p.stdout, self.wfile, 1 << 16)
                done = True
            finally:                # a caller gone or timed out mid-way: the backend is ended, not left running
                if p:
                    p.stdout.close()
                    try:
                        p.wait(timeout=600 if done else 5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                if body:
                    body.close()

        def cross_site(self) -> bool:
            """A browser page from somewhere else calling in. Agents send no Origin; pages always do."""
            origin = self.headers.get("Origin")
            return bool(origin) and urlparse(origin).netloc != self.headers.get("Host")

        def do_GET(self):
            url, api = urlparse(self.path), self.api()
            try:
                if api is None and JOIN_PATH.fullmatch(url.path):  # no secret in it: the password is the joiner's
                    return self.join_sh()
                if api is None and INVITE_PATH.fullmatch(url.path):     # nor here: a link's code stays in the browser
                    return self.invite_page()
                if api is None:
                    return self.page(url)
                if api.startswith("/mcp"):
                    self.send_response(405)             # this server answers POST only: no stream to listen to
                    self.send_header("Allow", "POST")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                node = self.node()
                if node is None:
                    return
                if api.startswith("/git/"):
                    return self.git(node)
                if api == "/v1/published":       # long-poll: returns once generation `gen` can be fetched
                    q = parse_qs(url.query)
                    want, wait = number(q, "gen", 0), number(q, "wait", 25.0, float, 0, 55)
                    with hub.published:
                        if hub.published_gen < want:
                            hub.published.wait_for(lambda: hub.published_gen >= want, timeout=wait)
                        return self.reply(200, {"published": hub.published_gen})
                if api == "/v1/status":
                    return self.reply(200, status_json(hub))
                if api == "/v1/compute/status":
                    return self.reply(200, hub.compute.status())
                m = re.fullmatch(r"/v1/compute/jobs/(J[0-9a-f]{12})(/log)?", api)
                if m:
                    job = hub.compute.get(m.group(1))
                    if job is None:
                        return self.reply(404, {"error": "no such job"})
                    if m.group(2):
                        return self.reply(200, hub.compute.log(job["id"], number(parse_qs(url.query), "since", 0)),
                                          "application/octet-stream")
                    return self.reply(200, job)
                if api == "/v1/events":          # the stream: returns the moment something concerns the caller
                    q = parse_qs(url.query)
                    since, wait = number(q, "since", -1), number(q, "wait", 25.0, float, 0, 55)
                    kinds = set(q["kinds"][0].split(",")) if q.get("kinds") else None
                    deadline, scanned = time.time() + wait, since
                    while True:                         # each wake looks only at what was added since the last one:
                        out = hub.stream(node, scanned, kinds, q.get("all", ["0"])[0] == "1")   # nothing before
                        left = deadline - time.time()                                         # it concerned the caller
                        if out["events"] or since < 0 or left <= 0:
                            return self.reply(200, out)
                        scanned = out["next"]
                        with hub.changed:               # woken by the hub; the short wait hears other processes too
                            hub.changed.wait(min(1.0, left))
                if api == "/v1/recall":
                    q = parse_qs(url.query)
                    n, hid = number(q, "n", 10, int, 1, 50), standing.kept_from(hub, node)
                    found = [f for f in library.recall(
                        hub.ws, q.get("q", [""])[0], q.get("kind", [None])[0], q.get("where", [None])[0],
                        n + len(hid)) if f["id"] not in hid][:n]
                    return self.reply(200, {"found": found})
                if api.startswith("/v1/library/"):
                    e = library.get(hub.ws, api.rsplit("/", 1)[1])
                    if e["id"] in standing.kept_from(hub, node):
                        return self.reply(403, {"error": f"{e['id']} is a newcomer's: it is not shown to a member who "
                                                         "holds a planning task until the run's owner has vouched for "
                                                         "them or confirmed it. Plan without it"})
                    return self.reply(200, {**e, "text": library.body(hub.ws, e["id"])})
                if api == "/v1/library":
                    hid = standing.kept_from(hub, node)
                    return self.reply(200, {"entries": [e for e in library.entries(hub.ws) if e["id"] not in hid]})
                if api.startswith("/v1/blob/"):
                    try:                        # streamed: an attachment may be as large as a submitted file
                        f = library.blob_path(hub.ws, api.rsplit("/", 1)[1]).open("rb")
                    except FileNotFoundError:
                        return self.reply(404, {"error": "no such attachment"})
                    with f:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                        self.end_headers()
                        return shutil.copyfileobj(f, self.wfile, 1 << 16)
                if api == "/v1/code":           # the code this hub runs, as a git bundle, for any member to move to
                    if not hub.code_offer():
                        return self.reply(404, {"error": "this hub gives no code"})
                    with hub.follow.bundle_path().open("rb") as f:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                        self.end_headers()
                        return shutil.copyfileobj(f, self.wfile, 1 << 16)
                if api == "/v1/notes":
                    q = parse_qs(url.query)
                    return self.reply(200, hub.notes(node, q.get("task", [""])[0], number(q, "since", 0)))
                if api == "/v1/feed":
                    return self.reply(200, hub.feed(node, parse_qs(url.query).get("task", [""])[0]))
                if api == "/v1/tasks":           # long-poll: returns as soon as anything changes on the hub
                    hub.polled(node)
                    q = parse_qs(url.query)
                    seen, wait = number(q, "since", -1), number(q, "wait", 25.0, float, 0, 55)
                    with hub.changed:
                        if hub.version == seen:
                            hub.changed.wait(wait)
                        version = hub.version
                    turn, now = hub.snapshot(), hub.clock()  # one shared read per change, for every waiter
                    mine = hub.owner(turn.team, node)       # open means a `want` would be granted it: the tests
                    full = sum(1 for r in turn.tasks.values() if r["state"] == "leased"    # on_want applies, or an
                               and hub.owner(turn.team, r["node"]) == mine) >= hub.cfg("max_leases")   # idle node
                    return self.reply(200, {                                                # asks in a loop
                        "version": version, "status": turn.status(),
                        "open": [] if full else [t for t, r in turn.tasks.items() if r["state"] == "open"
                                                 and turn.open(r) and hub.eligible(turn.rounds, turn.team, node, t, r, now)
                                                 and not hub.clashes(turn, r)],
                        "mine": [t for t, r in turn.tasks.items() if r["state"] == "leased" and r["node"] == node],
                        **hub.code_reply()})
                self.reply(404, {"error": "not found"})
            except HamError as e:
                self.reply(400, {"error": str(e)})
            except Exception as e:      # noqa: BLE001  answer, so the caller sees an error and not a hang-up
                self.server_error(e)

        def do_DELETE(self):
            """Nothing here is deleted over HTTP. An MCP client ending its session is told so, as MCP allows."""
            self.close_connection = True            # any body it sent is left unread
            self.send_response(405)
            self.send_header("Allow", "POST" if (self.api() or "").startswith("/mcp") else "GET, POST")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def own_address(self) -> str:
            """The hub's address to print for a joiner: the run's remembered one, else the Host this request came to.
            Empty when it is not plainly an address."""
            base = ((hub.team() or {}).get("url") or f"http://{self.headers.get('Host', '')}").rstrip("/")
            return base if SAFE_BASE.fullmatch(base) else ""

        def invite_page(self):
            """The page an invite link opens: how to join. It reads no link and changes nothing."""
            if self.from_internet():
                return self.reply(403, "not on the public internet", "text/plain; charset=utf-8")
            base = self.own_address()
            if not base:
                return self.reply(400, "this hub does not know its own address: its owner sets it with "
                                       "`ham hub link --people N --url ADDRESS`\n", "text/plain; charset=utf-8")
            return self.reply(200, invites.page(base, self.caller_login()), "text/html; charset=utf-8")

        def join_sh(self):
            """The script behind the one line a person pastes to join. The hub's address goes into a shell line,
            so it must be one: the run's remembered address, else the Host this request came to, checked."""
            if self.from_internet():
                return self.reply(403, "not on the public internet", "text/plain; charset=utf-8")
            base = self.own_address()
            if not base:
                return self.reply(400, "echo 'this hub does not know its own address: its owner sets it with "
                                       "`ham hub password --url ADDRESS` or `ham hub invite --url ADDRESS`' >&2; "
                                       "exit 1\n", "text/x-shellscript; charset=utf-8")
            return self.reply(200, JOIN_SH.format(url=base, quoted=shlex.quote(base), install=INSTALL_SH),
                              "text/x-shellscript; charset=utf-8")

        def server_error(self, e):
            traceback.print_exc()                   # the hub's log has the detail; the caller is not shown its insides
            try:
                self.reply(500, {"error": "the hub failed on this request; its log says why"})
            except OSError:
                self.close_connection = True

        def do_POST(self):
            try:
                if self.cross_site():
                    return self.reply(403, {"error": "cross-origin requests are not accepted"})
                api = self.api() or ""
                if int(self.headers.get("Content-Length") or 0) < 0:
                    self.close_connection = True
                    return self.reply(400, {"error": "Content-Length is not a size"})
                if api == "/v1/login":                      # the one request without a key: it is how one is got
                    if self.from_internet():
                        return self.reply(403, {"error": "this hub is not served on the public internet"})
                    if hub.trust_identity and not self.caller_login() and not hub.cfg("allow_unverified"):
                        return self.reply(403, {"error": "log in through the hub's Tailscale address, as a Tailscale "
                                                         "user: that is how the hub knows whose agent this is. A "
                                                         "machine with no Tailscale user gets a key from the hub's "
                                                         "owner instead (`ham hub key <person>`)"})
                    try:
                        body = json.loads(self.body(4096) or b"{}")
                    except TooBig:
                        return self.reply(413, {"error": "a login is a few fields"})
                    if not isinstance(body, dict):
                        return self.reply(400, {"error": "a login is a JSON object"})
                    try:
                        got = invites.login(hub, body.get("password"), body.get("name"), body.get("owner"),
                                            body.get("roles"), login=self.caller_login(), invite=body.get("invite"),
                                            caller=self.client_address[0])
                    except HamError as e:
                        return self.reply(403, {"error": str(e)})
                    return self.reply(200, got)
                node = self.node()              # before a byte of the body is read
                if node is None:
                    self.close_connection = True
                    return
                if api.startswith("/git/"):
                    return self.git(node)
                if api == "/v1/token":                  # a standing node renews its key before it runs out
                    auth = self.headers.get("Authorization", "")
                    self.body(4096)                     # its `{}`, read so the connection can carry the next one
                    try:
                        return self.reply(200, hub.renew(auth[7:] if auth.startswith("Bearer ") else ""))
                    except HamError as e:
                        return self.reply(401, {"error": str(e)})
                if api == "/v1/blob":                   # as large as a submitted file: streamed to disk, not memory
                    owner, quota = hub.owner(hub.team(), node), hub.cfg("blob_quota_mb") * 1024 * 1024
                    if quota and library.used(hub.ws, owner) >= quota:       # full: not a byte read
                        self.close_connection = True
                        return self.reply(413, {"error": f"{owner}'s attachments already take what team."
                                                         "blob_quota_mb allows on the hub"})
                    f, n = self.body_file(hub.cfg("max_file_mb") * 1024 * 1024, "an attachment")
                    with f:
                        sha = library.put_blob(hub.ws, f)
                    try:
                        with hub.ws.lock():
                            library.charge(hub.ws, sha, owner, n, quota, hub.clock())
                    except HamError as e:
                        return self.reply(413, {"error": str(e)})
                    return self.reply(200, {"sha256": sha, "bytes": n})
                raw = self.body(MAX_BODY)
                raw = raw or b"{}"
                if api.startswith("/mcp"):
                    try:
                        req = json.loads(raw)
                    except ValueError:
                        return self.reply(400, mcp._err(None, -32700, "the body is not JSON"))
                    status, body = mcp.dispatch(hub, node, req, dict(self.headers))
                    if body is None:
                        self.send_response(status)
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                    return self.reply(status, body)
                if api.startswith("/v1/compute/"):
                    try:
                        return self.reply(*hub.on_compute(node, api, raw))
                    except HamError as e:
                        return self.reply(400, {"error": str(e)})
                if api == "/v1/task/scope":
                    body = json.loads(raw)
                    if not isinstance(body, dict):
                        return self.reply(400, {"error": "a scope change is a JSON object"})
                    tid = body.get("task")
                    if not isinstance(tid, str) or not tid:
                        return self.reply(400, {"error": "task: a task id is required"})
                    with hub.ws.lock():
                        st = board.load(hub.ws)
                        old, new = board.set_scope(hub.ws, st, tid, body.get("scope"), by=node, now=hub.clock())
                        board.save(hub.ws, st)
                    if hub.deferred:
                        hub.stale.set()
                        with hub.changed:
                            hub.version += 1
                            hub.changed.notify_all()
                    else:
                        hub.handle([])
                    return self.reply(200, {"ok": True, "task": tid, "old": old, "scope": new})
                if api != "/v1/envelope":
                    return self.reply(404, {"error": "not found"})
                env = json.loads(raw)
                if not isinstance(env, dict):
                    return self.reply(400, {"error": "an envelope is a JSON object"})
                env["node"] = node               # the token, not the body, says who is speaking
                body = env.get("body")
                if env.get("type") == "post" and isinstance(body, dict) and not body.get("wide_scope") \
                        and isinstance(body.get("scope"), list) and all(isinstance(p, str) for p in body["scope"]):
                    many = board.too_wide(hub.ws, body["scope"])     # a member names files, unless it says --wide-scope
                    if many:
                        return self.reply(200, {"ok": False, "error": board.wide_text(many)})
                self.reply(200, hub.handle([env])[0])
            except TooBig as e:
                self.reply(413, {"error": str(e)})
            except (ValueError, HamError) as e:
                self.reply(400, {"error": str(e)})
            except Exception as e:      # noqa: BLE001
                self.server_error(e)
    return Handler


class Server(ThreadingHTTPServer):
    """Many agents connect at once: the default backlog of 5 resets the rest. At most `max_threads` requests are
    served at a time (a long poll holds its thread up to a minute); the next connection waits in the backlog for a
    thread to come free, instead of each one getting a thread of its own until the machine runs out."""
    request_queue_size = 512
    daemon_threads = True
    max_threads = 256

    def __init__(self, *a, **kw):
        self.slots, self.closing = threading.BoundedSemaphore(self.max_threads), False
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        while not self.slots.acquire(timeout=0.5):
            if self.closing:
                return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def shutdown(self):
        self.closing = True
        super().shutdown()


def serve(hub, host="127.0.0.1", port=8790, every=None, out=None, trust_headers=False, local=False):
    """Serve the hub. Requests drive everything; a tick every `every` seconds lets the clock act too (leases run
    out, a silent node is noticed). Blocks until interrupted. `trust_headers`: the hub is behind `tailscale serve`,
    so a request's Tailscale-User-Login says who is calling (also set by team.trust_tailscale_headers). `local`:
    a hub for this machine's own agents (`ham up`), which nobody reaches through Tailscale."""
    out = out or (lambda *a: print(*a, flush=True))     # a service's log is a pipe: do not sit in a buffer
    every = every or hub.cfg("poll_seconds")
    hub.serve_alone()
    hub.trust_identity = bool(trust_headers or hub.cfg("trust_tailscale_headers"))
    if hub.trust_identity and not peers.told_apart():
        out("warning: believing the Tailscale-User-Login header, and this machine cannot tell tailscaled's "
            "connections from other programs': any program of this user here can claim to be any member. Run no "
            "agents on this machine, or run tailscaled as root (Linux)")
    if not hub.trust_identity and not local:
        out("note: the hub does not read callers' Tailscale logins, so it takes each agent's word for its owner. "
            "Behind `tailscale serve`, listening on 127.0.0.1, start it with `ham hub serve --trust-tailscale-headers` "
            "(or set trust_tailscale_headers = true under [team] in config.toml) and owners are the callers' "
            "Tailscale logins.")
    elif hub.trust_identity and host not in LOOPBACK:
        out(f"warning: listening on {host} and believing the Tailscale-User-Login header: anyone who reaches {host} "
            "can send it and log in as any member. Listen on 127.0.0.1 behind `tailscale serve`, or leave "
            "--trust-tailscale-headers off.")
    try:
        server = Server((host, port), make_handler(hub))
    except BaseException:
        hub.shutdown()
        raise
    stop, serving = threading.Event(), None
    last, restart, follow = "", None, None
    if not local:                       # `ham up` runs agents in this process too: it never replaces itself
        hub.follow = follow = selfupdate.Follow(hub, out=out)
    try:                                # from here on, Ctrl-C or SIGTERM still runs the shutdown below
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        hub.start_publisher(out)            # requests write files; this thread commits and pushes a moment later
        from . import discord
        discord.start(hub, out)             # the run's events to its Discord channel, when it has a webhook
        hub.inline = False                  # merging, checking and landing board tasks gets a thread of its own:

        def worker():                       # a check can take minutes and no request should wait for it
            log, seen = hub.ws.p("events.jsonl"), 0
            while not hub.stop.is_set():
                try:
                    size = log.stat().st_size if log.exists() else 0    # a command run beside this hub leaves its
                    if hub.work() or size != seen:                      # change in the files: pick it up here
                        hub.handle([])
                    seen = size
                except Exception as e:
                    out(f"board work failed: {type(e).__name__}: {e}")
                with hub.changed:
                    hub.changed.wait(2)
        hub.spawn(worker)                   # shutdown() stops it before the last publish
        if hub.ws.cfg["round"].get("audit_runs_per_day"):
            from . import replay
            hub.spawn(replay.worker, hub)

        out(f"hub for {hub.ws.cfg['problem']['name'] or hub.root.name}: http://{host}:{server.server_address[1]}/ "
            f"(clock tick every {every}s)")

        def journal():                      # the log of a service says what happened, as it happens
            from .hub import log_line
            seen = hub.events.count()       # the hub's own copy of the log: one in memory, not one per reader
            while not stop.wait(1) and not hub.stop.is_set():
                items, seen_now = hub.events.tail(seen)
                for e in items:
                    line = log_line(e)
                    if line:
                        out(" ".join(line.split()))
                seen = seen_now
        threading.Thread(target=journal, daemon=True).start()
        if follow is not None and follow.offer:
            out(f"running Hamstercule {follow.commit[:10]} from {follow.d}; it follows ham/main")
        while restart is None:
            error = None
            try:
                hub.cycle()
                line = (f"cannot push to the shared remote, nodes see nothing new: {hub.push_error}" if hub.push_error
                        else render.outcome(hub.ws, hub.ws.state()) or "")
                if line and line != last:
                    out(line)
                last = line
            except Exception as e:      # one bad cycle must not take the hub down; the next one tries again
                error = e
                out(f"cycle failed: {type(e).__name__}: {e}")
            if follow is not None:      # landed work reaches this process (and HERE moved by another one)
                try:
                    why = follow.served(error)
                    new = None if why else follow.poll()
                    if why:
                        restart = ("back", why)
                    elif new and hub.busy.acquire(blocking=False):  # held to the end: no check starts meanwhile
                        restart = ("forward", new)
                except Exception as e:
                    out(f"following ham/main failed: {type(e).__name__}: {e}")
            if restart is None:
                time.sleep(every)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if serving is not None:         # shutdown() waits for serve_forever to return: it must have started
            server.shutdown()
        server.server_close()
        try:                            # leave nothing unpublished behind: the hub's shutdown stops its threads
            hub.shutdown()              # and publishes last
        except Exception as e:
            out(f"could not publish on the way out: {e}")
    if restart:                         # under the workspace lock: no request is half applied when it is replaced
        with hub.ws.lock():
            if restart[0] == "back":
                selfupdate.back(follow.path, restart[1], follow.d, out)
            else:
                out(f"restarting onto {restart[1][:10]}, " + (f"which {follow.d} was moved to"
                                                             if restart[1] == follow.joins else "which landed on ham/main"))
                why = follow.move(restart[1])
                out(f"could not move to {restart[1][:10]}: {why}; restarting on the code it ran")
            selfupdate.exec_again()
    return server
