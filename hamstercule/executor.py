"""`ham executor serve`: a machine that runs the compute jobs a hub places on it (compute.py).

Every BEAT seconds it tells the hub what it sees and which jobs it runs, and is told which to start and which to
stop. A job runs in a scratch directory of its own: the job's files (a tar the hub keeps as a blob), the run's
linked data from this machine's data directory, and the command run there as it is. Where task-spooler (`tsp`) is
installed the command goes through this user's queue there, so the machine runs as many jobs at once as the hub
gives it slots and no more, and `tsp -l` on the machine lists them; a job's time limit counts from when it starts,
not from when it joins the queue. Its whole process group is ended at its time limit or when the hub says stop.
Each beat to a run's hub names the jobs it runs for that run (`own`); the hub says stop for each one it does not
have live there (canceled, its task's lease ended, or unknown to it), again at every beat while it still runs.
Its output streams to the hub as it comes; the files it declared come back as blobs. Each beat says how much space
the filesystem of its work folder has (`disk`), and that of its container runtime's image storage where it is
another filesystem (`image_disk`), and for NOSPACE_HOLD seconds after a job found none there, that it
has none: the hub places nothing here meanwhile, and such a job, which never started, goes back to its queue. The executor logs in with a
key of its own (`ham cluster keys`), whose sha256 the hub's cluster.toml keeps.

A job the hub gives a `container` runs in the project's image (compute.py: `container`). The image is built here,
on this machine, never on a member's: inside the job's own queued command, so the build waits its turn in the
queue like the job, and its output is the start of the job's log. It is tagged by a hash of the Dockerfile and of
the files its COPY and ADD lines take (`context_hash`), so a second job with the same inputs uses it as it is. The
job then runs in it with its files mounted at the same path as here, as `ham` (rootless Podman: the container's
root is `ham`; Docker: --user), a GPU job with its card (Podman: CDI, `nvidia.com/gpu=<index>`; Docker: --gpus).
The result names the image by its digest; each beat lists the images this machine keeps (`images`).

One executor serves every run hosted at its hub's address (hubs.py: each run its own hub at `/<run>`, an index at
the root). Every DISCOVER seconds it asks the root which runs know its key (`runs`, the index's /v1/compute/runs)
and beats each of them from a thread of its own (`link`), so a run that is added or removed is picked up or dropped
while it runs, and a hub that is down is said once and tried again every few seconds without holding up the
others. Where the root is a hub itself, or not an index, it serves the address it was given, as one run. The hubs
of one machine place on one shared record (compute.py: `Machine`), so its slots and its hosts' limits hold across
runs.

An executor that dies while jobs run (killed, or restarted outside systemd) leaves them running with nobody
tracking them. So each executor holds a lock of its own in its work folder while it lives (`owners/<token>.lock`),
labels the containers of its jobs with its token, and keeps a record of each running job's process groups
(`jobs/<job>.json`) until the job ends. A starting executor (`reap`) kills what such a record or label names when
its owner's lock is free, its owner dead, and says each; what a live executor of the same work folder runs is
left alone, as is anything not started for a job.

With HAM_ISOLATED_JOBS=1 in this machine's environment (off by default) a job runs in a container or not at all:
one without a container fails, checks included. The container, and the steps of an image's build, have no network;
the container has no capabilities, can gain no privileges, and is bounded in processes, CPUs and RAM (`limits`).
The run's data is only the folder given here (`--data`, not one the hub names), mounted read-only, and refused
where it would show a control socket or the system (`check_data`). Images built this way have tags of their own
and take no layer from the others' cache. Base images and a ready `image` are still pulled over the network, by
the runtime itself; a job and its host still share a kernel.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from pathlib import Path

from . import compute, gate, selfupdate
from .ws import HamError

OUTPUT_FILES = 200        # files one --output folder brings back at most
RUNTIMES = ("podman", "docker")     # the container runtime, the first found: rootless Podman where it is installed
IMAGE_REPO = "ham-env"              # the images built here: ham-env:<the start of their inputs' hash>
IMAGES_EVERY = 60                   # seconds between two listings of the images, unless a job ended
DISCOVER = 30                       # seconds between two askings of the address's root which runs it serves
NOSPACE_HOLD = 60                   # seconds a beat says the disk is full after a job found no space here
PIDS, PIDS_MAX = 512, 4096          # an isolated job's processes: unless it asks (`pids`), and at most
ISOLATED_CPUS = 4                   # its CPUs unless it asks (`cpus`); a heavy CPU job has them all
RUSTC_GB = 2                        # RAM one rustc of a build takes, about: see CARGO_JOBS
# Run as a job leaves the queue: unless the job's environment sets it, cargo runs no more compilers at once than
# the RAM free then holds at RUSTC_GB each (one at least, the CPUs at most), so one build cannot push the machine
# into swap. Exported, and passed into a job's container (`in_container`).
CARGO_JOBS = ('[ -n "${CARGO_BUILD_JOBS:-}" ] || CARGO_BUILD_JOBS=$(awk -v c="$(nproc 2>/dev/null || echo 1)" '
              f"'/^MemAvailable:/ {{n = int($2 / {RUSTC_GB * 1048576}); if (n < 1) n = 1; if (n > c) n = c; print n; exit}}'"
              ' /proc/meminfo 2>/dev/null)\n[ -z "$CARGO_BUILD_JOBS" ] || export CARGO_BUILD_JOBS')


def no_space(e) -> bool:
    """Whether an exception is, or was raised from, a write that found the disk (or the user's quota) full."""
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
            return True
        e = e.__cause__ or e.__context__
    return False


def copied(dockerfile: str) -> list:
    """The sources of a Dockerfile's COPY and ADD lines that come from the build context: not those of another
    stage or image (--from), a URL, or a here-document, whose content is in the Dockerfile itself."""
    lines, cur = [], ""
    for raw in dockerfile.splitlines():
        st = raw.strip()
        if st.startswith("#") or (not st and not cur):
            continue
        if st.endswith("\\"):
            cur += st[:-1] + " "
            continue
        lines.append(cur + st)
        cur = ""
    if cur:
        lines.append(cur)
    out = []
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) < 2 or parts[0].upper() not in ("COPY", "ADD"):
            continue
        m = re.match(r"((?:--\S+\s+)*)(.*)", parts[1], re.S)
        if re.search(r"(^|\s)--from=", m.group(1)):
            continue
        rest = m.group(2).strip()
        try:
            words = json.loads(rest) if rest.startswith("[") else rest.split()
        except ValueError:
            words = rest.split()
        out += [w for w in words[:-1] if isinstance(w, str) and not w.startswith("<<") and "://" not in w
                and not w.startswith("git@")]
    return out


