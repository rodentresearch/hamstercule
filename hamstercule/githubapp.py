"""The GitHub App a hub publishes as, so that no person's login is kept on its machine.

`ham hub app` makes the App from a manifest: the browser opens a page here that sends GitHub the App's settings, the
person presses Create, GitHub sends them back with a code, and the code is exchanged, once, for the App's private
key. The key stays in ~/.config/hamstercule, readable by its owner only.

From then on the hub signs a short statement with the key (a JWT, by the `openssl` program: Python's standard
library has no RSA) and trades it for a token that lasts an hour and reaches one repository. git gets the token in
its environment, never on its command line, in a remote's address or in a config file.

The App asks for no `workflows` permission, so GitHub refuses a push of its that changes a workflow: what agents
wrote can never become something GitHub runs with the repository's secrets."""
from __future__ import annotations

import base64
import contextlib
import html
import http.client
import http.server
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from .gitio import git
from .ws import HamError, write_private

API, WEB = "https://api.github.com", "https://github.com"
VERSION = "2026-03-10"          # GitHub's API as of this date: a dispatched workflow answers with its run's id
PERMISSIONS = {"contents": "write", "pull_requests": "write", "actions": "write", "metadata": "read"}
MAX_ANSWER = 64 * 1024 * 1024
EARLY = 300                     # seconds before its end a token is no longer used


class GitHubError(HamError):
    """GitHub's API said no (`status`), or could not be reached (`status` 0)."""

    def __init__(self, text, status=0):
        super().__init__(text)
        self.status = status


class _Stay(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: urllib would carry the token along to wherever it points."""
    def redirect_request(self, *a, **kw):
        return None


_OPEN = urllib.request.build_opener(_Stay).open


def request(method, path, body=None, bearer=None, raw=False):
    """One call to GitHub's API: its JSON answer, or with `raw` its bytes. A redirect (GitHub sends a job's log that
    way) is followed once, without the token: the address it gives carries its own permission."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": VERSION, "User-Agent": "hamstercule",
               **({"Authorization": f"Bearer {bearer}"} if bearer else {}),
               **({"Content-Type": "application/json"} if body is not None else {})}
    req = urllib.request.Request(API + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        try:
            with _OPEN(req, timeout=30) as r:
                data = r.read(MAX_ANSWER)
        except urllib.error.HTTPError as e:
            with e:
                to = e.headers.get("Location") if e.code in (301, 302, 307, 308) and raw else None
                if not to:
                    try:
                        why = json.loads(e.read(65536) or b"{}").get("message")
                    except (ValueError, AttributeError):
                        why = None
                    raise GitHubError(f"GitHub answered {e.code} to {method} {path.split('?')[0]}"
                                      + (f": {why}" if why else ""), e.code) from None
            if urllib.parse.urlsplit(to).scheme != urllib.parse.urlsplit(API).scheme:
                raise GitHubError("GitHub sent a redirect to an address that is not https")
            try:
                with _OPEN(urllib.request.Request(to, headers={"User-Agent": "hamstercule"}), timeout=60) as r:
                    data = r.read(MAX_ANSWER)
            except urllib.error.HTTPError as e2:
                with e2:
                    raise GitHubError(f"GitHub answered {e2.code} to redirect for {method} {path.split('?')[0]}",
                                      e2.code) from None
    except GitHubError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise GitHubError(f"cannot reach GitHub: {getattr(e, 'reason', e)}") from None
    if raw:
        return data
    try:
        return json.loads(data) if data.strip() else None
    except ValueError:
        raise GitHubError("GitHub did not answer with JSON") from None


# --------------------------------------------------------------------------- the App and its key

def folder() -> Path:
    return Path(os.environ.get("HAM_CONFIG_DIR") or "~/.config/hamstercule").expanduser()


def key_path() -> Path:
    return folder() / "github-app.pem"


def load() -> dict | None:
    """The App this machine publishes as ({"id", "slug", "owner"}), or None."""
    try:
        app = json.loads((folder() / "github-app.json").read_text())
    except (OSError, ValueError):
        return None
    return app if isinstance(app, dict) and app.get("id") and key_path().exists() else None


def save(got) -> dict:
    """Keep what GitHub answered when the App was made. The client and webhook secrets are not used: not kept."""
    app = {"id": got["id"], "slug": got["slug"], "owner": (got.get("owner") or {}).get("login", "")}
    write_private(key_path(), got["pem"])
    write_private(folder() / "github-app.json", json.dumps(app))
    with _LOCK:
        _TOKENS.clear()
    return app


def _b64(data) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(app, now=None) -> str:
    """The App's own statement of who it is, good for nine minutes: signed with its key, RS256."""
    if not shutil.which("openssl"):
        raise HamError("publishing as a GitHub App needs the openssl program: install it on the hub's machine")
    now = int(time.time() if now is None else now)
    said = ".".join(_b64(json.dumps(x, separators=(",", ":")).encode()) for x in
                    ({"alg": "RS256", "typ": "JWT"}, {"iat": now - 60, "exp": now + 540, "iss": str(app["id"])}))
    p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key_path())], input=said.encode(),
                       capture_output=True, timeout=30)
    if p.returncode:
        raise HamError(f"openssl could not sign with the GitHub App's key ({key_path()}): "
                       f"{p.stderr.decode(errors='replace').strip()[-200:]}")
    return f"{said}.{_b64(p.stdout)}"


