"""The compute broker: jobs that need hardware the machine running a task does not have (a GPU, a fast CPU) go to
executors, machines that run them and send the result back.

The hub is the only scheduler of tasks; this only places jobs, on the executors its inventory names. The inventory
is `cluster.toml`, kept on the hub machine (`.hamstercule/local/cluster.toml`, else
`~/.config/hamstercule/cluster.toml`): the physical hosts, and on them the executors, each with its hardware and
the sha256 of the key it logs in with (`ham cluster keys`). The keys belong to the inventory, not to a run: with
the inventory in ~/.config/hamstercule/, every run hosted on that machine has the same executors, with nothing
to set up again. Executors pull: every BEAT seconds each sends what it sees
(free VRAM, GPU use and temperature, load, free RAM, its running jobs) and is answered with the jobs to start and
the ones to stop. A job's input is a tar of the files it runs on, stored as a blob; its outputs come back as blobs.

Placement (`place`): a GPU job needs a GPU with the VRAM it asks for free, the CUDA architecture it names, below
its temperature limit, and a free slot. A small one (at most SMALL_VRAM GB, not heavy) goes to the smallest GPU
that fits, which keeps the large card free for the jobs only it can take; a heavy or large one to the largest.
A heavy CPU job goes to the fastest CPU, never to the hub's own guest. Light CPU jobs prefer non-hub CPU
guests, then GPU guests, and use the hub guest last. Across one physical host the jobs never reserve more RAM than the host has
(less what it keeps), and a heavy CPU job shares its host with no other job: the guests share its cores. A heavy
CPU job that only light jobs hold up has the host it would take kept for it (`reserve`): the jobs after it in the
queue go elsewhere until it starts, so a stream of light jobs cannot starve it. One host is kept at a time.
GPU jobs reserve one card each, regardless of executor slots. A job that names an executor (`host`, `ham compute
run --host pve2-cpu`; `fastest`: the one a heavy CPU job goes to first) goes there and nowhere else: it waits in
the queue while that executor is busy, and a heavy one has it kept for it as above. One whose executor is not in
the inventory is refused when it is sent, as is one whose executor has not been heard from for the run's host wait
(`host_wait`: [compute] host_wait_minutes, HOST_WAIT seconds by default); one still queued when its executor has
been silent that long fails, rather than waiting for ever. A job placed or running on an executor silent that long
stops holding its slot and its task's lease: one the executor never said it runs goes back to the queue, one it
runs fails ("went silent"). A run with one heavy host sets a long wait, so pinned jobs queue through its outage.
The queue goes by priority: checks and evaluations, then verification, training, and anything speculative; within
one, the oldest first.

Several runs on one machine (hubs.py) share its inventory, and one executor serves them all (executor.py). Their
hubs place on one record, `placement.json` beside the inventory (`Machine`): under its lock, the hub an executor
beats places the queued jobs of every run, its own and the others', on what all of them hold, and writes down where
each goes. The run a job belongs to takes it from there at its next beat. So the slots, a host's RAM,
a heavy CPU job's host to itself and the GPUs hold across runs, and the priority order is one queue across runs. A run whose
hub is not heard from for STALE seconds has its queued jobs left out, and keeps only the jobs an executor still
says it runs.

On the executor's machine a job runs through task-spooler (`tsp`) where it is installed: the machine's own queue,
with as many jobs at once as cluster.toml gives the executor `slots` (cores/4, at least one, unless told).
So the hub decides which machine a job goes to and when, and the machine never runs more at once than it should, whatever else was put in
its queue by hand.

An executor whose work folder's filesystem, or the one its container runtime keeps images on (when another), has
less than MIN_FREE_GB free (its `min_free_gb` in cluster.toml), or is its `full_pct` (FULL_PCT%) full, or that has just failed to write there (ENOSPC), gets no new job until its beat says it has
space again (`low_disk`); its jobs wait in the queue or go elsewhere. A job that finds no space on its executor
before it starts goes back to the queue (`Broker.finish`), up to REQUEUE_MAX times, rather than failing.

A project that declares its environment runs every job in it (`container`): a Dockerfile at the root of the job's
files, or the one `[compute] dockerfile` names, or a ready image, `[compute] image`. Such a job goes only to an
executor whose beat says it has a container runtime (executor.py builds the image there, in the job's own queue
slot, and runs the job inside it); without one, jobs run as they are. Each job's result names the image it ran in
by its digest, and each beat lists the images the executor keeps.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import tomllib
from pathlib import Path

from .ws import HamError

BEAT = 5                        # seconds between an executor's beats (it also beats the moment a job ends)
STALE = 3 * BEAT + 5            # an executor not heard from for this long gets no new job
SMALL_VRAM = 8
PRIORITY = ("check", "eval", "verify", "train", "speculative")
LIVE = ("queued", "placed", "running")
LOG_MAX = 20 << 20              # bytes of one job's log kept; the rest is dropped, and said
KEEP_JOBS = 500                 # finished jobs kept in compute.json
MIN_FREE_GB = 5                 # an executor whose work disk has less free (or is FULL_PCT full) gets no new job
FULL_PCT = 95
REQUEUE_MAX = 20                # times a job that found no disk space before it started goes back to the queue
LOST_BEATS = 3                  # beats in a row of an executor that no longer names a job it ran: lost
HOST_WAIT = 300                 # seconds a job that names its executor waits for it to be heard from, then fails
                                # (the default of [compute] host_wait_minutes: `host_wait`)


class HostDown(HamError):
    """A job refused when it is sent because the executor it names has not been heard from for the host wait."""


def host_wait(ws) -> int:
    """Seconds a job that names its executor waits for it to be heard from, and a job placed or running on an
    executor is kept while it is silent: [compute] host_wait_minutes of the run, HOST_WAIT by default. Never less
    than STALE."""
    got = ((getattr(ws, "cfg", None) or {}).get("compute") or {}).get("host_wait_minutes")
    try:
        sec = int(float(got) * 60) if got is not None else HOST_WAIT
    except (TypeError, ValueError):
        sec = HOST_WAIT
    return max(STALE, sec)


def budget(ws) -> tuple:
    """(seconds a day, live jobs) one node may use: [compute] node_seconds_per_day and node_jobs, 0 for no limit."""
    cfg = (getattr(ws, "cfg", None) or {}).get("compute") or {}
    got = tuple(cfg.get(k, 0) for k in ("node_seconds_per_day", "node_jobs"))
    if any(type(v) is not int or v < 0 for v in got):
        raise HamError("[compute] node_seconds_per_day and node_jobs: whole numbers, 0 for no limit")
    return got


def exempt(by, priority) -> bool:
    """The hub's own checks and evaluations, which no node's budget holds. Members never get these priorities."""
    return by == "hub" and priority in ("check", "eval")


def charged(j) -> int:
    """Seconds a job counts for: its timeout while it is live, then what it ran (at most its timeout); none if it
    was never placed. What it ran is what its executor measured (`run_seconds`); with no such word (it was canceled,
    its executor went silent or is on older code), all the time since its placement: `started` is only when a beat
    first named it, which can be as late as its end."""
    if j["state"] in LIVE:
        return j["timeout"]
    if j.get("placed") is None:
        return 0
    ran = seconds(j.get("run_seconds"))
    return min(j["timeout"], max(0, (j.get("ended") or 0) - j["placed"]) if ran is None else ran)


def seconds(v) -> int | None:
    """A run time an executor reports, in whole seconds rounded up; None when it is not one."""
    if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
        return None
    return math.ceil(v)


def node_usage(jobs, by, now, spent=None) -> dict:
    """What a node uses of its budget: {"active": its live jobs, "seconds": of the jobs it sent this UTC day}.
    `jobs` are compute.json's, by id; `spent` its record of the jobs of the day it no longer keeps."""
    day, active, seconds = now // 86400, 0, 0
    if spent and spent.get("day") == day:
        seconds = spent["nodes"].get(by, 0)
    for j in jobs.values():
        if j["by"] != by or exempt(by, j.get("priority")):
            continue
        active += j["state"] in LIVE
        if j["t"] // 86400 == day:
            seconds += charged(j)
    return {"active": active, "seconds": seconds}