def context_hash(root, dockerfile) -> str:
    """The sha256 an image is cached by: the Dockerfile, the .dockerignore, and every file its COPY and ADD lines
    take from `root` (a folder: all the files in it; a link: where it points, not followed). It takes in more
    than the build may use (.dockerignore is not applied), so a change can only cause a build, never miss one."""
    root = Path(root).resolve()
    text = (root / dockerfile).read_bytes()
    h = hashlib.sha256(b"ham-env 1\0" + text + b"\0")
    ignore = root / ".dockerignore"
    h.update(ignore.read_bytes() if ignore.is_file() else b"")
    files = set()
    for src in copied(text.decode(errors="replace")):
        src = src.strip("/") or "."
        found = sorted(root.glob(src)) if any(c in src for c in "*?[") else [root / src]
        for f in found:
            if not os.path.lexists(f) or not Path(os.path.abspath(f)).is_relative_to(root):
                continue
            if f.is_dir() and not f.is_symlink():
                for d, dirs, names in os.walk(f):
                    files.update(Path(d, n) for n in names + [x for x in dirs if Path(d, x).is_symlink()])
            else:
                files.add(f)
    for f in sorted(files):
        rel = Path(os.path.abspath(f)).relative_to(root).as_posix()
        body = ("-> " + os.readlink(f)).encode() if f.is_symlink() else hashlib.sha256(f.read_bytes()).digest()
        h.update(rel.encode() + b"\0" + body + b"\0")
    return h.hexdigest()


def limits(job) -> tuple:
    """What an isolated job may use, from its request: (processes, CPUs, MB of RAM)."""
    def num(k, default, most):
        try:
            v = float(default if job.get(k) is None else job[k])
        except (TypeError, ValueError):
            v = 0.0
        if not 0 < v < math.inf:
            raise HamError(f"{k}: a number above 0")
        return min(v, most)
    have = os.cpu_count() or 1
    cpus = num("cpus", have if job.get("heavy") and not job.get("gpu") else ISOLATED_CPUS, have)
    return max(1, int(num("pids", PIDS, PIDS_MAX))), cpus, max(1, int(num("ram_gb", 4, 4096) * 1024))


def check_dockerfile(text: str):
    """Refuse what would give an isolated build the network in spite of `--network none` (ADD, which can fetch a
    URL; a RUN with flags of its own; another frontend), and what could hide it from this reading of the file."""
    text = text.removeprefix("\ufeff")
    if text.lstrip().startswith("{") or re.search(r"(?im)^\s*(#|//)\s*(syntax|escape)\s*=", text):
        raise HamError("an isolated build takes no syntax or escape directive in its Dockerfile")
    lines, cur = [], ""
    for raw in text.split("\n"):
        raw = raw.rstrip()
        if not raw or raw.lstrip().startswith("#"):         # skipped inside a continued line too
            continue
        if raw.endswith("\\\\"):
            raise HamError("an isolated build takes no Dockerfile line that ends in two backslashes")
        if raw.endswith("\\"):
            cur += raw[:-1]
            continue
        lines.append(cur + raw)
        cur = ""
    for line in [*lines, cur]:
        m = re.match(r"\s*(?:ONBUILD\s+)*(ADD|RUN)\s+((?:--\S+\s+)*)", line, re.I)
        if m and m.group(1).upper() == "ADD":
            raise HamError("an isolated build takes no ADD, which can use the network: use COPY")
        if m and set(m.group(2).split()) - {"--network=none"}:
            raise HamError(f"an isolated build takes no RUN flag but --network=none: {m.group(2).strip()[:100]}")
        if re.search(r"<<(?!-?([\"']?)\w+\1(\s|$))", line):
            raise HamError("an isolated build takes only here-documents ended by a plain word")


def check_data(data, private):
    """Refuse a data folder that is, holds or lies in a system folder or one of the `private` paths, or that holds
    a socket bound on this machine: a read-only mount does not stop a job from connecting to one."""
    top = os.path.realpath(data)
    inside = lambda a, b: a == b or a.startswith(b.rstrip("/") + "/")
    for q in ("/dev", "/etc", "/proc", "/run", "/sys", "/var/run", *map(str, private)):
        q = os.path.realpath(q)
        if inside(top, q) or inside(q, top):
            raise HamError(f"an isolated job cannot mount {data} as its data: it would share {q}")
    with contextlib.suppress(OSError):
        for row in Path("/proc/net/unix").read_text(errors="replace").splitlines()[1:]:
            path = (row.split(None, 7) + [""] * 8)[7]
            if path.startswith("/") and inside(os.path.realpath(path), top):
                raise HamError(f"an isolated job cannot mount {data} as its data: it holds the socket {path}")


