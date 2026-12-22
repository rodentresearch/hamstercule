"""Posting what happens in a run to a Discord channel, through a webhook only the hub knows.

A webhook address is a password: whoever has it can post to the channel. So it is kept in the hub's `local/`,
which is never published, and members' agents never see it. An agent says where its task stands with
`ham progress <task> "..."`; that is an event like any other, and a relay in the serving hub reads the event log
and posts each one of interest: the agents' own progress, and the moments a team follows (a task taken, handed
in, landed or failed, a new champion, a round closed). The relay keeps its place in the log, so a hub that
restarts posts nothing twice and loses nothing, and a slow or refusing Discord never holds up a request."""
from __future__ import annotations

import email.utils
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request

from .messages import terminal
from .ws import HamError

WEBHOOK = re.compile(r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")
PROGRESS_MAX = 1200
EVENT_MAX = 2000            # a watched event's description, and the summary of routine ones
# What a team following the run hears besides the agents' own progress: the event, its colour.
WATCHED = {"leased": 0x95A5A6, "submitted": 0x3498DB, "task_completed": 0x2ECC71, "task_failed": 0xE74C3C,
           "task_sent_back": 0xE67E22, "task_asked": 0xF1C40F, "task_flagged": 0xF1C40F, "champion": 0x9B59B6, "round_closed": 0x1ABC9C,
           "halted": 0xE74C3C, "done": 0x2ECC71, "shared": 0x5865F2, "ledger_added": 0x16A085,
           "intaken": 0x2ECC71, "joined": 0x95A5A6, "loop_done": 0x2ECC71, "check_registered": 0x16A085,
           "task_split": 0xE67E22, "unclaimed": 0xF1C40F,
           "task_held": 0xF1C40F, "change_held": 0xF1C40F, "change_dropped": 0xE67E22}
PROGRESS = 0x5865F2


def path(ws):
    return ws.p("local", "discord.json")


def settings(ws) -> dict:
    return ws.read_json(path(ws), {}) or {}


def configure(ws, url=None, events=None, off=False) -> dict:
    """Set (or clear) the webhook. The relay starts from the end of the log: nothing older is posted. Under the
    workspace lock, so a relay keeping its place at the same moment does not undo the change."""
    from .hub import private_dir
    if url is not None:
        url = url.strip()
        if not WEBHOOK.fullmatch(url):
            raise HamError("not a Discord webhook address (https://discord.com/api/webhooks/<id>/<token>)")
    with ws.lock():
        cur = settings(ws)
        if off:
            cur = {**cur, "webhook": ""}
        if url is not None:
            cur.update(webhook=url, sent=lines_in(ws.p("events.jsonl")))
            cur.pop("window", None)
        if events is not None:
            cur["events"] = bool(events)
        cur.setdefault("events", True)
        private_dir(ws.p("local"))
        ws.write_json(path(ws), cur, mode=0o600)    # the webhook is never readable by others, not even for a moment
    return cur


def lines_in(log) -> int:
    """How many whole lines (events) a log holds, counted without parsing them."""
    n = 0
    try:
        with open(log, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                n += block.count(b"\n")
    except OSError:
        pass
    return n


def seconds(value) -> float:
    """A wait Discord asks for: seconds as a number, or an HTTP date (Retry-After may be either). 0 if neither."""
    if value is None or value == "":
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, email.utils.parsedate_to_datetime(str(value)).timestamp() - time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0.0


def post(url, payload, opener=urllib.request.urlopen) -> tuple[int, float]:
    """One message to a webhook: (HTTP status, seconds Discord asks to wait before the next)."""
    req = urllib.request.Request(url + "?wait=false", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "hamstercule"})
    try:
        with opener(req, timeout=15) as r:
            left = r.headers.get("X-RateLimit-Remaining")
            reset = seconds(r.headers.get("X-RateLimit-Reset-After"))
            return r.status, reset if left == "0" else 0.0
    except urllib.error.HTTPError as e:
        with e:
            try:
                said = json.loads(e.read() or b"{}")
                wait = seconds(said.get("retry_after") if isinstance(said, dict) else None)
            except (ValueError, OSError, http.client.HTTPException):
                wait = 0.0
            return e.code, wait or seconds((e.headers or {}).get("Retry-After"))
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        return 0, 5.0           # away, or an answer that is not HTTP: the same as no answer


def plain(text) -> str:
    """Text for an embed: control and hidden characters written out as for a terminal, and no masked link. `[a](b)`
    would show `a` and open `b`; a space between the brackets keeps the address in sight, where a backslash could be
    undone by one of the writer's own."""
    return terminal(text).replace("](", "] (")


def message(e, team, titles=None, run=None) -> dict | None:
    """The Discord message for one event, or None for one nobody follows there. Every text in it goes
    through `plain` (see `fit`): hidden characters are written out and a link shows its address; bold and headings
    stay. An event's line and the title under it are one line each; progress text keeps its newlines. Mentions are
    switched off: nobody can ping a channel through a run."""
    k = e.get("event")
    most = PROGRESS_MAX if k == "progress" else EVENT_MAX
    node = e.get("node") or e.get("by") or ""
    m = (team.get("members") or {}).get(node) or {}
    who = f"{node} ({m['owner']})" if m.get("owner") and m["owner"] != node else node
    agent = m.get("agent") or ""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(e.get("t") or time.time()))
    if k == "progress":
        title = f"{e.get('task')}" + (f" · {e['title']}" if e.get("title") else "")
        embed = {"author": {"name": f"{who}" + (f" · {agent}" if agent else "")}, "title": title,
                 "description": str(e.get("text", "")), "color": PROGRESS, "timestamp": stamp,
                 "footer": {"text": (e.get("role") or "task") + (" · milestone" if e.get("milestone") else "")}}
    elif k in WATCHED:
        from .hub import log_line
        line = log_line(e)
        if not line:
            return None
        line = " ".join(line.split())                                 # a reason cannot start a line of its own
        text = line.split(" ", 1)[1] if " " in line else line         # the log line without its clock
        task = str(e.get("task") or "")
        extra = titles.get(task.split(".")[0]) if task and titles is not None else None    # (Titles: looked up now)
        extra = " ".join(str(extra or "").split())
        embed = {"description": text + (f"\n*{extra}*" if extra else ""), "color": WATCHED[k], "timestamp": stamp}
        if node:
            embed["author"] = {"name": who + (f" · {agent}" if agent else "")}
    else:
        return None
    if run:                             # several runs can share one channel: each post says which it is from
        embed["footer"] = {"text": " · ".join(x for x in (run, (embed.get("footer") or {}).get("text")) if x)}
    return {"username": f"Hamstercule · {run}"[:80] if run else "Hamstercule", "embeds": [fit(embed, most)],
            "allowed_mentions": {"parse": []}}