_LOCK = threading.Lock()
_TOKENS: dict = {}          # (App, repository) -> (token, when it ends)


def token(repo) -> str:
    """A token for this one repository, from the App's installation there. Raises GitHubError, with status 404 when
    the App is not installed on it."""
    app = load()
    if not app:
        raise HamError("this machine has no GitHub App: `ham hub app`")
    key = (app["id"], repo.lower())
    with _LOCK:
        got = _TOKENS.get(key)
        if got and got[1] - EARLY > time.time():
            return got[0]
        me = jwt(app)
        where = request("GET", f"/repos/{urllib.parse.quote(repo)}/installation", bearer=me)
        made = request("POST", f"/app/installations/{int(where['id'])}/access_tokens",
                       {"repositories": [repo.partition("/")[2]], "permissions": PERMISSIONS}, bearer=me)
        ends = datetime.fromisoformat(made["expires_at"].replace("Z", "+00:00")).timestamp()
        _TOKENS[key] = (made["token"], ends)
        return made["token"]


def forget(repo):
    with _LOCK:
        for key in [k for k in _TOKENS if k[1] == repo.lower()]:
            del _TOKENS[key]


def installed(repo) -> bool:
    """Is there an App on this machine, and is it installed on this repository? Anything but a clear no is raised."""
    if not repo or not load():
        return False
    try:
        token(repo)
    except GitHubError as e:
        if e.status == 404:
            return False
        raise
    return True


def call(repo, method, path, body=None, raw=False):
    """One API call as the App, under /repos/<repo>. A token GitHub no longer takes is replaced once."""
    for last in (False, True):
        try:
            return request(method, f"/repos/{urllib.parse.quote(repo)}{path}", body, token(repo), raw)
        except GitHubError as e:
            if e.status != 401 or last:
                raise
            forget(repo)


# --------------------------------------------------------------------------- git, as the App

def remote_repo(root, mirror) -> str | None:
    from .hub import github_repo
    return github_repo(git(root, "remote", "get-url", mirror, check=False) or mirror)