def image_of(info, runtime) -> dict:
    """What a job's result and a beat say of an image, from `<runtime> image inspect`: its tag, id, digest (the
    manifest's where the runtime has one, else the id, itself the sha256 of the image's config), the hash of
    its inputs, size and when it was built."""
    iid = str(info.get("Id") or "")
    iid = iid if not iid or iid.startswith("sha256:") else "sha256:" + iid
    repo = [d.split("@", 1)[1] for d in info.get("RepoDigests") or [] if "@" in d]
    digest = str(info.get("Digest") or "") or (repo[0] if repo else iid)
    labels = (info.get("Config") or {}).get("Labels") or info.get("Labels") or {}
    tags = info.get("RepoTags") or []
    ref = next((t for t in tags if IMAGE_REPO + ":" in t), tags[0] if tags else iid[:19])
    size = info.get("Size")
    return {"ref": ref, "id": iid, "digest": digest, "hash": str(labels.get("ham.hash") or ""), "runtime": runtime,
            "size_mb": round(size / 1e6) if isinstance(size, (int, float)) else None,
            "built": str(info.get("Created") or "")[:19]}


class Executor:
    def __init__(self, hub, key, workdir=None, wrap=None, out=print, data=None, runtime=None):
        self.hub, self.key = hub.rstrip("/"), key
        self.dir = Path(workdir or Path.home() / ".cache" / "hamstercule" / "executor")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.wrap = wrap                # a line with {dir} {tmp} {cmd} to run a job with, in place of ours: tests
        self.tsp = None if wrap else shutil.which("tsp")       # Debian's name for task-spooler (`ts` is another tool)
        # One queue for this user on this machine, where `tsp -l` typed by hand finds it too. Said outright: tsp
        # would otherwise put its socket under TMPDIR, which is each job's own.
        self.env = {**os.environ, "TS_SOCKET": os.environ.get("TS_SOCKET") or f"/tmp/socket-ts.{os.getuid()}"}
        self.slots = None               # how many the queue runs at once, as the hub last said
        self.data = Path(data) if data else None
        self.out = out
        self.running, self.mu = {}, threading.Lock()
        self.finished = {}              # hub -> the results it has not been told yet
        self.wake = {}                  # hub -> an Event: a job of its run ended, it is told at once, and so places
        self.offers = {}                # the next one at once; hub -> the commit it gives executors to run, if any
        self.discover_every, self.started = DISCOVER, 0
        self.keep = selfupdate.Keep(self.dir, out=out)     # the code the hub runs, which this one follows
        self.draining, self.tried = False, 0.0  # on other code than the hub: no new job, then move to its code
        self.well = False
        self.nospace_t = 0.0            # when a job last found no space in self.dir
        self.store = None               # where the runtime keeps its images: None not asked yet, "" unknown
        # The container runtime: given, else the first of RUNTIMES installed (none under a test's wrap).
        found = runtime if runtime is not None else "" if wrap else next(filter(None, map(shutil.which, RUNTIMES)), "")
        self.runtime = found or None
        self.docker = bool(found) and "docker" in Path(found).name
        self.version, self.images_seen, self.images_t, self.pulled = None, [], 0.0, set()
        if self.runtime:
            run_dir = Path(f"/run/user/{os.getuid()}")        # rootless Podman's own, where linger made it
            if not self.env.get("XDG_RUNTIME_DIR") and run_dir.is_dir() and os.access(run_dir, os.W_OK):
                self.env["XDG_RUNTIME_DIR"] = str(run_dir)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                got = subprocess.run([self.runtime, "--version"], capture_output=True, text=True, timeout=30,
                                     env=self.env)
                self.version = got.stdout.strip() or None if got.returncode == 0 else None
            if not self.version:
                self.out(f"{self.runtime} does not answer `--version`: jobs here run without containers")
                self.runtime = None
        self.isolated = os.environ.get("HAM_ISOLATED_JOBS", "").strip() not in ("", "0")
        if self.isolated and (self.wrap or not self.runtime):
            raise HamError("HAM_ISOLATED_JOBS is set, and this machine has no working container runtime to run jobs in")
        self.token, self.lockf = self.own()

    # ---- what an earlier executor of this work folder left running ----------------
    def own(self):
        """Take this executor's lock (`owners/<token>.lock`), held while the process lives: an executor that finds
        it free knows its owner has died. Checked to still be the file at that path once locked, since a reaper
        removes the lock files of the dead."""
        d = self.dir / "owners"
        d.mkdir(exist_ok=True)
        while True:
            token = f"{os.getpid()}-{secrets.token_hex(4)}"
            fd = os.open(d / f"{token}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with contextlib.suppress(OSError):
                if os.stat(d / f"{token}.lock").st_ino == os.fstat(fd).st_ino:
                    weakref.finalize(self, os.close, fd)       # held until this executor (or its process) ends
                    return token, fd
            os.close(fd)

    def alive(self, token) -> bool:
        """Whether the executor `token` still runs: its lock is held (by it, or this is it). A missing lock file is
        an owner long gone."""
        if not isinstance(token, str) or not re.fullmatch(r"[0-9]+-[0-9a-f]+", token):
            return False
        if token == self.token:
            return True
        try:
            f = open(self.dir / "owners" / f"{token}.lock", "r")
        except OSError:
            return False
        with f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False

    @staticmethod
    def born(pid) -> str | None:
        """When a process started, to tell it apart from a later one given the same pid; None: it does not run."""
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return None if fields[0] in ("Z", "X") else "proc:" + fields[19]
        except (OSError, IndexError):
            pass
        if Path("/proc/self/stat").exists():            # a /proc where the pid has none: it does not run
            return None
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            got = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
            return "ps:" + got.stdout.strip() if got.returncode == 0 and got.stdout.strip() else None
        return None

    def record(self, jid, pids, boxed):
        """Keep, while job `jid` runs, which process groups it runs as (`pids`, the group leaders) and its
        container, so that an executor started after this one died can end them (`reap`)."""
        d = self.dir / "jobs"
        with contextlib.suppress(OSError):
            d.mkdir(exist_ok=True)
            got = {"owner": self.token, "job": jid, "container": f"ham-{jid}" if boxed else None,
                   "groups": [[pid, self.born(pid)] for pid in dict.fromkeys(pids)]}
            tmp = d / f".{jid}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(got))
            os.replace(tmp, d / f"{jid}.json")

    def unrecord(self, jid):
        with contextlib.suppress(OSError):
            (self.dir / "jobs" / f"{jid}.json").unlink()

    def reap(self) -> int:
        """Kill what an executor of this work folder that has died left running: the process groups its job
        records name, and the containers labelled with its token; each said. A group whose leader's pid now
        belongs to another process (started at another time) is not touched. Returns how many were killed."""
        n = 0
        for f in sorted((self.dir / "jobs").glob("*.json")) if (self.dir / "jobs").is_dir() else []:
            try:
                rec = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or self.alive(rec.get("owner")):
                continue
            jid = str(rec.get("job") or f.stem)
            for g in rec.get("groups") or []:
                try:
                    pid, when = int(g[0]), g[1]
                except (TypeError, ValueError, IndexError):
                    continue
                now = self.born(pid)
                if pid <= 1 or pid == os.getpid() or when is None or (now is not None and now != when):
                    continue
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    continue
                n += 1
                self.out(f"{jid}: killed process group {pid}, left running by an executor here that has died")
            if rec.get("container") and self.runtime:
                if self.unbox(str(rec["container"])):
                    n += 1
                    self.out(f"{jid}: removed its container {rec['container']}, left by an executor here that has died")
            with contextlib.suppress(OSError):
                f.unlink()
        n += self.reap_containers()
        for f in (self.dir / "owners").glob("*.lock"):     # the locks of the dead: nothing names them any more
            if not self.alive(f.stem):
                with contextlib.suppress(OSError):
                    f.unlink()
        return n

    def reap_containers(self) -> int:
        """The containers labelled as jobs of an executor of this work folder that has died: removed."""
        if not self.runtime:
            return 0
        n = 0
        with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
            ids = subprocess.run([self.runtime, "ps", "-a", "-q", "--no-trunc", "--filter", f"label=ham.dir={self.dir_id}"],
                                 capture_output=True, text=True, timeout=60, env=self.env).stdout.split()
            if not ids:
                return 0
            got = subprocess.run([self.runtime, "inspect", *ids], capture_output=True, text=True, timeout=60,
                                 env=self.env)
            for info in json.loads(got.stdout or "[]"):
                labels = ((info or {}).get("Config") or {}).get("Labels") or {}
                name = str(info.get("Name") or "").lstrip("/")
                if labels.get("ham.dir") != self.dir_id or not labels.get("ham.job") or not name \
                        or self.alive(labels.get("ham.owner")):
                    continue
                if self.unbox(name):
                    n += 1
                    self.out(f"{labels['ham.job']}: removed its container {name}, left by an executor here that has died")
        return n

    @property
    def dir_id(self) -> str:
        """This work folder, as the label of its jobs' containers says it."""
        return hashlib.sha256(str(self.dir.resolve()).encode()).hexdigest()[:16]

    # ---- the hub -----------------------------------------------------------
    def http(self, method, path, body=None, raw=None, timeout=60, hub=None):
        hub = hub or self.hub
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(hub + path, method=method, data=data, headers={
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/octet-stream" if raw is not None else "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                got = r.read()
                return got if path.startswith(("/v1/blob/", "/v1/compute/code")) else json.loads(got or b"{}")
        except urllib.error.HTTPError as e:
            with e:
                raise HamError(f"the hub answered {e.code}: {e.read().decode(errors='replace')[:300]}")
        except (urllib.error.URLError, OSError) as e:
            raise HamError(f"cannot reach the hub at {hub}: {getattr(e, 'reason', e)}")

    def runs(self) -> list | None:
        """The hubs to serve: each run the root of the address lists for this key (the index of several runs on
        one machine, hubs.py), else the one address given. None: the root did not answer, so what is served
        stays as it is."""
        u = urllib.parse.urlsplit(self.hub)
        root = f"{u.scheme}://{u.netloc}"
        try:
            got = self.http("GET", "/v1/compute/runs", hub=root, timeout=20)
        except HamError as e:
            return None if str(e).startswith("cannot reach") else [self.hub]
        except ValueError:                      # not JSON: no index there
            return [self.hub]
        if not isinstance(got, dict) or not isinstance(got.get("runs"), list):
            return [self.hub]
        hubs = [root + r["path"] for r in got["runs"]
                if isinstance(r, dict) and re.fullmatch(r"/[A-Za-z0-9_-]+", str(r.get("path")))]
        if u.path.strip("/") and self.hub not in hubs:      # the run it was given, as before, whatever the index says
            hubs.append(self.hub)
        return hubs

    def beat(self, hub=None) -> dict:
        hub = hub or self.hub
        with self.mu:
            done = self.finished.pop(hub, [])
            running = list(self.running)        # of every run: each hub places on what this machine runs
            own = [jid for jid, r in self.running.items() if r.get("hub") == hub]  # its own: it says which are dead
        try:
            return self.http("POST", "/v1/compute/beat", {**compute.here(), "running": running, "own": own,
                                                           "finished": done, "isolated": self.isolated,
                                                           "code": self.keep.report(), "draining": self.draining,
                                                           "disk": self.disk(),
                                                           **({"image_disk": d} if (d := self.image_disk()) else {}),
                                                           **({"runtime": self.version, "images": self.images()}
                                                              if self.runtime else {})}, hub=hub)
        except HamError:
            with self.mu:                       # told again next time
                self.finished[hub] = done + self.finished.get(hub, [])
            raise

    def disk(self) -> dict | None:
        """The space where jobs unpack and run (compute.disk_here), and `nospace` while a job's failure to find
        any there is recent: the free space may be back before the files filling it are gone."""
        got = compute.disk_here(self.dir)
        if time.time() - self.nospace_t < NOSPACE_HOLD:
            got = {**(got or {"path": str(self.dir)}), "nospace": True}
        return got

    def image_disk(self) -> dict | None:
        """The space of the filesystem the container runtime keeps its images on (podman's GraphRoot, docker's
        DockerRootDir), as `disk` says it, when that is another filesystem than the work folder's. None with no
        runtime, when the runtime does not say where, or when it is the same filesystem."""
        if not self.runtime:
            return None
        with self.mu:
            store = self.store
        if store is None:               # asked once: it does not move while the executor runs
            fmt = "{{.DockerRootDir}}" if self.docker else "{{.Store.GraphRoot}}"
            found = ""
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                got = subprocess.run([self.runtime, "info", "--format", fmt], capture_output=True, text=True,
                                     timeout=60, env=self.env)
                found = got.stdout.strip() if got.returncode == 0 else ""
            with self.mu:
                if self.store is None:
                    self.store = found
                store = self.store
        if not store:
            return None
        try:
            if os.stat(store).st_dev == os.stat(self.dir).st_dev:
                return None
        except OSError:
            return None
        return compute.disk_here(store)

    def serve(self, stop=None, every=None) -> int:
        """Serve the runs at the address until `stop`: a `link` for each, started as a run appears there and
        ended once it has gone and none of its jobs runs here. Returns how many jobs it started."""
        stop = stop or threading.Event()
        self.reap()                     # before any job: what an executor here that died left running
        links, hubs, asked, said = {}, [self.hub], None, [self.hub]
        while not stop.is_set():
            if asked is None or time.monotonic() - asked >= self.discover_every:
                asked = time.monotonic()
                got = self.runs()
                hubs = hubs if got is None else got
                if hubs != said:
                    said = hubs
                    self.out(f"serving the compute jobs of {', '.join(hubs)}" if hubs else
                             f"no run at {self.hub} knows this executor's key yet")
            for h in hubs:
                if h not in links or not links[h][1].is_alive():
                    ends = threading.Event()
                    links[h] = (ends, threading.Thread(target=self.link, args=(h, ends, every), daemon=True))
                    links[h][1].start()
            for h in [h for h in links if h not in hubs and not self.busy(h)]:
                ends, thread = links.pop(h)
                ends.set()
                with self.mu:
                    self.offers.pop(h, None)
                    self.finished.pop(h, None)
                self.out(f"{h} is no longer served at this address: dropped")
            stop.wait(0.2)
        for ends, _ in links.values():
            ends.set()
        for _, thread in links.values():
            thread.join(10)
        for jid in list(self.running):
            self.stop(jid)
        return self.started

    def busy(self, hub) -> bool:
        with self.mu:
            return any(r.get("hub") == hub for r in self.running.values())

    def link(self, hub, ends, every=None):
        """Beat one run's hub until `ends`: what it says to stop is stopped, what it says to start is started. A
        hub out of reach is said once, then tried again quietly until it answers; the other runs go on meanwhile."""
        down = None
        with self.mu:
            wake = self.wake.setdefault(hub, threading.Event())
        while not ends.is_set():
            try:
                reply = self.beat(hub)
            except HamError as e:           # no run is served there just now, or the network: said once, then
                if str(e) != down:          # tried again quietly until it answers
                    down = str(e)
                    self.out(f"hub out of reach ({e}); trying again every {every or compute.BEAT}s")
                ends.wait(every or compute.BEAT)
                continue
            if down:
                down = None
                self.out("the hub answers again" if hub == self.hub else f"the hub at {hub} answers again")
            with self.mu:
                slots = int(reply["slots"]) if self.tsp and reply.get("slots") and reply["slots"] != self.slots \
                    else None
                if slots:
                    self.slots = slots
            if slots:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run([self.tsp, "-S", str(slots)], capture_output=True, timeout=30, env=self.env)
            for jid in reply.get("stop") or []:
                self.stop(jid, hub)
            for job in reply.get("start") or []:
                with self.mu:
                    if job["id"] in self.running:
                        continue
                    self.running[job["id"]] = {"proc": None, "stopped": False, "hub": hub}
                    self.started += 1
                threading.Thread(target=self.run, args=(job,), daemon=True).start()
            if not self.well:               # restarted onto new code: it has served
                self.well = True
                selfupdate.healthy(self.keep.path, self.keep.d)
            code = reply.get("code") if isinstance(reply.get("code"), dict) else {}
            with self.mu:                   # the code to follow: that of a run whose hub gives it, if any does
                self.offers[hub] = code.get("commit")
                giver = next((h for h, c in self.offers.items() if c), None)
            if giver in (None, hub):
                self.follow(code.get("commit"), hub)
            wait = every or reply.get("every") or compute.BEAT
            for _ in range(int(wait / 0.1)):    # until the next beat is due, a job ends, or we are told to stop
                if ends.is_set() or wake.is_set():
                    break
                time.sleep(0.1)
            wake.clear()

    def follow(self, want, hub=None):
        """The hub runs the commit `want`: while this executor runs other code it takes no new job (its beats say
        `draining`), and once its last job has ended it moves to that commit and restarts (selfupdate.py). A try
        that could not fetch is made again a minute later at most."""
        self.draining = self.keep.wants(want)
        with self.mu:
            idle = not self.running
        if not (self.draining and idle) or time.time() - self.tried < 60:
            return
        self.tried = time.time()
        why = self.keep.take(want, lambda: self.http("POST", "/v1/compute/code", {}, timeout=600, hub=hub))
        self.draining = self.keep.wants(want)      # not taken: back to work unless it is worth another try
        if why and self.draining:
            self.out(f"could not move to the hub's code {want[:10]} yet: {why}")

    def stop(self, jid, hub=None):
        proc, kids, container = None, (), None
        with self.mu:
            r = self.running.get(jid)
            if r and (hub is None or r.get("hub") == hub):
                r["stopped"] = True
                if r["proc"] is not None:
                    proc, kids, container = r["proc"], tuple(r.get("kids") or ()), jid if r.get("container") else None
        if proc is not None:
            self.kill(proc, kids, container)

    @staticmethod
    def kids(p) -> list:
        """The processes a job's own process started. tsp gives the command a session of its own, so ending the
        job's process group alone would leave the command running."""
        try:
            return [int(x) for x in Path(f"/proc/{p.pid}/task/{p.pid}/children").read_text().split()]
        except (OSError, ValueError):
            try:
                got = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True, timeout=10).stdout.split()
            except (OSError, subprocess.SubprocessError):
                return []
            return [int(x) for x in got if x.isdigit()]

    def kill(self, p, kids=(), jid=None):
        """End everything of one job: its process group, the groups of what it started (see `kids`), and its
        container (`jid`), which runs under the runtime's own processes, not under the job's. The container goes
        first, while the runtime's client still runs: killed first, it can leave the container locked."""
        if jid and self.runtime:
            self.unbox(f"ham-{jid}", jid)
        for pid in {*kids, *self.kids(p), p.pid}:
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)

    def unbox(self, name, jid=None) -> bool:
        """Remove the container `name`; whether there was one, and it is gone."""
        rm = [self.runtime, "rm", "-f", *([] if self.docker else ["-t", "0"]), name]
        with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
            got = subprocess.run(rm, capture_output=True, text=True, timeout=60, env=self.env)
            if got.returncode and "no such container" not in got.stderr.lower():
                # The runtime could not stop it: its first process is ham's (rootless), so ended here, by
                # its pid, and the container removed again.
                pid = subprocess.run([self.runtime, "inspect", "--format", "{{.State.Pid}}", name],
                                     capture_output=True, text=True, timeout=60, env=self.env).stdout.strip()
                if pid.isdigit() and int(pid) > 1:
                    with contextlib.suppress(OSError):
                        os.kill(int(pid), signal.SIGKILL)
                    time.sleep(1)
                got = subprocess.run(rm, capture_output=True, text=True, timeout=60, env=self.env)
                if got.returncode and "no such container" not in got.stderr.lower():
                    self.out(f"{jid or name}: its container was not removed: {got.stderr.strip()[-300:]}")
                    return False
            return got.returncode == 0
        return False

    # ---- images ------------------------------------------------------------
    def images(self) -> list:
        """The images this machine keeps for jobs: those built here (label ham.hash) and those pulled for one;
        listed again at most every IMAGES_EVERY seconds, and after each job that ran in one."""
        if time.time() - self.images_t < IMAGES_EVERY:
            return self.images_seen
        self.images_t = time.time()
        try:
            ids = subprocess.run([self.runtime, "images", "-q", "--no-trunc", "--filter", "label=ham.hash"],
                                 capture_output=True, text=True, timeout=60, env=self.env).stdout.split()
            with self.mu:
                pulled = sorted(self.pulled)
            got = subprocess.run([self.runtime, "image", "inspect", *dict.fromkeys(ids + pulled)],
                                 capture_output=True, text=True, timeout=60, env=self.env) if ids or pulled else None
            infos = json.loads(got.stdout or "[]") if got else []
        except (OSError, subprocess.SubprocessError, ValueError):
            return self.images_seen
        name = Path(self.runtime).name
        self.images_seen = [image_of(i, name) for i in infos if isinstance(i, dict)][:50]
        return self.images_seen

    def refuse_raw(self, job):
        """With HAM_ISOLATED_JOBS, no job runs outside a container, whatever sent it."""
        if job.get("isolated") and not self.isolated:
            raise HamError("this job requires an isolated executor")
        if self.isolated and (self.wrap or not self.runtime or not job.get("container")):
            raise HamError("this executor runs jobs only in a container (HAM_ISOLATED_JOBS), and this one has none: "
                           "give the project a Dockerfile or [compute] image")

    def isolate(self, job, wt, data) -> tuple:
        """The flags of an isolated job's build and of its run, its mounts checked."""
        pids, cpus, mb = limits(job)
        if data and data.is_dir():
            hosts = [self.env.get(k) or "" for k in ("DOCKER_HOST", "CONTAINER_HOST")]
            check_data(data, [self.dir, self.env["TS_SOCKET"], *filter(None, [self.env.get("XDG_RUNTIME_DIR")]),
                              *(h[7:] for h in hosts if h.startswith("unix:///"))])
        if ":" in f"{wt}{os.path.abspath(data) if data else ''}":
            raise HamError("an isolated job's folders cannot have a colon in their path")
        ram = ["--memory", f"{mb}m", "--memory-swap", f"{mb}m"]
        proxy = [] if self.docker else ["--http-proxy=false"]       # Podman hands the host's proxy settings in
        return (["--no-cache", *ram, "--cpu-period", "100000", "--cpu-quota", str(int(cpus * 100000)), *proxy],
                ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(pids),
                 "--cpus", f"{cpus:g}", *ram, *proxy])

    def in_container(self, job, wt, tmp, data) -> str:
        """The shell lines that make the job's image here (build it, or pull it, unless this machine has it) and
        run its command in it. The image's `inspect` is left in tmp/image.json for the result."""
        c, rt, jid, wt = job["container"], self.runtime, job["id"], wt.resolve()
        q = shlex.quote
        net, (build_flags, run_flags) = "host", ([], [])
        if self.isolated:
            net, (build_flags, run_flags) = "none", self.isolate(job, wt, data)
        if c.get("image"):
            ref = c["image"]
            # Not an option, another transport, or an image of this machine's own: its id, or one built here.
            named = r"[A-Za-z0-9][\w.-]*(:\d+)?(/[\w.-]+)*(:[\w.-]+)?(@sha256:[0-9a-f]{64})?"
            if self.isolated and (not re.fullmatch(named, ref, re.A) or re.fullmatch(r"(sha256:)?[0-9a-f]+", ref)
                                  or re.search(rf"(^|/){IMAGE_REPO}([:@]|$)", ref)):
                raise HamError(f"an isolated job cannot use the image {ref!r}: name one of a registry")
            with self.mu:
                self.pulled.add(ref)
            make = f"{q(rt)} pull {q(ref)}"
        else:
            df = (wt / c["dockerfile"]).resolve()
            if not df.is_file() or not df.is_relative_to(wt):
                raise HamError(f"no Dockerfile {c['dockerfile']} in the job's files")
            h = context_hash(wt, c["dockerfile"])
            ref = f"{IMAGE_REPO}:{h[:24]}"
            if self.isolated:                           # never an image, or a layer, that was built with the network
                if df.suffix == ".in":                  # Podman runs those through cpp, which can include any file
                    raise HamError("an isolated build takes no Dockerfile named *.in")
                check_dockerfile(df.read_text(errors="replace"))
                h = hashlib.sha256(f"isolated 1\0{h}".encode()).hexdigest()
                ref = f"{IMAGE_REPO}:isolated-{h[:24]}"
            say = f"[ham] building {ref} from {c['dockerfile']} here: no job on this machine has used it yet"
            build = [rt, "build", "--network", net, "--tag", ref, "--label", f"ham.hash={h}", *build_flags,
                     "-f", str(df), str(wt)]
            make = f"echo {q(say)} && {shlex.join(build)}"
        have = f"{q(rt)} image inspect {q(ref)} >/dev/null 2>&1"
        make = f"{have} || {{ {make}; }}"
        if shutil.which("flock"):                       # one build of an image at a time; the others wait for it
            (self.dir / "images").mkdir(exist_ok=True)
            lock = self.dir / "images" / (hashlib.sha256(ref.encode()).hexdigest()[:24] + ".lock")
            make = f"flock {q(str(lock))} sh -c {q(make)}"
        run = [rt, "run", "--rm", "--name", f"ham-{jid}", "--pull", "never", "--network", net, *run_flags,
               "--label", f"ham.job={jid}", "--label", f"ham.owner={self.token}", "--label", f"ham.dir={self.dir_id}",
               "-v", f"{wt}:{wt}", "-w", str(wt), "-e", f"HAM_JOB={jid}", "-e", "TMPDIR=/tmp"]
        run += ["-e", "CARGO_BUILD_JOBS"]               # as CARGO_JOBS set it outside (unset: not passed)
        if data and data.is_dir():                     # where the links to the run's data lead, as they name it
            run += ["-v", f"{os.path.abspath(data)}:{os.path.abspath(data)}" + (":ro" if self.isolated else "")]
        if self.docker:                                 # files it writes stay ham's
            run += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
        if job.get("gpu"):
            i = job.get("gpu_index")
            run += (["--gpus", f"device={i}" if i is not None else "all"] if self.docker else
                    ["--device", f"nvidia.com/gpu={i if i is not None else 'all'}", "--security-opt", "label=disable"])
        fmt = "{{.Id}}" if self.docker else "{{.Digest}}"
        return "\n".join([
            f"{make} || {{ echo {q(f'[ham] the image {ref} could not be made here')} >&2; exit 125; }}",
            f"{q(rt)} image inspect {q(ref)} > {q(str(tmp / 'image.json'))} || exit 125",
            f"echo \"[ham] runs in {ref}, $({q(rt)} image inspect --format {q(fmt)} {q(ref)})\"",
            f"exec {shlex.join([*run, ref, 'sh', '-c', job['cmd']])}"])

    # ---- one job -----------------------------------------------------------
    def link_data(self, links, wt, data):
        """Link the run's data into the job's files, as this machine keeps it. Every link is checked before the
        first is made: neither end may lead out of its folder, by its name or through a symlink there."""
        top, todo = wt.resolve(), []
        for name in map(compute.check_link, links):
            dst = wt / name
            for p in (dst.parent, dst):
                if not p.resolve().is_relative_to(top):
                    raise HamError(f"the link {name!r} leads out of the job's folder")
            if dst.resolve() == top:
                raise HamError(f"the link {name!r} is the job's folder itself")
            src = data / name if data else None
            if src and src.exists():
                if not src.resolve().is_relative_to(data.resolve()):
                    raise HamError(f"the link {name!r} leads out of the data folder {data}")
                todo.append((src, dst))
        for src, dst in todo:
            if not os.path.lexists(dst):
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.symlink_to(src)

    def line(self, job, wt, tmp, data=None) -> list | str:
        """The command line a job runs: its command in its files' folder (or in its image: `in_container`),
        through the machine's task-spooler queue where there is one (`-f`: we wait for it; `-n`: its output comes
        to us, not to a file of tsp's). The first thing it does is leave `started`, which is when its time starts
        to count, the image's build included; the next sets CARGO_BUILD_JOBS from the RAM free then (CARGO_JOBS)."""
        self.refuse_raw(job)
        if self.wrap:
            return gate.fill(self.wrap, dir=shlex.quote(str(wt)), tmp=shlex.quote(str(tmp)),
                             cmd=shlex.quote(job["cmd"]))
        cmd = self.in_container(job, wt, tmp, data) if job.get("container") else job["cmd"]
        sh = ["sh", "-c", f": > {shlex.quote(str(tmp / 'started'))}\n{CARGO_JOBS}\n{cmd}"]
        return [self.tsp, "-n", "-f", "-L", job["id"], *sh] if self.tsp else sh

    def run(self, job):
        jid, result = job["id"], {"id": job["id"], "exit": None}
        with self.mu:
            hub = (self.running.get(jid) or {}).get("hub") or self.hub     # the run it came from
        tmp, started = None, False
        try:
            links = job.get("links") or []
            if not isinstance(links, list):
                raise HamError("the job's links: a list of paths")
            for name in links:
                compute.check_link(name)
            self.refuse_raw(job)
            if self.isolated and job.get("data") and not self.data:
                raise HamError(f"the hub names the data folder {job['data']}, and an isolated executor mounts only "
                               "its own: start it with --data")
            tmp = Path(tempfile.mkdtemp(prefix=f"ham-job-{jid}-", dir=self.dir))
            wt = tmp / "files"
            data = self.data or (Path(job["data"]) if job.get("data") else None)
            if self.isolated:
                self.isolate(job, wt, data)             # its mounts and limits refused before anything is made
            wt.mkdir()
            (tmp / "home").mkdir()
            compute.untar(self.http("GET", f"/v1/blob/{job['tar']}", timeout=600, hub=hub), wt)
            self.link_data(links, wt, data)
            env = {**self.env, "TMPDIR": str(tmp / "home"), "HAM_JOB": jid}
            boxed = bool(job.get("container")) and not self.wrap
            if boxed and not self.runtime:
                raise HamError("the job runs in its project's container, and this machine has no container runtime "
                               "(deploy/proxmox-cluster-setup.sh installs one)")
            with self.mu:
                self.running[jid]["container"] = boxed
            with open(tmp / "log", "x+b") as log, open(tmp / "log", "rb") as tail:
                cmd = self.line(job, wt, tmp, data)
                p = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=wt, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                started = True
                self.record(jid, [p.pid], boxed)
                with self.mu:
                    self.running[jid]["proc"] = p
                    stopped = self.running[jid]["stopped"]
                if stopped:
                    self.kill(p, (), jid if boxed else None)
                end, sent, kids = None, time.time(), ()
                began = time.monotonic()                # when it was last seen still in the queue
                while p.poll() is None:
                    if end is None and not (self.wrap or (tmp / "started").exists()):
                        began = time.monotonic()
                    elif end is None:                   # out of the queue: it runs
                        end, kids = time.time() + job["timeout"], self.kids(p)
                        self.record(jid, [p.pid, *kids], boxed)
                        with self.mu:
                            self.running[jid]["kids"] = kids
                    if end and time.time() > end:
                        self.kill(p, kids, jid if boxed else None)
                        result["timed_out"] = True
                        break
                    time.sleep(0.2)
                    if time.time() - sent > 2:
                        self.send_log(jid, tail, hub)
                        sent = time.time()
                p.wait()
                if self.wrap or (tmp / "started").exists():     # what the budget counts: not its wait in the queue
                    result["run_seconds"] = min(max(1, math.ceil(time.monotonic() - began)), job["timeout"])
                self.kill(p, kids, jid if boxed else None)      # what it left running ends with it
                self.send_log(jid, tail, hub)
                result["exit"] = None if result.get("timed_out") else p.returncode
            if boxed:
                self.images_t = 0                       # listed again at the next beat
                try:
                    result["image"] = image_of(json.loads((tmp / "image.json").read_text())[0],
                                               Path(self.runtime).name)
                except (OSError, ValueError, IndexError, KeyError, TypeError):
                    result["error"] = (f"its image ({job['container']}) was not built or pulled here: the job's log "
                                       "says why")
            if self.running.get(jid, {}).get("stopped"):
                result["error"] = "stopped by the hub"
            outs = {}
            for rel in job.get("want") or []:      # a file, or a folder: the files in it (a checkpoints/ folder)
                f = wt / rel
                files = sorted(x for x in f.rglob("*") if x.is_file()) if f.is_dir() and not f.is_symlink() else [f]
                for g in files[:OUTPUT_FILES]:
                    if g.is_file() and not g.is_symlink() and g.resolve().is_relative_to(wt.resolve()):
                        outs[g.relative_to(wt).as_posix()] = self.http("POST", "/v1/blob", raw=g.read_bytes(),
                                                                       timeout=600, hub=hub)["sha256"]
            result["outputs"] = outs
        except Exception as e:                 # the hub hears why, whatever it was
            result["error"] = f"{type(e).__name__}: {e}"[:500]
            if not started and no_space(e):    # nothing ran: the hub puts it back in the queue, and places
                result["nospace"] = True        # nothing here until the disk has space
                self.nospace_t = time.time()
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            if started:
                self.unrecord(jid)
            with self.mu:
                self.running.pop(jid, None)
                self.finished.setdefault(hub, []).append(result)
                wake = self.wake.get(hub)
            if wake:
                wake.set()
            self.out(f"{jid} ended: exit {result.get('exit')}" + (f" ({result['error']})" if result.get("error") else ""))

    def send_log(self, jid, tail, hub=None):
        data = tail.read(1 << 19)              # under the hub's limit for one request
        while data:
            with contextlib.suppress(HamError):
                self.http("POST", f"/v1/compute/jobs/{jid}/log", raw=data, hub=hub)
            data = tail.read(1 << 19)
