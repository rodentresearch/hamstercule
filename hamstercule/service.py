"""A joined clone's standing agent in the background, kept running by what this machine has: a systemd user
service on Linux, a launchd agent on macOS, or else a plain background process (until the machine restarts).
`ham join` starts it when the person says yes; `ham agent --background` and `ham agent --stop` do it later."""
from __future__ import annotations

import hashlib
import json
import math
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .ws import HamError, write_private

HERE = Path(__file__).resolve().parent.parent
HAM = HERE / "bin" / "ham"
UNIT = "ham-agent@.service"
# What may go into the agent's flags. The systemd unit splits them on spaces, so a value with a space, a quote,
# a glob or a `$` would become words or code of its own: a flag outside this set is refused instead.
SAFE = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+")
STOP_WAIT = 70          # seconds a background process gets to hand its tasks back (a node waits 30 for its agents)
STARTUP_WAIT = 5        # seconds a service just started is watched for an exit, before it is said to be working


def _run(*cmd) -> tuple:
    try:
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=60)
        return p.returncode, (p.stderr or p.stdout).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def how() -> str:
    """How this machine keeps a program running: 'systemd', 'launchd' or 'process'."""
    if os.environ.get("HAM_BACKGROUND"):
        return os.environ["HAM_BACKGROUND"]
    if sys.platform == "darwin" and shutil.which("launchctl"):
        return "launchd"
    if shutil.which("systemctl") and _run("systemctl", "--user", "show-environment")[0] == 0:
        return "systemd"
    return "process"


def flags(harness="") -> list:
    return ["--harness", harness] if harness else []