def auth_env(repo) -> dict:
    """Environment that makes one git command the App's. The empty values first clear what the machine's own git
    settings hold: another header, or a credential helper with a person's login to fall back on."""
    basic = base64.b64encode(f"x-access-token:{token(repo)}".encode()).decode()
    header = f"http.{WEB}/.extraHeader"
    pairs = [("credential.helper", ""), (f"credential.{WEB}.helper", ""), (header, ""),
             (header, f"Authorization: Basic {basic}")]
    env = {"GIT_CONFIG_COUNT": str(len(pairs)), "GIT_TERMINAL_PROMPT": "0"}
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def reach(root, mirror, app) -> tuple[str, dict]:
    """Where git finds the mirror, and the environment to go there with: as the App (over https, whatever address
    the remote has), or with whatever login the machine has."""
    if not app:
        return mirror, {"GIT_TERMINAL_PROMPT": "0"}
    repo = remote_repo(root, mirror)
    if not repo:
        raise HamError(f"{mirror} is not a GitHub repository, and this run publishes as a GitHub App")
    return f"{WEB}/{repo}.git", auth_env(repo)


# --------------------------------------------------------------------------- making the App

def manifest(owner, back) -> dict:
    """What the App may do and where GitHub sends the person after making it. No webhook, no events."""
    return {"name": f"hamstercule-{owner}"[:34].rstrip("-"), "url": f"{WEB}/rodentresearch/hamstercule",
            "description": "Publishes what a Hamstercule run's agents built, once it has passed its checks.",
            "hook_attributes": {"url": "https://example.com/unused", "active": False},
            "redirect_url": back, "public": False, "default_permissions": PERMISSIONS, "default_events": []}


def listen_on() -> str:
    """The address the person's browser can open: this machine itself, or, over SSH or with no screen, its
    Tailscale address."""
    screen = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or os.uname().sysname == "Darwin"
    if screen and not os.environ.get("SSH_CONNECTION"):
        return "127.0.0.1"
    from . import tailscale
    ips = (tailscale.status().get("Self") or {}).get("TailscaleIPs") or []
    return next((ip for ip in ips if ":" not in ip), "127.0.0.1")


def _page(title, body) -> bytes:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>{title}</title>"
            f"<body style='font:16px/1.5 system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem'><h1>{title}</h1>"
            f"{body}").encode()


def create(owner, out=print, host=None, port=0, wait=1800, opened=None) -> dict:
    """Make the App for `owner` (a person or an organization) with the person's browser, and keep its key. The page
    is at an address nobody can guess: whoever could open it could give this hub an App of their own."""
    kind = (request("GET", f"/users/{urllib.parse.quote(owner, safe='')}") or {}).get("type")
    form = f"{WEB}/organizations/{urllib.parse.quote(owner, safe='')}/settings/apps/new" if kind == "Organization" \
        else f"{WEB}/settings/apps/new"
    host, secret, state = host or listen_on(), secrets.token_urlsafe(16), secrets.token_urlsafe(24)
    got, done, convert_lock = {}, threading.Event(), threading.Lock()

    class Page(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self, code, body, **headers):
            self.send_response(code)
            for k, v in {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(body)),
                         "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", **headers}.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            at = urllib.parse.urlsplit(self.path)
            asked = {k: v[0] for k, v in urllib.parse.parse_qs(at.query).items()}
            if at.path == f"/{secret}":
                said = html.escape(json.dumps(manifest(owner, f"{address}/done")), quote=True)
                self.answer(200, _page("Make the GitHub App", (
                    f"<p>GitHub asks you to name the App and press Create.</p><form id=f method=post action='{form}?state={state}'>"
                    f"<input type=hidden name=manifest value=\"{said}\"><button>Continue to GitHub</button></form>"
                    "<script>document.getElementById('f').submit()</script>")))
            elif at.path == f"/{secret}/done" and secrets.compare_digest(asked.get("state", ""), state) \
                    and asked.get("code") and not done.is_set():
                with convert_lock:
                    if done.is_set():
                        self.answer(404, _page("Nothing here", ""))
                        return
                    try:
                        app = save(request("POST", f"/app-manifests/{urllib.parse.quote(asked['code'], safe='')}/conversions"))
                    except (HamError, KeyError, TypeError) as e:
                        self.answer(502, _page("That did not work", f"<p>{html.escape(str(e))}</p>"))
                        return
                    got.update(app)
                    self.answer(302, b"", Location=install_url(app))
                    done.set()
            else:
                self.answer(404, _page("Nothing here", ""))

    try:
        server = http.server.ThreadingHTTPServer((host, port), Page)
    except OSError as e:
        raise HamError(f"cannot listen on {host}:{port}: {e.strerror}. Give another with --host and --port") from None
    address = f"http://{host}:{server.server_address[1]}/{secret}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out(f"Open this in your browser:\n\n  {address}\n\n"
            "It takes you to GitHub twice: press Create GitHub App, then pick the repository and press Install.")
        if opened:
            opened(address)
        if not done.wait(wait):
            raise HamError("nobody finished making the App: run `ham hub app` again")
        time.sleep(0.2)                 # the last answer is on its way to the browser
    finally:
        server.shutdown()
        server.server_close()
    return got


