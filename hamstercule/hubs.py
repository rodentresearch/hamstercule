"""Several runs on one machine: each project its own hub, its own port and its own path under one `tailscale
serve` address, and an index page at that address's root that lists them all.

    ~/ham-hub/<run>/         the hub's clone of the project, with the run in .hamstercule/
    ~/ham-hub/<run>.env      HAM_HOST=127.0.0.1, HAM_PORT and PATH for the `ham-hub@<run>` service
    (another --root, or HAM_HUB_ROOT: each service gets a drop-in that says where its run is)
    https://<machine>.<tailnet>.ts.net:9443/<run>     that run's hub, for the tailnet only
    https://<machine>.<tailnet>.ts.net:9443/          the index

`ham hub new <repo>` does all of it for one more project: clone, adopt, publish, port, service, path, password."""
from __future__ import annotations

import contextlib
import fcntl
import html
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

from . import githubapp, service as servicemod
from .service import HAM                    # this checkout's `ham`: the services run it, wherever it is kept
from .ws import WS, HamError

_user = servicemod.user


ROOT = Path(os.environ.get("HAM_HUB_ROOT") or "~/ham-hub").expanduser()
SERVE_PORT = 9443          # an HTTPS port Tailscale Funnel cannot open: the hubs stay on the tailnet
FIRST_PORT = 8790          # the first run's hub, as `ham hub serve` and ham-hub@.service default to
INDEX_PORT = 8770          # the index, as ham-index.service defaults to
HERE = Path(__file__).resolve().parent.parent


def _port(text):
    """A port number from an env file, or None for a missing or mistyped one (it is not this code's to fix)."""
    try:
        port = int(str(text).strip().strip('"'))
    except ValueError:
        return None
    return port if 0 < port < 65536 else None


def runs(root=ROOT) -> list:
    """The runs kept under `root`, each with what the index shows. Nothing secret is read."""
    out, now = [], time.time()
    for team_file in sorted(Path(root).glob(f"*/{WS}/team.json")):
        d = team_file.parent.parent
        try:
            team = json.loads(team_file.read_text())
            st = json.loads((d / WS / "state.json").read_text())
            board = json.loads((d / WS / "board" / "state.json").read_text()) if (d / WS / "board" / "state.json").exists() else {}
        except (OSError, ValueError):
            continue
        items = board.get("items", {})
        count = lambda *states: sum(1 for x in items.values() if x.get("state") in states)
        env = Path(root) / f"{d.name}.env"
        port = next((_port(ln.split("=", 1)[1]) for ln in (env.read_text().splitlines() if env.exists() else [])
                     if ln.startswith("HAM_PORT=")), None)
        try:                            # agents that can still log in: a revoked or expired one has no key left
            keys = json.loads((d / WS / "local" / "tokens.json").read_text())
            live = {r.get("member") for r in keys.values() if not r.get("expires") or r["expires"] >= now}
        except (OSError, ValueError, AttributeError, TypeError):
            live = set(team.get("members", {}))
        loop = board.get("loop") or {}
        try:
            cluster = json.loads((d / WS / "local" / "compute.json").read_text()).get("executors", {})
        except (OSError, ValueError, AttributeError):
            cluster = {}
        leased = {r.get("item") for r in (board.get("tasks") or {}).values()
                  if isinstance(r, dict) and r.get("state") == "leased" and r.get("item")}
        working = sum(1 for i, x in items.items() if x.get("state") in ("checking", "integrating")
                      or (x.get("state") == "open" and i in leased))
        open_ = sum(1 for i, x in items.items() if x.get("state") == "open" and i not in leased)
        out.append({"name": d.name, "dir": str(d), "url": team.get("url"), "port": port,
                    "loop": f"{loop.get('n', 1)}: {loop.get('phase', 'brainstorm')}" if loop else "", "executors": sum(1 for x in cluster.values() if isinstance(x, dict)
                                                                       and now - (x.get("t") or 0) <= 60),
                    "status": st.get("status"), "members": len(live & set(team.get("members", {}))),
                    "open": open_, "working": working,
                    "done": count("completed"), "pr": team.get("pr_url"), "mirror": team.get("mirror"),
                    "upstream": team.get("upstream")})
    return out