def user() -> str:
    """This account's login name, from the system rather than $USER, which a service or `sudo -E` may not set."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return os.environ.get("USER") or ""


def agent_args(harness="", parallel=1, idle=None, sandbox=True, binds=()) -> list:
    """The `ham` arguments the background agent runs with, each checked: they end up in a service's environment
    file and are split into words there. Its agents run in a sandbox unless `sandbox` is False (`--no-sandbox`,
    kept in the service's flags so that a restart runs them the same way); `binds` are more paths they may read."""
    if harness and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", harness):
        raise HamError(f"--harness {harness!r} is not the name of an agent program (`ham join --help` lists them)")
    if isinstance(parallel, bool) or not isinstance(parallel, int) or parallel < 1:
        raise HamError(f"--parallel must be a whole number of at least 1, not {parallel!r}")
    extra = [*flags(harness), *([] if sandbox else ["--no-sandbox"])]
    for b in binds or ():
        extra += ["--bind", os.path.expanduser(str(b))]     # no shell in between to expand a ~
    if idle is not None:
        if not isinstance(idle, (int, float)) or isinstance(idle, bool) or not math.isfinite(idle) or idle < 0:
            raise HamError(f"--idle must be a number of minutes, not {idle!r}")
        if idle > 0:
            extra += ["--idle", f"{float(idle):g}"]
    for word in extra:
        if not SAFE.fullmatch(word):
            raise HamError(f"{word!r} cannot be given to an agent in the background (only letters, digits and "
                           "_@%+=:,./~- are kept intact by the service): rename or link it, or run `ham agent` in a "
                           "terminal with it")
    return ["agent", "--parallel", str(parallel), *extra]


def _env_value(value) -> str:
    """One value of a systemd environment file, in double quotes, with the characters that are special there
    escaped. A line break would start a new variable, so it is refused."""
    value = str(value)
    if any(c in value for c in "\n\r\0"):
        raise HamError(f"{value!r} holds a line break, which a service's environment cannot carry")
    return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'


def env_text(args, path) -> str:
    """The agent.env the systemd unit reads: how many tasks at once, the agent's flags, which `ham`, and PATH."""
    return "".join(f"{k}={_env_value(v)}\n" for k, v in (
        ("HAM_PARALLEL", args[2]), ("HAM_AGENT_FLAGS", " ".join(args[3:])), ("HAM_BIN", HAM), ("PATH", path)))


def _instance(proj) -> str:
    p = subprocess.run(["systemd-escape", "--path", str(proj)], capture_output=True, text=True)
    if p.returncode:
        raise HamError(f"systemd-escape failed: {p.stderr.strip()}")
    return p.stdout.strip()


def _label(proj) -> str:
    return f"com.hamstercule.agent.{hashlib.sha1(str(proj).encode()).hexdigest()[:10]}"


def _plist(proj) -> Path:
    return Path("~/Library/LaunchAgents").expanduser() / f"{_label(proj)}.plist"


def plist_data(proj, args, path) -> dict:
    """The launchd agent: `ham` and its arguments as a list, so nothing in them is read by a shell."""
    log = str(Path(proj) / ".ham-node" / "agent.log")
    return {"Label": _label(proj), "ProgramArguments": [str(HAM), *args], "WorkingDirectory": str(proj),
            "EnvironmentVariables": {"PATH": path}, "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
            "StandardOutPath": log, "StandardErrorPath": log}


def _exit_word(code) -> str:
    """How a program ended, in words: `code` is its exit code, or minus the signal that ended it."""
    return f"killed by signal {-code}" if code < 0 else f"exit code {code}"


def _systemd_health(name) -> tuple:
    """(running, last exit) of the service `name`, as systemd has it. `running` is None when it does not say, or is
    still starting it; the last exit is None when there was none, or it is not known. A unit that waits to be
    started again after a crash is `activating` to systemd (sub-state auto-restart): that is not running."""
    code, out = _run("systemctl", "--user", "show", name, "-p",
                     "ActiveState,SubState,ExecMainCode,ExecMainStatus")
    got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if code == 0 else {}
    state, last = got.get("ActiveState", ""), None
    # ExecMainCode is how the main process ended (waitid's CLD_*): 0 not yet, 1 exited, 2 or 3 killed by a signal
    if got.get("ExecMainCode") in ("1", "2", "3") and got.get("ExecMainStatus", "").isdigit():
        last = int(got["ExecMainStatus"]) * (1 if got["ExecMainCode"] == "1" else -1)
    if state in ("active", "reloading"):
        return True, last
    if state in ("inactive", "failed", "deactivating") or got.get("SubState", "").startswith("auto-restart"):
        return False, last
    return None, last


def _launchd_health(label) -> tuple:
    """(running, last exit) of the launchd agent `label`, as `_systemd_health`. A plist that is loaded is not an
    agent that runs: only a pid says so. With neither a pid nor an exit it is still to be started (None)."""
    code, out = _run("launchctl", "print", f"gui/{os.getuid()}/{label}")
    if code == 0:
        got = {}
        for key, value in re.findall(r"^\s*(state|pid|last exit code|last terminating signal) = (.*)$", out, re.M):
            got.setdefault(key, value.strip())          # the agent's own come first, then those of nested blocks
        last = None
        if m := re.match(r"-?\d+", got.get("last exit code", "")):     # else "(never exited)"
            last = int(m[0])
        if not last and (m := re.search(r"(\d+)$", got.get("last terminating signal", ""))):    # "Killed: 9"
            last = -int(m[1])
        if got.get("pid", "0").isdigit() and int(got.get("pid", "0")) or got.get("state") == "running":
            return True, last
        return (None if last is None else False), last
    code2, out2 = _run("launchctl", "list", label)
    if code2 == 0:
        pid = re.search(r'"PID" = (\d+);', out2)
        m = re.search(r'"LastExitStatus" = (\d+);', out2)              # as wait() gives it: 512 is exit code 2
        last = None if m is None else -(int(m[1]) & 127) if int(m[1]) & 127 else int(m[1]) >> 8
        if pid:
            return True, last
        return (False if last else None), last          # 0 is also what one that never ran has
    return (False if "could not find service" in (out + out2).lower() else None), None


def _watch(health) -> tuple:
    """Watch a service just started for STARTUP_WAIT seconds, or until it has exited: its last (running, exit).
    One that crashed and was started again within that time counts as exited."""
    deadline = time.monotonic() + STARTUP_WAIT
    while True:
        running, last = health()
        if last:
            return False, last
        if running is False or time.monotonic() >= deadline:
            return running, last
        time.sleep(0.25)


def _verdict(health, take_away, logs, tail=lambda: "") -> str:
    """What a service just started came to, in words that claim no more than was seen. One that failed is taken away
    again, so that it is not started over and over, and is an error with its exit status."""
    running, last = _watch(health)
    if running:
        return "working in the background"
    if running is None:
        return f"started in the background, but not seen running within {STARTUP_WAIT} seconds (look at its logs)"
    if last == 0:
        return "not running now: it was started in the background and finished at once, with exit code 0"
    said = tail()
    take_away()
    raise HamError("the background agent did not stay up: "
                   + (f"it ended right after it started ({_exit_word(last)})" if last else "it is not running, and "
                      "the system gives no exit status")
                   + ". The service was taken away again, so it does not restart over and over."
                   + (f"\n  it said: {said}" if said else "") + f"\n  logs: {logs}")


def _tail(log, since) -> str:
    """The end of what was written to `log` after its first `since` bytes."""
    try:
        with open(log, "rb") as f:
            f.seek(since)
            return f.read().decode(errors="replace").strip()[-600:]
    except OSError:
        return ""


def _check_sandbox(node):
    """Refuse a service whose agent would refuse to run: one that needs a sandbox where none can be made exits at
    once, each time it is started. A clone that joined with --no-sandbox (its node.json) needs none."""
    from . import drive
    try:
        cfg = json.loads((node / "node.json").read_text())
    except (OSError, ValueError):
        cfg = {}
    if not (isinstance(cfg, dict) and cfg.get("sandbox", True) is False):
        drive.need_sandbox()


def start(proj, harness="", parallel=1, idle=None, sandbox=True, binds=()) -> str:
    """Start the clone's standing agent in the background, to keep running. Returns what was done and how to stop.
    One started another way before (a process, then a service) is stopped first, so there is only ever one.
    A service is registered only where its agent can run, and is an error when it exits right after its start."""
    proj = Path(proj).resolve()
    node = proj / ".ham-node"
    if not (node / "node.json").exists():
        raise HamError(f"{proj} is not a joined clone: `ham join` first")
    args = agent_args(harness, parallel, idle, sandbox, binds)
    path = os.environ.get("PATH", "")
    via = how()
    if sandbox and via in ("systemd", "launchd"):
        _check_sandbox(node)                    # before anything is stopped, written or registered
    for other, fn in (("systemd", _stop_systemd), ("launchd", _stop_launchd), ("process", _stop_process)):
        if other != via or via == "process":    # a process started before is replaced, not left running
            fn(proj)
    if (node / "agent.pid").exists():
        raise HamError("the background agent started before is still handing its tasks back; run this again in a "
                       "minute")
    if via == "systemd":
        dest = Path("~/.config/systemd/user").expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(HERE / "deploy" / UNIT, dest / UNIT)
        write_private(node / "agent.env", env_text(args, path))
        name = f"ham-agent@{_instance(proj)}.service"
        for cmd in (["daemon-reload"], ["enable", "--now", name], ["restart", name]):
            code, out = _run("systemctl", "--user", *cmd)
            if code:
                raise HamError(f"systemctl --user {' '.join(cmd)} failed: {out[-300:]}")
        logs = f"journalctl --user -u '{name}' -f"
        said = _verdict(lambda: _systemd_health(name), lambda: _stop_systemd(proj), logs)
        who = user()
        linger = _run("loginctl", "show-user", who, "-p", "Linger")[1].strip() == "Linger=yes"
        return (f"{said}, as the systemd service {name}"
                + ("" if linger else f" (it stops when you log out; to keep it running: sudo loginctl enable-linger {who})")
                + f".\n  logs: {logs}\n  stop: ham agent --stop (in {proj})")
    if via == "launchd":
        plist, log = _plist(proj), node / "agent.log"
        plist.parent.mkdir(parents=True, exist_ok=True)
        with open(plist, "wb") as f:
            plistlib.dump(plist_data(proj, args, path), f)
        uid = os.getuid()
        _run("launchctl", "bootout", f"gui/{uid}/{_label(proj)}")
        since = log.stat().st_size if log.exists() else 0
        code, out = _run("launchctl", "bootstrap", f"gui/{uid}", str(plist))
        if code:
            code, out = _run("launchctl", "load", "-w", str(plist))
        if code:
            raise HamError(f"launchctl could not start it: {out[-300:]}")
        said = _verdict(lambda: _launchd_health(_label(proj)), lambda: _stop_launchd(proj), log,
                        lambda: _tail(log, since))
        return (f"{said} (launchd agent {_label(proj)}; it starts again when you log in).\n"
                f"  logs: {log}\n  stop: ham agent --stop (in {proj})")
    log = node / "agent.log"
    with open(log, "ab") as f:
        p = subprocess.Popen([str(HAM), *args], cwd=proj, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             start_new_session=True)
    write_private(node / "agent.pid", json.dumps({"pid": p.pid, "started": _started(p.pid)}), mode=0o644)
    return (f"working in the background (process {p.pid}; it does not start again after a restart: run "
            f"`ham agent --background` in {proj} then).\n  logs: {log}\n  stop: ham agent --stop (in {proj})")


def _started(pid) -> str | None:
    """When process `pid` started, as the system says; None when there is no such process or it has exited. Two
    processes with one number never share this, so it tells the agent started here from a later one."""
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{int(pid)}/stat") as f:
                rest = f.read().rsplit(")", 1)[1].split()
            state, started = rest[0], rest[19]
        except (OSError, IndexError, ValueError):
            return None
        if state in ("Z", "X"):             # exited; if it was ours, collect it
            try:
                os.waitpid(int(pid), os.WNOHANG)
            except OSError:
                pass
            return None
        return started
    code, out = _run("ps", "-o", "stat=", "-o", "lstart=", "-p", str(int(pid)))
    if code or not out or out.startswith("Z") or len(out.split(None, 1)) < 2:
        return None
    return out.split(None, 1)[1]


def _ours(pid) -> bool:
    """Is process `pid` a `ham` (of an agent.pid from before start times were kept)?"""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            return b"hamstercule" in f.read()
    except OSError:
        code, out = _run("ps", "-o", "command=", "-p", str(int(pid)))
        return code == 0 and ("hamstercule" in out or "/bin/ham" in out)


def _stop_systemd(proj) -> str | None:
    if not (shutil.which("systemctl") and shutil.which("systemd-escape")):
        return None
    name, said = f"ham-agent@{_instance(proj)}.service", None
    if _run("systemctl", "--user", "is-enabled", name)[0] == 0 or _run("systemctl", "--user", "is-active", name)[0] == 0:
        _run("systemctl", "--user", "disable", "--now", name)
        said = f"stopped the service {name}"
    (proj / ".ham-node" / "agent.env").unlink(missing_ok=True)
    return said


def _stop_launchd(proj) -> str | None:
    if not _plist(proj).exists():
        return None
    _run("launchctl", "bootout", f"gui/{os.getuid()}/{_label(proj)}")
    _plist(proj).unlink()
    return f"stopped the launchd agent {_label(proj)}"


def _stop_process(proj, wait=None) -> str | None:
    """Stop the background process, if it is still the one started here: a number in agent.pid may since have
    gone to another process, which is left alone. The file goes only once the process has exited."""
    pid_file = proj / ".ham-node" / "agent.pid"
    try:
        text = pid_file.read_text().strip()
    except OSError:
        return None
    try:
        rec = json.loads(text)
        has_started = isinstance(rec, dict) and "started" in rec
        pid, was = (int(rec["pid"]), rec.get("started")) if isinstance(rec, dict) else (int(rec), None)
    except (ValueError, TypeError, KeyError):
        pid_file.unlink(missing_ok=True)
        return None
    now = _started(pid)
    if now is None or (now != was if has_started else not _ours(pid)):
        pid_file.unlink(missing_ok=True)            # it exited already
        return None
    try:
        os.kill(pid, signal.SIGTERM)                # as Ctrl-C: its agents stop and their tasks go back
    except OSError:
        pass
    deadline = time.time() + (STOP_WAIT if wait is None else wait)
    while _started(pid) == now and time.time() < deadline:
        time.sleep(0.2)
    if _started(pid) == now:
        return f"asked process {pid} to stop; it is still handing its tasks back (`ham agent --stop` again to check)"
    pid_file.unlink(missing_ok=True)
    return f"stopped process {pid}"


def stop(proj, quiet=False) -> str:
    """Stop the clone's background agent, whichever way it was started, and take it away. Its tasks go back."""
    proj = Path(proj).resolve()
    done = [d for d in (_stop_systemd(proj), _stop_launchd(proj), _stop_process(proj)) if d]
    if not done and not quiet:
        return "nothing was working in the background here"
    return "; ".join(done)


def _state(running, last) -> tuple:
    """(active, state) for `status`: a service that is loaded but whose agent crashed is not active."""
    if running:
        return True, "active"
    if running is None:
        return None, "not confirmed"
    return False, f"crash-looping, last {_exit_word(last)}" if last else "inactive"


def _systemd_status(proj) -> dict | None:
    if not ((proj / ".ham-node" / "agent.env").exists() and shutil.which("systemctl") and shutil.which("systemd-escape")):
        return None
    who = user()
    try:
        name = f"ham-agent@{_instance(proj)}.service"
    except HamError:
        return {"via": "systemd", "name": None, "active": None, "state": "not confirmed",
                "logs": None, "linger": None, "user": who}
    active, state = _state(*_systemd_health(name))
    if active is False and _run("systemctl", "--user", "is-failed", name)[1].strip() == "failed":
        state = state.replace("crash-looping", "failed")        # systemd gave up on it: it is not started again
    lcode, lout = _run("loginctl", "show-user", who, "-p", "Linger")
    linger = (lout.strip() == "Linger=yes") if lcode == 0 else None
    return {"via": "systemd", "name": name, "active": active, "state": state,
            "logs": f"journalctl --user -u '{name}' -f", "linger": linger, "user": who}


def _launchd_status(proj) -> dict | None:
    if not (_plist(proj).exists() and shutil.which("launchctl")):
        return None
    label = _label(proj)
    log = str(proj / ".ham-node" / "agent.log")
    active, state = _state(*_launchd_health(label))
    return {"via": "launchd", "name": label, "active": active, "state": state,
            "logs": log, "linger": None, "user": user()}


def _process_status(proj) -> dict | None:
    pid_file = proj / ".ham-node" / "agent.pid"
    if not pid_file.exists():
        return None
    log = str(proj / ".ham-node" / "agent.log")
    try:
        rec = json.loads(pid_file.read_text().strip())
        pid, was = (int(rec["pid"]), rec.get("started")) if isinstance(rec, dict) else (int(rec), None)
    except (OSError, ValueError, TypeError, KeyError):
        return {"via": "process", "name": None, "active": None, "state": "not confirmed",
                "logs": log, "linger": None, "user": user()}
    now = _started(pid)
    alive = now is not None and (now == was if was else _ours(pid))
    return {"via": "process", "name": f"process {pid}", "active": alive,
            "state": "active" if alive else "inactive", "pid": pid,
            "logs": log, "linger": None, "user": user()}


def status(proj) -> dict:
    """Read back whether this clone's background agent is running, from systemd, launchd or its pid."""
    proj = Path(proj).resolve()
    found = [r for r in (_systemd_status(proj), _launchd_status(proj), _process_status(proj)) if r is not None]
    for r in found:
        if r["active"]:
            return r
    if found:
        return found[0]
    return {"via": None, "name": None, "active": False, "state": "not running",
            "logs": str(proj / ".ham-node" / "agent.log"), "linger": None, "user": user()}