HOME_INVENTORY = Path.home() / ".config" / "hamstercule" / "cluster.toml"      # for every run on this machine


def inventory_path(ws) -> Path | None:
    """A run's own cluster.toml, else the machine's. `ws` None: the machine's (no run is needed to give keys)."""
    for p in ([ws.p("local", "cluster.toml")] if ws else []) + [HOME_INVENTORY]:
        if p.is_file():
            return p
    return None


def inventory(ws) -> dict:
    """cluster.toml as {"hosts": {name: {...}}, "executors": {name: {...}}}, with the defaults filled in; empty
    when there is none. A mistake in it is said, with where."""
    return read_inventory(inventory_path(ws))


def read_inventory(path) -> dict:
    """One cluster.toml file, as `inventory` gives it."""
    if path is None or not Path(path).is_file():
        return {"hosts": {}, "executors": {}}
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise HamError(f"{path}: {e}")
    hosts = {n: {"ram_gb": float(h.get("ram_gb", 0) or 0), "reserve_gb": float(h.get("reserve_gb", 0) or 0)}
             for n, h in (raw.get("hosts") or {}).items()}
    exes = {}
    for n, e in (raw.get("executors") or {}).items():
        host = e.get("host") or n
        hosts.setdefault(host, {"ram_gb": 0.0, "reserve_gb": 0.0})
        exes[n] = {"host": host, "agent": str(e.get("agent") or n), "key_sha256": str(e.get("key_sha256") or ""),
                   "cpus": int(e.get("cpus", 1)),
                   "ram_gb": float(e.get("ram_gb", 0) or 0), "cpu_speed": float(e.get("cpu_speed", 1.0)),
                   "slots": max(1, int(e.get("slots", max(1, int(e.get("cpus", 1)) // 4)))), "hub": bool(e.get("hub", False)),
                   "data": str(e.get("data", "")), "note": str(e.get("note", ""))[:300],
                   "min_free_gb": float(e.get("min_free_gb", MIN_FREE_GB)),
                   "full_pct": float(e.get("full_pct", FULL_PCT)),
                   "gpus": [{"name": str(g.get("name", "gpu")), "vram_gb": float(g.get("vram_gb", 0)),
                             "arch": str(g.get("arch", "")), "temp_limit_c": float(g.get("temp_limit_c", 85))}
                            for g in e.get("gpus") or []]}
    return {"hosts": hosts, "executors": exes}


def published(ws) -> list:
    """What every agent is told of the cluster: each executor's name, GPUs, cores, RAM and note. No keys, agent
    ids or hosts' sizes. The hub writes it into the workspace, which it publishes to members."""
    try:
        exes = inventory(ws)["executors"]
    except HamError:
        return []
    return [{"name": n, "cpus": e["cpus"], "ram_gb": e["ram_gb"], "hub": e["hub"], "note": e["note"],
             "gpus": [{k: g[k] for k in ("name", "vram_gb", "arch")} for g in e["gpus"]]} for n, e in exes.items()]


def give_keys(ws, out=print) -> list:
    """`ham cluster keys`: a key for each executor of cluster.toml that has none. The file gets the key's sha256
    (`key_sha256`); the key itself is returned to be shown once, and lives only on the executor. Returns
    [(executor, key)]; an executor that has one already is left as it is, so this can be run again after adding
    one. To change an executor's key, delete its `key_sha256` line and run this again."""
    path = inventory_path(ws)
    if path is None:
        raise HamError(f"no cluster.toml: write {HOME_INVENTORY} (for every run on this machine)"
                       + (f" or {ws.p('local', 'cluster.toml')} (for this run)" if ws else "")
                       + " first (INFO.md: A compute cluster)")
    text = path.read_text()
    raw = tomllib.loads(text)
    made = []
    for name, e in (raw.get("executors") or {}).items():
        if e.get("key_sha256") or e.get("agent"):       # `agent`: a key made the old way, with `ham hub key`
            continue
        key = secrets.token_urlsafe(32).lstrip("-") or secrets.token_hex(24)
        head = re.search(r'^\[executors\.(?:"' + re.escape(name) + r'"|' + re.escape(name) + r')\]\s*$', text, re.M)
        if head is None:
            raise HamError(f"{path}: cannot find the [executors.{name}] line to write its key's sha256 under")
        text = text[:head.end()] + f'\nkey_sha256 = "{hashlib.sha256(key.encode()).hexdigest()}"' + text[head.end():]
        made.append((name, key))
        out(f"{name}: key made")
    path.write_text(text)
    return made


def key_agent(ws, token) -> str | None:
    """The agent id an executor's key speaks for, by the sha256 the inventory keeps of it; None for any other
    token. This is how an executor is known to every run that reads the same cluster.toml."""
    return key_at(inventory_path(ws), token)


def key_at(path, token) -> str | None:
    """`key_agent` for the inventory at `path`."""
    if not token or path is None:
        return None
    h = hashlib.sha256(token.encode()).hexdigest()
    try:
        exes = read_inventory(path)["executors"].values()
    except HamError:
        return None
    return next((e["agent"] for e in exes if e["key_sha256"] and hmac.compare_digest(e["key_sha256"], h)), None)


def doctor(ws, broker, now=None) -> list:
    """`ham cluster doctor`: for each executor, (level, line): online, and the GPUs it reports
    against what cluster.toml says it has."""
    inv, st = inventory(ws), broker.load()
    now = now or broker.clock()
    out = []
    if not inv["executors"]:
        return [("FAIL", "no executors: write cluster.toml (INFO.md: A compute cluster), then `ham cluster keys`")]
    queued = sum(1 for j in st["jobs"].values() if j["state"] == "queued")
    for name, e in inv["executors"].items():
        seen = st["executors"].get(name) or {}
        if now - seen.get("t", 0) > STALE:
            out.append(("FAIL", f"{name}: not heard from" + (f" for {(now - seen['t']) // 60} minutes" if seen.get("t")
                                                            else " yet") + " (on it: `systemctl status "
                                                                          "ham-executor`; its key is the one `ham "
                                                                          "cluster keys` printed for it)"))
            continue
        disk = seen.get("disk") if isinstance(seen.get("disk"), dict) else {}
        out.append(("OK", f"{name}: online, load {seen.get('load')}, {seen.get('free_ram_gb')} GB RAM free"
                          + (f", {disk.get('free_gb')} GB disk free" if disk.get("free_gb") is not None else "")))
        low = low_disk(seen, e)
        if low:
            out.append(("WARN", f"{name}: low disk: {low}; no job is placed on it until it has space again"))
        got = seen.get("gpus") or []
        if len(got) != len(e["gpus"]):
            out.append(("FAIL", f"{name}: cluster.toml lists {len(e['gpus'])} GPU(s), it reports {len(got)}"
                                + ("" if got else " (is the NVIDIA driver loaded, and nvidia-smi on its PATH?)")))
        for i, (want, have) in enumerate(zip(e["gpus"], got)):
            bad = []
            if abs(float(have.get("vram_gb") or 0) - want["vram_gb"]) > 1.5:
                bad.append(f"{have.get('vram_gb')} GB, not {want['vram_gb']:g}")
            if want["arch"] and have.get("arch") and have["arch"] != want["arch"]:
                bad.append(f"arch {have['arch']}, not {want['arch']}")
            if isinstance(have.get("temp_c"), (int, float)) and have["temp_c"] >= want["temp_limit_c"]:
                bad.append(f"at {have['temp_c']}C, its limit {want['temp_limit_c']:g}C")
            out.append(("WARN" if bad else "OK", f"{name} GPU {i} {have.get('name')}: "
                        + ("; ".join(bad) if bad else f"{have.get('free_vram_gb')} of {have.get('vram_gb')} GB free")))
    for h, host in inv["hosts"].items():
        mine = [e for e in inv["executors"].values() if e["host"] == h]
        total = sum(e["ram_gb"] for e in mine)
        if host["ram_gb"] and total > host["ram_gb"] - host["reserve_gb"]:
            out.append(("WARN", f"host {h}: its guests are given {total:g} GB, more than its {host['ram_gb']:g} GB "
                                f"less {host['reserve_gb']:g} kept: placement keeps within the host's"))
    out.append(("OK", f"queue: {queued} job(s) waiting"))
    return out


def check_link(name) -> str:
    """One path of [round] link as a job carries it, which its executor joins to its data folder and to the job's:
    relative, normalized, with no way out of either. Returned as given, or refused."""
    if not isinstance(name, str) or not name or "\0" in name or os.path.isabs(name) \
            or any(p in ("", ".", "..") for p in name.split("/")):
        raise HamError(f"[round] link {name!r}: a path relative to the project, with no . or .. in it")
    return name


def request(body, ws) -> dict:
    """What a job asks for, checked: the command, the tar of its files (a blob), its resources and limits."""
    def num(k, default, lo, hi):
        try:
            v = float(body.get(k, default) if body.get(k) is not None else default)
        except (TypeError, ValueError):
            raise HamError(f"{k}: a number")
        if not lo <= v <= hi:
            raise HamError(f"{k}: between {lo} and {hi}")
        return v
    cmd = body.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 4000:
        raise HamError("cmd: the command to run, as one line of shell (at most 4000 characters)")
    tar = str(body.get("tar") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", tar):
        raise HamError("tar: the sha256 of the uploaded tar of the job's files")
    outs = body.get("outputs") or []
    if not isinstance(outs, list) or len(outs) > 20 or not all(
            isinstance(o, str) and o and not o.startswith("/") and ".." not in Path(o).parts for o in outs):
        raise HamError("outputs: up to 20 paths relative to the job's files, to bring back")
    gpu = bool(body.get("gpu"))
    host = str(body.get("host") or "").strip()
    if len(host) > 100:
        raise HamError("host: the name of one executor (`ham compute status`), or fastest")
    return {"cmd": cmd, "tar": tar, "want": outs, "gpu": gpu, "heavy": bool(body.get("heavy")), "host": host,
            "vram_gb": num("vram_gb", 1 if gpu else 0, 0, 1024) if gpu else 0.0,
            "ram_gb": num("ram_gb", 4, 0.1, 4096), "arch": str(body.get("arch") or "")[:20],
            "timeout": int(num("timeout", 3600, 10, 7 * 86400)),
            "links": [check_link(Path(x).as_posix() if isinstance(x, str) and x else x)     # `data/` is `data`
                      for x in ws.cfg["round"]["link"]]}


def tar_names(ws, sha) -> set:
    """The paths in a job's tar, as the hub keeps it; an empty set when it has no such blob or cannot read it."""
    import tarfile
    from . import library
    try:
        with tarfile.open(library.blob_path(ws, sha), mode="r:*") as tf:
            return {n.removeprefix("./") for n in tf.getnames()}
    except (OSError, tarfile.TarError, HamError):
        return set()


def container(ws, names) -> dict:
    """The environment a job runs in, from the run's [compute] section and the job's files (`names`):
    {"image": ref}, {"dockerfile": path in the files}, or {} (none: the job runs as it is)."""
    cfg = ws.cfg.get("compute") or {}
    image, dockerfile = str(cfg.get("image") or "").strip(), str(cfg.get("dockerfile") or "").strip()
    if image:
        return {"image": image}
    if dockerfile:
        dockerfile = dockerfile.removeprefix("./")
        if dockerfile not in names:
            raise HamError(f"[compute] dockerfile = {dockerfile!r} is not among the job's files")
        return {"dockerfile": dockerfile}
    return {"dockerfile": "Dockerfile"} if "Dockerfile" in names else {}


def low_disk(beat, ex=None) -> str:
    """Why an executor's beat says its work disk, or the disk its container runtime keeps images on
    (`image_disk`, reported only when another filesystem), is too full for a new job, or "": less than its
    `min_free_gb` free, its `full_pct` (FULL_PCT) full, or a job that found no space on the work disk just now
    (`nospace`). A beat without a disk report (an executor on older code) is taken as having space."""
    beat = beat or {}
    least, most = (ex or {}).get("min_free_gb", MIN_FREE_GB), (ex or {}).get("full_pct", FULL_PCT)
    d = beat.get("disk")
    if isinstance(d, dict):
        if d.get("nospace"):
            return "a job found no space left on the device" + (f" at {d['path']}" if d.get("path") else "") \
                   + " just now"
        why = _too_full(d, least, most)
        if why:
            return why
    d = beat.get("image_disk")
    why = _too_full(d, least, most) if isinstance(d, dict) else ""
    return f"image storage: {why}" if why else ""


def _too_full(d, least, most) -> str:
    """Why one reported disk (disk_here) is too full by these thresholds, or ""."""
    where = f" at {d['path']}" if d.get("path") else ""
    free, pct = d.get("free_gb"), d.get("used_pct")
    if isinstance(free, (int, float)) and free < least:
        return f"{free:g} GB free{where}, under {least:g} GB" + (f" ({pct:g}% full)" if isinstance(pct, (int, float))
                                                                   else "")
    if isinstance(pct, (int, float)) and pct >= most:
        return f"{pct:g}% full{where}" + (f", {free:g} GB free" if isinstance(free, (int, float)) else "")
    return ""


def disk_here(path) -> dict | None:
    """The filesystem `path` is on, as a beat reports it: free GB (what a non-root user may still write), total
    GB and how full it is in percent, as `df` counts it. None when it cannot be read."""
    import shutil
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    seen = u.used + u.free
    return {"path": str(path), "free_gb": round(u.free / 2 ** 30, 1), "total_gb": round(u.total / 2 ** 30, 1),
            "used_pct": round(100 * u.used / seen, 1) if seen else None}


def fits(job, inv) -> str:
    """Why no executor of the inventory could ever take this job, or ""."""
    exes = inv["executors"].values()
    if not exes:
        return "this hub has no compute executors (no cluster.toml)"
    if job["gpu"]:
        ok = [g for e in exes for g in e["gpus"] if g["vram_gb"] >= job["vram_gb"]
              and (not job["arch"] or g["arch"] == job["arch"])]
        if not ok:
            return (f"no GPU of the cluster has {job['vram_gb']:g} GB" + (f" and arch {job['arch']}" if job["arch"]
                                                                            else ""))
    elif job["heavy"] and not [e for e in exes if not e["hub"]]:
        return "a heavy CPU job never runs on the hub's own machine, and the cluster has no other"
    if job["ram_gb"]:
        fit_ram = [e for e in exes
                   if (not e["ram_gb"] or job["ram_gb"] <= e["ram_gb"])
                   and (not inv["hosts"][e["host"]]["ram_gb"]
                        or job["ram_gb"] <= inv["hosts"][e["host"]]["ram_gb"] - inv["hosts"][e["host"]]["reserve_gb"])]
        if not fit_ram:
            return f"no executor of the cluster has {job['ram_gb']:g} GB of RAM available"
    name = job.get("host")
    if name:
        ex = inv["executors"].get(name)
        if ex is None:
            return f"no executor named {name!r}: the cluster has {', '.join(sorted(inv['executors']))} (or fastest)"
        if job["gpu"] and not [g for g in ex["gpus"] if g["vram_gb"] >= job["vram_gb"]
                               and (not job["arch"] or g["arch"] == job["arch"])]:
            return f"{name} has no GPU with {job['vram_gb']:g} GB" + (f" and arch {job['arch']}" if job["arch"] else "")
        if job["heavy"] and not job["gpu"] and ex["hub"]:
            return f"{name} is the hub's own guest, where a heavy CPU job never runs"
        if ex["ram_gb"] and job["ram_gb"] > ex["ram_gb"]:
            return f"{name} has {ex['ram_gb']:g} GB of RAM, less than the {job['ram_gb']:g} GB the job asks for"
        host = inv["hosts"][ex["host"]]
        if host["ram_gb"] and job["ram_gb"] > host["ram_gb"] - host["reserve_gb"]:
            return f"{name}'s host {ex['host']} leaves less than {job['ram_gb']:g} GB of RAM for jobs"
    return ""


def able(job, name, inv) -> bool:
    """Whether executor `name` of the inventory, with nothing else on it, has all this job asks for at once: its
    GPU, RAM (its own and its host's), and that it is the one the job names, if it names one."""
    ex = inv["executors"].get(name)
    if ex is None or job.get("host") and job["host"] != name:
        return False
    if job["gpu"]:
        if not any(g["vram_gb"] >= job["vram_gb"] and (not job["arch"] or g["arch"] == job["arch"]) for g in ex["gpus"]):
            return False
    elif job["heavy"] and ex["hub"]:
        return False
    host = inv["hosts"][ex["host"]]
    return not (ex["ram_gb"] and job["ram_gb"] > ex["ram_gb"]
                or host["ram_gb"] and job["ram_gb"] > host["ram_gb"] - host["reserve_gb"])


def no_isolation(job, inv, seen) -> str:
    """Why no executor that has registered (`seen`: each one's last beat) could run this isolated job, or "". One
    that is only offline just now counts: the job waits for it."""
    boxed = [n for n in inv["executors"] if (seen.get(n) or {}).get("isolated") is True and seen[n].get("runtime")]
    if not boxed:
        return "no isolated executor with a container runtime has registered"
    if any(able(job, n, inv) for n in boxed):
        return ""
    asks = ([f"host {job['host']}"] if job.get("host") else []) + (
        [f"a GPU with {job['vram_gb']:g} GB" + (f" and arch {job['arch']}" if job["arch"] else "")] if job["gpu"] else
        ["a heavy CPU job"] if job["heavy"] else []) + [f"{job['ram_gb']:g} GB of RAM"]
    return (f"this job must run isolated, and no isolated executor can take it ({', '.join(asks)}); the isolated "
            f"ones: {', '.join(sorted(boxed))}")


def fastest(inv) -> str | None:
    """The executor `--host fastest` names: the one a heavy CPU job goes to first when all are free (not the
    hub's guest; a CPU guest before a GPU one; the most cpu_speed x cpus)."""
    fit = [((bool(e["gpus"]), -e["cpu_speed"] * e["cpus"]), n) for n, e in inv["executors"].items() if not e["hub"]]
    return min(fit)[1] if fit else None


def place(jobs, inv, live, now) -> list:
    """Which queued jobs start where: [(job id, executor name, gpu index or None)], by the rules in the module's
    text. `jobs` are all jobs (the live ones hold their place), `live` each executor's last beat."""
    exes, hosts = inv["executors"], inv["hosts"]
    held = {n: [j for j in jobs.values() if j.get("executor") == n and j["state"] in ("placed", "running")]
            for n in exes}
    ram = {h: 0.0 for h in hosts}
    kinds = {h: set() for h in hosts}
    busy_gpus = set()                                  # (executor, gpu index) cards holding a running/placed job
    for n, js in held.items():
        for j in js:
            ram[exes[n]["host"]] += j["ram_gb"]
            kinds[exes[n]["host"]].add("gpu" if j["gpu"] else "heavy" if j["heavy"] else "light")
            if j["gpu"] and j.get("gpu_index") is not None:
                busy_gpus.add((n, j["gpu_index"]))
    out = []
    queue = sorted((j for j in jobs.values() if j["state"] == "queued"),
                   key=lambda j: (PRIORITY.index(j.get("priority", "train")) if j.get("priority") in PRIORITY else 9,
                                  j["t"]))
    reserved = None                                    # a host kept for a heavy CPU job that only light jobs hold up
    for job in queue:
        best = None
        for n, ex in exes.items():
            if job.get("host") and n != job["host"]:
                continue                                # it named its executor: there or nowhere
            beat = live.get(n) or {}
            if now - beat.get("t", 0) > STALE or len(held[n]) >= ex["slots"] or beat.get("draining"):
                continue                                # draining: it moves to the hub's code once its jobs end
            if low_disk(beat, ex):                      # a job there would fail before it starts
                continue
            if ex["host"] == reserved:                  # everything after that job in the queue keeps off it
                continue
            host = hosts[ex["host"]]
            if host["ram_gb"] and ram[ex["host"]] + job["ram_gb"] > host["ram_gb"] - host["reserve_gb"]:
                continue
            if ex["ram_gb"] and sum(j["ram_gb"] for j in held[n]) + job["ram_gb"] > ex["ram_gb"]:
                continue                                # the guest's own memory, as well as its host's
            if "heavy" in kinds[ex["host"]] or (job["heavy"] and not job["gpu"] and kinds[ex["host"]]):
                continue
            if job.get("isolated") and beat.get("isolated") is not True:
                continue
            if beat.get("isolated") and not job.get("container"):
                continue
            if job.get("container") and not beat.get("runtime"):
                continue                                # its image is built and run only where a runtime is
            if job["gpu"]:
                seen = {g.get("index"): g for g in (beat.get("gpus") or []) if isinstance(g, dict)}
                for i, g in enumerate(ex["gpus"]):
                    if (n, i) in busy_gpus:        # one job per card, independently of CPU slots
                        continue
                    now_free = seen.get(i, {}).get("free_vram_gb")
                    free = min(g["vram_gb"], now_free if isinstance(now_free, (int, float)) else g["vram_gb"])
                    temp = seen.get(i, {}).get("temp_c")
                    if free < job["vram_gb"] or job["arch"] and g["arch"] != job["arch"] \
                            or isinstance(temp, (int, float)) and temp >= g["temp_limit_c"]:
                        continue
                    small = job["vram_gb"] <= SMALL_VRAM and not job["heavy"]
                    key = (g["vram_gb"] if small else -g["vram_gb"], len(held[n]))
                    if best is None or key < best[0]:
                        best = (key, n, i)
            else:
                if job["heavy"] and ex["hub"]:
                    continue
                load = beat.get("load")
                busy = (load / max(1, ex["cpus"])) if isinstance(load, (int, float)) else len(held[n]) / ex["slots"]
                key = ((bool(ex["gpus"]), -ex["cpu_speed"] * ex["cpus"], busy) if job["heavy"] else
                       (ex["hub"], bool(ex["gpus"]), len(held[n]) / ex["slots"], busy))
                if best is None or key < best[0]:
                    best = (key, n, None)
        if best is None:
            if job["heavy"] and not job["gpu"] and reserved is None:
                reserved = reserve(job, exes, hosts, kinds, live, now)
            continue
        _, n, i = best
        out.append((job["id"], n, i))
        held[n].append({**job, "executor": n})
        ram[exes[n]["host"]] += job["ram_gb"]
        kinds[exes[n]["host"]].add("gpu" if job["gpu"] else "heavy" if job["heavy"] else "light")
        if i is not None:
            busy_gpus.add((n, i))
    return out


def reserve(job, exes, hosts, kinds, live, now) -> str | None:
    """The host a heavy CPU job that could not start waits for, when only light jobs hold it: the one it would go
    to (not the hub's guest, the fastest CPU) of those it fits once they end. While light jobs keep arriving a heavy
    job would otherwise never find its host empty. None when no such host: a heavy or GPU job holds them all."""
    fit = []
    for n, ex in exes.items():
        beat = live.get(n) or {}
        if job.get("host") and n != job["host"]:
            continue
        if ex["hub"] or kinds[ex["host"]] != {"light"}:
            continue
        if now - beat.get("t", 0) > STALE or beat.get("draining") or job.get("container") and not beat.get("runtime"):
            continue
        if job.get("isolated") and beat.get("isolated") is not True:        # it never goes there: nothing to keep
            continue
        if low_disk(beat, ex):
            continue
        host = hosts[ex["host"]]
        if host["ram_gb"] and job["ram_gb"] > host["ram_gb"] - host["reserve_gb"] \
                or ex["ram_gb"] and job["ram_gb"] > ex["ram_gb"]:
            continue
        fit.append(((bool(ex["gpus"]), -ex["cpu_speed"] * ex["cpus"]), ex["host"]))
    return min(fit)[1] if fit else None


def code_of(seen) -> str:
    """The commit of Hamstercule an executor said it runs, for the status page (selfupdate.py)."""
    code = seen.get("code") if isinstance(seen.get("code"), dict) else {}
    out = str(code.get("commit") or "?")[:10]
    if seen.get("draining"):
        out += ", moving to the hub's once its jobs end"
    failed = code.get("failed") if isinstance(code.get("failed"), dict) else None
    if failed:
        out += f"; could not take {str(failed.get('commit'))[:10]}: {str(failed.get('why'))[:200]}"
    return out

_LOCKS, _GUARD = {}, threading.Lock()       # the record's lock within this process, beside its flock across them
SLIM = ("id", "state", "executor", "gpu_index", "ram_gb", "gpu", "heavy", "vram_gb", "arch", "priority", "t",
        "requeued", "host", "isolated")


def slim(j) -> dict:
    """What placement needs of a job, as the machine's record keeps it."""
    return {**{k: j.get(k) for k in SLIM}, "container": bool(j.get("container"))}


class Machine:
    """The one record placement on an inventory's executors reads and writes, whichever run's hub places:
    `placement.json` beside cluster.toml, changed only under its lock (`.placement.lock`). It keeps each executor's
    last beat, to whichever hub it went, and the live jobs of each run, by the run's folder:
    {"executors": {name: {...beat, "wall", "running"}}, "runs": {run: {"wall", "jobs": {id: slim job}}}}. Times are
    the machine's clock (`wall`): every hub reading it is on this machine."""

    def __init__(self, inventory_file):
        d = Path(inventory_file).parent
        self.path, self.lock_path = d / "placement.json", d / ".placement.lock"

    @contextlib.contextmanager
    def held(self):
        key = os.path.realpath(self.lock_path)
        with _GUARD:
            mu = _LOCKS.setdefault(key, threading.Lock())
        with mu:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def load(self) -> dict:
        try:
            got = json.loads(self.path.read_text())
        except (OSError, ValueError):
            got = {}
        got = got if isinstance(got, dict) else {}
        for k in ("executors", "runs"):
            if not isinstance(got.get(k), dict):
                got[k] = {}
        return got

    def save(self, rec):
        tmp = self.path.with_name(f".placement.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, self.path)

    def place(self, me, st, inv, name, ran, now) -> list:
        """One run's turn at placement, when executor `name` beats its hub: [(job id, executor, gpu index)] for
        the run's own jobs, those placed for it at another run's turn included. `st` is the run's compute.json,
        with this beat in st["executors"][name]; `ran` the jobs the executor says it runs (of every run)."""
        wall = time.time()
        with self.held():
            rec = self.load()
            rec["executors"][name] = {**st["executors"].get(name, {}), "wall": wall, "running": sorted(ran)}
            out, mine = [], (rec["runs"].get(me) or {}).get("jobs") or {}
            for jid, j in mine.items():         # placed for this run at another's turn: taken as it was placed
                own = st["jobs"].get(jid)
                if own and own["state"] == "queued" and j.get("executor") in inv["executors"] \
                        and j.get("requeued") == own.get("requeued") \
                        and not (own.get("isolated")        # nor one that must run isolated now, and was placed as not
                                 and (rec["executors"].get(j["executor"]) or {}).get("isolated") is not True):
                    out.append((jid, j["executor"], j.get("gpu_index")))
            pool = {jid: slim(j) for jid, j in st["jobs"].items() if j["state"] in LIVE}
            for jid, n, i in out:
                pool[jid].update(state="placed", executor=n, gpu_index=i)
            for run, r in list(rec["runs"].items()):
                if run == me or not isinstance(r, dict):
                    continue
                fresh = wall - float(r.get("wall") or 0) <= STALE
                keep = {}
                for jid, j in (r.get("jobs") or {}).items():
                    seen = rec["executors"].get(j.get("executor") or "") or {}
                    if fresh or j.get("state") in ("placed", "running") and jid in (seen.get("running") or ()):
                        keep[jid] = j               # a run not heard from: only what an executor still runs
                if not keep and not fresh:
                    del rec["runs"][run]
                    continue
                r["jobs"] = keep
                for jid, j in keep.items():
                    pool[f"{run}\0{jid}"] = {**j, "id": f"{run}\0{jid}"}
            live = {n: {**b, "t": now - (wall - float(b.get("wall") or 0))} for n, b in rec["executors"].items()
                    if isinstance(b, dict)}
            for pid, n, i in place(pool, inv, live, now):
                run, _, jid = pid.rpartition("\0")
                if run:
                    rec["runs"][run]["jobs"][jid].update(state="placed", executor=n, gpu_index=i)
                else:
                    out.append((jid, n, i))
                    pool[jid].update(state="placed", executor=n, gpu_index=i)
            rec["runs"][me] = {"wall": wall, "jobs": {jid: j for jid, j in pool.items() if "\0" not in jid}}
            self.save(rec)
        return out


class Broker:
    """The jobs and the executors' last beats, in `local/compute.json` (never published), changed under the
    workspace lock. Logs are in `local/compute/<job>.log`. `refuse`, if given, says why an agent may send no job
    ("" if it may)."""

    def __init__(self, ws, clock=None, refuse=None):
        self.ws = ws
        self.refuse = refuse
        self.clock = clock or (lambda: int(time.time()))
        self.started = self.clock()     # a hub that just started has heard no beat yet: silence counts from here

    def load(self) -> dict:
        got = self.ws.read_json(self.ws.p("local", "compute.json"), {})
        got = got if isinstance(got, dict) else {}
        got.setdefault("jobs", {})
        got.setdefault("executors", {})
        return got

    def save(self, st):
        from . import library
        done = [j for j in st["jobs"].values() if j["state"] not in LIVE]
        limited = ((getattr(self.ws, "cfg", None) or {}).get("compute") or {}).get("node_seconds_per_day")
        for j in sorted(done, key=lambda j: j.get("ended") or j["t"])[:max(0, len(done) - KEEP_JOBS)]:
            day = self.clock() // 86400
            if limited and j["t"] // 86400 == day and not exempt(j["by"], j.get("priority")):
                if (st.get("spent") or {}).get("day") != day:       # a job forgotten still counts until its day ends
                    st["spent"] = {"day": day, "nodes": {}}
                nodes = st["spent"]["nodes"]
                nodes[j["by"]] = nodes.get(j["by"], 0) + charged(j)
            st["jobs"].pop(j["id"], None)
            self.ws.p("local", "compute", f"{j['id']}.log").unlink(missing_ok=True)
        self.ws.p("local").mkdir(parents=True, exist_ok=True)
        self.ws.write_json(self.ws.p("local", "compute.json"), st)
        library.release(self.ws, {j["tar"] for j in done if j.get("tar")}
                        - {j.get("tar") for j in st["jobs"].values() if j["state"] in LIVE}, self.clock())

    def executor_of(self, agent) -> str | None:
        """The executor a key belongs to, by the agent id the inventory gives it."""
        return next((n for n, e in inventory(self.ws)["executors"].items() if e["agent"] == agent), None)

    def submit(self, by, body, priority="train", task=None, lease=None) -> dict:
        from . import library
        no = self.refuse(by) if self.refuse else ""
        if no:
            raise HamError(no)
        job, inv = request(body, self.ws), inventory(self.ws)
        if job["host"] == "fastest" and "fastest" not in inv["executors"]:
            if job["gpu"]:
                raise HamError("host fastest: the fastest CPU, for a CPU job; a GPU job names its executor")
            job["host"] = fastest(inv) or ""
            if not job["host"]:
                raise HamError("host fastest: the cluster has no executor but the hub's own guest")
        why = fits(job, inv)
        if why:
            raise HamError(why)
        if job["host"]:                                 # it would wait for an executor that is not there
            seen = (self.load()["executors"].get(job["host"]) or {}).get("t") or 0
            if self.clock() - max(seen, self.started) > host_wait(self.ws):
                raise HostDown(f"{job['host']} has not been heard from "
                               + (f"for {(self.clock() - seen) // 60} minutes" if seen else "yet")
                               + ": a job that names it would wait for it; send it once it is back (`ham compute "
                                 "status`), or without --host")
        job["container"] = container(self.ws, tar_names(self.ws, job["tar"]))
        if self.must_isolate():
            job["isolated"] = True
            if not job["container"]:
                raise HamError("runner.require_wrap requires a project container for remote compute")
            why = no_isolation(job, inv, self.load()["executors"])
            if why:
                raise HamError(why)
        if job["container"] and not any(e.get("runtime") for e in self.load()["executors"].values()):
            raise HamError(f"this project runs its jobs in a container ({job['container']}), and no executor of the "
                           "cluster has a container runtime yet: install one on a guest with `sh "
                           "deploy/proxmox-cluster-setup.sh executor --hub <address>` (deploy/README.md)")
        job.update(id="J" + secrets.token_hex(6), by=by, task=task, lease=lease, state="queued",
                   priority=priority if priority in PRIORITY else "train", t=self.clock(), executor=None,
                   gpu_index=None, exit=None, outputs={}, error="")
        with self.ws.lock():
            st = self.load()
            self.within_budget(st, job)
            st["jobs"][job["id"]] = job
            self.save(st)
            library.claim(self.ws, job["tar"])
        self.ws.event("compute_job", job=job["id"], by=by, gpu=job["gpu"], heavy=job["heavy"], task=task,
                      **({"host": job["host"]} if job["host"] else {}))
        return job

    def must_isolate(self) -> bool:
        """Whether the run's jobs run only isolated: [runner] require_wrap, as it is now."""
        return bool(((getattr(self.ws, "cfg", None) or {}).get("runner") or {}).get("require_wrap"))

    def isolate(self, j, now, must) -> bool:
        """Hold a job that has not started to the isolation the run asks for now (`must`), whatever it asked for
        when the job was sent. One with no container can never run isolated: it fails. Whether the job changed."""
        was = j.get("isolated")
        if must:
            j["isolated"] = True
        if j.get("isolated") and not j.get("container"):
            j.update(state="failed", ended=now, executor=None, gpu_index=None, placed=None,
                     error="runner.require_wrap requires a container on an isolated executor, and this job has none: "
                           "give the project a Dockerfile or [compute] image, and send it again")
            self.ws.event("compute_not_isolated", job=j["id"])
            return True
        return j.get("isolated") != was

    def within_budget(self, st, job):
        """Refuses a job that would take its node past the run's limits (`budget`). Called under the lock."""
        if exempt(job["by"], job["priority"]):
            return
        most, live = budget(self.ws)
        if not (most or live):
            return
        got = node_usage(st["jobs"], job["by"], job["t"], st.get("spent"))
        if live and got["active"] >= live:
            raise HamError(f"{job['by']} has {got['active']} compute job(s) queued or running, and the limit is {live} "
                           "([compute] node_jobs): wait for one to end, or cancel one")
        if most and got["seconds"] + job["timeout"] > most:
            raise HamError(f"this job reserves {job['timeout']}s (its timeout), and {job['by']} has "
                           f"{max(0, most - got['seconds'])}s left of {most}s today ([compute] node_seconds_per_day): "
                           "give it a shorter timeout, wait for a running job to end and free what it did not use, or "
                           "send it after 00:00 UTC")

    def usage(self, by) -> dict:
        """`node_usage` of one node now, with the jobs of the day no longer kept."""
        st = self.load()
        return node_usage(st["jobs"], by, self.clock(), st.get("spent"))

    def orphans(self, st, now) -> list:
        """Fails each queued job whose named executor (`host`) has not been heard from for the host wait
        (`host_wait`) since the job was sent or the executor last beat, whichever is later. A job placed or running
        on an executor silent that long (since it was placed, or since the hub heard any executor again after
        hearing none: its own outage is not theirs) no longer holds the executor's slot or its task's lease: one
        the executor never said it runs goes back to the queue, one it runs fails. Returns them."""
        out, wait = [], host_wait(self.ws)
        listening = now - (st.get("heard") or 0) <= STALE        # the hub hears some executor: it can tell silence
        for j in st["jobs"].values():
            if j["state"] == "queued" and j.get("host"):
                seen = (st["executors"].get(j["host"]) or {}).get("t") or 0
                if now - max(seen, j["t"]) > wait:
                    j.update(state="failed", ended=now, error=f"{j['host']}, the executor it named, has not been "
                                                              f"heard from for {wait // 60} minutes: send it again once "
                                                              "it is back (`ham compute status`), or without --host")
                    self.ws.event("compute_host_gone", job=j["id"], host=j["host"])
                    out.append(j)
                continue
            if not listening or j["state"] not in ("placed", "running") or not j.get("executor"):
                continue
            x = j["executor"]
            seen = (st["executors"].get(x) or {}).get("t") or 0
            if now - max(seen, j.get("placed") or 0, st.get("resumed") or 0) <= wait:
                continue
            if j["state"] == "placed":          # it never said it runs it: nothing ran, it waits for another turn
                j.update(state="queued", executor=None, gpu_index=None, requeued=j.get("requeued", 0) + 1,
                         error=f"back in the queue: executor {x} went silent before it started")
                j.pop("placed", None)
                j.pop("told", None)
            else:
                j.update(state="failed", ended=now, error=f"executor {x} went silent: not heard from for "
                                                          f"{(now - seen) // 60} minutes while it ran the job")
            self.ws.event("compute_silent", job=j["id"], executor=x, requeued=j["state"] == "queued")
            out.append(j)
        return out

    def beat(self, name, seen, finished=(), leases=None) -> dict:
        """One executor's beat: what it sees, the jobs it finished. Answers {"start": [jobs], "stop": [ids]}.
        `leases` ({task: lease} of the leases held now): a member's job whose lease ended is stopped. A job the
        executor says it runs (`own`) that this hub does not have live on it is stopped too."""
        now = self.clock()
        with self.ws.lock():
            st = self.load()
            st["executors"][name] = {**{k: seen.get(k) for k in ("load", "free_ram_gb", "gpus", "cpus", "code", "draining",
                                                                  "runtime", "images", "disk", "image_disk", "isolated")
                                        if k in seen}, "t": now}
            if now - (st.get("heard") or 0) > STALE:    # it heard no executor before this one: silence counts from now
                st["resumed"] = now
            st["heard"] = now
            for f in finished or ():
                j = st["jobs"].get(str(f.get("id")))
                if j and j.get("executor") == name and j["state"] in LIVE:
                    self.finish(j, f, now)
            must = self.must_isolate()
            for j in st["jobs"].values():
                if j["state"] == "queued":
                    self.isolate(j, now, must)
            self.orphans(st, now)
            stop = []
            for j in st["jobs"].values():
                if j["state"] in LIVE and j.get("lease") and leases is not None \
                        and leases.get(j.get("task")) != j["lease"]:
                    j.update(state="canceled", ended=now, error="the task's lease ended")
                if j.get("executor") == name and (j["state"] == "canceled" and not j.get("stopped")):
                    stop.append(j["id"])
                    j["stopped"] = True
            ran = {str(x) for x in seen.get("running") or []}
            # What it runs for this run (`own`; an executor on older code says only what it runs of every run, so
            # those this hub knows): each one not live on it here, canceled, ended, unknown or forgotten, is stopped,
            # and said again at every beat while it still runs, so a reply that never reached it costs one beat.
            own = seen.get("own") if isinstance(seen.get("own"), list) else None
            mine = {str(x) for x in own} if own is not None else {x for x in ran if x in st["jobs"]}
            for jid in sorted(mine - set(stop)):
                j = st["jobs"].get(jid)
                if not (j and j["state"] in LIVE and j.get("executor") == name):
                    stop.append(jid)
                    if j:
                        j["stopped"] = True
            if own is not None:     # running here, and not named by LOST_BEATS beats in a row (it restarted): lost.
                for j in st["jobs"].values():   # More than one: a late beat, sent before the job started, is not it.
                    if j.get("executor") != name or j["state"] != "running":
                        continue
                    j["unnamed"] = 0 if j["id"] in mine else j.get("unnamed", 0) + 1
                    if j["unnamed"] >= LOST_BEATS:
                        j.update(state="failed", ended=now, error=f"{name} no longer runs it (the executor restarted?)")
                        self.ws.event("compute_lost", job=j["id"], executor=name)
            start = []
            for jid, n, i in self.placements(st, name, ran, now):
                st["jobs"][jid].update(state="placed", executor=n, gpu_index=i, placed=now, told=n == name)
                if n == name:
                    start.append(st["jobs"][jid])
            for j in st["jobs"].values():       # placed on it, and it has not got it: said again
                if j.get("executor") == name and j["state"] == "placed" and j["id"] not in ran \
                        and j not in start and (not j.get("told", True) or now - j.get("placed", now) > BEAT):
                    start.append(j)
                    j["told"] = True
                if j.get("executor") == name and j["state"] == "placed" and j["id"] in ran:
                    j.update(state="running", started=now)      # the hub's lease ceiling follows it from here
            for job in list(start):             # the last word before it is handed over: a job placed earlier, too
                self.isolate(job, now, must)
                if job["state"] == "placed" and job.get("isolated") and seen.get("isolated") is not True:
                    job.update(state="queued", executor=None, gpu_index=None, placed=None,
                               requeued=(job.get("requeued") or 0) + 1)
                    job.pop("told", None)
                if job["state"] != "placed":
                    start.remove(job)
            self.save(st)
        slots = (inventory(self.ws)["executors"].get(name) or {}).get("slots", 1)
        return {"start": start, "stop": stop, "every": BEAT, "slots": slots}

    def placements(self, st, name, ran, now) -> list:
        """Where this run's queued jobs go, decided on the record every run on these executors shares (`Machine`).
        No inventory: no executor, nothing placed."""
        path = inventory_path(self.ws)
        if path is None:
            return []
        me = os.path.realpath(self.ws.root)
        return Machine(path).place(me, st, inventory(self.ws), name, ran, now)

    def finish(self, j, f, now):
        if nospace(f) and j.get("requeued", 0) < REQUEUE_MAX:
            # It found no space on the executor before it started: nothing ran, so it waits for another turn,
            # placed where there is space (the executor's beat says it has none just now), not failed.
            why, was = str(f.get("error") or "no space left on the device")[:300], j.get("executor")
            j.update(state="queued", executor=None, gpu_index=None, requeued=j.get("requeued", 0) + 1,
                     error=f"back in the queue: on {was} it could not start: {why}")
            j.pop("placed", None)
            j.pop("told", None)
            self.ws.event("compute_requeued", job=j["id"], executor=was, times=j["requeued"])
            return
        outs = f.get("outputs") if isinstance(f.get("outputs"), dict) else {}
        j.update(state="done" if f.get("exit") == 0 else "failed", exit=f.get("exit"), ended=now,
                 outputs={str(k): str(v) for k, v in outs.items() if re.fullmatch(r"[0-9a-f]{64}", str(v))},
                 error=str(f.get("error") or "")[:500], timed_out=bool(f.get("timed_out")))
        ran = seconds(f.get("run_seconds"))
        if ran is not None:
            j["run_seconds"] = min(ran, j["timeout"])
        image = f.get("image") if isinstance(f.get("image"), dict) else None
        if image:                                       # what it ran in, by digest
            j["image"] = {k: str(image[k])[:200] for k in ("ref", "id", "digest", "hash", "runtime") if image.get(k)}
        self.ws.event("compute_done", job=j["id"], executor=j.get("executor"), exit=j["exit"])

    def append_log(self, name, jid, data: bytes) -> bool:
        st = self.load()
        j = st["jobs"].get(jid)
        if not j or j.get("executor") != name:
            return False
        path = self.ws.p("local", "compute", f"{jid}.log")
        path.parent.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size if path.exists() else 0
        if size < LOG_MAX:
            with open(path, "ab") as f:
                f.write(data[:LOG_MAX - size])
                if size + len(data) > LOG_MAX:
                    f.write(b"\n[the log goes on: only its first part is kept]\n")
        return True

    def log(self, jid, since=0) -> bytes:
        path = self.ws.p("local", "compute", f"{jid}.log")
        try:
            with open(path, "rb") as f:
                f.seek(max(0, since))
                return f.read(1 << 20)
        except OSError:
            return b""

    def get(self, jid) -> dict | None:
        """One job; while it waits, with `ahead`: how many queued jobs are placed before it."""
        jobs = self.load()["jobs"]
        j = jobs.get(jid)
        must = self.must_isolate()
        # Its executor gone, or no container to run isolated in: no beat may come that would end it.
        if j and j["state"] == "queued" and (j.get("host") or (must or j.get("isolated")) and not j.get("container")):
            with self.ws.lock():
                st, now = self.load(), self.clock()
                changed = [x for x in st["jobs"].values() if x["state"] == "queued" and self.isolate(x, now, must)]
                if self.orphans(st, now) or changed:
                    self.save(st)
                jobs = st["jobs"]
                j = jobs.get(jid)
        if j and j["state"] == "queued":
            rank = lambda x: (PRIORITY.index(x["priority"]) if x.get("priority") in PRIORITY else 9, x["t"])
            queue = sorted((x for x in jobs.values() if x["state"] == "queued"), key=rank)     # as `place` takes them
            j = {**j, "ahead": [x["id"] for x in queue].index(jid)}
        return j

    def cancel(self, jid, by, why="canceled") -> bool:
        with self.ws.lock():
            st = self.load()
            j = st["jobs"].get(jid)
            if not j or j["state"] not in LIVE:
                return False
            if by not in ("hub", j["by"]):
                raise HamError(f"{jid} is not your job")
            j.update(state="canceled", ended=self.clock(), error=why)
            self.save(st)
        return True

    def pending(self, task, lease) -> list:
        """The jobs sent under one task's lease that are still queued or running, oldest first."""
        if not (task and lease):
            return []
        return sorted((j for j in self.load()["jobs"].values()
                       if j["state"] in LIVE and j.get("task") == task and j.get("lease") == lease),
                      key=lambda j: j["t"])

    def kept(self, task, lease=None) -> list:
        """The jobs of one task (of one of its leases, with `lease`) that ended with exit 0 and whose outputs the hub
        still has as blobs, oldest first; each with only the outputs still there. What a later holder of the task
        can fetch (`ham compute fetch JOB`) instead of running the job again."""
        if not task:
            return []
        from . import library
        out = []
        for j in self.load()["jobs"].values():
            if j.get("state") != "done" or j.get("exit") != 0 or j.get("task") != task \
                    or lease is not None and j.get("lease") != lease:
                continue
            outs = {p: s for p, s in (j.get("outputs") or {}).items() if library.blob_path(self.ws, s).is_file()}
            if outs:
                out.append({**j, "outputs": outs})
        return sorted(out, key=lambda j: j.get("ended") or j["t"])

    def status(self) -> dict:
        st, inv, now = self.load(), inventory(self.ws), self.clock()
        return {"executors": {n: {**{k: e[k] for k in ("host", "cpus", "gpus", "hub", "slots", "min_free_gb",
                                                         "full_pct")},
                                  "slots_used": sum(j.get("executor") == n and j["state"] in ("placed", "running")
                                                    for j in st["jobs"].values()),
                                  "seen": st["executors"].get(n, {}), "online": now - st["executors"].get(n, {}).get("t", 0) <= STALE,
                                  "jobs": [j["id"] for j in st["jobs"].values() if j.get("executor") == n and j["state"] in LIVE]}
                              for n, e in inv["executors"].items()},
                "queued": [j["id"] for j in st["jobs"].values() if j["state"] == "queued"]}

    def panel(self) -> list:
        """One row per executor, for the status page and the index: online, its GPUs (free VRAM, temperature,
        use), load, free RAM and the jobs it runs."""
        rows = []
        for n, e in self.status()["executors"].items():
            seen = e.get("seen") or {}
            gpus = seen.get("gpus") or [{"name": g["name"], "vram_gb": g["vram_gb"]} for g in e["gpus"]]
            rows.append({"executor": n, "host": e["host"], "online": e["online"], "load": seen.get("load"),
                         "free_ram_gb": seen.get("free_ram_gb"), "jobs": ", ".join(e["jobs"]), "code": code_of(seen),
                         "images": images_text(seen.get("images")),
                         "gpus": "; ".join(f"{g.get('name')}: {g.get('free_vram_gb', '?')}/{g.get('vram_gb')} GB free, "
                                           f"{g.get('temp_c', '?')}C, {g.get('util', '?')}%" for g in gpus) or "none"})
        return rows

    def wait(self, jid, timeout, stop=None) -> dict:
        """Wait for one job to end (the hub's own checks and evaluations that run on an executor)."""
        end = time.time() + timeout
        while time.time() < end and not (stop and stop.is_set()):
            j = self.get(jid)
            if j is None or j["state"] not in LIVE:
                return j or {"state": "failed", "error": "the job is gone"}
            time.sleep(1)
        self.cancel(jid, "hub", "it ran past its time")
        return {**(self.get(jid) or {}), "state": "failed", "error": "it ran past its time"}

    def referenced(self) -> set:
        """Blobs the jobs still use: their inputs until they end, their outputs while the jobs are kept."""
        jobs = self.load()["jobs"].values()
        return {j["tar"] for j in jobs if j["state"] in LIVE} | {s for j in jobs for s in j["outputs"].values()}


def nospace(f) -> bool:
    """Whether an executor's result says the job found no disk space before it started: `nospace`, which
    executor.py sets, or (an executor on older code) an ENOSPC error with no exit code and no time-out."""
    if f.get("nospace"):
        return True
    return f.get("exit") is None and not f.get("timed_out") \
        and str(f.get("error") or "").startswith(("OSError: [Errno 28]", "OSError: [Errno 122]"))


def images_text(images) -> str:
    """An executor's images in one line: the tag and the start of the digest of each."""
    if not isinstance(images, list):
        return ""
    return ", ".join(f"{i.get('ref')} {str(i.get('digest') or i.get('id') or '?')[:19]}"
                     for i in images if isinstance(i, dict)) or "none"


def tar_files(root, paths, whole=()) -> bytes:
    """A gzipped tar of these files under `root` (regular files only: no link is followed or kept). Of `paths` whatever
    else is left out; `whole` names files and folders (as entries, without what they hold) that go in or raise OSError."""
    import io
    import tarfile
    buf = io.BytesIO()

    def add(tf, p, rel):
        info = tf.gettarinfo(str(p), arcname=str(rel))
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if info.isdir():
            return tf.addfile(info)
        with open(p, "rb") as f:
            tf.addfile(info, f)

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in paths:
            p = Path(root) / rel
            if p.is_symlink() or not p.is_file():
                continue
            add(tf, p, rel)
        for rel in whole:
            p = Path(root) / rel
            if p.is_symlink() or not (p.is_file() or p.is_dir()):
                raise OSError(f"{rel} is gone, or is no longer a regular file or folder")
            add(tf, p, rel)
    return buf.getvalue()


def untar(data: bytes, dest):
    """Unpack a job's tar into `dest`, with Python's `data` filter: nothing outside `dest`, no links out of it,
    no device files, no set-id bits."""
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        tf.extractall(dest, filter="data")


def gpus_here() -> list:
    """This machine's NVIDIA GPUs as nvidia-smi reports them; [] without one."""
    import shutil
    import subprocess
    if not shutil.which("nvidia-smi"):
        return []
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free,utilization.gpu,"
                            "temperature.gpu,compute_cap", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in p.stdout.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 7:
            continue
        num = lambda x: float(x) if re.fullmatch(r"[0-9.]+", x) else None
        out.append({"index": int(f[0]) if f[0].isdigit() else len(out), "name": f[1],
                    "vram_gb": round((num(f[2]) or 0) / 1024, 1), "free_vram_gb": round((num(f[3]) or 0) / 1024, 1),
                    "util": num(f[4]), "temp_c": num(f[5]), "arch": "sm_" + f[6].replace(".", "") if f[6] else ""})
    return out


def here() -> dict:
    """What this machine has and how busy it is: CPUs, load, free RAM and its GPUs."""
    free = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    free = round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    return {"cpus": os.cpu_count() or 1, "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
            "free_ram_gb": free, "gpus": gpus_here()}