def executor_runs(token, root=ROOT) -> list:
    """The runs a cluster executor serves, for its key: each run kept here whose inventory (its own
    .hamstercule/local/cluster.toml, else the machine's) knows that key, as [{"name", "path"}], `path` being where
    `tailscale serve` publishes it (`new`). [] for any other token: the list says nothing to anyone else."""
    from . import compute
    out = []
    for team_file in sorted(Path(root).glob(f"*/{WS}/team.json")):
        d = team_file.parent.parent
        own = d / WS / "local" / "cluster.toml"
        if compute.key_at(own if own.is_file() else compute.HOME_INVENTORY, token):
            out.append({"name": d.name, "path": f"/{d.name}"})
    return out


def index_runs(token, root=ROOT) -> list | None:
    """What the index answers an executor at /v1/compute/runs: `executor_runs`, [] for a key of the machine's
    inventory while no run here knows it yet, None for any other token."""
    from . import compute
    got = executor_runs(token, root) if token else []
    return got if got or (token and compute.key_at(compute.HOME_INVENTORY, token)) else None


def free_port(root=ROOT, start=FIRST_PORT) -> int:
    """The first local port no run here uses and nothing listens on."""
    taken = {r["port"] for r in runs(root) if r["port"]}
    for env in Path(root).glob("*.env"):
        for ln in env.read_text().splitlines():
            if ln.startswith(("HAM_PORT=", "HAM_INDEX_PORT=")):
                taken.add(_port(ln.split("=", 1)[1]))
    for port in range(start, start + 500):
        if port in taken:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise HamError(f"no free port between {start} and {start + 500}")