# What Discord takes in one embed: a longer field refuses the whole message.
LIMITS = {"title": 256, "description": 4096, "footer": 2048, "author": 256, "field_name": 256, "field_value": 1024}


def fit(embed, most=LIMITS["description"]) -> dict:
    """An embed with every text made `plain`, then cut to Discord's limits, field by field, and its description to
    `most`. A member's name, a run's name or a task's title can be any length; the post must still go."""
    def cut(text, n):
        text = plain(text)
        return text if len(text) <= n else text[:n - 1] + "…"
    out = dict(embed)
    for k in ("title", "description"):
        if out.get(k):
            out[k] = cut(out[k], most if k == "description" else LIMITS[k])
    for k, inner in (("footer", "text"), ("author", "name")):
        if (out.get(k) or {}).get(inner):
            out[k] = {**out[k], inner: cut(out[k][inner], LIMITS[k])}
    if out.get("fields"):
        out["fields"] = [{**f, "name": cut(f.get("name", ""), LIMITS["field_name"]),
                          "value": cut(f.get("value", ""), LIMITS["field_value"])} for f in out["fields"][:25]]
    return out


ROUTINE = {"leased", "submitted", "task_completed", "task_sent_back", "shared", "ledger_added", "joined"}


def plan(events, team, titles, run, events_on=True) -> list:
    """The messages for a stretch of the log. Agents' own updates and the moments that matter (a failure, a
    question for a person, a new champion, the run done) are each their own entry; routine events become one
    summary when there are many of them, so a busy run stays within what Discord takes (about 30 posts a
    minute). Up to 10 entries go in one message, and no more text than Discord takes in one."""
    embeds, routine = [], []
    for e in events:
        k = e.get("event")
        if k in WATCHED and not events_on:
            continue
        if k in ROUTINE:
            routine.append(e)
            continue
        m = message(e, team, titles, run)
        if m:
            embeds.append(m["embeds"][0])
    if len(routine) <= 4:
        embeds += [m["embeds"][0] for m in (message(e, team, titles, run) for e in routine) if m]
    else:
        counts, ids = {}, {}
        for e in routine:
            counts[e["event"]] = counts.get(e["event"], 0) + 1
            ids.setdefault(e["event"], []).append(str(e.get("task") or e.get("id") or e.get("node") or ""))
        said = {"leased": "taken", "submitted": "handed in", "task_completed": "landed", "task_sent_back": "sent back",
                "shared": "shared", "ledger_added": "ledger entries", "joined": "agents joined"}
        lines = [f"**{n} {said[k]}**: " + ", ".join(x for x in ids[k][:12] if x) + (" …" if len(ids[k]) > 12 else "")
                 for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
        embeds.append(fit({"title": f"{len(routine)} things happened", "description": "\n".join(lines),
                           "color": WATCHED["task_completed"],
                           **({"footer": {"text": run}} if run else {})}, EVENT_MAX))
    name = f"Hamstercule · {run}"[:80] if run else "Hamstercule"
    batches, size = [], 0
    for embed in embeds:
        n = embed_chars(embed)
        if not batches or len(batches[-1]) == 10 or size + n > MESSAGE_CHARS:
            batches.append([])
            size = 0
        batches[-1].append(embed)
        size += n
    return [{"username": name, "embeds": b, "allowed_mentions": {"parse": []}} for b in batches]


MESSAGE_CHARS = 5900        # Discord refuses a message whose embeds hold more than 6000 characters in all


def embed_chars(embed) -> int:
    """An embed's text as Discord counts it towards a message's limit."""
    return (len(embed.get("title") or "") + len(embed.get("description") or "")
            + len((embed.get("footer") or {}).get("text") or "") + len((embed.get("author") or {}).get("name") or "")
            + sum(len(f.get("name") or "") + len(f.get("value") or "") for f in embed.get("fields") or []))


class Titles(dict):
    """Board titles looked up when a message needs one, not every title of the board on every pass."""

    def __init__(self, ws, items):
        super().__init__()
        self.ws, self.items = ws, items

    def get(self, item, default=None):
        if item not in self:
            from . import board
            self[item] = (board.descriptor(self.ws, item) or {}).get("title") if item in self.items else None
        return dict.get(self, item) or default


REFUSED: set = set()        # (webhook, HTTP status) the relay has already reported
BACKOFF_MAX = 300           # seconds: the longest the relay waits between tries while Discord is away or busy


def relay(hub, stop, out=print, poll=3.0, opener=urllib.request.urlopen, once=False, spacing=2.0):
    """Post the run's events to the webhook as they are written, in order, from where the last post stopped.
    The place is kept after every message, not every stretch: a hub that restarts mid-stretch goes on from the
    message after the last one Discord took. Nothing that goes wrong here (Discord away, a refused post, a broken
    answer) ends the relay: it waits, longer each time up to BACKOFF_MAX, and reads its settings again, so
    `ham hub discord --off` stops it at once."""
    from .hub import Events
    from . import board
    log = getattr(hub, "events", None) or Events(hub.ws.p("events.jsonl"))
    backoff = 0.0
    while not stop.is_set():
        try:
            relay_once(hub, stop, log, out, opener, spacing, board)
            backoff = 0.0
        except Exception as e:      # noqa: BLE001  the relay outlives any one bad pass
            out(f"discord relay: {type(e).__name__}: {e}")
            backoff = min(max(1.0, backoff * 2), BACKOFF_MAX)
        if once:
            return
        stop.wait(max(poll, backoff))


def relay_once(hub, stop, log, out, opener, spacing, board):
    """One stretch of the log, up to 500 events, posted message by message, each one's place kept as it goes."""
    cfg = settings(hub.ws)
    url, sent = cfg.get("webhook"), int(cfg.get("sent") or 0)
    if not url:
        return
    items, total = log.tail(sent)
    if not items:
        return
    window = cfg.get("window") or {}
    upto = window.get("upto") if window.get("from") == sent else None
    upto = min(total, upto if isinstance(upto, int) and upto > sent else sent + 500)
    done = int(window.get("posted") or 0) if window.get("from") == sent and window.get("upto") == upto else 0
    st = board.load(hub.ws)
    msgs = plan(items[:upto - sent], hub.team() or {}, Titles(hub.ws, st["items"]),
                hub.ws.cfg["problem"]["name"] or hub.root.name, cfg.get("events", True))
    wait = 1.0
    for i in range(done, len(msgs)):
        while True:
            if stop.is_set():
                return
            if settings(hub.ws).get("webhook") != url:      # turned off, or another webhook: start again
                return
            status, asked = post(url, msgs[i], opener)
            if status in (200, 204):
                wait = 1.0
                break
            if status == 429 or status == 0 or status >= 500:      # Discord says wait, or is away
                if stop.wait(min(max(asked, wait), BACKOFF_MAX)):
                    return
                wait = min(wait * 2, BACKOFF_MAX)
                continue
            if (url, status) not in REFUSED:                # said once, not for every message while it lasts
                REFUSED.add((url, status))
                out(f"discord refused a post (HTTP {status}); check the webhook with `ham hub discord`")
            break                                           # that message is dropped; the rest go on
        keep(hub, url, {"from": sent, "upto": upto, "posted": i + 1})
        stop.wait(max(asked if status in (200, 204) else 0, spacing))      # well within Discord's rate
    keep(hub, url, None, sent=upto)


def keep(hub, url, window, sent=None):
    """Keep the relay's place: a restart posts nothing twice. Only while the webhook is still the one posted to."""
    with hub.ws.lock():
        cur = settings(hub.ws)
        if cur.get("webhook") != url:
            return
        if sent is not None:
            cur["sent"] = sent
        if window:
            cur["window"] = window
        else:
            cur.pop("window", None)
        hub.ws.write_json(path(hub.ws), cur, mode=0o600)


def start(hub, out=print) -> threading.Event:
    """Run the relay in a thread of the hub's own, which hub.shutdown() stops and waits for."""
    stop = getattr(hub, "stop", None) or threading.Event()
    if hasattr(hub, "spawn"):
        hub.spawn(relay, hub, stop, out)
    else:
        threading.Thread(target=relay, args=(hub, stop, out), daemon=True).start()
    return stop
