"""Sharing the hub's machine on Tailscale from `ham`, through Tailscale's API: `ham hub invite` shares it with the
person invited, `ham hub remove` takes the share back, `ham hub people` says who accepted.

A share gives that person this one machine and nothing else of the tailnet. Tailscale lets only a person share a
machine, so the API needs an access token of yours: Settings, Keys, "Generate access token" in the admin console.
A scoped token or an OAuth client is refused ("API access token must be user-owned"). That token can do whatever
you can in the admin console, and it expires (within 90 days; `ham` warns two weeks before). It is set once per
machine with `ham hub setup` and kept in ~/.config/hamstercule/tailscale.json, readable only by you. Once it has
expired, or Tailscale refuses it, `ham hub invite` and `ham hub remove` ask for a new one and carry on. Without
one, `ham` says what to share by hand in the admin console instead."""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import ws as wsmod
from .ws import HamError

CONSOLE = "https://login.tailscale.com/admin"
KEYS_PAGE = f"{CONSOLE}/settings/keys"
API = "https://api.tailscale.com/api/v2"
API_KEY = re.compile(r"tskey-api-([A-Za-z0-9]+)-\S+")      # an access token: tskey-api-<its id>-<the secret>
MAX_ANSWER = 8 * 1024 * 1024


class Refused(HamError):
    """Tailscale's API refused the token: it expired, was revoked, or is not a person's own."""


def api_base() -> str:
    """Tailscale's API, or HAM_TAILSCALE_API (a test's stand-in). It is sent the admin token, so only over https,
    or plain http to this machine."""
    base = (os.environ.get("HAM_TAILSCALE_API") or API).rstrip("/")
    u = urllib.parse.urlsplit(base)
    if (u.scheme == "https" and u.hostname) or (u.scheme == "http" and u.hostname in ("127.0.0.1", "::1", "localhost")):
        return base
    raise HamError(f"HAM_TAILSCALE_API={base!r} is not an https:// address (or http:// on this machine): it would be "
                   "sent your Tailscale access token. Unset it to use Tailscale's own API")


def part(text) -> str:
    """One segment of an API path: an id from Tailscale or the environment never adds segments of its own."""
    return urllib.parse.quote(str(text), safe="")


def cred_path() -> Path:
    return Path(os.environ.get("HAM_CONFIG_DIR") or "~/.config/hamstercule").expanduser() / "tailscale.json"


def credentials() -> dict:
    try:
        return json.loads(cred_path().read_text())
    except (OSError, ValueError):
        return {}


def save_credentials(api_key, expires=None) -> Path:
    path = cred_path()
    wsmod.write_private(path, json.dumps({"api_key": api_key, "expires": expires}))
    return path


def token(cred=None) -> str:
    cred = cred or credentials()
    if not cred.get("api_key"):
        raise HamError("Tailscale's API is not set up on this machine: `ham hub setup`")
    return cred["api_key"]


def key_info(api_key) -> dict:
    """What Tailscale says of an access token: whether it is limited to some scopes and when it expires. A token
    made with "Generate access token" can do everything, and Tailscale lists that as the scopes "all" and
    "all:read"; a scoped one lists only what it may do (e.g. "devices:core")."""
    api_key = str(api_key or "").strip()
    m = API_KEY.fullmatch(api_key)
    if not m:
        raise HamError(f"that is not a Tailscale access token (tskey-api-…): make one at {KEYS_PAGE}, Generate "
                       "access token")
    got = _request("GET", f"{api_base()}/tailnet/-/keys/{part(m.group(1))}", None,
                   {"Authorization": f"Bearer {api_key}"}) or {}
    if not isinstance(got, dict) or got.get("id") != m.group(1):   # an answer about some other key, or a list
        raise HamError("Tailscale's API did not describe that token, so whether it is scoped is not known")
    scopes = got.get("scopes") or []
    return {"expires": got.get("expires"), "scoped": bool(scopes) and "all" not in scopes, "type": got.get("keyType")}


def days_left(now=None):
    """Days until the token expires (below 0 once it has), or None when that is not known."""
    exp = credentials().get("expires")
    try:
        when = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:                 # Tailscale writes UTC
        when = when.replace(tzinfo=timezone.utc)
    return (when.timestamp() - (now or time.time())) / 86400


def expired(now=None) -> bool:
    left = days_left(now)
    return left is not None and left < 0