@contextlib.contextmanager
def _ports(root):
    """Held while a port is picked and written down: two `ham hub new` at once do not pick the same one."""
    Path(root).mkdir(parents=True, exist_ok=True)
    with open(Path(root) / ".ports.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def env_value(value) -> str:
    """A value for a systemd env file: as it is when plain, else quoted so systemd reads it back unchanged."""
    value = str(value)
    if "\n" in value or "\r" in value:
        raise HamError(f"a line break in {value!r}: it cannot go into a service's settings")
    if re.fullmatch(r"[A-Za-z0-9_./:@%+,=~-]*", value):
        return value
    return '"' + re.sub(r'(["\\$`])', r"\\\1", value) + '"'


def tailnet_name() -> str | None:
    """This machine's name on the tailnet (machine.tailnet.ts.net), from Tailscale itself."""
    from . import tailscale
    return ((tailscale.status().get("Self") or {}).get("DNSName") or "").rstrip(".") or None


def serve_status() -> dict:
    """`tailscale serve status --json`, or {} when Tailscale is not here or nothing is served."""
    try:
        p = subprocess.run(["tailscale", "serve", "status", "--json"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if p.returncode != 0:
        return {}
    try:
        got = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _served_at(path, https=SERVE_PORT, status=None) -> str | None:
    """What `tailscale serve` currently serves at `path` on `https` (e.g. 'http://127.0.0.1:8790'), or None."""
    st = serve_status() if status is None else status
    web = st.get("Web") if isinstance(st, dict) else None
    if not isinstance(web, dict):
        return None
    want = "/" + path.strip("/") if path.strip("/") else "/"
    for host_port, cfg in web.items():
        if not isinstance(cfg, dict):
            continue
        port = str(host_port).rsplit(":", 1)[1] if ":" in str(host_port) else "443"
        if port != str(https):
            continue
        handlers = cfg.get("Handlers")
        if not isinstance(handlers, dict):
            continue
        for p, h in handlers.items():
            norm = "/" + str(p).strip("/") if str(p).strip("/") else "/"
            if norm != want or not isinstance(h, dict):
                continue
            target = h.get("Proxy") or h.get("Path") or h.get("Text")
            if target:
                return str(target)
    return None


def _proxies_port(target, port) -> bool:
    """Whether a `tailscale serve` handler target proxies to http(s)://127.0.0.1:<port> (or localhost/::1)."""
    if not target or port is None:
        return False
    u = urlparse(target)
    if u.scheme not in ("http", "https") or u.hostname not in ("127.0.0.1", "localhost", "::1"):
        return False
    if u.path not in ("", "/"):
        return False
    try:
        return u.port == int(port)
    except ValueError:
        return False


def _check_serve_path(path, port, https=SERVE_PORT, status=None):
    """Refuse to replace an existing `tailscale serve` mapping at `path` on `https` that serves another port."""
    norm = "/" + path.strip("/") if path.strip("/") else "/"
    served = _served_at(norm, https, status=status)
    if not served or _proxies_port(served, port):
        return
    if norm == "/":
        raise HamError(
            f"tailscale serve already maps / on :{https} to {served} (not the index on port {port}): "
            f"refusing to replace it. Move that run to /<run> first "
            f"(`tailscale serve --bg --https={https} --set-path=/<run> {served}`), "
            f"point its executors and members at the new /<run> address, "
            f"and remove the / mapping (`tailscale serve --https={https} --set-path=/ off`) before running `ham hub new`"
        )
    raise HamError(
        f"tailscale serve already maps {norm} on :{https} to {served} (not port {port}): "
        f"refusing to replace it. Pick another --run-name, or move or remove the existing {norm} mapping "
        f"(`tailscale serve --https={https} --set-path={norm} off`) first"
    )


def serve_path(path, port, https=SERVE_PORT) -> str:
    """Publish http://127.0.0.1:<port> at <path> of this machine's tailnet HTTPS address. Returns the error, if any."""
    try:
        p = subprocess.run(["tailscale", "serve", "--bg", f"--https={https}", f"--set-path={path}",
                            f"http://127.0.0.1:{port}"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)[-400:]
    return "" if p.returncode == 0 else (p.stderr or p.stdout).strip()[-400:]


def install_service(unit, instance=None, settings=()) -> str:
    """Copy a unit from deploy/ into the user's systemd directory and start it. `settings` are [Service] lines for
    this one instance, in a drop-in beside it: where its run is kept, which the unit alone can only assume to be
    ~/ham-hub. Returns the error, if any."""
    dest = Path("~/.config/systemd/user").expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / "deploy" / unit, dest / unit)
    name = unit.replace("@.service", f"@{instance}.service") if instance else unit
    if settings:
        (dest / f"{name}.d").mkdir(exist_ok=True)
        (dest / f"{name}.d" / "hamstercule.conf").write_text(
            "# written by `ham hub new`: where this run is kept\n[Service]\n" + "".join(f"{ln}\n" for ln in settings))
    for cmd in (["daemon-reload"], ["enable", "--now", name]):
        try:
            p = subprocess.run(["systemctl", "--user", *cmd], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)[-300:]
        if p.returncode:
            return (p.stderr or p.stdout).strip()[-300:]
    return ""


def clone(repo, dest, branch=None):
    """A GitHub `owner/name`, as the GitHub App where it is installed or through gh (it has the login), or any git URL."""
    env = None
    if githubapp.short(repo) and githubapp.installed(repo):
        cmd = ["git", "clone", "-q", *(["--branch", branch] if branch else []), "--",
               f"{githubapp.WEB}/{repo}.git", str(dest)]
        env = {**os.environ, **githubapp.auth_env(repo)}
    elif githubapp.short(repo) and shutil.which("gh"):
        cmd = ["gh", "repo", "clone", repo, str(dest), "--", "-q", *(["--branch", branch] if branch else [])]
    else:                               # `--`: a "repository" that starts with a dash is not an option to git
        # --no-local: a local path is sent as a pack, so a push or repack there meanwhile cannot break the clone
        cmd = ["git", "clone", "-q", "--no-local", *(["--branch", branch] if branch else []), "--", repo, str(dest)]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, env=env)
    if p.returncode:
        raise HamError(f"could not clone {repo}: {(p.stderr or p.stdout).strip()[-300:]}")


def _where(root, env, workdir) -> list:
    """A drop-in's lines for a run kept under `root`, with systemd's % escaped and the quoted value's \\ and ".
    The base unit's env file (under ~/ham-hub) is cleared first: settings of a run of the same name kept there
    must not leak into this one."""
    def q(p):
        p = str(p)
        if "\n" in p or "\r" in p:
            raise HamError(f"a line break in {p!r}: it cannot go into a service's settings")
        return p.replace("%", "%%")
    root_value = q(root).replace("\\", "\\\\").replace('"', '\\"')
    return ([f"WorkingDirectory={q(workdir)}"] if workdir else []) + [
        f'Environment="HAM_HUB_ROOT={root_value}"', "EnvironmentFile=", f"EnvironmentFile=-{q(Path(root) / env)}"]


def ensure_index(root=ROOT, https=SERVE_PORT, service=True, publish=True) -> list:
    """The index at the root of the tailnet address, set up once. Returns problems, if any."""
    env, problems = Path(root) / "index.env", []
    host = tailnet_name() if publish else None
    with _ports(root):
        if env.exists():
            return problems
        port = free_port(root, INDEX_PORT)
        if publish and host:
            _check_serve_path("/", port, https)
        env.write_text(f"HAM_INDEX_PORT={port}\nHAM_BIN={env_value(HAM)}\n")
    if service:
        err = install_service("ham-index.service", settings=_where(root, "index.env", None))
        if err:
            problems.append(f"the index did not start: {err}")
    if publish and host:
        err = serve_path("/", port, https)
        if err:
            problems.append(f"tailscale serve refused the index: {err}")
    return problems


def code_only(root, base, mirror, out) -> tuple:
    """`--code-only`: share a run whose mirror gets the landed code alone from the first push on, as nothing published
    can be recalled. It is made with no mirror, set to code-only, and only then given one. Returns (the hub, why the
    mirror could not be set, with the lines that finish it, or ''). A HamError means that nothing was made."""
    from . import board, hub as hubmod
    team = hubmod.Workspace(root).team()
    if team is not None:                # a plain `ham hub mirror origin` here would publish everything
        lines = ["ham hub mirror code-only"]
        if mirror and not team.get("mirror"):
            lines.append(f"ham hub mirror {shlex.quote(mirror)}")
        raise HamError("this workspace already has a team, so nothing was made. To have its mirror get the landed code "
                       f"alone, run in {root}{', in this order' if len(lines) > 1 else ''}:\n  " + "\n  ".join(lines))
    if mirror:
        hubmod.mirror_free(root, mirror, githubapp.installed(githubapp.remote_repo(root, mirror)))
        # What ham/main will start from: itself if it is there, else the champion's branch if that is, else `base`
        kept = next((ref for ref in (board.MAIN, hubmod.CHAMPION) if hubmod.rev(root, ref)), None)
        for ref in (base, kept):
            # --full-history: without it git leaves out a merged side branch that added the folder and removed it again
            sha = ref and hubmod.rev(root, ref) and hubmod.git(
                root, "log", "-1", "--full-history", "--format=%h", ref, "--not", f"--remotes={mirror}", "--", WS)
            if sha:
                raise HamError(
                    f"commit {sha}, in the history of {hubmod.short(ref)}, is not on {mirror} yet and has files under "
                    f"{WS}/: they would be published in the history of ham/main. Nothing was made. If it was pushed there "
                    f"already, `git fetch {shlex.quote(mirror)}` and run this again; else take the folder out of the "
                    "commits that are not published, or share the run with no mirror: --no-mirror")
    hubmod.init(root, None, base, None)

    def say(line):
        if not line.startswith("A hub that was started before this version"):       # this run has had none
            out(line)
    try:
        hubmod.set_mirror(root, "code-only", out=say)
        if mirror:
            hubmod.set_mirror(root, mirror, out=say)
    except HamError as e:
        h = hubmod.Hub(root)
        lines = [] if h.team().get("mirror_code_only") else ["ham hub mirror code-only"]
        if mirror:
            lines.append(f"ham hub mirror {shlex.quote(mirror)}")
        return h, f"{e}\nThe run is kept. Once the cause is mended, finish it in {root}:\n  " + "\n  ".join(lines)
    return hubmod.Hub(root), ""


def new(repo, name=None, root=ROOT, branch=None, discord=None, service=True, publish=True, https=SERVE_PORT,
        out=print, mirror=True, private=False) -> dict:
    """One more project on this machine, working from the end of this call: its hub set up, served, joinable. With
    `mirror` False the run is published nowhere but the hub: nothing is pushed to the repository it came from.
    With `private` that repository gets the landed code alone, from the first push on (`code_only`)."""
    from . import adopt as adoptmod, discord as discordmod, hub as hubmod
    root = Path(root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", name or Path(repo.rstrip("/")).name.removesuffix(".git")).strip("-")
    if not name:
        raise HamError("give the run a --run-name")
    if name.lower() in ("index", "v1", "mcp", "git"):   # reserved by the index and the hub's API routing
        raise HamError(f"a run cannot be called {name}: that name is reserved. Give it another --run-name")
    dest = root / name
    if dest.exists():
        raise HamError(f"{dest} exists already: a run of that name is here (`ham hub runs`), or pick another "
                       "--run-name")
    hook = None
    if discord:                         # before anything is made: a wrong one leaves no half-made run behind
        if discord.startswith("https://"):
            hook = discord.strip()
        elif (root / discord / WS).is_dir():
            hook = discordmod.settings(hubmod.Workspace(root / discord)).get("webhook")
        if not hook:
            raise HamError(f"--discord {discord}: give a webhook URL, or the name of a run here that posts to Discord "
                           "(`ham hub runs`)")
        if not discordmod.WEBHOOK.fullmatch(hook):
            raise HamError("--discord: not a Discord webhook address (https://discord.com/api/webhooks/<id>/<token>)")
    host = tailnet_name()
    if publish and host:                # before cloning: never replace an existing serve mapping for another port
        st = serve_status()
        if not (root / "index.env").exists():
            _check_serve_path("/", free_port(root, INDEX_PORT), https, status=st)
        _check_serve_path(f"/{name}", free_port(root), https, status=st)
    out(f"cloning {repo} into {dest} ...")
    clone(repo, dest, branch)
    mirror = "origin" if mirror and hubmod.git(dest, "remote", "get-url", "origin", check=False) else None
    try:
        if mirror:                      # before anything is set up: a refused run leaves nothing behind
            hubmod.mirror_free(dest, mirror, githubapp.installed(githubapp.remote_repo(dest, mirror)))
        adoptmod.adopt(dest, name=name, out=lambda line: out(f"  {line}"))
        if private:                     # what fails once the run is made comes back as `late`, and the folder stays: the
            h, late = code_only(dest, "HEAD", mirror, out)      # mirror may have a mark that only this run's history owns
        else:
            h, late = hubmod.init(dest, None, "HEAD", mirror), ""
    except HamError:
        shutil.rmtree(dest, ignore_errors=True)     # made by this call a moment ago
        raise
    # PATH as it is here: the checks `ham adopt` just ran found their tools on it (cargo, npm under nvm, go),
    # and the service, which starts with systemd's bare PATH, runs the same checks on every candidate
    with _ports(root):
        port = free_port(root)
        (root / f"{name}.env").write_text(f"HAM_HOST=127.0.0.1\nHAM_PORT={port}\n"
                                          f"HAM_BIN={env_value(HAM)}\n"
                                          f"PATH={env_value(os.environ.get('PATH', ''))}\n")
    url = f"https://{host}:{https}/{name}" if host else f"http://127.0.0.1:{port}"
    with h.ws.lock():
        team = h.team()
        team["url"] = url
        h.save_team(team)
    if hook:
        discordmod.configure(h.ws, url=hook)
    problems = ensure_index(root, https, service, publish) + ([late] if late else [])
    if service:
        err = install_service("ham-hub@.service", name, _where(root, f"{name}.env", dest))
        if err:
            problems.append(f"the service did not start: {err}")
    if publish and host:
        _check_serve_path(f"/{name}", port, https)
        err = serve_path(f"/{name}", port, https)
        if err:
            problems.append(f"tailscale serve refused: {err} (once: `sudo tailscale set --operator={servicemod.user()}`)")
    return {"name": name, "dir": str(dest), "port": port, "url": url, "problems": problems,
            "pr": "opens once the first change lands" if h.team().get("upstream") else None}


# --------------------------------------------------------------------------- the index

def _web(url) -> str:
    """`url` if it is an http(s) address, else '': a link from a run's files is never javascript: or data:."""
    return url if isinstance(url, str) and re.match(r"https?://", url, re.I) else ""


def index_html(items, host=None) -> str:
    rows = []
    for r in items:
        url, pr = _web(r["url"]), _web(r.get("pr"))
        pr = f'<a href="{html.escape(pr)}">pull request</a>' if pr else ""
        name = (f"<a href='{html.escape(url.rstrip('/'))}/'>{html.escape(r['name'])}</a>" if url
                else html.escape(r["name"]))
        status = html.escape(str(r['status'] or ''))
        rows.append(f"<tr><td><b>{name}</b></td>"
                    f"<td>{f'<span class=pill>{status}</span>' if status else ''}</td>"
                    f"<td class=num>{r['members']}</td>"
                    f"<td>{r['open']} open, <span class=busy>{r['working']} in progress</span>, "
                    f"<span class=dim>{r['done']} done</span></td>"
                    f"<td>{html.escape(r.get('loop') or '')}</td><td class=num>{r.get('executors') or ''}</td>"
                    f"<td>{html.escape(r.get('upstream') or '')} {pr}</td></tr>")
    body = ("<section class=card><div class=scroll><table><tr><th>Run</th><th>Rounds</th><th class=num>Agents</th>"
            "<th>Board</th><th>R&amp;D loop</th><th class=num>Executors online</th><th>GitHub</th></tr>"
            + "".join(rows) + "</table></div></section>") if rows else \
        "<section class=card><p>No runs here yet: <code>ham hub new &lt;repo&gt;</code>.</p></section>"
    from .httpd import THEME_CSS, THEME_SCRIPT, THEME_TOGGLE
    return ("<!doctype html><meta charset=utf-8><meta name=color-scheme content='light dark'>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Hamstercule</title><style>{THEME_CSS}.busy{{color:var(--busy)}}</style>"
            f"{THEME_SCRIPT}"
            f"<header class=top><h1>Hamstercule{' on ' + html.escape(host) if host else ''}</h1>"
            f"{THEME_TOGGLE}</header>{body}"
            "<p class=dim>To take part in a run, ask its owner for an invite: it shares this machine with you on "
            "Tailscale and comes with the one line to paste.</p>")


def logins(run_dir) -> set:
    """The Tailscale logins a run lets in (lowercased): people invited or joined, less those removed."""
    d = Path(run_dir) / WS
    try:
        people = json.loads((d / "local" / "people.json").read_text())
    except (OSError, ValueError):
        people = {}
    try:
        members = json.loads((d / "team.json").read_text()).get("members", {})
    except (OSError, ValueError, AttributeError):
        members = {}
    people = people if isinstance(people, dict) else {}
    low = lambda v: v.strip().lower() if isinstance(v, str) and v.strip() else None
    gone = {low(p.get("login")) for p in people.values() if isinstance(p, dict) and p.get("removed")}
    held = {low(p.get("login")) for p in people.values() if isinstance(p, dict) and not p.get("removed")}
    held |= {low(m.get("login")) for m in members.values() if isinstance(m, dict)}
    return held - gone - {None, ""}


def public_status(run_dir) -> bool:
    try:
        cfg = tomllib.loads((Path(run_dir) / WS / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return (cfg.get("team") or {}).get("public_status") is True


def visible(items, login, owner) -> list:
    """The runs one caller of the index may see: every run, for the machine's owner; for anyone else, the runs
    that let them in and those whose status page is public. Someone shared onto the machine for one run does not
    learn of the others."""
    who = login.strip().lower() if isinstance(login, str) else ""
    own = owner.strip().lower() if isinstance(owner, str) else ""
    if who and who == own:
        return items
    return [r for r in items if public_status(r["dir"]) or (who and who in logins(r["dir"]))]


def index_mark(root=ROOT) -> Path:
    """The index's selfupdate marker (under `root`, beside the runs: no run's folder)."""
    return Path(root) / ".ham-index" / "selfupdate.json"


def serve_index(root=ROOT, host="127.0.0.1", port=INDEX_PORT, every=30):
    """The index page, behind `tailscale serve` (which says who is calling in Tailscale-User-Login). Every
    `every` seconds it looks whether the clone it runs from was moved on by another process (the hub of the run
    that develops Hamstercule) and, when so, stops serving and restarts onto it (selfupdate.join); a start that
    fails runs the old commit from a copy of its own (selfupdate.run_copy). The index keeps nothing in memory."""
    from . import selfupdate, tailscale
    from .httpd import SECURITY_HEADERS, Server
    info = {"name": tailnet_name(), "owner": tailscale.self_login()}

    class Index(BaseHTTPRequestHandler):
        timeout = 30

        def do_GET(self):
            path, ctype = urlparse(self.path).path.rstrip("/"), "text/plain; charset=utf-8"
            if self.headers.get("Tailscale-Funnel-Request"):
                data, code = b"not on the public internet", 403
            elif path == "/v1/compute/runs":       # an executor of the cluster asks which runs to serve
                auth = self.headers.get("Authorization", "")
                got = index_runs(auth[7:].strip() if auth.startswith("Bearer ") else "", root)
                data, code = json.dumps({"runs": got} if got is not None else
                                        {"error": "an executor's key, as `ham cluster keys` gave it"}).encode(), \
                    200 if got is not None else 401
                ctype = "application/json"
            elif path in ("", "/runs.json"):
                from . import peers
                if not info["owner"]:               # tailscaled may have come up after ham-index started
                    info["owner"] = tailscale.self_login()
                if not info["name"]:
                    info["name"] = tailnet_name()
                login = self.headers.get("Tailscale-User-Login", "").strip()
                if login and not peers.from_tailscale(self.client_address, self.server.server_address):
                    login = ""          # a program on this machine, not Tailscale, sent it
                items = visible(runs(root), login, info["owner"])
                if path:            # no local port or folder: they are this machine's business
                    data, ctype = json.dumps([{k: v for k, v in r.items() if k not in ("dir", "port")}
                                              for r in items]).encode(), "application/json"
                else:
                    data, ctype = index_html(items, info["name"]).encode(), "text/html; charset=utf-8"
                code = 200
            else:
                data, code = b"not found", 404
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    mark, commit = index_mark(root), selfupdate.running()
    server, new = Server((host, port), Index), None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        time.sleep(min(every, 1))
        selfupdate.healthy(mark)            # serving: a fresh start onto new code stays
        while new is None:
            time.sleep(every)
            new, _ = selfupdate.moved_by_sibling(selfupdate.HERE, commit, mark)
    finally:
        server.shutdown()
        server.server_close()
    print(f"restarting onto {new[:10]}, which {selfupdate.HERE} was moved to", flush=True)
    why = selfupdate.join_or_stay(mark, new, selfupdate.HERE, commit, mark.parent / "code")
    print(f"could not restart onto {new[:10]}: {why}; restarting on the code it ran", flush=True)
    selfupdate.exec_again()


# --------------------------------------------------------------------------- setting a machine up as a hub

def _run(cmd, timeout=30) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def shown(how) -> str:
    """A step's command as a person would type it."""
    return how[2] if how[:2] == ["sh", "-c"] else shlex.join(how)


def setup_steps() -> list:
    """What a machine needs to host runs, each as (what, done, how to do it: a command, as a list of its words, or a
    sentence)."""
    from . import tailscale
    user = servicemod.user()
    have_ts = bool(shutil.which("tailscale"))
    st = tailscale.status() if have_ts else {}
    running = st.get("BackendState") == "Running"
    try:
        operator = json.loads(_run(["tailscale", "debug", "prefs"])[1] or "{}").get("OperatorUser") == user if running else False
    except ValueError:
        operator = False
    linger = _run(["loginctl", "show-user", user, "-p", "Linger"])[1].strip() == "Linger=yes" if shutil.which("loginctl") else None
    return [
        ("Tailscale installed", have_ts, ["sh", "-c", "curl -fsSL https://tailscale.com/install.sh | sh"]),
        ("Tailscale signed in", running, ["sudo", "tailscale", "up"]),
        ("`tailscale serve` allowed without sudo", operator, ["sudo", "tailscale", "set", f"--operator={user}"]),
        *([("GitHub App, to publish as", True, "")] if githubapp.load() else [
            ("GitHub CLI installed", bool(shutil.which("gh")), "install gh: https://github.com/cli/cli#installation"),
            ("GitHub CLI signed in (or, with no login of yours kept here: `ham hub app <owner>`)",
             bool(shutil.which("gh")) and _run(["gh", "auth", "status"])[0] == 0, ["gh", "auth", "login"])]),
        ("hubs keep running after you log out", linger, ["sudo", "loginctl", "enable-linger", user]),
        ("Tailscale's API, so invites share this machine", tailscale.configured() and not tailscale.expired(),
         "credentials"),
    ]


SHARED_RULE = """  To let the people you invite reach the hubs and nothing else on this machine, in the access controls
  ({console}/acls):
    - where a rule lets everyone in ("src": ["*"]), make it "src": ["autogroup:member"], so it no longer covers
      people a machine was only shared with;
    - add this rule, to the "grants" list (make one if there is none):
        {{"src": ["autogroup:shared"], "dst": ["{host}"], "ip": ["tcp:{port}"]}}"""


def use_token(api_key) -> str:
    """Check a Tailscale access token and keep it. Returns '' or why it will not do."""
    from . import tailscale
    api_key = str(api_key or "").strip()
    try:
        info = tailscale.key_info(api_key)
    except HamError as e:
        return str(e)
    if info["scoped"]:
        return ("that is a scoped token, and Tailscale shares a machine only for a person's own token: "
                f"{tailscale.KEYS_PAGE}, Generate access token (no scopes to choose)")
    tailscale.save_credentials(api_key, info["expires"])
    return ""


def setup(ask, out=print, api_key=None, yes=False) -> int:
    """Check each thing a hub machine needs; offer to do each one missing (a command it runs, or the Tailscale
    token it asks for). `ask(question, secret=False)` answers from the person; None when nobody can answer."""
    from . import tailscale
    if api_key == "-":                  # asked for, not typed: a full-access token stays out of the shell's history
        api_key = (ask("  Paste a new Tailscale access token (tskey-api-…; empty to skip): ", secret=True) or "").strip()
    if api_key:
        why = use_token(api_key)
        if why:
            out(f"  the Tailscale token was not kept: {why}")
    missing = 0
    for what, done, how in setup_steps():
        if done or done is None:
            out(f"  ok    {what}" if done else f"  --    {what}: not this machine's kind (skipped)")
            if what.startswith("Tailscale's API") and done and tailscale.expiry_warning():
                out(f"        but it expires on {tailscale.credentials()['expires'][:10]}: to renew it now, run "
                    f"`ham hub setup --tailscale-key`, which asks for it (make it at {tailscale.KEYS_PAGE})")
            continue
        if how == "credentials":
            out(f"  TODO  {what}" + (f" (the token here expired on {tailscale.credentials()['expires'][:10]})" if tailscale.expired() else "") + "\n"
                f"        Make an access token of your own: {tailscale.KEYS_PAGE}, Generate access token. Tailscale\n"
                "        shares a machine only for a person's own token (not a scoped one, not an OAuth client). It\n"
                "        can do what you can in the admin console, and expires within 90 days: then ham asks again.")
            key = ask("        Paste it here (tskey-api-…; empty to skip): ", secret=True)
            why = use_token(key.strip()) if key else "skipped"
            out(f"  ok    {what} (kept in {tailscale.cred_path()}, readable only by you)" if not why else
                f"        {why}")
            missing += bool(why)
            continue
        if isinstance(how, str):        # a sentence: nothing to run for the person
            out(f"  TODO  {what}: {how}")
            missing += 1
            continue
        answer = "y" if yes else ask(f"  TODO  {what}. Run `{shown(how)}` now? [Y/n] ")
        if answer is None:
            out(f"        run: {shown(how)}")
            missing += 1
            continue
        if answer.strip().lower() in ("", "y", "yes"):
            try:                        # its words as they are: no shell reads them
                code = subprocess.run(how).returncode
            except OSError:
                code = 127
            out(f"        {'done' if code == 0 else f'that failed (exit {code})'}")
            missing += code != 0
        else:
            missing += 1
    host = next(iter((tailscale.status().get("Self") or {}).get("TailscaleIPs") or []), "<this machine's Tailscale IP>")
    out("\n" + SHARED_RULE.format(console=tailscale.CONSOLE, host=host, port=SERVE_PORT))
    out("\n" + ("This machine is ready to host runs: `ham hub new <owner/repo>`, then `ham hub invite <email>`."
                if not missing else f"{missing} thing(s) still to do: run `ham hub setup` again once they are."))
    return 1 if missing else 0
