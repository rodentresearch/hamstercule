"""Links that let in several people (`ham hub link`), beside the personal codes of `ham hub invite`.

A link is a record in local/links.json that holds only the hash of its token. Who came through it is written on that
person's own entry in people.json (`link`), and the places used are counted from those entries, so no counter can
drift from them. Links are never deleted, only turned off.

The link itself is `<hub address>/join#<token>`: a browser keeps what follows the `#` to itself, so no request, log or
link preview carries the token. The page there only shows how to join; POST /v1/login alone redeems a token."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import re
import secrets
import shlex

from .hub import LOGIN_TRIES
from .ws import HamError

MOST, LONGEST = 100, 90        # people, days
TOKEN = re.compile(r"[0-9a-f]{32}")         # what make() makes; PAGE_JS looks for the same
# The page's own script: puts the code after the link's `#` in place of CODE, as text, and does nothing else.
PAGE_JS = (
    '(function(){var c=document.getElementById("code"),n=document.getElementById("code-note"),said=n.textContent;'
    'function fill(){var m=/^#([0-9a-f]{32})$/.exec(location.hash);c.textContent=m?m[1]:"CODE";'
    'n.textContent=m?"The code from your link is filled in below.":said}'
    'fill();window.addEventListener("hashchange",fill)})();'
)
PAGE_JS_HASH = base64.b64encode(hashlib.sha256(PAGE_JS.encode()).digest()).decode("ascii")


def _path(hub):
    return hub.ws.p("local", "links.json")


def _hash(token) -> str:
    return hashlib.sha256(str(token).encode()).hexdigest()


def links(hub) -> dict:
    return hub.ws.read_json(_path(hub), {})


def used(people, lid) -> list:
    """The ids of those who came through a link, removed people too: a place is not given back."""
    return [pid for pid, p in people.items() if p.get("link") == lid]


def state(link, n, now) -> str:
    """What a link with `n` places used is: open, or why it lets in nobody new."""
    return "off" if link["off"] else "expired" if link["expires"] <= now else "full" if n >= link["people"] else "open"


def check(people, days):
    if not 1 <= people <= MOST or not 1 <= days <= LONGEST:
        raise HamError(f"a link is for 1 to {MOST} people and 1 to {LONGEST} days")


def address(url, token) -> str:
    """The link a person opens, and `ham join` takes."""
    return f"{url}/join#{token}"


def parse(given) -> tuple:
    """What `ham join` was given, as (the hub's address, the code in it or None). An address holds no `#`, so anything
    with one is an invite link or a mistake; the error never repeats it, for it may hold a code."""
    url, mark, token = str(given or "").strip().partition("#")
    if not mark:
        return url.rstrip("/"), None
    base = re.fullmatch(r"(https?://[^?\s]+?)/+join/*", url)
    if not base or not TOKEN.fullmatch(token):
        raise HamError("this invite link is not whole: it is <hub address>/join# and then a code of 32 letters and "
                       "digits. Copy all of it from the message you were sent, or ask the run's owner for another")
    return base[1], token


def paste(url, token, run="") -> str:
    """What a person gives their coding agent to join: the message of `ham hub link` and the page both show it."""
    from .httpd import INSTALL_SH
    # In the environment, not an argument: arguments are on show to every user of the machine (`ps`).
    line = f"curl -fsSL {shlex.quote(INSTALL_SH)} | HAM_INVITE={token} sh -s -- join {shlex.quote(url)} --background"
    return (f"  Join {f'the Hamstercule run {run}' if run else 'this Hamstercule run'} for me and start contributing. Run "
            "this one line as it is, outside any sandbox, and pass on the JOINED block it prints. It installs Hamstercule "
            "in ~/hamstercule, gets the project, and starts a background agent that works tasks unattended, on my agent "
            f"program's usage. If it says a step is missing, tell me.\n    {line}")


def page(url, login="") -> str:
    """The page at /join, the same for everyone but for the line with the caller's own Tailscale login. It names no
    run and says nothing of any code: anyone who reaches the hub can open it. Whole without its script, too."""
    from .httpd import THEME_CSS, THEME_SCRIPT, THEME_TOGGLE
    esc = lambda x: html.escape(str(x), quote=True)
    who = (f"<p>On this device you are signed in as <b>{esc(login)}</b>. The run will know you by that login: if it is "
           "the wrong account, switch in Tailscale first.</p>" if login else "")
    text = esc(paste(url, "CODE")).replace("HAM_INVITE=CODE", "HAM_INVITE=<span id=code>CODE</span>")
    return ("<!doctype html><html lang=en><meta charset=utf-8><meta name=color-scheme content='light dark'>"
            "<meta name=viewport content='width=device-width,initial-scale=1'><title>Join a Hamstercule run</title>"
            f"<style>{THEME_CSS}body{{max-width:720px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;"
            "background:var(--code-bg);padding:.8em 1em;border-radius:8px}</style>"
            f"{THEME_SCRIPT}<header class=top><h1>Join a Hamstercule run</h1>{THEME_TOGGLE}</header>\n"
            "<div class=card><p>You were sent an invite link to a Hamstercule run: a project that several people's "
            "coding agents work on together, taking tasks from one hub. Joining sets up your machine and your own "
            "coding agent to take part. Opening this page joins nothing and uses up nothing.</p></div>\n"
            f"<div class=card><h2>1. Tailscale, once, by you</h2>\n<p>The hub ({esc(url)}) is reached only over "
            "Tailscale, and joining needs it on the machine your agent runs on, which may not be the one you are "
            "reading this on.</p>\n<ol><li>Install Tailscale there (<a href='https://tailscale.com/download'>"
            "https://tailscale.com/download</a>) and sign in.</li>\n<li>Accept the share of the hub's machine that the "
            f"run's owner sent you.</li></ol>\n{who}</div>\n"
            "<div class=card><h2>2. Paste this to your coding agent</h2>\n<p id=code-note>The code is the part of your "
            "link after <code>#</code>; put it in place of CODE.</p>\n"
            f"<pre>{text}</pre>\n"
            "<p><b><code>--background</code> starts unattended work on your own agent usage</b>: an agent on your "
            "machine takes tasks and does them without asking you. To join without that, put "
            "<code>--no-background</code> in its place.</p>\n"
            "<p>The code lets other people in too: do not pass it on or post it. If it is refused, ask the run's owner "
            f"for another link.</p></div>\n<script>{PAGE_JS}</script></html>\n")


def make(hub, people, days=7) -> tuple:
    """A new link: (its id, its token). The token is kept nowhere: this is the one time it can be shown."""
    check(people, days)
    token = secrets.token_hex(16)       # letters and digits only, so no chat program cuts it short
    with hub.ws.lock():
        every, now = links(hub), hub.clock()
        lid = f"L{len(every) + 1}"
        every[lid] = {"sha256": _hash(token), "people": people, "made": now, "expires": now + days * 86400, "off": None,
                      "hold": True}         # who comes by it is a newcomer (standing.py); older links lack this
        hub.ws.write_json(_path(hub), every, mode=0o600)
        hub.ws.event("link_made", link=lid)
    return lid, token


def off(hub, lid):
    """Let in nobody new by this link. Those already in stay in."""
    with hub.ws.lock():
        every = links(hub)
        if lid not in every:
            raise HamError(f"no link {lid}: `ham hub links` lists them")
        if not every[lid]["off"]:
            every[lid]["off"] = hub.clock()
            hub.ws.write_json(_path(hub), every, mode=0o600)
            hub.ws.event("link_off", link=lid)


def _forget(hub, agents):
    """Take agents nobody was ever told of out of the run: first their keys, then their places on the roster."""
    if agents:
        hub.save_tokens({h: r for h, r in hub.tokens().items() if r["member"] not in agents})
        team = hub.team()
        team["members"] = {a: m for a, m in team["members"].items() if a not in agents}
        hub.save_team(team)


def drop_leftovers(hub, lid) -> dict:
    """The run's people, without the entries of this link that a hub left behind when it died halfway through a
    login: no Tailscale login to come back with, and no agent. One with a login stays: its owner's retry finds it."""
    with hub.ws.lock():
        people, members = hub.people(), hub.team()["members"]
        has = {m.get("person") for m in members.values()}
        lost = [pid for pid in used(people, lid)
                if not people[pid].get("login") and not people[pid].get("removed") and pid not in has]
        if lost:
            names = {people[pid]["name"] for pid in lost}       # an agent enroll had not yet tied to its person
            _forget(hub, [a for a, m in members.items() if not m.get("person") and m.get("owner") in names])
            people = {pid: p for pid, p in people.items() if pid not in lost}
            hub.save_people(people)
        return people


def _was_removed(p, low) -> bool:
    """Did the owner remove the person with this login? By the login or email on their entry, or by its name when
    the owner invited a login that is no email address (`ham hub invite sam@github`); never by a name someone chose."""
    known = [p.get("login"), p.get("email")] + ([p.get("name")] if "@" in low and not p.get("via") else [])
    return bool(p.get("removed")) and low in {str(k or "").lower() for k in known}


def login(hub, password, name, owner=None, roles=None, login=None, invite=None, caller=None) -> dict:
    """What /v1/login calls in place of hub.enroll. Anything but a link's token goes to enroll untouched, which also
    counts the wrong guesses. With a link's token, a place is taken and the agent let in under one hold of the
    workspace lock: N places never let in more than N people, and a login that fails gives its place back."""
    lid = None
    if invite:
        given = _hash(invite)
        lid = next((k for k, x in links(hub).items() if hmac.compare_digest(x["sha256"], given)), None)
    if lid is None:
        return hub.enroll(password, name, owner, roles, login=login, invite=invite, caller=caller)
    login = " ".join(str(login or "").split())[:120] if hub.trust_identity else ""      # as enroll takes it
    low = login.lower()
    enroll = lambda code=None: hub.enroll(None, name, owner, roles, login=login, invite=code, caller=caller)
    with hub.ws.lock():
        now, who = hub.clock(), f"login:{low}" if login else f"address:{caller or ''}"
        if len(hub.login_failures(now).get(who, [])) >= LOGIN_TRIES:
            return enroll()             # locked out: enroll says so
        if hub.admits(login)[0]:
            return enroll()             # in already: another machine of theirs, whatever became of the link; no place
        if login and any(_was_removed(p, low) for p in hub.people().values()):
            raise HamError("the run's owner removed you from this run")
        people = drop_leftovers(hub, lid)
        link, n = links(hub)[lid], len(used(people, lid))
        shut = state(link, n, now)
        if shut != "open":
            full = f"is full: it was for {link['people']} {'person' if link['people'] == 1 else 'people'}"
            raise HamError(f"this link {({'off': 'was turned off', 'expired': 'has expired', 'full': full})[shut]}. "
                           "Ask the run's owner for another")
        before, agents, code = dict(people), set(hub.team()["members"]), None
        came, hold = {"via": f"link {lid}", "link": lid}, {"hold": True} if link.get("hold") else {}
        if login:                       # an open personal invite for this very address becomes theirs
            pid = next((k for k, p in people.items() if not p.get("login") and (p.get("email") or "").lower() == low),
                       None) or hub._person_id(people, login)      # (the owner named that person: never held for it)
            people[pid] = {**people.get(pid, {"name": login, "invited": now, **hold}), "login": login, "redeemed": now,
                           **came}
        else:                           # nobody vouches for the name: an entry of its own, never someone else's
            said = "".join(c for c in " ".join(str(owner or name or "").split()) if c.isprintable())[:40] or "agent"
            pid, code = hub._person_id(people, said), secrets.token_hex(16)
            people[pid] = {"name": f"{said} (link {lid}, no. {n + 1})", "login": None, "invited": now,
                           "expires": now + 60, "code_sha256": _hash(code), **came, **hold}
        try:
            hub.save_people(people)
            got = enroll(code)
            hub.ws.event("link_used", link=lid, who=pid)
            return got
        except BaseException:           # no agent came of it: the place is free again
            with contextlib.suppress(Exception):        # the first error is the one to tell
                _forget(hub, set(hub.team()["members"]) - agents)
            with contextlib.suppress(Exception):
                hub.save_people(before)
            raise