def install_url(app) -> str:
    return f"{WEB}/apps/{app['slug']}/installations/new"


def installations(app) -> list:
    """The accounts the App is installed on."""
    return [(x.get("account") or {}).get("login", "?") for x in
            request("GET", "/app/installations?per_page=100", bearer=jwt(app)) or []]


def command(owner, new=False, out=print, host=None, port=0, wait=600, pause=3.0) -> int:
    """`ham hub app [owner]`: make the App if there is none, wait for it to be installed, and say where it is."""
    app = load()
    if not app or new:
        if not owner:
            raise HamError("say whose repositories it is for: ham hub app <owner>   (a GitHub user or organization)")
        app = create(owner.partition("/")[0], out, host, port)
        out(f"\nmade the GitHub App {app['slug']}; its key is in {key_path()}, readable only by you.\n"
            f"Now choose the repository in the browser: {install_url(app)}")
        until = time.time() + wait
        while time.time() < until and not installations(app):
            time.sleep(pause)
    on = installations(app)
    out(f"GitHub App {app['slug']}: " + (f"installed for {', '.join(on)}" if on else "not installed anywhere yet"))
    out(f"add or remove repositories: {install_url(app)}")
    if on:
        out("next: ham hub new <owner/repo>   (or, for a run that is here already: ham hub mirror <owner/repo>)")
    return 0 if on else 1


# --------------------------------------------------------------------------- what the hub asks of it

def pull_request(repo, head, base, title, body) -> str:
    """The address of the open pull request from `head` into `base`, opened now if there is none."""
    q = urllib.parse.urlencode({"head": f"{repo.partition('/')[0]}:{head}", "base": base, "state": "open"})
    there = call(repo, "GET", f"/pulls?{q}")
    return (there[0] if there else call(repo, "POST", "/pulls", {"title": title, "head": head, "base": base,
                                                                 "body": body}))["html_url"]


WORKFLOWS = ".github/workflows/"


def workflow_edits(root, base, sha, upstream) -> list:
    """The workflow files a change leaves different from both what it started from and the project's own branch
    (taking in what a person pushed there is not an edit). GitHub runs these with the repository's secrets."""
    def files(rev):
        out = git(root, "ls-tree", "-r", "-z", rev, "--", WORKFLOWS, check=False) if rev else ""
        return {ln.partition("\t")[2]: ln.partition("\t")[0] for ln in out.split("\0") if ln}
    before, after = files(base), files(sha)
    if before == after:
        return []
    theirs = files(upstream)
    return sorted(p for p in before.keys() | after.keys()
                  if after.get(p) != before.get(p) and after.get(p) != theirs.get(p))


@contextlib.contextmanager
def scratch_index():
    with tempfile.TemporaryDirectory(prefix="ham-index-") as d:
        yield {"GIT_INDEX_FILE": str(Path(d) / "index")}


def short(repo) -> bool:
    return bool(re.fullmatch(r"\w[\w.-]*/[\w.-]+", repo))