def expiry_warning(now=None) -> str:
    """A sentence when the token has expired or soon will, else ''."""
    left, exp = days_left(now), str(credentials().get("expires"))[:10]
    if left is None or left >= 14:
        return ""
    if left < 0:
        return (f"the Tailscale access token on this machine expired on {exp}: `ham hub invite` asks for a new one "
                f"(make it at {KEYS_PAGE}), or set it with `ham hub setup`")
    return (f"the Tailscale access token on this machine expires on {exp}, in {int(left)} day(s). After that "
            f"`ham hub invite` asks for a new one; to renew it now, make one at {KEYS_PAGE}, then `ham hub setup`")


class _Stay(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: urllib would carry the admin token along to wherever it points."""
    def redirect_request(self, *a, **kw):
        return None


_OPEN = urllib.request.build_opener(_Stay).open


def _request(method, url, data=None, headers=None):
    req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    try:
        with _OPEN(req, timeout=30) as r:
            body = r.read(MAX_ANSWER + 1)
            if len(body) > MAX_ANSWER:
                raise HamError(f"Tailscale's API answered with more than {MAX_ANSWER // 1024 ** 2} MB")
            try:
                return json.loads(body) if body.strip() else None
            except ValueError:
                raise HamError("Tailscale's API did not answer with JSON") from None
    except urllib.error.HTTPError as e:
        with e:
            try:
                why = json.loads(e.read(65536) or b"{}").get("message")
            except (ValueError, AttributeError):
                why = None
        if e.code in (401, 403) or "user-owned" in (why or ""):
            raise Refused(f"Tailscale's API refused the token ({e.code}{': ' + why if why else ''}): it has expired or "
                          "been revoked, or it is a scoped one. Sharing a machine needs an access token of your own: "
                          f"{KEYS_PAGE}, Generate access token; then `ham hub setup`")
        raise HamError(f"Tailscale's API answered {e.code}{': ' + why if why else ''}")
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise HamError(f"cannot reach Tailscale's API: {getattr(e, 'reason', e)}")


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    return _request(method, f"{api_base()}{path}", data,
                    {"Authorization": f"Bearer {token()}", **({"Content-Type": "application/json"} if data else {})})


def status() -> dict:
    """`tailscale status --json`, or {} when Tailscale is not here or not running."""
    for exe in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            p = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        try:
            return json.loads(p.stdout) if p.stdout.strip() else {}
        except ValueError:
            return {}
    return {}


def this_device() -> str:
    """This machine's device ID for the API (its stable node ID)."""
    dev = os.environ.get("HAM_TAILSCALE_DEVICE") or (status().get("Self") or {}).get("ID")
    if not dev:
        raise HamError("Tailscale is not running on this machine (`tailscale status`), so it cannot be shared")
    return dev


def configured() -> bool:
    return bool(credentials().get("api_key"))


def invites(device=None) -> list:
    got = call("GET", f"/device/{part(device or this_device())}/device-invites")     # null when there are none
    return got if isinstance(got, list) else (got or {}).get("invites") or (got or {}).get("deviceInvites") or []


def share(email=None, device=None) -> dict:
    """Share this machine with one person. With an email Tailscale sends them the invite; either way the invite's
    link is in `inviteUrl`. An invite to that email already open or accepted is used again, not doubled."""
    device = device or this_device()
    if email:
        for inv in invites(device):
            if str(inv.get("email") or "").lower() == email.lower():
                return inv
    got = call("POST", f"/device/{part(device)}/device-invites", [{"email": email} if email else {}])
    inv = (got[0] if got else {}) if isinstance(got, list) else ((got or {}).get("invites") or [got or {}])[0]
    if not inv.get("id"):
        raise HamError("Tailscale made no invite")
    return inv


def unshare(invite_id):
    """Revoke a share: once revoked, its person cannot reach this machine, even if they had accepted it."""
    try:
        call("DELETE", f"/device-invites/{part(invite_id)}")
    except HamError as e:
        if "answered 404" not in str(e):        # gone already
            raise


def accepted_by(inv) -> str:
    """The Tailscale login that accepted an invite, or '' while nobody has."""
    by = inv.get("acceptedBy") or {}
    return (by.get("loginName") or by.get("email") or "accepted") if inv.get("accepted") or by else ""


def self_login() -> str:
    """The Tailscale login this machine is signed in as."""
    st = status()
    uid = str((st.get("Self") or {}).get("UserID", ""))
    return ((st.get("User") or {}).get(uid) or {}).get("LoginName", "")
