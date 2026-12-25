"""A node: one person's agent taking part in a shared run.

A node lives in a clone of the project (with its data and builds) and keeps its own files in .ham-node/. It talks
to the hub over HTTP, and its work reaches the hub as pushed git commits.
"""
from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import errno
import fcntl
import hashlib
import http.client
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from . import autoscale, board, drive, egress, instructions, library, messages, render, routing, selfupdate, stream
from .gitio import IDENT, NET, git, git_rc, rev
from .hub import PROTO
from .ws import WS, HamError, Workspace, fingerprint, fresh, write_private

DIR = ".ham-node"


def find_node(start=None) -> Path:
    here = Path(start or os.getcwd()).resolve()
    for d in [here, *here.parents]:
        if (d / DIR / "node.json").exists():
            return d
    raise HamError(f"this is not a joined project (no {DIR}/node.json here or above); run `ham join` first")


MUTABLE = ("seq", "outbox", "leases", "setup_done")
TASK = re.compile(r"[A-Za-z0-9]+(\.[A-Za-z0-9]+){0,3}")       # a task id, safe as a directory and a ref name
HEX40 = re.compile(r"[0-9a-f]{40}")
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")    # an agent program's session id, safe as an argument
LITTER = ("__pycache__/**", "*.pyc", ".pytest_cache/**", ".DS_Store",       # never part of a change
          ".crush/**")                  # an agent program's own records, kept in the worktree
OUT = "compute-out"     # where `ham compute run` brings a job's outputs back in a worktree: never part of a change
UNSENT_REFS, UNSENT_TREES = 20, 3       # how much finished work that could not be handed in a clone keeps (`unsent`)
# a line of an agent program's output that names why it ended (T213)
ERRORISH = re.compile(r"rate.?limit|usage|quota|429|401|403|auth|log ?in|credential|api.?key|crash|error|exception|"
                      r"traceback|fatal|killed|segmentation|panic|denied|overloaded", re.I)


def quit_at_once(measure) -> bool:
    """A run that ended in under ten seconds with no tool calls: its agent quit at once (T213)."""
    return bool(measure.get("ended")) and measure.get("elapsed_ms", 10000) < 10000 and measure.get("calls") == 0


def last_said(ran) -> str:
    """The last non-empty line of a run's output (its log's tail, else its one-line summary); a JSON line gives its
    `result`, `error` or `message`."""
    tail, log = str(ran or ""), getattr(ran, "log", None)
    if log:
        with contextlib.suppress(OSError):
            with open(log, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 4000))
                tail = f.read().decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    line = lines[-1] if lines else ""
    with contextlib.suppress(ValueError):
        ev = json.loads(line)
        if isinstance(ev, dict):
            got = next((v for v in (ev.get("result"), ev.get("error"), ev.get("message")) if v), None)
            line = got if isinstance(got, str) else json.dumps(got) if got else line
    return " ".join(line.split())


def how_it_ran(measure, ran) -> str:
    """What a release's `why` says of the agent's run: that it quit at once (with its last output when that names an
    error), or how long it ran and how many calls it made; empty when the run was not measured."""
    if quit_at_once(measure):
        said = f"its agent quit at once ({measure.get('elapsed_ms', 0) / 1000:.1f} s, no tool calls)"
        line = last_said(ran)
        return said + (f"; its last output: {line[:200]}" if line and ERRORISH.search(line) else "")
    if not measure:
        return ""
    return f"its agent ran {round(measure.get('elapsed_ms', 0) / 1000)} s and made {measure.get('calls', 0)} calls"


class Pool:
    """Task slots and one usage pause, shared by the nodes of several projects that one `ham agent` works: the
    person's account runs out once, not once per project, and `--parallel` counts tasks across all of them.

    Also what the process's code is doing: `active` (a selfupdate.Active, set by `ham agent`) is held while any task
    runs, so no process moves the code clone under it; `want_code` is the newest commit the hub named, and while
    `draining` no node of the process takes a task, so a `ham agent DIR1 DIR2` restarts onto new code as one."""

    def __init__(self, slots):
        self.slots, self.used, self.paused, self.lock = slots, 0, 0.0, threading.Lock()
        self.running = 0                # slots whose task runs; the rest of `used` are reserved by a node asking
        self.active, self.want_code, self.draining = None, None, False
        self.waiting = None             # the commit a sibling process's task holds this one off, once said
        self.moving = threading.Lock()  # one node of the process moves the code at a time
        self.drain_since = 0.0          # when it began to drain
        self.held = set()               # (project, task) of every task at work in this process
        self.handoff = None             # Handoff: the tasks earlier processes of this `ham agent` still run
        self.successor = None           # starts this command again on new code (`ham agent` only): see Handoff
        self.handed = None              # the commit a process started for the free slots runs: none taken here
        # By agent program, for the nodes that run several or scale themselves (Fleet); a single program's node only
        # says here what it runs and when that is out of usage.
        self.using = {}                 # (project, task) -> the program at work on it
        self.copying = {}               # program -> how many worker copies run with it now
        self.cooling = {}               # program -> (until when it takes no task, why)
        self.off = {}                   # program -> why it takes no task here any more
        self.placing = threading.Lock()     # one task or copy at a time gets its program, and counts from then on

    def cool(self, name, until, why="is out of usage"):
        """Start nothing with the agent program `name` until `until`: its account is out of usage. No other program
        waits for it (`pause` is for a process whose tasks all run on the one account)."""
        with self.lock:
            if until > self.cooling.get(name, (0.0, ""))[0]:
                self.cooling[name] = (until, why)

    def rests(self, name) -> float:
        """Until when the program `name` takes no task; 0 when it may take one now."""
        with self.lock:
            until = self.cooling.get(name, (0.0, ""))[0]
        return until if until > time.time() else 0.0

    def resting(self, name) -> str:
        """Why the program `name` can take nothing now, in words; '' when it can."""
        with self.lock:
            off, (until, why) = self.off.get(name), self.cooling.get(name, (0.0, ""))
        if off:
            return f"{name} {off}"
        return f"{name} {why} until {time.strftime('%H:%M:%S', time.localtime(until))}" if until > time.time() else ""

    def by_program(self) -> dict:
        """{program: tasks at work with it} in this process and in earlier ones of this `ham agent` (Handoff)."""
        got = self.handoff.programs() if self.handoff is not None else {}
        with self.lock:
            for name in self.using.values():
                got[name] = got.get(name, 0) + 1
        return got

    def elsewhere(self) -> int:
        """Slots the tasks of earlier processes of this `ham agent` take (Handoff): not this one's to fill."""
        return self.handoff.count() if self.handoff is not None else 0

    def theirs(self, proj) -> set:
        """The tasks of the project `proj` that an earlier process of this `ham agent` runs."""
        return self.handoff.theirs(proj) if self.handoff is not None else set()

    def room(self) -> int:
        other = self.elsewhere()
        with self.lock:
            return self.slots - self.used - other

    def reserve(self, n) -> int:
        """Take up to `n` free slots at once, and say how many were taken (none while draining). A node takes its
        slots before it asks the hub for tasks, so two nodes of one process never count the same free slot. A
        reserved slot holds nothing else: `start` it when a task comes for it, `unreserve` it when none did.
        Slots that earlier processes' tasks take are not free (they only end, never start, so none is counted
        twice)."""
        other = self.elsewhere()
        with self.lock:
            k = 0 if self.draining else max(0, min(n, self.slots - self.used - other))
            self.used += k
            return k

    def unreserve(self, n):
        """Give back `n` reserved slots no task came for."""
        if n > 0:
            with self.lock:
                self.used -= n

    def start(self):
        """A task runs in a reserved slot: `active` is held while any does (only then, so a node that merely asks
        the hub never waits on, or holds off, a process moving the code clone)."""
        with self.lock:
            self.running += 1
            if self.running == 1 and self.active is not None:
                self.active.acquire()

    def give(self):
        """The task in a started slot ended."""
        with self.lock:
            self.used -= 1
            self.running -= 1
            if self.running == 0 and self.active is not None:
                self.active.release()

    def pause(self, until):
        """Take no task until `until`: the account the agents run on is out of usage."""
        with self.lock:
            self.paused = max(self.paused, until)


class Handoff:
    """A code move that does not idle the pool behind one long task. A `ham agent` that has drained for
    Node.HANDOFF_AFTER seconds with tasks still at work and slots free starts its own command again on the new code
    (`Pool.successor`, `selfupdate.spawn`), for the free slots. The old process takes no new task, keeps only its
    running ones, hands them in, and then ends: or, when it is the first of them (the service's own process), waits
    for the processes started after it, and ends with them (it is their `subreaper`, so a later one that ends
    leaves the one it started to it).

    Every process that handed over keeps a record, `<host>/handoff/<pid>.json` (host/ is the node's own; no agent
    writes there): its tasks at work, by project, and the process it started. A process counts the tasks in the
    records of live processes other than itself as slots taken (Pool.elsewhere) and leaves those tasks alone
    (Pool.theirs): it never prepares, runs, beats or drops them. A record only shrinks after it is written, and it
    is written before the new process starts, so no slot is ever counted free twice: the processes together never
    run more than --parallel tasks."""

    TOP = "HAM_HANDOFF_TOP"         # pid:start:reaper of the first process (reaper 1: it is a subreaper), given to
                                    # every process started after it

    def __init__(self, d, me=None):
        self.d = Path(d)
        self.me = str(me or os.getpid())

    @staticmethod
    def alive(pid, start) -> bool:
        """Is the process `pid` that started at `start` (drive.proc_start) still running (and not a zombie)?"""
        if not isinstance(pid, int) or pid <= 1:
            return False
        try:
            st = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            st = None
        if st is not None:
            fields = st.rsplit(")", 1)[1].split()
            return fields[0] != "Z" and (start is None or str(start) == fields[19])
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True

    def records(self) -> dict:
        """{name: record} of every record here, live or not."""
        out = {}
        with contextlib.suppress(OSError):
            for f in self.d.glob("*.json"):
                try:
                    rec = json.loads(read_plain(f) or "")
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out[f.stem] = rec
        return out

    def others(self) -> list:
        """The records of live processes other than this one."""
        return [r for k, r in self.records().items() if k != self.me and self.alive(r.get("pid"), r.get("start"))]

    def theirs(self, proj) -> set:
        got = set()
        for r in self.others():
            tasks = r.get("tasks") if isinstance(r.get("tasks"), dict) else {}
            ids = tasks.get(str(Path(proj).resolve()))
            got |= {t for t in ids if isinstance(t, str)} if isinstance(ids, list) else set()
        return got

    def count(self) -> int:
        n = 0
        for r in self.others():
            tasks = r.get("tasks") if isinstance(r.get("tasks"), dict) else {}
            n += sum(len(v) for v in tasks.values() if isinstance(v, list))
        return n

    def programs(self) -> dict:
        """{agent program: tasks at work with it} in the other processes; "" for those that do not say."""
        out = {}
        for r in self.others():
            tasks = r.get("tasks") if isinstance(r.get("tasks"), dict) else {}
            n = sum(len(v) for v in tasks.values() if isinstance(v, list))
            said = r.get("programs") if isinstance(r.get("programs"), dict) else {}
            for name, k in said.items():
                k = max(0, min(k, n)) if type(k) is int else 0
                out[name] = out.get(name, 0) + k
                n -= k
            out[""] = out.get("", 0) + n
        return {name: k for name, k in out.items() if k}

    def write(self, held, child=None, commit=None, using=None):
        """Record the tasks at work here (`held`: {(project, task)}) and the process started for the free slots.
        `using`: the agent program at work on each (Pool.using), of which the record keeps how many run each."""
        old = self.records().get(self.me) or {}
        tasks, programs = {}, {}
        for proj, tid in held:
            tasks.setdefault(str(proj), []).append(tid)
            name = (using or {}).get((proj, tid))
            if name:
                programs[name] = programs.get(name, 0) + 1
        rec = {"pid": os.getpid(), "start": drive.proc_start(os.getpid()), "tasks": tasks,
               **({"programs": programs} if programs else {}),
               "child": child if child is not None else old.get("child"), "commit": commit or old.get("commit")}
        self.d.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_plain(self.d / f"{self.me}.json", json.dumps(rec))

    def forget(self):
        clear(self.d / f"{self.me}.json")

    def spawn(self, want=None) -> dict:
        """Start this process's command again (`selfupdate.spawn`), as Pool.successor: the first process to do so
        becomes the subreaper of those after it, and they are told which it is. Gives the new one's pid and start."""
        top = os.environ.get(self.TOP) or f"{os.getpid()}:{drive.proc_start(os.getpid())}:{int(selfupdate.subreaper())}"
        self.child = selfupdate.spawn({self.TOP: top})      # kept: never reaped behind finish's back
        return {"pid": self.child.pid, "start": drive.proc_start(self.child.pid)}

    def clear_dead(self):
        """At a fresh start: the records of processes gone (a service that was stopped) go."""
        for k, r in self.records().items():
            if not self.alive(r.get("pid"), r.get("start")):
                clear(self.d / f"{k}.json")

    def chain(self) -> list:
        """The processes started after this one, one by one ([(pid, start)]), the last the one that serves now."""
        recs, out, seen = {str(r.get("pid")): r for r in self.records().values()}, [], set()
        child = (self.records().get(self.me) or {}).get("child")
        while isinstance(child, dict) and isinstance(child.get("pid"), int) and child["pid"] not in seen:
            seen.add(child["pid"])
            out.append((child["pid"], child.get("start")))
            rec = recs.get(str(child["pid"]))
            child = rec.get("child") if isinstance(rec, dict) and rec.get("start") == child.get("start") else None
        return out

    def finish(self, stopping=False, out=print, every=1.0, grace=60) -> int:
        """This process handed over, and its own tasks have ended (or it is `stopping`). One started by an earlier
        process that is a subreaper just ends: the process it started goes on, under that one. The first waits for
        those started after it, ending them when it is stopped, and gives the exit code of the last."""
        self.write(set())
        pid, start, reaper = (os.environ.get(self.TOP, "").split(":") + ["", "", ""])[:3]
        first = not pid or pid == str(os.getpid())
        if not first and reaper == "1" and pid.isdigit() and \
                self.alive(int(pid), int(start) if start.isdigit() else None):
            out("its tasks have ended: the process on the new code carries on")
            return 0
        codes, deadline, chain = {}, None, []

        def reap():
            while True:
                try:
                    pid, status = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    return
                if not pid:
                    return
                codes[pid] = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status

        def end(live):
            for pid, _ in live:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGTERM)
            return time.time() + grace
        if not stopping:
            out("its tasks have ended: waiting for the processes on the new code")
        while True:
            try:
                reap()
                chain = self.chain()
                live = [(p, s) for p, s in chain if self.alive(p, s)]
                if not live or (deadline is not None and time.time() > deadline):
                    break
                if stopping and deadline is None:
                    deadline = end(live)
                time.sleep(every)
            except KeyboardInterrupt:       # stopped (SIGTERM, Ctrl-C): so are they
                stopping = True
        reap()                              # the last one may have ended between the reap and the look above
        for k in (self.records() if first else [self.me]):
            clear(self.d / f"{k}.json")
        code = codes.get(chain[-1][0], 0) if chain else 0
        return 128 - code if code < 0 else code


PARALLEL = 2            # tasks at once of a node whose member says nothing (`--parallel`)
# What in node.json gives a node a Fleet, and the keys of the tables among it.
FLEET = ("harnesses", "routing", "harness_budgets", "autoscale")
BUDGET = ("min_workers", "max_workers", "quota_mode", "max_copies", "ram_mb_per_worker")
SCALER, SPARED = ("max_total_workers", "hold_seconds", "workers_per_cpu"), ("reserve_ram_mb", "reserve_cpus")
NAMED = re.compile(r"[a-z0-9][a-z0-9._-]*")                 # a program or a model family, as routing.py takes one


class Fleet:
    """The agent programs of a node that runs several, or that scales itself, and what its member says of them: in
    .ham-node/node.json, which belongs to this clone alone (no agent can write it, and no other member's node hears
    of it), and over that on `ham agent`'s command line. A node whose member says none of it has no Fleet
    (`Node.fleet` is None) and works as it does without this class: its one program, up to --parallel tasks.

        "harnesses": ["claude", "codex", "agy"]     the programs, in order of preference (`--harnesses`); left out: the
                                                    node's own, and those its budgets and rules name
        "routing": {"rules": [...]}                 which tasks go to which program, with what model, effort and
                                                    copies: routing.py has the form
        "harness_budgets": {"claude": {"max_workers": 4, "quota_mode": "unlimited", "max_copies": 4}}
                                                    what each program may take (autoscale.HarnessBudget)
        "autoscale": true                           tasks at once and copies follow the work that waits, the budgets
                                                    and this machine's free memory and CPUs (`--autoscale`). A table
                                                    turns it on too, unless its `enabled` is false, and may set
                                                    max_total_workers, hold_seconds, workers_per_cpu, reserve_ram_mb
                                                    and reserve_cpus (autoscale.Autoscaler, HostResources)

    A task gets its program when it is taken (`Look.place`), and each program runs in a sandbox of its own. One that is
    out of usage rests alone (Pool.cool): what would be its goes to the others meanwhile. The hub knows one registered
    model family for a node, that of the first one that takes tasks (Node.lead), for offering tasks; each hand-in also
    sends the model family of the program that ran it (`Node.submit`)."""

    SLOTS = 8               # tasks at once of a node that scales itself, unless its member says; the hub gives no more
    LOOK_EVERY = 5          # seconds that a count of the waiting tasks, or a plan made for a copy, is good for

    def __init__(self, programs, policy=None, budgets=None, scaler=None, spared=None, ceiling=None):
        self.programs = dict(programs)          # name -> drive.Harness, in order of preference
        self.policy = policy or routing.RoutingPolicy()
        self.budgets = budgets or {}            # name -> what "harness_budgets" says of it
        self.scaler, self.spared, self.ceiling = scaler, spared or {}, ceiling      # scaler None: it does not scale
        self.boxes = None                       # name -> the sandbox its agents run in (Node.ready); None: no sandbox
        self.copies, self.run_copies = None, 2  # copies for a worker: as the member says (Node.copies), as the run does
        self.max_leases = 4                     # the most tasks the hub lets one person hold, as the run last said
        self.pool, self.parallel = Pool(1), 1   # Node.serve's
        self.queue, self.open, self.asked = {}, [], 0.0     # tasks that wait, by difficulty; those open, as of when
        self.quits = {}                         # name -> [its runs in a row that quit at once, its rests for that]
        self.said, self.stuck = {}, False       # last said in the log: each program's workers, and that none can start
        self.lock = threading.RLock()           # one thread at a time makes a plan: a copy that starts asks for one

    @classmethod
    def of(cls, cfg, own, names=None, scale=None, only=False) -> Fleet | None:
        """The Fleet that the settings `cfg` (node.json) and the command line make, or None when they say nothing that
        takes one. `own`: the node's own agent program. `names`, `scale`: --harnesses and --[no-]autoscale (None: not
        given). `only`: the member named `own` for this process (`--harness`): it works alone, or first among `names`.
        What makes no sense is refused here, naming the setting: before any task is taken."""
        try:
            return cls._of(cfg, own, names, scale, only)
        except ValueError as e:                 # as routing.py and autoscale.py refuse a value
            raise HamError(f"node.json: {e}") from None

    @classmethod
    def _of(cls, cfg, own, names, scale, only) -> Fleet | None:
        mine = drive.harness_name(own.name)
        programs = {mine: own}
        if cfg.get("agent_cmd"):                # the clone's own command stays known by its name beside another one
            kept = drive.harness(cfg.get("harness"), cfg["agent_cmd"])
            programs.setdefault(drive.harness_name(kept.name), kept)

        def known(name, where) -> str:
            if not isinstance(name, str) or not name.strip():
                raise HamError(f"{where}: {name!r} is not the name of an agent program")
            name = drive.harness_name(name)
            if name not in programs:
                try:
                    programs[name] = drive.harness(name)
                except HamError as e:
                    raise HamError(f"{where}: {e}") from None
            return name

        def table(value, where, keys=None) -> dict:
            if value is not None and not isinstance(value, dict):
                raise HamError(f"{where} must be a table, not {value!r}")
            odd = [k for k in value or {} if keys and k not in keys]
            if odd:
                raise HamError(f"{where}: unknown key {odd[0]!r}: one of {', '.join(keys)}")
            return {k: v for k, v in (value or {}).items() if v is not None}
        rules = []
        for i, r in enumerate(routing.RoutingPolicy.from_dict(cfg.get("routing")).rules):
            where = f"node.json: routing.rules[{i}]"
            rules.append(dataclasses.replace(r, harness=tuple(known(h, where) for h in r.harness),
                                             models={known(h, where): m for h, m in r.models.items()}))
        budgets = {}
        for name, b in table(cfg.get("harness_budgets"), "node.json: harness_budgets").items():
            where = f"node.json: harness_budgets.{name}"
            name, b = known(name, where), table(b, where, BUDGET)
            if name in budgets:                 # under its name and an alias of it
                raise HamError(f"{where}: {name} has a budget there already")
            autoscale.HarnessBudget(name, **{"max_workers": 1 << 20, **b})      # refuses what makes no sense
            budgets[name] = b
        said = cfg.get("autoscale")
        how = table(said if not isinstance(said, bool) else None, "node.json: autoscale (true, false, or its settings)",
                    ("enabled", *SCALER, *SPARED))
        on = how.pop("enabled", True)
        if not isinstance(on, bool):
            raise HamError(f"node.json: autoscale: enabled must be true or false, not {on!r}")
        scaler = autoscale.Autoscaler(**{k: v for k, v in how.items() if k in SCALER})
        spared = {k: v for k, v in how.items() if k in SPARED}
        autoscale.HostResources(0, 1, **spared)             # refuses what makes no sense
        ceiling = how.get("max_total_workers")
        if ceiling == 0:
            raise HamError("node.json: autoscale: max_total_workers must be at least 1")
        on = scale if scale is not None else on and (said is True or isinstance(said, dict))
        where = "--harnesses"
        if names is None and not only and cfg.get("harnesses") is not None:
            names, where = cfg["harnesses"], "node.json: harnesses"
            if not isinstance(names, list) or not names:
                raise HamError(f'{where} must be a list of agent programs, such as ["claude", "codex"], not {names!r}')
        if names is not None:
            chosen = [known(n, where) for n in names]
            if only and mine not in chosen:
                raise HamError(f"--harnesses {','.join(chosen)} leaves out {mine}, which this command names besides: "
                               "add it there, or name it only there")
            chosen = [mine, *chosen] if only else chosen
        else:                                   # beside its own program, the ones its budgets and rules are about
            chosen = [mine] if only else [mine, *budgets, *(h for r in rules for h in r.harness)]
        chosen = list(dict.fromkeys(chosen))
        if chosen == [mine] and not rules and mine not in budgets and not on:
            return None
        if not all(map(NAMED.fullmatch, chosen)):           # a command of the member's own, called what they like
            raise HamError(f"{mine!r} cannot name an agent program that tasks are routed to: small letters, digits, "
                           "'.', '_' and '-' can")
        if all(budgets.get(n, {}).get("max_workers") == 0 for n in chosen):
            raise HamError(f"node.json: harness_budgets: max_workers is 0 for {' and '.join(chosen)}, so this node "
                           "could take no task")
        return cls({n: programs[n] for n in chosen}, routing.RoutingPolicy(tuple(rules)), budgets,
                   scaler if on else None, spared, ceiling)

    @property
    def first(self):
        """The first program that takes tasks, not one its budget keeps for copies. The hub is told of it: which model
        family this node is of, for checks of other members' work."""
        takes = [h for n, h in self.programs.items() if self.budgets.get(n, {}).get("max_workers") != 0]
        return (takes or [*self.programs.values()])[0]

    def most(self, parallel=None) -> int:
        """How many tasks at once this node takes at most: `parallel` (--parallel) when given, but never more than the
        "max_total_workers" of its settings, which a member may lower under a service that was given --parallel."""
        if self.scaler is None:
            return PARALLEL if parallel is None else parallel
        return (self.ceiling or self.SLOTS) if parallel is None else min(parallel, self.ceiling or parallel)

    def describe(self) -> str:
        """The programs, and how they are chosen and counted, for the line a node starts with."""
        *rest, last = self.programs
        n, how = len(self.policy.rules), []
        if n:
            how.append(f"by {n} routing rule{'s'[:n != 1]}")
        elif rest and not self.scaler:
            how.append("in this order of preference")
        if self.scaler:
            how.append(f"as many{' of each' if rest else ''} at once as the work, the budgets and this machine allow")
        return (", ".join(rest) + " or " if rest else "") + last + (f" ({'; '.join(how)})" if how else "")

    def each(self, do) -> dict:
        """{name: do(program)} of every program. One that `do` refuses takes no task from now on, and it is said why;
        with none left, this node is refused."""
        got, why = {}, {}
        for name, h in self.programs.items():
            try:
                got[name] = do(h)
            except HamError as e:
                why[name] = str(e)
        if not got:
            raise HamError(next(iter(why.values())) if len(why) == 1 else "none of this node's agent programs can run "
                           "here:" + "".join(f"\n  {name}: {e}" for name, e in why.items()))
        for name, e in why.items():
            print(f"WARNING: {name} takes none of this node's tasks: {e}", flush=True)
        self.programs = {name: self.programs[name] for name in got}
        return got

    def takers(self, now=False, beside=None) -> list:
        """The programs that take tasks here, `beside` left out: not one that is logged out, or whose budget gives it
        none. `now`: nor one that rests."""
        return [n for n in self.programs if n != beside and n not in self.pool.off and self.cap(n) > 0
                and not (now and self.pool.rests(n))]

    def quit(self, name) -> int | None:
        """A run with the program `name` quit at once: the seconds it rests for that, 0 for none. The third in a row
        rests it, and each after that: 60 s, then twice as long each time, to 30 minutes, as a node of one program.
        None when it rests already: runs that quit together count once."""
        with self.lock:
            if self.pool.rests(name):
                return None
            streak = self.quits.setdefault(name, [0, 0])
            streak[0] += 1
            if streak[0] < 3:
                return 0
            streak[1] += 1
            wait = min(60 * 2 ** (streak[1] - 1), 1800)
            self.pool.cool(name, time.time() + wait, "quit at once, several times in a row, and rests")
        return wait

    def worked(self, name, called=True):
        """A run with the program `name` did not quit at once: its streak ends, and when it did work (`called`: it made
        calls, or its task was handed in) its next rest is a short one again."""
        with self.lock:
            self.quits[name] = [0, 0 if called else self.quits.get(name, (0, 0))[1]]

    def box(self, name) -> dict | None:
        """The sandbox of the program `name`; None when this node's agents run in none. Where they do have one, a
        program without it is an error: it never runs bare for that."""
        return None if self.boxes is None else self.boxes[name]

    # ---- which program, model, effort and copies a task gets ---------------
    def cap(self, name) -> int:
        """How many tasks at once the program `name` may have."""
        return self.budgets.get(name, {}).get("max_workers", self.parallel)

    def ram(self, name) -> float:
        return self.budgets.get(name, {}).get("ram_mb_per_worker", autoscale.RAM_MB_PER_WORKER)

    def families(self) -> dict:
        """{program: the model family it runs on}, for a check another family than its author's should do. The first
        program's is the one the hub is told (Node.register)."""
        said = {n: h.family for n, h in self.programs.items()}
        said[drive.harness_name(self.first.name)] = os.environ.get("HAM_FAMILY") or self.first.family
        return {n: f.lower() for n, f in said.items() if NAMED.fullmatch(f.lower())}

    def route(self, t, free, rest=()) -> routing.RouteDecision:
        """What the task `t` gets by its member's rules, and by the run's [models] and the member's own limit on copies
        where no rule says, of the programs in `free`: those in `rest` can take nothing now."""
        base = {k: v for k, v in t.items() if (k == "model" or k.endswith("_model") and NAMED.fullmatch(k[:-6]))
                and isinstance(v, str) and v.strip()}
        if t.get("effort") in routing.EFFORTS:
            base["effort"] = t["effort"]
        if self.copies is not None:
            base["copies"] = self.copies
        # What the hub says of the task, as far as routing.py takes it: a word it would refuse matches no rule, and
        # never leaves a task without a program.
        of = {k: str(t[k]).lower() for k in (*routing.MATCH_KEYS, "avoid_family") if t.get(k)
              and NAMED.fullmatch(str(t[k]).lower())}
        return routing.resolve_route(self.policy, of, [*free, *rest], self.families(), rest,
                                     avoid_family=of.get("avoid_family"), defaults=base)

    def assign(self, t, route):
        """Write into the task `t` what its `route` gives it: its program, effort and copies, and for every program
        here the model it would have (drive.task_model reads its own), since a copy of it may run with any."""
        models = {n: route.model if n == route.harness else self.route(t, [n]).model for n in self.programs}
        t.update(harness=route.harness, effort=route.effort or t.get("effort"), copies=route.copies)
        for n, h in self.programs.items():
            t["model" if h.name == "claude" else f"{h.name}_model"] = models[n]

    # ---- how many ----------------------------------------------------------
    def queued(self, node, skip) -> dict:
        """The tasks that wait for this node, by difficulty: those the hub lists as open for it, and those it holds
        with nobody at work on them (cut off when it stopped). `skip`: the ones at work. The hub lists all that are
        open, and lets one person hold `team.max_leases`: room is planned for no more than this node may still get."""
        if time.time() - self.asked >= self.LOOK_EVERY:
            got = node.http("GET", "/v1/tasks?wait=0")
            node.moves_to(got)                          # it names the hub's code too
            self.open, self.asked = [x for x in got.get("open") or [] if isinstance(x, str)], time.time()
        with contextlib.suppress(HamError, OSError, ValueError, TypeError, KeyError):   # one that cannot be read comes
            run = Workspace(node.dir / "state")             # anew with the next tasks, which this must not hold up
            self.run_copies, self.max_leases = drive.board_copies(run), run.cfg["team"]["max_leases"]
        held, out = node.leases(), {}
        more = max(0, self.max_leases - len(held))
        for tid in [*[t for t in self.open if t not in held][:more], *[t for t in held if t not in skip]]:
            hard = node.difficulty(tid)
            out[hard] = out.get(hard, 0) + 1
        return out

    def room(self, plan) -> tuple:
        """What is left of this machine by `plan`, beside the tasks and the copies at work now, whichever project's:
        tasks, agents for its CPUs, and MB of memory."""
        mb = lambda n: plan.budgets.get(n, {}).get("ram_mb_per_worker", autoscale.RAM_MB_PER_WORKER)
        active = self.pool.by_program()
        with self.pool.lock:
            copying = dict(self.pool.copying)
        tasks, copies = sum(active.values()), sum(copying.values())
        return (plan.limits["max_total_workers"] - tasks, plan.limits["cpu_agents"] - tasks - copies,
                plan.limits["ram_mb"] - sum(k * mb(n) for x in (active, copying) for n, k in x.items()))

    def plan(self, queue=None, fresh=0) -> autoscale.ScalePlan | None:
        """What autoscale.py decides now; None on a node that does not scale itself. `queue`: the tasks that wait, by
        difficulty (None: as last counted). A plan made in the last `fresh` seconds will do."""
        if self.scaler is None:
            return None
        with self.lock:
            now, last, pool = time.time(), self.scaler.last, self.pool
            if queue is not None:
                self.queue = queue
            elif last is not None and 0 <= now - last.now < fresh:
                return last
            with pool.lock:
                off, copying = set(pool.off), {n: k for n, k in pool.copying.items() if k > 0}
            # A rule's copies are the member's word as much as a budget is: no program is planned fewer for want of one.
            allowed, budgets = self.run_copies if self.copies is None else self.copies, []
            allowed = min(autoscale.MAX_COPIES, max([allowed, *(r.copies or 0 for r in self.policy.rules)]))
            for name in [n for n in self.programs if n not in off]:
                b = self.budgets.get(name, {})
                budgets.append(autoscale.HarnessBudget(name, **{
                    "max_workers": max(self.parallel, b.get("min_workers", 0)), "max_copies": allowed, **b,
                    "cooldown_until": pool.rests(name)}))
            self.scaler.max_total_workers = self.parallel
            return self.scaler.decide(self.queue, pool.by_program(), autoscale.probe_resources(**self.spared), now,
                                      budgets, copying)

    def look(self, node, skip, out=print) -> Look:
        """What this node's programs can take now. `skip`: its tasks at work."""
        plan = self.plan(self.queued(node, skip)) if self.scaler else None
        if plan:
            told = {n: k for n, k in plan.target_workers.items() if k or self.said.get(n)}
            if any(self.said.get(n, 0) != k for n, k in told.items()):
                out("workers: " + "; ".join(line for n, line in zip(plan.harnesses, plan.explain()) if n in told))
            self.said = dict(plan.target_workers)
        got = Look(self, plan)
        why = got.why() if got.n < 1 and not (got.rests or got.over or any(got.active.values())) else ""
        if why and not self.stuck:              # nothing is at work, and nothing else would ever say it
            out(f"no task can start on this node now: {why}")
        self.stuck = bool(why)
        return got


class Look:
    """What a node's Fleet can take at one moment (Node.serve looks before it asks the hub for tasks). `n`: how many
    tasks to ask for. With none, `wait`: the seconds until it is worth looking again; `rests`: every program waits for
    its account; `over`: none takes a task any more. `place` gives each task that came its program."""

    def __init__(self, fleet, plan=None):
        self.fleet, self.plan, now = fleet, plan, time.time()
        self.start = dict(plan.can_start) if plan else {}                   # program -> how many more the plan gives it
        self.count()
        free = [n for n in fleet.programs if not self.short(n)]
        if not free:
            self.n = 0
        elif plan is None:
            self.n = sum(fleet.cap(n) - self.active.get(n, 0) for n in free)
        else:           # as many as the plan starts, while they fit whichever programs they turn out to need; with
            fit = int(self.room[2] // max(map(fleet.ram, free)))        # nothing listed one all the same: the hub may
            self.n = min(max(1, fit), max(sum(self.start.values()), 0 if any(plan.queue.values()) else 1))     # have it
        ends = [fleet.pool.rests(n) for n in fleet.takers()]        # when those that take tasks may go on again
        self.over, self.rests = not ends, bool(ends) and all(ends)
        self.wait = min(60, max(0.1, min(ends) - now)) if self.rests else 2 if plan is None else fleet.LOOK_EVERY

    def count(self):
        """Count what is at work now, in every project of this process: `active`, each program's tasks, and with a plan
        `room`, what that leaves of the machine (Fleet.room; else None)."""
        self.active = self.fleet.pool.by_program()
        self.room = self.fleet.room(self.plan) if self.plan else None

    def short(self, name) -> str:
        """Why the program `name` can take no task now, in words; '' when it can."""
        why, cap = self.fleet.pool.resting(name), self.fleet.cap(name)
        if why or self.active.get(name, 0) >= cap:
            return why or f"{name} has the {cap} task{'s'[:cap != 1]} it may have at once"
        if self.room is None:
            return ""
        tasks, agents, mb = self.room
        if tasks < 1 or agents < 1:
            return "this node has all the tasks it may have" if tasks < 1 else \
                "this machine's CPUs carry no more agents"
        need = self.fleet.ram(name)
        return f"{name} needs {need:g} MB of memory and {max(0, mb):.0f} are left" if mb < need else ""

    def why(self) -> str:
        """Why no program can take a task now, those that can left out."""
        return "; ".join(dict.fromkeys(filter(None, map(self.short, self.fleet.programs))))

    def place(self, node, t) -> str:
        """Give the task `t` its program, and the model, effort and copies it has with it (Fleet.assign), by the rules
        and among the programs that can take one now: the plan's first. '' when it has them, else why it has none.
        A task whose session was cut off when this node stopped goes to the program that can carry it on. It counts as
        at work with its program from here on (Pool.using), for the nodes of other projects in this process too."""
        fleet, pool, begun = self.fleet, self.fleet.pool, node.begun(t)
        with pool.placing:
            self.count()                # those may have started tasks since the look
            short = {n: self.short(n) for n in fleet.programs}
            free = [n for n in short if not short[n]]
            if not free:
                return self.why()
            if self.plan:       # those it gives another task, and as it does the ones without a quota first
                free.sort(key=lambda n: (self.start.get(n, 0) < 1,
                                         fleet.budgets.get(n, {}).get("quota_mode") != "unlimited"))
            route = fleet.route(t, [begun]) if begun in free else fleet.route(t, free, [n for n in short if short[n]])
            fleet.assign(t, route)
            name = route.harness
            with pool.lock:
                pool.using[(str(getattr(node, "proj", "")), t["id"])] = name
        self.start[name] = self.start.get(name, 0) - 1
        if self.plan:
            with fleet.lock:    # it waits no more: a plan made before they are counted anew would have it twice
                hard = t.get("difficulty")
                fleet.queue[hard] = max(0, fleet.queue.get(hard, 0) - 1)
        why = "" if begun in free else route.fallback_reason or ""
        for n in short:         # what routing.py calls cooling down is, here, whatever keeps it from a task
            why = why.replace(f"{n} is cooling down", short[n])
        t["by"] = ", ".join(filter(None, (name, route.model, t["effort"] and f"effort {t['effort']}"))) \
            + (f" ({why})" if why else "")
        return ""


class Crew:
    """Who may do the copies of one worker (`ham copy`) on a node with a Fleet, for drive.WorkerCopies: any of the
    node's programs, each in its own sandbox, as many at once as the task's route and the program's budget, or the
    newest plan of a node that scales itself, give when one is asked for."""

    def __init__(self, fleet, t, run_copies=2):
        self.fleet, self.t, self.run_copies = fleet, t, run_copies      # run_copies: the run's board.copies
        self.names = [n for n in fleet.programs if n not in fleet.pool.off]

    def program(self, name) -> tuple:
        fleet = self.fleet
        if name not in fleet.programs:
            raise HamError(f"{name} is not set up on this node, which runs {', '.join(fleet.programs)}: name one of "
                           "those, or leave --harness out for the worker's own")
        why = fleet.pool.resting(name)
        if why:
            raise HamError(f"{why}: {self.instead(name)}")
        return fleet.programs[name], fleet.box(name)

    def others(self, name) -> list:
        """The programs beside `name` that can do a copy for this worker now."""
        return [n for n in self.names if n != name and not self.fleet.pool.resting(n) and self.limit(n)]

    def instead(self, name) -> str:
        """What a worker is to do when no copy can run with the program `name`."""
        others = self.others(name)
        return (f"have the copy done by another program (`--harness {others[0]}`), or do " if others else "do ") \
            + "this part yourself"

    def limit(self, name) -> int:
        """How many copies this worker may have at once with the program `name`, as things are now: what its rule or
        this node's member says, else that program's budget, else the run; and never more than the budget, or the
        newest plan, gives."""
        plan, own = self.fleet.plan(fresh=self.fleet.LOOK_EVERY), self.fleet.budgets.get(name, {}).get("max_copies")
        said = next(n for n in (self.t.get("copies"), own, self.run_copies) if n is not None)
        most = plan.recommended_copies(name, self.t.get("difficulty")) if plan else said if own is None else own
        return min(drive.COPIES_MAX, said, most)

    def most(self) -> int:
        """How many it may have at once, with all programs together: what the one that may have the most has."""
        return max(map(self.limit, self.names), default=0)

    def started(self, name):
        """Count a copy that starts with the program `name`. A node that scales itself refuses it when the machine has
        no room for one more agent: `limit` is for this worker alone, and the others have copies too."""
        fleet, pool = self.fleet, self.fleet.pool
        plan = fleet.plan(fresh=fleet.LOOK_EVERY)
        with pool.placing:
            if plan:
                _, agents, mb = fleet.room(plan)
                if agents < 1 or mb < fleet.ram(name):
                    what = "CPUs carry" if agents < 1 else "free memory holds"
                    raise HamError(f"this machine's {what} no more agents "
                                   "now: wait for a running copy to finish, or do this part yourself")
            with pool.lock:
                pool.copying[name] = pool.copying.get(name, 0) + 1

    def ended(self, name, ran=None):
        """A copy with the program `name` ended. What it says of that program's account goes for its tasks as well."""
        pool = self.fleet.pool
        with pool.lock:
            pool.copying[name] -= 1
        limited, login = getattr(ran, "limited", None), getattr(ran, "login", None)
        if limited:
            pool.cool(name, limited["until"])
        elif login:
            with pool.lock:
                pool.off[name] = f"is not logged in ({login})"
        if limited or login:
            print(f"  {self.t['id']}: a copy could not be done: {pool.resting(name)}", flush=True)


class Refused(HamError):
    """The hub answered, and the answer was no."""


class Unauthorized(Refused):
    """The hub rejected this node's token (HTTP 401): revoked, expired or unknown."""


# var/ is where the `ham` commands an agent runs keep the node's sequence number and outbox, and the node works
# there too: what an agent leaves at one of the node's names (a link to ~/.bashrc, a pipe, a directory) must never
# be written through, emptied or waited on. What only the node writes (the processes it started, the lock) is in
# host/.
def read_plain(path) -> str | None:
    """The text of a plain file, or None when there is no plain file at path."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):      # a directory, a pipe: no plain file
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read().decode(errors="replace")


def clear(path):
    """Take away whatever is at path, without following it anywhere."""
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def write_plain(path, text):
    """Replace path with a new file: a new name renamed over the old, so it is never written through a link and
    never left half written. A directory left at the name is taken away first: a file cannot be renamed over one."""
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        clear(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fresh(tmp, text.encode(), 0o600)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


TASK_TEXT = re.compile(r"(<task-text>.*?</task-text>)", re.S)
RETRY = "\n\n## This is a retry\n\n"
WHOLE = r"(?<![\w./~-]){}(?![\w/~-]|\.[\w/])"       # a path standing whole, not the start of a longer one


def localize_prompt(text, hub_paths, root, ham) -> str:
    """The hub's rendered prompt of a task, with the hub's two absolute paths (its root and its ham command, which
    render.portable writes quoted for the shell) turned into this node's: `root` (the task's worktree) and `ham`.
    A raw path, when its quoted form differs, is replaced only where it stands as a whole path, never as the start
    of a longer one. What stands inside <task-text> was written by others and is left exactly as it is."""
    pairs = []
    for hub, here in ((hub_paths["root"], str(root)), (hub_paths["ham"], str(ham))):
        q = shlex.quote(hub)
        # a quoted form delimits itself; one the shell needs no quotes for is a raw path, and is matched as one
        pairs.append((re.escape(q) if q != hub else WHOLE.format(re.escape(hub)), shlex.quote(here)))
        if q != hub:
            pairs.append((WHOLE.format(re.escape(hub)), here))
    pairs.sort(key=lambda x: -len(x[0]))         # the longer first: a root may be the start of the ham path
    find = re.compile("|".join(f"({p})" for p, _ in pairs))
    sub = lambda m: pairs[m.lastindex - 1][1]
    return "".join(part if i % 2 else find.sub(sub, part) for i, part in enumerate(TASK_TEXT.split(text)))


def with_notes(text, thread) -> str:
    """A board prompt with its notes block (messages.render, which board.prompt puts right after the task's text)
    made `thread`, the notes as they stand now: the hub's copy was rendered when the task was issued, and notes
    left since (a takeover note, an answer) are part of what the next holder reads."""
    m = TASK_TEXT.search(text)
    if m is None or not text.startswith("\n\n", m.end()):
        return text
    at = end = m.end() + 2
    head, close = "## Notes on this task\n", f"</{messages.FENCE}>\n\n"
    if text.startswith(head, at):
        end = text.find(close, at)
        if end < 0:
            return text
        end += len(close)
    return text[:at] + (thread.rstrip() + "\n\n" if thread else "") + text[end:]


def retried(text, errors) -> str:
    """A prompt with its `## This is a retry` section (the one board.prompt writes) put in place of any it had."""
    at = text.rfind(RETRY)
    if at >= 0 and at > text.rfind("</task-text>"):
        text = text[:at]
    return (text + RETRY + "A previous attempt left output that could not be accepted:\n\n"
            + "\n".join(f"- {messages.label(e)}" for e in list(errors)[:12])
            + "\n\nFix these; earlier files may still be there.\n")


def left_out(*paths) -> list:
    """Pathspecs that leave these paths, and all under them, out of a `git add`. Git makes it an error to name a path
    that is ignored, even to leave it out (`:(exclude)node_modules`), but not to match one with a pattern: so each
    is a pattern of itself, its first character escaped, which matches the same path and nothing else."""
    out = []
    for p in paths:
        p = posixpath.normpath(str(p))
        if p != ".":
            pattern = "\\" + p[0] + re.sub(r"([*?\[\\])", r"\\\1", p[1:])
            out += [f":(exclude,glob){pattern}", f":(exclude,glob){pattern}/**"]
    return out


def no_hooks_env(env=None) -> dict:
    """`env` with `core.hooksPath=/dev/null` appended to GIT_CONFIG_*, for helpers that run git in a worktree."""
    out = dict(env or {})
    raw = {**os.environ, **out}.get("GIT_CONFIG_COUNT", "")
    n = int(raw) if raw.isdigit() else 0
    return {**out, "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "core.hooksPath", f"GIT_CONFIG_VALUE_{n}": "/dev/null"}


def wt_git(wt, *args, rc=False, **kw):
    """Run git in an agent's worktree with hooks turned off. A relative `core.hooksPath` (husky sets one) resolves
    against the worktree it runs in, so a hook the agent wrote there would otherwise run as the member."""
    return (git_rc if rc else git)(wt, "-c", "core.hooksPath=/dev/null", *args, **kw)


def exclude_locally(root, entry):
    """Keep `entry` (a directory of the run's or the node's own) out of git in this clone: a line in
    .git/info/exclude, the clone's own ignore list that is never committed."""
    root = Path(root)
    where = Path(git(root, "rev-parse", "--git-common-dir"))
    f = (where if where.is_absolute() else root / where) / "info" / "exclude"
    f.parent.mkdir(parents=True, exist_ok=True)
    line = entry.rstrip("/") + "/"
    if line not in (f.read_text(errors="replace") if f.exists() else "").splitlines():
        with open(f, "a") as out:
            out.write(f"\n{line}\n")


def link_into(src_root, dst_root, links) -> list:
    """Link each of the run's `round.link` entries (untracked data and dependencies a checkout needs) from
    src_root into dst_root. An entry is a path inside the project: one that is absolute, climbs out with `..`, or
    leads out of either tree through a link is skipped, and so is one whose place is taken. Returns those linked."""
    src_root = Path(src_root).resolve()
    return [posixpath.normpath(str(link)) for link in links if board.linked(src_root, dst_root, link)]


TAR_TIMEOUT = 300       # seconds `git archive` may take to give the hub's published state


def unpack(data, dest):
    """Unpack a tar of the hub's published state into dest. Every entry must stay inside dest: none absolute, none
    climbing out with `..`, no device or other special file, no link pointing out (tarfile's "data" filter, which
    also drops set-id bits and never sets the owner)."""
    dest = Path(dest)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
            members = tf.getmembers()
            for m in members:
                name = posixpath.normpath(m.name)
                bad = m.name.startswith("/") or name == ".." or name.startswith("../") or not (
                    m.isfile() or m.isdir() or m.issym())
                if m.issym() and not bad:
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), m.linkname))
                    bad = m.linkname.startswith("/") or target == ".." or target.startswith("../")
                if bad:
                    raise HamError(f"the hub's published state holds {m.name!r}, which would land outside {dest}: "
                                   "nothing of it was unpacked")
            if hasattr(tarfile, "data_filter"):
                tf.extractall(dest, members=members, filter="data")
            else:                       # Python before 3.11.4: checked above, entry by entry
                tf.extractall(dest, members=members)
    except (tarfile.TarError, OSError) as e:
        raise HamError(f"the hub's published state could not be unpacked into {dest}: {e}")


@contextlib.contextmanager
def _state_lock(dest: Path, wait: float = 60):
    """Serialize clean refreshes of `dest` across threads and processes without holding Node's edit lock."""
    path = dest / f"{WS}.lock"
    fd = None
    for _ in range(3):
        for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):
            try:
                fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                break
            except OSError:
                continue
        if fd is not None:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                break
            os.close(fd)
            fd = None
        with contextlib.suppress(OSError):
            clear(path)
    else:
        raise HamError(f"cannot take the state lock at {path}: something keeps replacing it")
    try:
        deadline = time.time() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise HamError(f"the state lock ({path}) has been held for over {wait}s by another process")
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def _exchange_paths(a: Path, b: Path) -> bool:
    """Atomically swap two entries `a` and `b` on the same filesystem. Returns False when the kernel or
    filesystem does not support atomic directory exchange."""
    if sys.platform == "linux":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fn = libc.renameat2
        except (OSError, AttributeError):
            return False
        fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        fn.restype = ctypes.c_int
        rc = fn(-100, os.fsencode(a), -100, os.fsencode(b), 2)   # AT_FDCWD, RENAME_EXCHANGE
    elif sys.platform == "darwin":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fn = libc.renamex_np
        except (OSError, AttributeError):
            return False
        fn.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        fn.restype = ctypes.c_int
        rc = fn(os.fsencode(a), os.fsencode(b), 2)               # RENAME_SWAP
    else:
        return False
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
        return False
    raise OSError(err, os.strerror(err), str(a), None, str(b))


def _swap_path(staged: Path, live: Path, backup: Path):
    """Put directory `staged` at `live`, swapping atomically when `live` already exists."""
    if not os.path.lexists(live):
        os.rename(staged, live)
        return
    try:
        if _exchange_paths(staged, live):
            return
    except FileNotFoundError:
        os.rename(staged, live)
        return
    os.rename(live, backup)
    try:
        os.rename(staged, live)
    except BaseException:
        with contextlib.suppress(OSError):
            if not os.path.lexists(live):
                os.rename(backup, live)
        raise
    finally:
        if os.path.lexists(live):
            clear(backup)


_HEAD: dict = {}


class Node:
    RETRY = 15                      # seconds a standing agent waits after a pass that went wrong
    keep = None                     # selfupdate.Keep: this process follows the hub's code (`ham agent` only)
    draining = False                # taking no task until it has moved to the hub's code
    handed = None                   # the commit a process started for the free slots runs (Handoff)
    HANDOFF_AFTER = 600             # seconds it drains with tasks at work before that process is started
    well = False                    # a first cycle of `serve` reached the hub: new code that got this far stays
    tried = 0.0                     # when it last tried to move to the hub's code
    pinged = 0.0                    # when it last told the hub it drains with nothing at work
    CLONE_EVERY = 10                # seconds between looks at whether a sibling moved the code clone (clone_moved)
    clone_at = 0.0                  # when it last looked
    clone_seen = None               # what it saw: the commit the clone moved to, or None
    hub_code = None                 # the commit the hub named in the last task list `idle` read
    offer_state = None              # True once the hub offered code, False once a reply had none and we said so
    setup_refused = None            # the setup command it said it will not run (setup_here)
    copies = None                   # how many copies each worker may run at once, as the member says (ready); None: the run's
    box = None                      # the sandbox its headless agents run in (see ready); None: none
    fleet = None                    # Fleet: it runs several agent programs, or scales itself (see use); None: neither

    def __init__(self, proj):
        self.proj = Path(proj).resolve()
        self.dir = self.proj / DIR
        self.var = self.dir / "var"     # what changes as the node works, written by the agents' `ham` too
        self.var.mkdir(exist_ok=True)
        self.host = self.dir / "host"   # what only the node writes
        self.mu = threading.RLock()     # one thread at a time changes the node's state, in this process
        self.sending = threading.Lock()     # and one sends: outbox drained and reply taken in one go
        self.orphans = set()            # tasks whose worktree goes once the thread at work in it is done
        with contextlib.suppress(OSError):
            self.host.mkdir(mode=0o700, exist_ok=True)
            self.migrate()
        self.beat_every = 60        # seconds between heartbeats while agents work
        self.stops = {}             # task -> event that ends the agent working on it
        self.working = {}           # task -> the thread running its agent, while `serve` runs
        self.closing = False        # set by shutdown(): an agent that ends now hands its task back
        self.paused = 0             # until when this node takes no task: its agents' account is out of usage
        self.activity = {}          # task -> what its agent did since the last heartbeat (stream.Activity)
        self.refocusing = {}        # task -> its running agent's drive.Refocus (T212), while it runs
        self.watching = {}          # task -> its agent run's drive.CheckWatch (T214), until its result is sent
        self.ran_with = {}          # task -> the exact model, program and effort of its agent's run (heard_model)
        self.ran_family = {}        # task -> model family of the program that ran it, on a node with a Fleet
        self.load()
        self.harness = drive.harness(self.cfg.get("harness"), self.cfg.get("agent_cmd"))

    _MADE = {"mu": threading.RLock, "sending": threading.Lock, "orphans": set, "stops": dict, "refocusing": dict,
             "watching": dict, "ran_with": dict, "ran_family": dict}

    def __getattr__(self, name):
        """What __init__ makes, for a node put together without it (as tests do): made when first wanted."""
        if name in self._MADE:
            return self.__dict__.setdefault(name, self._MADE[name]())
        if name == "host" and "dir" in self.__dict__:
            return self.dir / "host"
        raise AttributeError(name)

    def use(self, name=None, cmd=None, harnesses=None, scale=None):
        """Run tasks with another agent program than the one this clone joined with, and tell the hub, which
        prefers a check by another model family when one is around. With `harnesses` (--harnesses) or `scale`
        (--[no-]autoscale), or settings of that kind in node.json, it runs several, or as many at once as the work asks
        for (Fleet): the hub is told of the first."""
        h = self.settle(name, cmd, harnesses, scale)
        if self.fleet is not None:
            return self.lead()
        if (h.name, h.family) != (self.harness.name, self.harness.family):
            self.harness = h
            self.register(quick=True)
        return h

    def settle(self, name=None, cmd=None, harnesses=None, scale=None):
        """Settle which program this node runs with, and its Fleet if it has one, as `use` does but telling nobody: for
        a command that only starts the agent in the background. What cannot work is refused here."""
        h = drive.harness(name or (None if cmd else self.cfg.get("harness")),
                          cmd or (None if name else self.cfg.get("agent_cmd")))
        self.fleet = Fleet.of(self.cfg, h, harnesses, scale, only=bool(name or cmd))
        return h

    def lead(self):
        """Have the first program of this node's Fleet be the node's own, the one the hub is told of. A node whose hub
        is out of reach starts all the same, as one with a single program does."""
        was, self.harness = self.harness, self.fleet.first
        if (was.name, was.family) != (self.harness.name, self.harness.family):
            try:
                self.register(quick=True)
            except Refused:                     # its answer: this node's key is no good, for one
                raise
            except HamError:                    # what it was to be told waits in the outbox, ahead of what comes next
                pass
        return self.harness

    def most(self, parallel=None) -> int:
        """How many tasks at once this node takes at most: `parallel` (--parallel) when given."""
        return self.fleet.most(parallel) if self.fleet is not None else PARALLEL if parallel is None else parallel

    def program(self, t=None):
        """The agent program that does the task `t`: the one it was given, on a node with a Fleet; else the node's."""
        given = self.fleet.programs.get(t.get("harness")) if self.fleet is not None and t else None
        return given or getattr(self, "harness", None)

    def called(self, t=None) -> str:
        """The name of that program, as Pool and Fleet have it."""
        return drive.harness_name(getattr(self.program(t), "name", None) or "")

    def heard_model(self, t, model, program, effort=None):
        """Keep what the hub is told of the run of the task `t` (`ran`, on its heartbeats and hand-in), for the
        status page: its role, program and effort, and the exact model its program itself reported. `model` None: it
        named none. Never the name [models] asked for."""
        self.ran_with[t["id"]] = {"role": t.get("role"), "model": model, "program": drive.harness_name(program),
                                  "effort": effort}

    def difficulty(self, tid) -> str | None:
        """How hard the board says the task `tid` is, in the hub's state as last brought here; None: it does not say."""
        try:
            d = json.loads((self.dir / "state" / WS / "board" / f"{tid.split('.')[0]}.json").read_text()) \
                if TASK.fullmatch(tid) else None
        except (OSError, ValueError):
            return None
        hard = d.get("difficulty") if isinstance(d, dict) else None
        return hard if isinstance(hard, str) else None

    def begun(self, t) -> str | None:
        """The program at work on the task `t`, under the same lease, when this node was stopped under it: no other can
        carry its session on (see resumable)."""
        rec = self.sessions().get(t["id"])
        if isinstance(rec, dict) and rec.get("state") == "running" and not rec.get("fresh") \
                and rec.get("lease") == t.get("lease"):
            return drive.harness_name(rec.get("harness") or "")
        return None

    def migrate(self):
        """A node made before host/ existed kept everything in var/: its caches move to host/ (downloads one task
        made serve the next). Its record of agent sessions does not: an agent could have written it, so a process
        it names cannot be shown to be one this node started; a task it names starts afresh, once."""
        old, new = self.var / "home-cache", self.host / "home-cache"
        if old.is_dir() and not old.is_symlink() and not os.path.lexists(new):
            os.replace(old, new)
        for name in ("sessions.json", ".lock"):
            clear(self.var / name)

    def load(self):
        """node.json says who this node is: its name, the hub, the token, the git remotes. It is written when
        joining and never again. Sequence number, outbox and leases live in var/state.json, which an agent can
        write: so nothing from there is used as a path or handed to git before it is checked, and
        what is not of the right kind is left out rather than stopping the node."""
        who = json.loads((self.dir / "node.json").read_text())
        if not isinstance(who, dict):
            raise HamError(f"{self.dir / 'node.json'} is not this node's settings; run `ham join` again")
        for k in ("remote", "push"):
            if str(who.get(k) or "").startswith("-"):
                raise HamError(f"node.json: {k} is not a git remote")
        try:
            now = json.loads(read_plain(self.var / "state.json") or "")
            if not isinstance(now, dict):
                raise ValueError(now)
        except ValueError:
            now = {k: who[k] for k in MUTABLE if k in who}      # a clone joined before the two were apart
        try:
            seq = max(0, int(now.get("seq") or 0))
        except (TypeError, ValueError, OverflowError):
            seq = 0
        outbox = now.get("outbox") if isinstance(now.get("outbox"), list) else []
        leases = now.get("leases") if isinstance(now.get("leases"), dict) else {}
        self.cfg = {**{k: v for k, v in who.items() if k not in MUTABLE}, "seq": seq,
                    "setup_done": str(now.get("setup_done") or ""),     # the setup command this machine ran last
                    "outbox": [x for x in outbox if isinstance(x, dict) and type(x.get("seq")) is int
                               and isinstance(x.get("type"), str) and isinstance(x.get("body"), dict)],
                    "leases": {t: x for t, x in leases.items() if isinstance(t, str) and TASK.fullmatch(t)
                               and isinstance(x, dict) and HEX40.fullmatch(str(x.get("base") or ""))
                               and type(x.get("attempt")) is int and isinstance(x.get("lease"), str)}}

    def save(self):
        write_plain(self.var / "state.json", json.dumps({k: self.cfg[k] for k in MUTABLE}, indent=1))

    LOCK_WAIT = 60          # seconds the node waits for its lock before it says who may be holding it

    @contextlib.contextmanager
    def locked(self):
        """The node's lock, in host/. The `ham` commands an agent runs take it too. It is opened for reading,
        which is all a lock needs, and without following a
        link, and waited for at most LOCK_WAIT seconds: a process that holds it for good stops nothing for good."""
        path = self.host / ".lock"
        for _ in range(3):
            fd = None
            for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):
                try:
                    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                    break
                except OSError:
                    continue
            if fd is not None:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    break
                os.close(fd)
            with contextlib.suppress(OSError):
                clear(path)
        else:
            raise HamError(f"cannot take the node's lock at {path}: something keeps replacing it")
        try:
            deadline = time.time() + self.LOCK_WAIT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() > deadline:
                        raise HamError(f"the node's lock ({path}) has been held for over {self.LOCK_WAIT}s by "
                                       "another process: a `ham` command that hangs, or an agent's. Stop it "
                                       "(`fuser -v` on the file names it) and try again")
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def edit(self):
        """Change the node's state under a lock, starting from what is on disk now. Several `ham` processes
        share it (a dispatcher asking for work while another submits), and a sequence number must never be used
        twice: the hub would answer the second envelope with the first one's reply."""
        with self.mu, self.locked():
            self.load()
            yield self.cfg
            self.save()

    def leases(self) -> dict:
        """The leases held, as they stand now: a copy to go through while other threads take and drop them."""
        with self.mu:
            return dict(self.cfg["leases"])

    def genuine(self, wt) -> bool:
        """Is this still the worktree git made? An agent can write inside it, and the node runs git
        there afterwards: git must be reading this clone's repository, not one the agent pointed it at."""
        dot = Path(wt) / ".git"
        try:
            if dot.is_symlink() or not dot.is_file():
                return False
            admin = Path(dot.read_text().strip().removeprefix("gitdir: ")).resolve()
            return (self.proj / ".git" / "worktrees").resolve() in admin.parents \
                and (admin / "gitdir").read_text().strip() == str(dot)
        except OSError:
            return False

    # ---- reading the hub's state ------------------------------------------
    def sync(self, gen=0, wait=90):
        """Bring the hub's published state and refs here. With `gen`, wait until the state the hub spoke of has
        been published: the hub answers before it pushes."""
        deadline = time.time() + wait
        if gen:
            self.wait_published(gen, deadline)
        while True:
            rc, _, err = git_rc(self.proj, "fetch", "-q", "--no-tags", self.cfg["remote"],
                                "+refs/heads/ham/state:refs/ham/state", "+refs/heads/ham/champion:refs/ham/champion",
                                "+refs/heads/ham/draft/*:refs/ham/draft/*", "+refs/heads/ham/main:refs/ham/main",
                                "+refs/heads/ham/try/*:refs/ham/try/*",
                                "+refs/heads/ham/wip/*:refs/ham/wip/*", timeout=NET, env=self.net())
            said = f" (git fetch: {err.splitlines()[-1][:300]})" if rc and err.strip() else ""
            if rev(self.proj, "refs/ham/state") is None:
                raise HamError(f"no shared run on remote {self.cfg['remote']!r} (ham/state is missing): "
                               f"has the hub run `ham hub init`, and can you fetch from the remote?{said}")
            try:
                have = int(git(self.proj, "show", f"refs/ham/state:{WS}/gen", check=False) or 0)
            except ValueError:
                have = 0
            if have >= gen:
                return
            if time.time() > deadline:
                raise HamError(f"the hub has not published what it told this node about within {wait}s (it is at "
                               f"generation {have}, the task needs {gen}): is the hub able to push to the remote?"
                               + said)
            time.sleep(0.5)

    def wait_published(self, gen, deadline):
        """Wait, over HTTP, until the hub has published generation `gen`: then one fetch brings it, instead of
        fetching again and again until it does. A hub that cannot say is fetched from as before."""
        while time.time() < deadline:
            try:
                got = self.http("GET", f"/v1/published?gen={gen}&wait={min(25, max(1, deadline - time.time())):.0f}",
                                timeout=60)
            except Unauthorized:
                raise
            except HamError:
                return                          # an older hub, or out of reach: fall back to fetching
            if int(got.get("published") or 0) >= gen:
                return

    def materialise(self, dest, clean=False, tar=None) -> Workspace:
        """Unpack the hub's published workspace into dest/.hamstercule and open it. `tar` is its archive, when
        one caller unpacks it in several places. With `clean`, unpack beside dest/.hamstercule and swap it in
        under a lock so readers see either the whole old copy or the whole new one."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if not clean:
            unpack(tar or self.archive(), dest)
            return Workspace(dest)
        live = dest / WS
        tmp_prefix, old_prefix = f"{WS}.tmp.", f"{WS}.old."
        with _state_lock(dest):
            if not os.path.lexists(live):
                for p in sorted(dest.iterdir()):
                    if p.name.startswith(old_prefix):
                        with contextlib.suppress(OSError):
                            os.rename(p, live)
                            break
            for p in list(dest.iterdir()):
                if p.name.startswith((tmp_prefix, old_prefix)):
                    clear(p)
            tag = f"{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}"
            stage = dest / f"{tmp_prefix}{tag}"
            stage.mkdir(mode=0o700)
            try:
                unpack(tar or self.archive(), stage)
                staged = stage / WS
                if not staged.is_dir() or staged.is_symlink():
                    raise HamError(f"the hub's published state holds no {WS} directory: nothing of it was replaced")
                _swap_path(staged, live, dest / f"{old_prefix}{tag}")
            finally:
                clear(stage)
        return Workspace(dest)

    def archive(self) -> bytes:
        return git(self.proj, "archive", "refs/ham/state", WS, binary=True, timeout=TAR_TIMEOUT)

    # ---- talking to the hub ------------------------------------------------
    def send(self, kind, body, wait=None) -> dict:
        """Deliver one envelope and return the hub's reply. An envelope the hub could not be reached for stays in
        the outbox and goes out, in order, ahead of the next one: delivery is at least once, and the sequence
        number makes a repeat harmless. One thread sends at a time, so no two post the same envelope and none
        finds its own gone; another process (an agent's `ham` command) may still deliver it first, and the hub,
        which keeps its recent replies, gives the reply again."""
        with self.sending:
            reply = self._send(kind, body)
            if reply.get("duplicate") and kind in ("want", "beat"):    # replaced by a later one before it went out:
                reply = self._send(kind, body)                          # say it again, as news
            return reply

    def _send(self, kind, body) -> dict:
        with self.edit() as cfg:
            cfg["seq"] += 1
            env = {"proto": PROTO, "node": cfg["name"], "seq": cfg["seq"], "type": kind, "body": body}
            if kind in ("want", "beat"):    # where the node stands, not news: a hub back from an outage needs the
                same = lambda x: x.get("type") == kind and (kind == "want" or       # latest of each, not hundreds
                                                            (x.get("body") or {}).get("task") == body.get("task"))
                cfg["outbox"] = [x for x in cfg["outbox"] if not same(x)]
            cfg["outbox"].append(env)
        reply = None
        for e in list(self.cfg["outbox"]):
            try:
                r = self.http("POST", "/v1/envelope", e)
            except Unauthorized:                # this node's token was rejected: stop trying anything else
                raise
            except Refused:                     # the hub heard it and said no: sending it again changes nothing
                with self.edit() as cfg:
                    cfg["outbox"] = [x for x in cfg["outbox"] if x["seq"] != e["seq"]]
                if e["seq"] == env["seq"]:
                    raise
                continue
            with self.edit() as cfg:
                cfg["outbox"] = [x for x in cfg["outbox"] if x["seq"] != e["seq"]]
            if e["seq"] == env["seq"]:
                reply = r
        if reply is None:               # delivered by another process meanwhile
            reply = self.http("POST", "/v1/envelope", env)
        return reply if isinstance(reply, dict) else {"ok": False, "error": "the hub's reply was not understood"}

    def http(self, method, path, body=None, timeout=60):
        req = urllib.request.Request(self.cfg["hub"].rstrip("/") + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self.cfg.get('token', '')}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            with e:
                said = f"hub answered {e.code}: {e.read().decode(errors='replace')[:300]}"
            if e.code == 401:
                raise Unauthorized(said)
            if e.code >= 500:       # the proxy in front of a hub that is restarting, not the hub saying no: what
                raise HamError(f"cannot reach the hub at {self.cfg['hub']}: {said}")    # was sent stays queued
            raise Refused(said)
        except (urllib.error.URLError, OSError) as e:
            raise HamError(f"cannot reach the hub at {self.cfg['hub']}: {e}")

    RENEW_EVERY = 6 * 3600      # seconds between asking the hub for a new key (it answers with one when due)

    def renew(self) -> bool:
        """Swap this node's key for a new one when the hub says it is due (`team.token_days`): a node that stays
        up keeps working past its key's date. Only node.json holds the key, written here. A
        hub from before keys were renewed says no, and nothing changes."""
        try:
            got = self.http("POST", "/v1/token", {}, timeout=30)
        except Unauthorized:
            raise
        except Refused:
            return False
        key = got.get("key") if isinstance(got, dict) else None
        if not isinstance(key, str) or not key or key.startswith("-") or not key.isprintable():
            return False
        with self.edit() as cfg:
            who = json.loads((self.dir / "node.json").read_text())
            who["token"] = key
            write_private(self.dir / "node.json", json.dumps(who, indent=1))
            cfg["token"] = key
        return True

    def push_remote(self):
        return self.cfg.get("push") or self.cfg["remote"]

    # ---- the code this node runs -------------------------------------------
    serving = False         # `serve` runs in this process: it knows which programs do this node's tasks
    BYE_TIMEOUT = 2         # seconds the hub is given, twice, when this node says that it stops
    here_at = 0.0           # when `still_here` last asked the hub

    def agents_report(self) -> dict:
        """What the hub is told of the agent programs this node runs, in order of preference, to show them: `agents`,
        or nothing from a process that does not know (an agent's own `ham` command has no Fleet)."""
        fleet = getattr(self, "fleet", None)
        if fleet is None and not self.serving:
            return {}
        names = list(fleet.programs) if fleet is not None else [getattr(getattr(self, "harness", None), "name", "")]
        return {"agents": [n for n in map(drive.harness_name, names) if n in drive.HARNESSES]}

    def bye(self):
        """Tell the hub that this node stops on purpose, so that it shows as stopped at once. Tried once, for a few
        seconds at most and outside the outbox: it never holds up the stop, and is not sent again by a later start."""
        cfg = getattr(self, "cfg", None) or {}
        if getattr(self, "handed", None) or not cfg.get("hub") or not cfg.get("token"):
            return                      # handed over: the process on the new code is this node now

        def tell():
            mine = self.sending.acquire(timeout=self.BYE_TIMEOUT)   # after a request for work still under way
            try:
                self.http("POST", "/v1/envelope", {"proto": PROTO, "node": cfg.get("name"), "seq": 0, "type": "ping",
                                                   "body": {"stopping": True}}, timeout=self.BYE_TIMEOUT)
            except Exception:           # noqa: BLE001  out of reach, or a hub from before this: it shows as offline later
                pass
            finally:
                if mine:
                    self.sending.release()
        th = threading.Thread(target=tell, daemon=True)     # a name lookup has no timeout of its own
        th.start()
        th.join(2 * self.BYE_TIMEOUT)

    def still_here(self):
        """Ask the hub for its task list once a minute while this node takes no task and holds none (its account is out
        of usage, other projects fill the slots): it would show as offline otherwise."""
        if time.time() - self.here_at < 60:
            return
        self.here_at = time.time()
        try:
            self.http("GET", "/v1/tasks?wait=0", timeout=10)
        except Unauthorized:
            raise
        except Exception:               # noqa: BLE001  out of reach, or no answer to read: the rest goes on as it was
            pass

    def code_report(self) -> dict:
        """What the hub is told of the code this process runs: its commit, and when it follows the hub's code, a
        commit it could not take and why it cannot move (`Keep.report`)."""
        if self.keep is not None:
            rep = self.keep.report()
            if self.handed:             # new work is the new process's: the node runs what that one does
                rep["commit"] = self.handed
            return rep
        if "commit" not in _HEAD:               # it does not change while the process runs
            _HEAD["commit"] = selfupdate.head(selfupdate.HERE)
        return {"commit": _HEAD["commit"]}

    @staticmethod
    def named(reply) -> str | None:
        """The commit a hub reply names as the code the hub runs (its `"code": {"commit": ...}`), or None."""
        code = reply.get("code") if isinstance(reply, dict) else None
        commit = code.get("commit") if isinstance(code, dict) else None
        return commit if isinstance(commit, str) and HEX40.fullmatch(commit) else None

    def get_code(self) -> bytes:
        """The commit the hub runs, as a git bundle."""
        req = urllib.request.Request(self.cfg["hub"].rstrip("/") + "/v1/code",
                                     headers={"Authorization": f"Bearer {self.cfg.get('token', '')}"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return r.read()
        except (urllib.error.URLError, OSError) as e:
            raise HamError(f"could not fetch the hub's code: {getattr(e, 'reason', e)}")

    def net(self) -> dict:
        """What a git fetch or push to the hub carries: this agent's key, for this one command only, never written
        into the clone's git config."""
        return auth_env(self.cfg.get("token")) if self.cfg.get("code") else {}

    # ---- joining -----------------------------------------------------------
    def register(self, quick=False) -> dict:
        """Tell the hub this node is here, and which files it holds of those the run protects. Unless `quick`,
        this machine is set up for the run (`team.setup_cmd`), and the champion scored here with the run's
        evaluator (`eval.cmd`) to catch an environment that differs. Every member is trusted: both just run."""
        self.sync()
        ws = self.materialise(self.dir / "state", clean=True)
        champ = ws.state().get("champion") or {}
        art = champ.get("stored") or champ.get("artifact")
        rescore = bool(not quick and art and isinstance(art, str) and champ.get("score") is not None
                       and ws.cfg["eval"]["cmd"] and (self.dir / "state" / art).exists())
        yes = not quick
        if yes:
            self.setup_here(ws)
        frozen = ws.read_json(ws.p("frozen.json"), {})
        hashes = {}
        for rel in frozen:
            f = self.proj / rel
            if not rel.startswith(WS + "/") and f.is_file():
                hashes[rel] = fingerprint(f)["sha"]
        h = getattr(self, "harness", None) or drive.harness(self.cfg.get("harness"), self.cfg.get("agent_cmd"))
        agent = os.environ.get("HAM_AGENT") or h.name           # what works here, and whose model it runs on:
        from . import compute
        mine = compute.here()                   # what this machine has: GPU tasks go first to a node with one
        reply = self.send("register", {"hashes": hashes, "agent": agent,        # a check by another family of
                                       "family": os.environ.get("HAM_FAMILY") or h.family,     # model sees more
                                       "hardware": {"cpus": mine["cpus"],
                                                    "gpus": [{k: g.get(k) for k in ("name", "vram_gb", "arch")}
                                                             for g in mine["gpus"]]},
                                       "code": self.code_report(), "draining": self.draining,
                                       **self.agents_report()})
        if reply and reply.get("acked"):
            with self.edit() as cfg:        # a fresh clone of a known node: carry on after its last number
                cfg["seq"] = max(cfg["seq"], reply["acked"])
        if reply and reply.get("ok") and reply.get("qualified") and rescore and yes:
            mine = self.score_here(ws, art)
            if mine is not None:
                reply["rescore"] = {"hub": champ["score"], "here": mine, "match": mine == champ["score"]}
        return reply

    def setup_here(self, ws=None, out=None) -> bool:
        """Run the run's setup command (team.setup_cmd: what installs the project's tools and libraries) in this
        clone, when this node has not run that command yet: at join, when an agent starts, and when it
        changes. A failure is said, not fatal: the tasks may still manage, and the next change runs it again.
        With `runner.require_wrap` it is not run, since it would run outside the wrap, unless this machine's person
        set HAM_ALLOW_SETUP=1: False, and how to do it by hand is said once."""
        out = out or (lambda line: print(line, flush=True))
        ws = ws or Workspace(self.dir / "state")
        cmd = ws.cfg["team"]["setup_cmd"]
        if not cmd or self.cfg.get("setup_done") == cmd:
            return True
        if ws.cfg["runner"].get("require_wrap") and os.environ.get("HAM_ALLOW_SETUP") != "1":
            if self.setup_refused != cmd:
                self.setup_refused = cmd
                out(f"WARNING: setup command NOT run, as this run requires isolation (runner.require_wrap): {cmd}. "
                    "Provision this machine by hand, or read the command and, if you trust it, let it run here "
                    "unwrapped with HAM_ALLOW_SETUP=1. Until then tasks may miss what it installs.")
            return False
        out(f"setting this machine up for the run: {cmd}")
        p = subprocess.run(cmd, shell=True, cwd=self.proj)
        if p.returncode:
            out(f"WARNING: the run's setup command failed (exit {p.returncode}): {cmd}. Its tasks may miss what it "
                "installs; it runs again when the run changes it, or with `ham join` here.")
            return False
        with self.edit() as cfg:
            cfg["setup_done"] = cmd
        return True

    def score_here(self, ws, artifact):
        """Score the champion with this node's evaluator and data, to catch an environment that differs. None
        when there is no champion to check out."""
        from . import gate
        base = rev(self.proj, "refs/ham/champion")
        if base is None:
            return None
        wt = self.dir / "wt" / "_qualify"
        try:
            self.worktree(wt, base, ws.cfg["round"]["link"])
            local = self.materialise(wt)
            return gate.run_eval(local, artifact).get("score")
        except gate.NoVerdict as e:         # joining goes on without the comparison
            print(f"the champion was not scored here: {e}", flush=True)
            return None
        finally:
            self.discard(wt)

    def worktree(self, wt, base, links):
        """A checkout of `base` at wt. One already there is kept only if it is git's and at that commit: a task
        handed in from an older base would undo everything that landed since."""
        wt = Path(wt)
        git(self.proj, "worktree", "prune", check=False)        # one gone from disk but still registered blocks `add`
        if (wt.exists() or wt.is_symlink()) and not (
                self.genuine(wt) and (wt_git(wt, "rev-parse", "-q", "--verify", "--end-of-options", "HEAD^{commit}",
                                             check=False) or None) == rev(self.proj, base)):
            self.discard(wt)
        if not wt.exists():
            git(self.proj, "worktree", "add", "-q", "--detach", str(wt), base)
            link_into(self.proj, wt, links)

    def discard(self, wt):
        """Remove a worktree and the drafts' checkouts inside it. An agent may have written anything there: no
        link is followed, and only what is git's own is handed to git to remove."""
        wt = Path(wt)
        if wt.is_symlink() or wt.exists() and not wt.is_dir():
            wt.unlink()
        elif wt.exists():
            trees = wt / WS / "trees"
            if not (wt / WS).is_symlink() and not trees.is_symlink() and trees.is_dir():
                for tree in sorted(trees.iterdir()):
                    if self.genuine(tree):
                        git(self.proj, "worktree", "remove", "--force", str(tree), check=False)
            if self.genuine(wt):
                git(self.proj, "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        git(self.proj, "worktree", "prune", check=False)

    def draft_trees(self, ws, base, only=None, tar=None):
        """A task that reads several drafts starts from one commit, and a draft may have changed the project's
        code. Give each such draft a checkout of its own inside the task's worktree, and say so in an index the
        prompt is written from: otherwise a reader reports the draft's code as missing. With `only`, just the
        drafts named: the ones a prover starts from or is shown."""
        found = {}
        refs = git(self.proj, "for-each-ref", "--format=%(refname) %(objectname)", "refs/ham/draft/", check=False)
        for line in refs.splitlines():
            parts = line.split()
            if len(parts) != 2 or not HEX40.fullmatch(parts[1]):
                continue
            ref, sha = parts
            name = ref.rsplit("/", 1)[1]
            if only is not None and name not in only:
                continue
            spec = ["--", ".", f":(exclude){WS}"]
            rc, out, _ = git_rc(self.proj, "diff", "-z", "--name-status", "--no-renames", f"{sha}^", sha, *spec)
            if rc:                              # a draft with no parent: all it holds is its change
                rc, out, _ = git_rc(self.proj, "diff-tree", "-z", "-r", "--root", "--no-commit-id", "--name-status",
                                    "--no-renames", sha, *spec)
            words = out.split("\0")
            changed = [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2) if words[i]]
            # The champion's code is already here: only what differs from the task's base needs a tree. One diff
            # of the two commits says which, instead of a lookup per file in each.
            other = set(git(self.proj, "diff", "-z", "--name-only", "--no-renames", base, sha, check=False,
                            raw=True).split("\0"))
            differs = [f"{st} {path}" for st, path in changed if path in other]
            if not differs:
                continue
            tree = ws.p("trees", name)
            self.worktree(tree, sha, ws.cfg["round"]["link"])
            self.materialise(tree, tar=tar)
            found[name] = {"commit": sha, "changed": differs[:30], "more": max(0, len(differs) - 30)}
        if found:
            ws.write_json(ws.p("trees", "index.json"), found)

    # ---- working -----------------------------------------------------------
    def next(self, n=1, wait=0) -> dict:
        """Ask for work; prepare a worktree and a locally rendered prompt for every lease held. With wait (seconds),
        ask once, then wait until the hub says something is open for this node before asking again."""
        deadline = time.time() + wait
        while True:
            got = self.ask(n)
            if got["tasks"] or got.get("status") not in ("running", None) or got.get("unqualified"):
                return got
            while True:
                left = deadline - time.time()
                if left <= 0:
                    return got
                if self.idle(left):
                    break

    def idle(self, seconds) -> bool:
        """Wait for news from the hub, after asking for work and getting none. True when asking again is worth it:
        something new is open for this node, the run stopped, or the hub cannot say. Over HTTP a long-poll returns
        the moment something visible changes. Tasks the hub lists as open that were open the last time too are no
        reason to ask again at once: the hub may not lease them to this node yet (a twin left for another owner,
        an owner at its limit), and asking again would be refused again, many times a second."""
        if seconds < 1:                 # too little left to ask the hub to wait: wait it out here
            time.sleep(max(0.0, seconds))
            return False
        try:
            now = self.http("GET", "/v1/tasks?wait=0")
            if self.moves_to(now):          # the hub runs new code: drain, even with nothing open
                return True
            listed = set(now.get("open") or [])
            if listed <= getattr(self, "listed", set()) and now.get("status") == "running":
                now = self.http("GET", f"/v1/tasks?since={now['version']}&wait={min(seconds, 25):.0f}")
                if self.moves_to(now):
                    return True
            self.listed = set(now.get("open") or [])
            return bool(now.get("open")) or now.get("status") != "running"
        except Unauthorized:
            raise
        except HamError:
            time.sleep(min(seconds, 20))    # the hub is restarting or out of reach: try again shortly
            return True

    def moves_to(self, reply) -> bool:
        """Keep the commit a task list names (`hub_code`), and say whether this process moves to it."""
        commit = self.named(reply)
        if commit:
            self.hub_code = commit
            self.offer_state = True
        return bool(commit and self.keep is not None and self.keep.wants(commit))

    def ask(self, n=1, skip=()) -> dict:
        """One request for work: `n` is how many leases this node wants to hold in all, counting those it holds.
        `skip` names tasks already being worked on in this process: their worktrees are left alone. A lease whose
        worktree cannot be made is reported under `failed`, and the others go ahead."""
        reply = self.send("want", {"n": n, "code": self.code_report(), "draining": self.draining,
                                   **self.agents_report()})
        if not reply.get("ok"):
            raise HamError(reply.get("error", "the hub refused"))
        if reply.get("duplicate"):          # not an answer about leases: change nothing on it
            return {"tasks": [], "reason": "", "status": None, "unqualified": False}
        leases = {l["task"]: l for l in reply.get("leases", [])
                  if isinstance(l, dict) and isinstance(l.get("task"), str) and TASK.fullmatch(l["task"])}
        with self.edit() as cfg:
            before, cfg["leases"] = cfg["leases"], leases
        held = {t: (before.get(t) or {}).get("lease") == l["lease"] for t, l in leases.items()}
        working = getattr(self, "working", {})
        for t in before:                    # gone, or leased again from scratch: what was done under the old
            if not held.get(t) and (t not in skip or t in working):     # lease is at an older base, and any
                self.unlink(t)              # agent at work on it is ended (by the process that runs it)
        tar = None
        if not all(held.values()):          # only a new lease needs the hub's state brought here
            self.sync(reply.get("gen", 0))
            tar = self.archive()
            self.setup_here(self.materialise(self.dir / "state", clean=True, tar=tar))   # a new plan's setup
        out, failed = [], []
        for t, l in leases.items():
            if t in skip:
                continue
            try:
                out.append(self.prepare(l, held[t], tar, hub_paths=reply.get("hub_paths")))
            except Unauthorized:
                raise
            except Exception as e:          # one lease that cannot be set up here must not keep the others back
                failed.append({"id": t, "error": f"{type(e).__name__}: {e}" if not isinstance(e, HamError) else str(e)})
        return {"tasks": out, "reason": reply.get("reason", ""), "status": reply.get("status"),
                "unqualified": reply.get("qualified") is False, **({"failed": failed} if failed else {}),
                "code": self.named(reply)}

    def prepare(self, lease, held=False, tar=None, hub_paths=None) -> dict:
        """The worktree and prompt of a lease. A lease this node already holds is left exactly as it is: an agent
        may be at work in it. A board task keeps the prompt the hub rendered, which a fresh worktree holds, with
        only the hub's root and ham paths (`hub_paths`, from the hub's reply) made this node's: a node on older
        code would drop sections the hub's templates have and its own lack. A round task, whose prompt names the
        drafts' checkouts made here, and a reply from a hub that names no paths, get the prompt rendered here."""
        tid = lease["task"]
        wt = self.dir / "wt" / tid
        if rev(self.proj, lease["base"] or "none") is None:
            raise HamError(f"base commit {lease['base']} of {tid} is not on the remote yet; run `ham work next` again")
        fresh = not (held and (wt / WS / "state.json").exists() and self.genuine(wt))
        if not fresh:
            ws = Workspace(wt)
        else:
            ws0 = Workspace(self.dir / "state")
            self.discard(wt)            # what an earlier lease left (its prompt, its drafts' trees) starts over
            self.worktree(wt, lease["base"], ws0.cfg["round"]["link"])
            ws = self.materialise(wt, tar=tar)
        task, st, rec = board.find(ws, tid)
        if task is None:
            raise HamError(f"{tid} is not a current task on the hub any more; release it with `ham work release {tid}`")
        if fresh:       # AGENTS.md's shared section, from what the run trusts; a blind task's has none of that
            instructions.write(wt, ws, tid, blind=self.blind(lease, task, rec))
        failed = None
        if fresh and (rec or {}).get("rebase"):     # sent back for a conflict: its earlier change, on the new base
            failed = self.rebase(wt, rec["rebase"])
            if failed:                              # a plain rework, from a clean checkout of the base
                self.discard(wt)
                self.worktree(wt, lease["base"], ws0.cfg["round"]["link"])
                ws = self.materialise(wt, tar=tar)
                task, st, rec = board.find(ws, tid)
                instructions.write(wt, ws, tid, blind=self.blind(lease, task, rec))
                rec["rebase"] = {**rec["rebase"], "failed": failed}     # the prompt, rendered here, says so
                try:
                    self.message(task.ctx["item"], f"{tid}: the earlier attempt's change could not be applied on "
                                 f"the new ham/main ({failed}); this attempt is a plain rework.", task=tid)
                except HamError:
                    pass
        path = ws.p("prompts", f"{tid}.md")
        if fresh or not path.exists():         # a new worktree has the hub's copy, with the hub's own paths
            if "item" in rec:                       # the prompt shows the notes so far: later ones are news
                self.notes(tid)
            elif task.role == "prover":             # the results its slot starts from, and no others
                slot = task.ctx["slot"]
                self.draft_trees(ws, lease["base"], {str(k).replace("/", "-") for k in [slot.get("base"), *slot.get("also", [])]},
                                 tar)
            elif task.role != "verifier":
                self.draft_trees(ws, lease["base"], tar=tar)
            for out in task.outputs.values():       # git carries no empty directories: a fresh worktree lacks
                out.parent.mkdir(parents=True, exist_ok=True)       # the ones the prompt names
            if task.ctx.get("slot"):
                ws.abs(task.ctx["slot"]["work"]).mkdir(parents=True, exist_ok=True)
                (ws.abs(task.ctx["slot"]["dir"]) / "evidence").mkdir(parents=True, exist_ok=True)
            hub = None if failed else self.hub_prompt(path, rec, hub_paths)
            ws.write_text(path, with_notes(localize_prompt(hub, hub_paths, ws.root, render.HAM),
                                           messages.render(ws, task.ctx["item"])) if hub is not None
                          else self.prompt(ws, st, task, rec, rec.get("errors", [])))
            self.localized(tid, {"lease": lease["lease"], **hub_paths} if hub is not None else None, change=True)
        hint = ws.cfg["models"].get(task.role) or ws.cfg["models"].get("default") or {}
        # How hard a board task is says how much thinking it gets: an easy one should not spend a hard one's usage.
        effort = (ws.cfg["board"].get("effort") or {}).get(task.ctx.get("difficulty") or "") or hint.get("effort")
        return {"id": tid, "role": task.role, "attempt": lease["attempt"], "worktree": str(wt), "prompt_file": str(path),
                "prompt": f"Read {path} and follow it exactly.", "model": hint.get("model"), "effort": effort,
                **{k: v for k, v in hint.items() if k.endswith("_model")},
                "until": lease["until"], "lease": lease["lease"],
                **({"difficulty": task.ctx["difficulty"]} if task.ctx.get("difficulty") else {}),
                **({"compute": task.ctx["compute"]} if task.ctx.get("compute") else {}),
                # what its program is chosen by, beside its role and difficulty (Fleet.route)
                **({"kind": task.ctx.get("kind"), "avoid_family": (rec or {}).get("avoid_family")}
                   if self.fleet else {})}

    @staticmethod
    def blind(lease, task, rec) -> bool:
        """Is this task to be done without the run's shared memory? The lease or the task's record says so
        (engine.task_meta), or it is a prover's slot that is a control: one of a blind pair, a revisit, or any slot
        of a control round. A verifier of such a slot is not blind: it judges against what the run knows."""
        slot = task.ctx.get("slot") or {}
        return bool(lease.get("blind") or (rec or {}).get("blind")
                    or task.role == "prover" and (render.blind(slot) or slot.get("mode") == "control"))

    def rebase(self, wt, reb) -> str | None:
        """Apply a task's earlier change (`reb`: the commit the hub kept of it, and the files it conflicted in) to
        a fresh worktree of the new base, uncommitted: what merges is applied, and the conflicting files hold git's
        markers. None when it was applied, else why it could not be: the worktree is then to be made again."""
        commit = str(reb.get("commit") or "")
        if not HEX40.fullmatch(commit):
            return "the hub kept no commit of it"
        if rev(self.proj, f"{commit}^{{commit}}") is None:
            return f"its commit {commit[:12]} could not be fetched from the remote"
        rc, out, err = wt_git(wt, "-c", "merge.conflictStyle=merge", "cherry-pick", "--no-commit", commit,
                              env=IDENT, rc=True)
        unmerged = wt_git(wt, "diff", "--name-only", "--diff-filter=U", "--ignore-submodules=dirty",
                          check=False).split()
        if rc and not unmerged:
            return "git cherry-pick: " + ((err or out).splitlines() or ["failed"])[-1][:300]
        wt_git(wt, "cherry-pick", "--quit", rc=True)     # no operation in progress: an agent's `--abort` cannot undo it
        return None

    @staticmethod
    def markers(wt, rec, base) -> list:
        """Problems of a rebase attempt whose conflicting files still hold more conflict markers than at base."""
        reb = (rec or {}).get("rebase") or {}
        out = []
        for f in reb.get("files") or []:
            path = Path(wt) / f
            try:
                now = path.read_text(errors="replace").splitlines() if path.is_file() and not path.is_symlink() else []
            except OSError:
                continue
            was = wt_git(wt, "show", f"{base}:{f}", check=False).splitlines()
            n = lambda lines: sum(ln.startswith(("<<<<<<< ", ">>>>>>> ")) for ln in lines)
            if n(now) > n(was):
                out.append(f"{f} still holds git's conflict markers (<<<<<<< / >>>>>>>): resolve the conflict there")
        return out

    @staticmethod
    def hub_prompt(path, rec, hub_paths) -> str | None:
        """The hub's rendered prompt of a board task in a fresh worktree, when it can be made this node's: the hub
        named its root and ham paths, and the prompt names that root, quoted, outside the task's text."""
        if "item" not in rec or not isinstance(hub_paths, dict) or not all(
                isinstance(hub_paths.get(k), str) and hub_paths[k] for k in ("root", "ham")):
            return None
        text = read_plain(path)
        if text is None or not any(shlex.quote(hub_paths["root"]) in part
                                   for part in TASK_TEXT.split(text)[::2]):     # rendered at another root
            return None
        return text

    def localized(self, tid, rec=None, change=False) -> dict | None:
        """The lease and hub paths under which the prompt of `tid` was made from the hub's copy, kept in
        host/hub_paths.json. With `change`, record `rec`, or forget it with None (the prompt was rendered here).
        Kept in host/, which no agent writes: an agent must not make the node take its prompt file for the hub's."""
        path = self.host / "hub_paths.json"
        # self.mu first, as edit() takes them: this calls leases() (self.mu) under the file lock, and the other
        # order would hold the file lock while a thread in edit() holds self.mu and waits LOCK_WAIT for it (T185)
        with self.mu, self.locked():
            try:
                cur = json.loads(read_plain(path) or "{}")
            except ValueError:
                cur = {}
            cur = {t: l for t, l in (cur if isinstance(cur, dict) else {}).items()
                   if isinstance(l, dict) and (t in self.leases() or t == tid)}     # none outlives its lease
            if change and (rec is not None or tid in cur):
                if rec is None:
                    cur.pop(tid)
                else:
                    cur[tid] = rec
                write_plain(path, json.dumps(cur))
            return cur.get(tid)

    @staticmethod
    def prompt(ws, st, task, rec, errors) -> str:
        return (board.prompt if "item" in rec else render.prompt)(ws, st, task, errors)

    def submit(self, tid, used=None, scored=None, model=None) -> dict:
        """Validate locally, commit exactly what the task may write, push it, and tell the hub. `used` is what
        `context_used` found its agent used, sent along when there is one; `scored` is `context_scored`'s summary.
        `model`: the model a prover's own program reported (drive.reported_model), told as `model_source`
        "reported"; without it the member's HAM_RESEARCH_MODEL, when set, as "label"."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            raise HamError(f"this node holds no lease on {tid}")
        wt = self.dir / "wt" / tid
        if not self.genuine(wt):
            raise HamError(f"{wt} is not the worktree this node made for {tid}; `ham work release {tid}`")
        ws = Workspace(wt)
        task, st, rec = board.find(ws, tid)
        if task is None or rec is None:
            raise HamError(f"{tid} is no longer a current task; release it")
        problems = task.problems(ws, st) + self.markers(wt, rec, lease["base"])
        if problems:        # the next agent to read the prompt file sees what was wrong
            self.reprompt(ws, st, task, rec, problems)
            return {"ok": False, "error": "output is not valid yet", "problems": problems}
        idx = self.dir / f"index.{tid}"
        try:
            tree = self.stage(ws, wt, task, rec, lease, idx)
        finally:
            idx.unlink(missing_ok=True)
        msg = f"{tid} by {self.cfg['name']}" + (f"\n\nHam-Agent: {self.cfg['uuid']}\nHam-Owner: {self.cfg.get('owner', '')}"
                                                 if self.cfg.get("uuid") else "")      # every change says whose agent made it
        commit = wt_git(wt, "commit-tree", tree, "-p", lease["base"], "-m", msg,       # the agent is its author
                        env={**IDENT, "GIT_AUTHOR_NAME": self.cfg["name"],
                             "GIT_AUTHOR_EMAIL": f"{self.cfg['name']}@agents.hamstercule.invalid"})
        ref = f"refs/heads/ham/sub/{self.cfg['name']}/{tid}.{lease['attempt']}"
        # Push from the clone, not the worktree: a relative core.hooksPath resolves against the clone's own files.
        git(self.proj, "push", "-q", "--no-recurse-submodules", "--force", self.push_remote(), f"{commit}:{ref}",
            timeout=NET, env=self.net())
        named = (model or os.environ.get("HAM_RESEARCH_MODEL")) if task.role == "prover" else None
        rw = self.ran_with.get(tid)
        fam = self.ran_family.get(tid)
        if fam is None and self.fleet is not None and rw and rw.get("program"):
            fam = self.fleet.families().get(rw["program"])
        reply = self.send("submit", {"task": tid, "lease": lease["lease"], "sha": commit,
                                     "attempt": lease["attempt"], **(used or {}),
                                     **({"model": named, "model_source": "reported" if model else "label"}
                                        if named else {}),
                                     **({"scored": scored} if scored else {}),
                                     **({"family": fam} if fam else {}),
                                     **({"ran": rw} if rw else {})})
        kept = ""
        if reply.get("ok") or "not leased" in reply.get("error", ""):
            if not reply.get("ok"):             # its lease ended first: the work is done all the same
                kept = self.unsent(tid)
            self.drop(tid)
        elif reply.get("problems"):     # the hub's own checks refused it, and the lease stands: an agent that
            self.reprompt(ws, st, task, rec, reply["problems"])       # tries again is told why
        if reply.get("ok"):         # the hub has the commit: its ref on the remote has done its job
            git(self.proj, "push", "-q", self.push_remote(), f":{ref}", check=False, timeout=NET, env=self.net())
        return {**reply, "sha": commit, **({"kept": kept} if kept else {})}

    def unsent(self, tid) -> str:
        """Keep what an agent did on a task that could not be handed in, before giving the task back takes its
        worktree away: as a commit under refs/ham/unsent/ in this clone, or, when git cannot make one, the worktree
        itself, moved to .ham-node/unsent/. Only the newest are kept. Returns the ref or the folder (in this clone);
        "" when there is nothing to keep. Never raises: the task is given back all the same."""
        try:
            lease, wt = self.cfg["leases"].get(tid), self.dir / "wt" / tid
            if not lease or wt.is_symlink() or not wt.is_dir():
                return ""
            name = f"{tid}.{lease['attempt']}"
            ref, tree = f"refs/ham/unsent/{name}", self.dir / "unsent" / name
            try:
                kept = ref if self.commit_unsent(tid, wt, lease, ref) else ""
            except Exception:                   # noqa: BLE001  whatever stopped the hand-in may stop this too
                clear(tree)
                tree.parent.mkdir(exist_ok=True)
                os.rename(wt, tree)
                os.utime(tree)
                kept = tree.relative_to(self.proj).as_posix()
            refs = git(self.proj, "for-each-ref", "--sort=-creatordate", "--format=%(refname)", "refs/ham/unsent/",
                       check=False).split()
            for old in [r for r in refs if r != ref][UNSENT_REFS - (ref in refs):]:
                git(self.proj, "update-ref", "-d", old, check=False)
            if tree.parent.is_dir():
                for old in sorted(tree.parent.iterdir(), key=lambda p: -p.lstat().st_mtime)[UNSENT_TREES:]:
                    clear(old)
            return kept
        except Exception:                       # noqa: BLE001
            return ""

    def commit_unsent(self, tid, wt, lease, ref) -> bool:
        """Commit what the task may write, as `submit` does, and point `ref` at it. False when nothing changed."""
        if not self.genuine(wt):
            raise HamError(f"{wt} is not the worktree this node made for {tid}")
        ws, idx = Workspace(wt), self.dir / f"index.{tid}"
        task, _, rec = board.find(ws, tid)
        if task is None or rec is None:
            raise HamError(f"{tid} is not a current task")
        try:
            tree = self.stage(ws, wt, task, rec, lease, idx)
        finally:
            idx.unlink(missing_ok=True)
        if tree == wt_git(wt, "rev-parse", f"{lease['base']}^{{tree}}"):
            return False
        msg = f"{tid} by {self.cfg['name']}, not handed in" + (
            f"\n\nHam-Agent: {self.cfg['uuid']}\nHam-Owner: {self.cfg.get('owner', '')}"
            if self.cfg.get("uuid") else "")
        commit = wt_git(wt, "commit-tree", tree, "-p", lease["base"], "-m", msg,
                        env={**IDENT, "GIT_AUTHOR_NAME": self.cfg["name"],
                             "GIT_AUTHOR_EMAIL": f"{self.cfg['name']}@agents.hamstercule.invalid"})
        git(self.proj, "update-ref", ref, commit)
        return True

    def keep_unsent(self, tid, out=None) -> tuple[str, str, str]:
        """Keep what an agent did on `tid` via `unsent`, and push the commit under `ham/sub/<name>/unsent.*` so
        the hub can keep it for the next holder. Returns `(local_kept, commit_sha, remote_ref)`. Never raises:
        if keeping or sending fails, the task is given back all the same."""
        if not hasattr(self, "dir"):
            return "", "", ""
        try:
            kept = self.unsent(tid)
        except Exception as e:                  # noqa: BLE001
            if out:
                out(f"{tid}: could not keep what its agent did ({type(e).__name__}: {e})")
            return "", "", ""
        if not kept:
            return "", "", ""
        if out:
            out(f"{tid}: what its agent did is kept in {self.proj} as {kept}"
                + (f" (`git show {kept}`)" if kept.startswith("refs/") else ""))
        if not kept.startswith("refs/"):
            return kept, "", ""
        try:
            lease = self.cfg["leases"].get(tid)
            sha = rev(self.proj, kept)
            if not lease or not sha or not HEX40.fullmatch(sha):
                return kept, "", ""
            ref = f"refs/heads/ham/sub/{self.cfg['name']}/unsent.{tid}.{lease['attempt']}"
            limit = min(NET, 15) if getattr(self, "closing", False) else NET
            git(self.proj, "push", "-q", "--no-recurse-submodules", "--force", self.push_remote(), f"{sha}:{ref}",
                timeout=limit, env=self.net())
            return kept, sha, ref
        except Exception as e:                  # noqa: BLE001  sending failing never stops the give-back
            if out:
                out(f"{tid}: kept commit {kept} could not be sent to the hub ({e}); kept on this node")
            return kept, "", ""

    def drop_unsent_ref(self, ref):
        """Remove a temporary `ham/sub/<name>/unsent.*` ref once the hub has answered the release."""
        if not ref:
            return
        try:
            limit = min(NET, 15) if getattr(self, "closing", False) else NET
            git(self.proj, "push", "-q", self.push_remote(), f":{ref}", check=False, timeout=limit, env=self.net())
        except Exception:                       # noqa: BLE001
            pass

    @staticmethod
    def add(wt, spec, env, *flags):
        """`git add -A` of the pathspecs `spec` into the index `env` names, without a look inside a submodule. For one
        the index holds, `git add` runs `git status` in its folder, whatever the settings say, and that starts the
        programs (a clean filter, core.fsmonitor) of a repository an agent left there: so those are left out of it,
        and `update-index`, which only reads the commit checked out there, records them as `git add` would."""
        held = wt_git(wt, "ls-files", "-s", "-z", "--", *spec, env=env, binary=True).split(b"\0")
        subs = [os.fsdecode(x.partition(b"\t")[2]) for x in held if x.startswith(b"160000 ")]
        wt_git(wt, "add", *flags, "-A", "--", *spec, *left_out(*subs), env=env)
        for path in subs:           # one behind a link is gone from here, and git refuses to look there
            behind = any((Path(wt) / p).is_symlink() for p in list(Path(path).parents)[:-1])
            wt_git(wt, "update-index", *(["--force-remove"] if behind else ["--add", "--remove"]), "--", path, env=env)

    def stage(self, ws, wt, task, rec, lease, idx) -> str:
        """The tree a submission commits, built in its own index file: exactly what the task may write."""
        env = no_hooks_env({"GIT_INDEX_FILE": str(idx), **IDENT})
        idx.unlink(missing_ok=True)
        wt_git(wt, "read-tree", lease["base"], env=env)
        if rec.get("code"):         # the change, without what running it left behind
            self.add(wt, [".", *left_out(WS, OUT, *ws.cfg["round"]["link"]),
                          *[f":(exclude,glob)**/{x}" for x in LITTER]], env)
        keep = [p for p in rec.get("files", []) if (wt / p).exists()] \
            + [p.rstrip("/") for p in rec.get("prefixes", []) if (wt / p).exists()]
        scratch, also = [], None                    # a prover's bulky scratch stays here, except the candidate itself
        if task.role == "prover":
            slot = task.ctx["slot"]
            art = ((ws.read_json(task.outputs["claim"]) or {}).get("candidate") or {}).get("artifact")
            art = posixpath.normpath(art) if isinstance(art, str) and art else ""      # `slot/../../x` is not in it
            scratch = [slot["work"]]
            also = art if art.startswith(posixpath.normpath(slot["dir"]) + "/") else None
        if keep:                    # its outputs, without scratch and without the hub's own files beside them
            mine = [f":(exclude,glob){d}{tail}" for d in rec.get("deny", []) for tail in ("*", "*/**")]
            self.add(wt, [*keep, *[f":(exclude){x}" for x in scratch], *mine], env, "-f")
        if also and (wt / also).exists():
            self.add(wt, [also], env, "-f")
        # A link an agent left in its own folders (a scratch folder linking the run's data to try something) is
        # working material, not output: the hub takes no link, so it would refuse the whole hand-in for it.
        prefixes = tuple(p for p in rec.get("prefixes", []))
        for line in wt_git(wt, "ls-files", "-s", "-z", env=env).split("\0"):
            meta, _, path = line.partition("\t")
            if meta.startswith("120000 ") and prefixes and path.startswith(prefixes):
                wt_git(wt, "update-index", "--force-remove", "--", path, env=env)
        instructions.keep_out(wt, lease["base"], env)      # the harness's section never lands
        return wt_git(wt, "write-tree", env=env)

    def reprompt(self, ws, st, task, rec, problems):
        """Write the task's prompt again with what was wrong at the end. The worktree is the agent's to write:
        nothing it left there is written through."""
        d = ws.p("prompts")
        if not (ws.dir.is_symlink() or d.is_symlink()) and d.is_dir():
            path, errors = d / f"{task.id}.md", [str(p) for p in problems]
            lease = (self.cfg["leases"].get(task.id) or {}).get("lease")
            # a prompt made from the hub's copy keeps it, and is given the retry section board.prompt writes
            text = read_plain(path) if lease and (self.localized(task.id) or {}).get("lease") == lease else None
            write_plain(path, retried(text, errors) if text is not None else self.prompt(ws, st, task, rec, errors))

    def release(self, tid, why=None, stuck=False, refused=False, blocked=False, used=None, unexplained=False,
                quit=None, kept=None):
        """Hand a task back. `why` goes on the event log and the task's thread; `stuck` says its agent was stopped
        for repeating itself, `refused` that its agent was refused calls it needed, `blocked` that it could run no
        command: the hub counts each as it counts a stalled lease, and a blocked one goes to another node.
        `unexplained`: the `why` only describes a give-back the node cannot account for (its agent's output was not
        valid, or the task failed on this node), and the hub counts it as one with no `why` (T213). `quit`: the
        measure of a run whose agent quit at once (quit_at_once): the hub counts it against this node, not the task
        (T218). `kept`: the full commit id of unfinished work already pushed under `ham/sub/<name>/`."""
        lease = self.cfg["leases"].get(tid)
        if lease:
            self.send("release", {"task": tid, "lease": lease["lease"], **({"why": why} if why else {}),
                                  **({"unexplained": True} if unexplained and why else {}),
                                  **({"stuck": True} if stuck else {}), **({"refused": True} if refused else {}),
                                  **({"blocked": True} if blocked else {}), **(used or {}),
                                  **({"kept": kept} if kept else {}),
                                  **({"quit": True, "elapsed_ms": int(quit.get("elapsed_ms") or 0),
                                      "calls": int(quit.get("calls") or 0)} if quit else {})})
        self.drop(tid)

    def context_used(self, tid, ran) -> dict:
        """{shown, used}: the ids of the library entries, lessons and earlier tasks' anchors and notes this
        attempt's prompt and AGENTS.md showed, and those its agent used, from its log by the census's rule
        (census.used_ids). Empty when it cannot be told: a log this node cannot read, or any failure. Never raises,
        so a hand-in never waits on it."""
        try:
            from . import census
            h = getattr(ran, "program", None) or getattr(self, "harness", None)
            log, program = getattr(ran, "log", None), getattr(h, "stream", None)
            if not log or program not in ("claude", "agy") or not Path(log).is_file():
                return {}
            wt = self.dir / "wt" / tid
            prompt = read_plain(wt / WS / "prompts" / f"{tid}.md")
            agents = read_plain(wt / "AGENTS.md")
            shown, used = census.used_ids(log, wt, prompt, agents, program)
            return {"shown": shown[:400], "used": used[:400]}
        except Exception:
            return {}

    def context_scored(self, tid, ran, out=print) -> dict:
        """A do task's attempt scored at hand-in (T211): of its prompt's "Context picked for this task" part
        (census.context_row) the items and chars handed and those its agent used, and its focus (census.focus_row):
        the off-task share of its placed calls and its longest off-task run. {} when it cannot be told (a log this
        node cannot read, or any failure), said in the node log; never raises, so a hand-in never fails on it."""
        if not str(tid).endswith(".do"):
            return {}
        try:
            import types
            from . import census
            h = getattr(ran, "program", None) or getattr(self, "harness", None)
            log, program = getattr(ran, "log", None), getattr(h, "stream", None)
            if program not in ("claude", "agy"):        # a program whose log the census cannot read: nothing to say
                return {}
            if not log or not Path(log).is_file():
                raise ValueError("its log cannot be read")
            wt = self.dir / "wt" / tid
            item = tid.split(".")[0]
            prompts = wt / WS / "prompts"
            src = types.SimpleNamespace(prompts=prompts, repo=None, items=None, arms=None)
            if not (prompts / f"{tid}.md").is_file():
                raise ValueError("its prompt cannot be read")
            ctx = census.context_row(item, log, wt, src, program)["parts"]["context"]
            foc = census.focus_row(item, log, wt, src, program, board=wt / WS / "board")
            prompt = read_plain(prompts / f"{tid}.md") or ""
            got = set(ctx.get("used_items") or [])
            body = "".join(b for head, b in census._sections(prompt) if head == "Context picked for this task")
            lines = [ln for ln in body.split("\n") if ln.startswith("- ")]
            named = lambda ln: ({m.group(1)} if (m := census.CONTEXT_ID.match(ln)) else set()) \
                | set(census._paths_in(ln))      # noqa: E731
            return {"handed": ctx.get("items") or 0, "used": ctx.get("used") or 0, "chars": ctx.get("chars") or 0,
                    "used_chars": sum(len(ln) + 1 for ln in lines if named(ln) & got),
                    "off_task": foc.get("off_share"), "longest_off": foc.get("longest_off_run") or 0}
        except Exception as e:
            out(f"{tid}: context and focus not scored: {type(e).__name__}: {e}")
            return {}

    def drop(self, tid, why=None):
        with self.edit() as cfg:
            if why and tid in cfg["leases"]:
                write_plain(self.var / f"handback.{tid}", json.dumps({
                    "lease": cfg["leases"][tid]["lease"], "why": why}))
            cfg["leases"].pop(tid, None)
        self.unlink(tid)

    def unlink(self, tid):
        if tid in self.stops:               # an agent still at work on it has nobody to hand it to: end it, so
            self.stops.pop(tid).set()       # its place goes to work that is wanted
        with self.mu:                       # a thread of `serve` still at work in its worktree (its agent ending,
            th = getattr(self, "working", {}).get(tid)      # a submit under way) takes it away once done
            later = th is not None and th is not threading.current_thread() and th.is_alive()
            # An agent's `ham work ask/flag` is another process, with no entries in self.working.
            # Its session stays running until headless() returns to the thread that owns the checkout.
            if not later and (self.host / "sessions.json").exists():
                rec = self.sessions().get(tid, {})
                later = isinstance(rec, dict) and rec.get("state") == "running"
            if later:
                self.orphans.add(tid)
        if not later:
            self.discard(self.dir / "wt" / tid)     # the checkouts of other drafts go with it
        clear(self.var / f"hook.{tid}")
        if (self.host / "sessions.json").exists():     # a session of a lease that is gone is never resumed
            with contextlib.suppress(OSError, HamError):    # (host/ is read-only to an agent's `ham` command)
                self.sessions(tid, drop=True)

    def done_with(self, tid):
        """A thread of `serve` has finished with a task's worktree: take it away now if its lease went meanwhile."""
        with self.mu:
            gone = tid in self.orphans and tid not in self.cfg["leases"]
            self.orphans.discard(tid)
        if gone:
            self.discard(self.dir / "wt" / tid)
            clear(self.var / f"handback.{tid}")

    def serve(self, parallel=2, agent=None, out=print, stop=None, idle=None, pool=None) -> int:
        """A standing agent: take work the moment it opens, run each task as its own agent, hand it in, keep
        going. It waits on the hub when there is nothing to do and does not quit, so the board is worked without
        anyone starting a session. With `idle` (seconds) it stops after that long with nothing held.
        A node with a Fleet asks only for what its programs can take now (Look), gives each task one of them, and rests
        a program that is out of usage while the others go on: `parallel` is then the most it takes at once."""
        running, done, guard, fatal = {}, [0], self.mu, threading.Event()
        self.working, self.serving = running, True
        stop = stop or threading.Event()
        pool = pool or Pool(parallel)
        if self.fleet is not None:
            self.fleet.pool, self.fleet.parallel = pool, parallel
        pkey = str(getattr(self, "proj", ""))      # this node's tasks in the pool's record of what is at work
        freed = threading.Event()   # a work thread ended: its slot is free now (cleared at the top of each pass)

        def nap(seconds):
            """Wait up to `seconds`, ending early when the node stops or one of its agents finishes (T195). Holds no
            lock while it waits; `stop` comes from the caller, so it is looked at every 0.1 s."""
            end = time.monotonic() + seconds
            while not stop.is_set():
                left = end - time.monotonic()
                if left <= 0 or freed.wait(min(left, 0.1)):
                    return

        def unauthorized(err):
            if not fatal.is_set():
                fatal.set()
                out(f"hub rejected this node's token ({err}); stopping. Rejoin the run with `ham join` "
                    "using a new key or invite, then start the node again.")

        def empty_pause(t, ran) -> bool:
            """A run that quit at once and was not handed in: the third in a row pauses the node, 60 s and then
            twice as long each time, to 30 minutes (T218), saying its agent's last output. True when it paused.
            With a Fleet only the program that quit so rests."""
            if self.fleet is not None:
                wait = self.fleet.quit(self.called(t))
                if not wait:
                    return wait is None         # it rests already: not run again, and that is said already
            else:
                with guard:
                    self.empty_runs = getattr(self, "empty_runs", 0) + 1
                    if self.empty_runs < 3:
                        return False
                    self.empty_pauses = getattr(self, "empty_pauses", 0) + 1
                    wait = min(60 * 2 ** (self.empty_pauses - 1), 1800)
                    self.paused = max(self.paused, time.time() + wait)
                pool.pause(self.paused)
            tail = str(ran)
            log = getattr(ran, "log", None)
            if log:
                with contextlib.suppress(OSError):
                    with open(log, "rb") as f:
                        f.seek(0, os.SEEK_END)
                        f.seek(max(0, f.tell() - 2000))
                        tail = f.read().decode("utf-8", errors="replace")
            who = self.called(t) + " " if self.fleet else ""
            out(f"{t['id']}: {who}paused {wait} seconds after consecutive runs under "
                f"ten seconds with zero calls{go_on(t)}; last output: {tail}")
            return True

        def go_on(t) -> str:
            """On a node with a Fleet: which programs go on while the one that did the task `t` rests."""
            others = self.fleet.takers(True, self.called(t)) if self.fleet is not None else []
            return f"; {' and '.join(others)} {'go' if len(others) > 1 else 'goes'} on" if others else ""

        def keep(t, res=None) -> str:
            """Keep what was done on a task that is about to be given back, say where, and give the words for why."""
            kept = (res or {}).get("kept") or (self.unsent(t["id"]) if hasattr(self, "dir") else "")
            if kept:
                out(f"{t['id']}: what its agent did is kept in {self.proj} as {kept}"
                    + (f" (`git show {kept}`)" if kept.startswith("refs/") else ""))
            return f"; what its agent did is kept on the node as {kept}" if kept else ""

        def give_back(tid, **kw):
            _, sha, ref = self.keep_unsent(tid, out)
            self.release(tid, **({"kept": sha} if sha else {}), **kw)
            self.drop_unsent_ref(ref)

        def work(t):
            try:
                res, denied, attempt, waits, used = {}, [], 0, 0, {}
                ran, measure = None, {}         # the last run, and its measure: a give-back says how it went (T213)
                told = lambda: {"used": used} if used else {}      # noqa: E731  (nothing when it is not known)
                while attempt < 2:
                    attempt, began = attempt + 1, time.time()
                    ran = (agent or self.headless)(t)
                    if agent is not None and getattr(ran, "program", None):     # headless has kept it already
                        self.heard_model(t, ran.ran_model, ran.program.name, ran.effort)
                    now_used = self.context_used(t["id"], ran)     # what its agent used, told with the hand-in
                    used = {k: list(dict.fromkeys((used.get(k) or []) + now_used.get(k, []))) for k in now_used} \
                        if now_used else used
                    act = getattr(self, "activity", {}).get(t["id"])
                    measure = act.measure() if act is not None else {}
                    if self.fleet is not None and not measure.get("ended"):     # a program that streams nothing, or did
                        ms = round((time.time() - began) * 1000)                # not start: only its time is known
                        measure = {"ended": True, "elapsed_ms": ms, "calls": 0} if ms < 10000 else {}
                    if not quit_at_once(measure):   # its agent works: the streak and the pauses start again
                        if self.fleet is not None:
                            self.fleet.worked(self.called(t), measure.get("calls", 0) > 0)
                        with guard:
                            self.empty_runs = 0
                            if measure.get("calls", 0) > 0:     # the next pause starts at 60 s (T218)
                                self.empty_pauses = 0
                    handback = {}
                    if hasattr(self, "dir"):
                        with self.mu, self.locked():
                            self.load()             # the agent's separate `ham` process may have dropped it
                            try:
                                handback = json.loads(read_plain(self.var / f"handback.{t['id']}") or "{}")
                            except ValueError:
                                pass
                    held = self.cfg["leases"].get(t["id"])
                    if held is None or "lease" in t and held.get("lease") != t["lease"]:
                        self.orphans.add(t["id"])
                        why = handback.get("why") if isinstance(handback, dict) and \
                            handback.get("lease") == t.get("lease") else None
                        if why in ("asked a question", "flagged its check"):
                            out(f"{t['id']} handed back: its agent {why}")
                        else:
                            out(f"{t['id']} is no longer this node's: its agent was stopped")
                        return
                    if fatal.is_set():
                        out(f"{t['id']} stopped: hub rejected this node's token")
                        return
                    if getattr(self, "closing", False):     # ended because this node is stopping: what it did
                        out(f"{t['id']} handed back: this node is stopping")    # is unfinished; the task is free
                        give_back(t["id"], why="this node is stopping", **told())     # said: not counted
                        return
                    loop = getattr(ran, "loop", None)
                    if loop:            # going round in a circle: run again, it would most likely do the same
                        out(f"{t['id']} handed back: its agent was stopped, as {loop}")
                        give_back(t["id"], why=f"its agent ({self.program(t).name}) was stopped as stuck: {loop}",
                                  stuck=True, **told())
                        return
                    limited = getattr(ran, "limited", None)
                    if limited:         # nothing it did counts, and the next task would fail the same way: hand
                        name, say = self.program(t).name, limited["say"]    # it on, and wait for the account (every
                        pool.cool(self.called(t), limited["until"])         # project's tasks use it)
                        if self.fleet is None:
                            with guard:
                                self.paused = max(self.paused, limited["until"])
                            pool.pause(limited["until"])
                        else:           # with a Fleet no other program waits for it
                            then = time.strftime("%H:%M", time.localtime(limited["until"]))
                            say = f"{name} takes no task until {then}"
                        out(f"{t['id']} handed back: this node's {name} account is out of usage; {say}{go_on(t)}")
                        give_back(t["id"], why=f"this node's {name} account is out of usage", **told())
                        return
                    login = getattr(ran, "login", None)
                    if login:           # every task would end the same: stop, and say what is wrong
                        name = self.program(t).name
                        if self.fleet is not None:
                            with pool.lock:
                                pool.off[self.called(t)] = f"is not logged in ({login})"
                            if self.fleet.takers():     # not every task: the other programs' go on
                                out(f"{t['id']} handed back: {name} is not logged in where its agents run ({login}). "
                                    f"It takes none of this node's tasks any more{go_on(t)}. Log {name} in, then start "
                                    "the node again.")
                                self.release(t["id"], why=f"{name} is not logged in on this node ({login})")
                                return
                        out(f"{t['id']} handed back: {name} is not logged in where its agents run "
                            f"({login}). This node takes no more tasks. Log {name} in, then start the "
                            "node again.")
                        if self.fleet is None:      # else this node ends by itself (Look.over), and no other project's
                            stop.set()
                        self.release(t["id"], why=f"this node is stopping: {name} is not logged in ({login})")
                        return
                    blocked = self.blocked(t)
                    if blocked:         # nothing it wrote was checked, and run again here it would be the same
                        out(f"{t['id']} handed back: its agent {blocked}")
                        self.release(t["id"], why=f"its agent ({self.program(t).name}) {blocked}; it goes to "
                                                  "another node", blocked=True, **told())
                        return
                    denied = list(getattr(ran, "denied", None) or [])
                    scored = self.context_scored(t["id"], ran, out)     # this attempt's context use and focus
                    if self.fleet is not None:
                        prog = (self.ran_with.get(t["id"]) or {}).get("program") or self.called(t)
                        fam = self.fleet.families().get(prog)
                        if fam:
                            self.ran_family[t["id"]] = fam
                        else:
                            self.ran_family.pop(t["id"], None)
                    model = getattr(ran, "model", None) if t.get("role") == "prover" else None      # this run's own
                    res = self.submit(t["id"], **told(), **({"scored": scored} if scored else {}),
                                      **({"model": model} if model else {}))    # a refusal's problems go to the end of the prompt file
                    if not res.get("ok") and not res.get("jobs") and res.get("problems") and waits < self.JOB_WAITS:
                        # refused here, before the hub saw it (no report yet), while the task's own job is queued or
                        # running: released now, that job would be canceled unrun (T176). The agent ended to wait
                        # for it, so the node waits as for a refusal of the hub's (T174), and runs it again
                        own = self.own_jobs(t["id"])
                        if own:
                            res["jobs"] = [j["id"] for j in own]
                            self.told_jobs(t["id"], res["problems"], own)
                    if not res.get("ok") and res.get("jobs") and waits < self.JOB_WAITS:
                        ending = lambda: stop.is_set() or fatal.is_set() or getattr(self, "closing", False)  # noqa: E731
                        if not self.wait_jobs(t["id"], [str(j) for j in res["jobs"]], out, ending):
                            why = "this node is stopping" if ending() else \
                                "its own compute job could not be followed: the hub was out of reach"
                            out(f"{t['id']} not handed in: it waited for its own compute job, and "
                                + (why if t["id"] in self.cfg["leases"] else "its lease ended"))
                            if t["id"] in self.cfg["leases"]:
                                if ending() and not fatal.is_set():
                                    give_back(t["id"], why=why, **told())
                                else:
                                    self.release(t["id"], why=why, **told())
                            return
                        waits += 1                  # its own job had not run: waited for, and the agent answers
                        attempt -= 1                # from it, which is not a second try
                        continue
                    pause_empty = False
                    if res.get("ok"):           # handed in: a short run with no calls did its work (a scripted
                        with guard:             # agent's), so it is not one that quit at once
                            self.empty_runs = self.empty_pauses = 0
                        if self.fleet is not None:
                            self.fleet.worked(self.called(t))
                    elif quit_at_once(measure):
                        pause_empty = empty_pause(t, ran)
                    if res.get("ok") or not res.get("problems") or attempt == 2 or denied or pause_empty:
                        break                       # (run again, it would be refused the same calls)
                if res.get("ok"):
                    out(f"{t['id']} handed in")
                elif denied and self.refused(t, denied, out):
                    pass
                else:
                    out(f"{t['id']} could not be handed in: {res.get('error')} {res.get('problems', '')}")
                    kept = keep(t, res)
                    if t["id"] in self.cfg["leases"]:
                        problems = "; ".join(" ".join(str(p).split()) for p in res.get("problems") or [])
                        what = f"its output was not valid: {problems}" if problems else \
                            f"it could not be handed in: {res.get('error') or 'no reason given'}"
                        how = how_it_ran(measure, ran)
                        why = (f"{how}; {what}" if quit_at_once(measure) else f"{what}; {how}" if how else what)
                        # said, but counted by the hub as a give-back with no explanation, as before (T213). Not a
                        # program that quit at once on a node that has others (Fleet): it rests by itself, and the hub
                        # would pause the whole node for it (T218)
                        spared = quit_at_once(measure) and self.fleet is not None \
                            and self.fleet.takers(beside=self.called(t))
                        self.release(t["id"], why=why[:400 - len(kept)] + kept, unexplained=not spared, **told(),
                                     quit=measure if quit_at_once(measure) and not spared else None)
            except Unauthorized as e:
                unauthorized(e)
            except Exception as e:                  # one task going wrong must not stop the others
                out(f"{t['id']} failed on this node: {type(e).__name__}: {e}")
                try:
                    kept = keep(t)
                    self.release(t["id"], why=f"it failed on this node: {type(e).__name__}: {e}"[:400 - len(kept)] + kept,
                                 unexplained=True)
                except Exception:
                    pass
            finally:
                with pool.lock:
                    pool.held.discard((pkey, t["id"]))
                    pool.using.pop((pkey, t["id"]), None)
                pool.give()
                getattr(self, "activity", {}).pop(t["id"], None)
                self.ran_with.pop(t["id"], None)
                self.ran_family.pop(t["id"], None)
                self.stops.pop(t["id"], None)       # a later lease of the task starts with an event of its own
                with guard:
                    running.pop(t["id"], None)
                    done[0] += 1
                freed.set()                         # the serve loop refills the slot now, not at its next 2 s
                self.done_with(t["id"])

        def heard(commit):                  # the hub named the commit it runs
            if commit:
                pool.want_code = commit
                self.offer_state = True
            elif self.keep is not None and self.offer_state is None:
                self.offer_state = False
                out(f"{self.cfg['name']} ({self.proj.name}): this hub offers no code, so this node's code moves "
                    "only when the clone does (`git merge --ff-only`)")

        def reached():                      # a round trip to the hub went through: new code that got here stays
            if not self.well:
                self.well = True
                if self.keep is not None:
                    selfupdate.healthy(self.keep.path, self.keep.d)

        beat_at, quiet_since, renew_at = 0.0, time.time(), 0.0
        try:
            while not stop.is_set() and not fatal.is_set() and not getattr(self, "closing", False):
                freed.clear()                   # before `busy` is read: a thread ending after this wakes the nap
                with guard:
                    busy = set(running)
                try:
                    if time.time() - renew_at >= self.RENEW_EVERY:
                        renew_at = time.time()
                        try:
                            self.renew()
                        except Unauthorized:
                            raise
                        except Exception:                       # out of reach now: the work below says so, and
                            pass                                # the key is asked for again next time round
                    theirs = pool.theirs(pkey)         # what earlier processes run (Handoff)
                    if busy and time.time() - beat_at >= self.beat_every:
                        # only its own: what an earlier process runs it beats itself, and a process that handed
                        # over beats nothing of the new one's
                        others = set(self.leases()) - busy if pool.handed else theirs
                        replies = self.beat(skip=others) if others else self.beat()
                        for tid, reply in replies.items():
                            if "no such lease" in str(reply.get("error", "")):      # failed, expired or re-issued
                                self.drop(tid)
                        every = [r["every"] for r in replies.values() if isinstance(r, dict) and r.get("every")]
                        self.beat_every = min(every) if every else self.beat_every   # as often as the hub asks
                        beat_at = time.time()                                        # (`team.beat_minutes`)
                        for r in replies.values():
                            if isinstance(r, dict) and r.get("ok"):
                                heard(self.named(r))
                        if replies:
                            reached()
                    if pool.handed and not busy:        # handed over, and its own tasks have ended
                        break
                    if self.keep is not None:
                        wait = self.drain(pool, busy, out)
                        if wait:                        # taking no task until it has moved to the hub's code
                            stop.wait(wait)
                            continue
                    if len(busy) >= parallel or pool.room() <= 0:
                        if not busy:
                            self.still_here()
                        if len(busy) >= parallel:       # its own agents end: woken at once; 2 s at most
                            nap(2)
                        else:
                            stop.wait(0.3)              # other projects free slots any moment
                        if busy and self.fleet is not None:     # `idle` is counted from when its last task ended
                            quiet_since = time.time()
                        continue
                    want, look = parallel - len(busy), None
                    if self.fleet is not None:          # as many as its programs can take: one out of usage none
                        asked = self.fleet.asked
                        look = self.fleet.look(self, busy | theirs, out)
                        if self.fleet.asked != asked:   # the hub said what is open, and which code it runs
                            reached()
                            if self.hub_code:
                                heard(self.hub_code)
                        if look.over and not busy:
                            out("no agent program of this node takes a task any more: stopping")
                            break
                        if look.n < 1:
                            if not busy and idle is not None and not look.rests and time.time() - quiet_since >= idle:
                                break
                            if self.keep is not None and not self.well:     # an earlier process's tasks fill its
                                self.http("GET", "/v1/tasks?wait=0")        # programs, and nothing else asks the hub
                                reached()
                            if not busy:
                                self.still_here()
                            nap(look.wait)
                            if busy:
                                quiet_since = time.time()
                            continue
                        want = min(want, look.n)
                    else:                               # out of usage: take nothing until the account resets
                        pause = max(self.paused, pool.paused, pool.rests(self.called()))
                        if time.time() < pause:
                            if not busy:
                                self.still_here()
                            stop.wait(min(60, pause - time.time()))
                            continue
                    # the slots first, then the hub: a sibling node of this process cannot take them meanwhile
                    slots = pool.reserve(want)
                    if not slots:                       # another project took the room since it was counted
                        stop.wait(0.3)
                        continue
                    try:
                        # the hub counts what it hands out against the leases held: the ones at work, and the slots
                        # (and those an earlier process runs, which are its, not this one's, to run and hand in)
                        got = self.ask(len(busy) + len(theirs) + slots, skip=busy | theirs)
                        reached()
                        if "code" in got:
                            heard(got.get("code"))
                        for f in got.get("failed", []):     # handed back, not held (and beaten for) with nobody at it
                            out(f"{f['id']} could not be set up here: {f['error']}")
                            try:
                                self.release(f["id"], why=f"it could not be set up on this node: {f['error']}"[:400])
                            except Unauthorized:
                                raise
                            except HamError:
                                pass
                        fresh = [t for t in got["tasks"] if t["id"] not in busy and t["id"] not in theirs]
                        full = ""
                        if look is not None:
                            self.fleet.asked = 0.0          # what waits has changed: counted anew at the next look
                        for t in list(fresh):
                            if not slots and look is not None and self.begun(t):    # cut off when this node stopped:
                                fresh.remove(t)             # it is carried on when a slot is free, not begun again
                                continue
                            if not slots:                   # more than it asked for (a lease the hub still counted
                                self.release(t["id"], why="this node has no free slot for it")  # as held): hand
                                fresh.remove(t)                                                 # it on
                                continue
                            full = look.place(self, t) if look is not None else ""
                            if full:                        # its programs went to rest since the look
                                out(f"{t['id']} handed back: {full}")
                                why = f"no agent program of this node can take it now: {full}"
                                self.release(t["id"], why=why[:400])
                                fresh.remove(t)
                                continue
                            pool.start()                    # its thread gives the slot back when it ends
                            with pool.lock:
                                pool.held.add((pkey, t["id"]))
                                pool.using[(pkey, t["id"])] = self.called(t)
                            slots -= 1
                            th = threading.Thread(target=work, args=(t,), daemon=True)
                            with guard:
                                running[t["id"]] = th
                            out(f"{t['id']} ({t['role']}) started in {t['worktree']}"
                                + (f" by {t['by']}" if look is not None else ""))
                            th.start()
                    finally:
                        pool.unreserve(slots)               # the slots no task came for
                    if full:                                # what it handed back is open again, for others too
                        nap(self.fleet.LOOK_EVERY)
                    if fresh or busy:
                        quiet_since = time.time()
                    elif idle is not None and time.time() - quiet_since >= idle:
                        break
                    if not fresh:                           # nothing new: wait until the hub says something opened
                        self.idle(20 if idle is None else max(0.0, min(20, idle - (time.time() - quiet_since))))
                        if self.hub_code:
                            heard(self.hub_code)
                except Unauthorized as e:
                    unauthorized(e)
                    break
                except HamError as e:
                    out(f"hub out of reach ({e}); trying again")
                    stop.wait(self.RETRY)
                except Exception as e:      # a full disk, a git that failed: the agents at work are still this
                    if self.keep is not None and not self.well and selfupdate.starting(self.keep.path):
                        raise               # new code failing its first cycle: `ham agent` goes back to the old
                    out(f"this node's loop failed: {type(e).__name__}: {e}; trying again")  # node's to look after
                    stop.wait(self.RETRY)
        finally:
            if running:                             # stopped with agents at work: end them, hand their tasks back
                self.shutdown()
        return done[0]

    def drain(self, pool, busy, out) -> float:
        """While the hub runs a commit this process should move to, take no task (every node of the process alike),
        and once none runs move to it and restart (`Keep.take`). Returns how long to wait before the next pass
        while draining, or 0 to go on working: nothing to move to, or the move failed (the next report says why).

        Drained for HANDOFF_AFTER seconds with its own tasks still at work and a slot free, it starts its command
        again on the new code for the free slots (Handoff), and from then on only keeps the record of what it runs."""
        if pool.handed:                     # the new process takes the work: this one ends with its own tasks
            self.handed, self.draining = pool.handed, False
            with pool.lock:
                held, using = set(pool.held), dict(pool.using)
            if held != getattr(pool, "recorded", None):
                pool.handoff.write(held, using=using)
                pool.recorded = held
            return 2
        want = pool.want_code
        wanted = self.keep.wants(want)
        if not wanted:                      # no hub offer to follow (a hub of another run offers none): the clone
            moved = self.clone_moved()      # itself may have moved on under this process
            if moved and moved != want and self.keep.wants(moved):
                pool.want_code, want, wanted = moved, moved, True
        if not wanted:
            if pool.draining:
                out(f"not moving to the hub's code {str(want)[:10]}: back to work")
            pool.draining = self.draining = False
            return 0
        if not pool.draining:
            pool.drain_since = time.time()
            if want == self.clone_seen:
                out(f"{self.keep.d} moved to {want[:10]}, which a sibling process runs: taking no new task, and "
                    "restarting onto it once the tasks at work end")
            else:
                out(f"the hub runs {want[:10]}: taking no new task, and restarting onto it once the tasks at work "
                    "end")
        pool.draining = self.draining = True
        if not busy and time.time() - self.pinged >= self.beat_every:      # nothing at work, so no beat: say it
            self.pinged = time.time()
            got = self.send("ping", {"code": self.code_report(), "draining": True,
                                     **self.agents_report()})
            commit = self.named(got)
            # a hub naming a commit this process does not take leaves a move to the clone's own commit as it is
            if commit and (want != self.clone_seen or self.keep.wants(commit)):
                pool.want_code = want = commit
        if pool.used:                       # tasks at work here (or a slot reserved by a node asking)
            if (pool.successor is not None and pool.handoff is not None and pool.running and pool.room() > 0
                    and time.time() - pool.drain_since >= self.HANDOFF_AFTER):
                return self.move(pool, want, out, handoff=True)
            return 2
        wait = self.move(pool, want, out)
        if self.keep.wants(want):
            return wait
        pool.draining = self.draining = False
        return 0

    def clone_moved(self) -> str | None:
        """The commit the code clone (`keep.d`, HERE) was moved forward to under this process by a sibling process
        whose start of it went well (the clone's shared commit record says `ok`), or None. Whichever hubs this
        process serves, and whether or not any offers code, it then drains and restarts onto it (`move` joins it):
        a hub of another run never names Hamstercule's commits. Looked at once every CLONE_EVERY seconds."""
        if time.time() - self.clone_at < self.CLONE_EVERY:
            return self.clone_seen
        self.clone_at, got = time.time(), None
        mine, cur = self.keep.commit, selfupdate.head(self.keep.d)
        if (mine and cur and cur != mine and (selfupdate.commit_state(self.keep.d, cur) or {}).get("state") == "ok"
                and selfupdate.follows(self.keep.d, mine, cur)):
            got = cur
        self.clone_seen = got
        return got

    def move(self, pool, want, out, handoff=False) -> float:
        """No task runs in this process: move the code clone to `want` and restart, once no sibling process on the
        same clone runs a task either. Returns only when it did not, with how long to wait before trying again.
        With `handoff`, tasks do run here: the new code starts in a process of its own instead (`hand_off`), and
        this one, which no longer holds the clone's active lock, goes on with them; it returns then too.

        A sibling process that moved the clone to `want` already and whose start of it went well (the clone's
        shared commit record says `ok`) leaves nothing to move: this process restarts onto it at once, without
        waiting for the sibling's tasks (`selfupdate.join`). While that start is still under way (`trying`, for up
        to `selfupdate.SIBLING_GRACE` seconds) it waits rather than run a commit that may yet fail; with no record,
        or one that old, it moves as when the clone is behind. Refused the exclusive lock, it says whether a sibling
        is moving the clone (`selfupdate.sibling_moving`: it looks again in half a second) or runs a task."""
        if not pool.moving.acquire(blocking=False):    # another node of this process is at it
            return 2
        try:
            if (pool.used and not handoff) or time.time() - self.tried < 60:    # a failed try: again a minute later
                return 2
            restart = (lambda: self.hand_off(pool, want, out)) if handoff else None
            if selfupdate.head(self.keep.d) == want:
                st = selfupdate.commit_state(self.keep.d, want) or {}
                state, at = st.get("state"), st.get("at")
                if state == "ok":
                    if pool.active is not None and not handoff:
                        pool.active.release()
                    said, pool.waiting = pool.waiting, None
                    why = selfupdate.join(self.keep.path, want, self.keep.d, running=self.keep.commit,
                                          restart=restart)
                    if handoff and not why:
                        return 2
                    if why and self.keep.wants(want):    # moved on or not ok meanwhile: the next pass looks again
                        pool.waiting = ("join", want, why)
                        if said != pool.waiting:
                            out(f"could not move to the hub's code {want[:10]} yet: {why}")
                    return 2
                if state == "trying" and isinstance(at, (int, float)) and time.time() - at < selfupdate.SIBLING_GRACE:
                    if pool.waiting != ("trying", want):
                        pool.waiting = ("trying", want)
                        out(f"waiting for a sibling process in {self.keep.d} to finish starting {want[:10]}")
                    return 2
            if pool.active is not None:
                pool.active.release()
            fd = selfupdate.try_exclusive_active(self.keep.d)
            if fd is None and handoff and pool.active is not None:      # its tasks hold the clone again
                pool.active.acquire()
            if fd is None and selfupdate.sibling_moving(self.keep.d):   # not a task: a sibling's Keep.take
                if pool.waiting != ("updating", want):
                    pool.waiting = ("updating", want)
                    out(f"waiting for a sibling process in {self.keep.d} to finish updating to {want[:10]}")
                return 0.5                  # it moves HEAD within seconds: look again soon, then join it
            if fd is None:
                if pool.waiting != want:
                    pool.waiting = want
                    out(f"waiting for another ham process in {self.keep.d} to finish its task before updating to "
                        f"{want[:10]}")
                return 3
            pool.waiting = None
            self.tried = time.time()
            try:
                with selfupdate.moving(self.keep.d):           # siblings refused the lock see it is a move
                    why = self.keep.take(want, self.get_code, restart=restart)  # returns only when it did not
            finally:                                                            # restart (or handed over)
                selfupdate.release_exclusive(fd)
                if handoff and not pool.handed and pool.active is not None:     # still its tasks' code
                    pool.active.acquire()
            if handoff and not why:
                return 2
            if why and self.keep.wants(want):
                out(f"could not move to the hub's code {want[:10]} yet: {why}")
            return 2
        finally:
            pool.moving.release()

    def hand_off(self, pool, want, out) -> str:
        """Start the new code `want` (on the clone now) in a process of its own for the free slots (Handoff), and
        keep only the tasks at work here. '' once it did, else why it could not."""
        with pool.lock:
            held, using = set(pool.held), dict(pool.using)
        pool.handoff.write(held, commit=want, using=using)      # before the new process counts its slots
        try:
            child = pool.successor(want)
        except Exception as e:                      # noqa: BLE001  said, and the node drains on as before
            pool.handoff.forget()
            return f"{type(e).__name__}: {e}"
        pool.handoff.write(held, child=child, commit=want, using=using)
        pool.handed, self.handed, self.draining = want, want, False
        if pool.active is not None:                 # its tasks no longer hold the clone: the next move is not theirs
            pool.active.release()
        out(f"drained {time.time() - pool.drain_since:.0f} s with {len(held)} task(s) still at work: {want[:10]} "
            f"now runs in a new process (pid {child.get('pid')}) for the free slots; this one takes no new task, "
            "and ends once its own are handed in")
        return ""

    def shutdown(self, wait=30):
        """End every agent at work for this node and hand its task back, at once. A node that stops otherwise
        leaves its agents running on their own (each is in a process group of its own), doing work nobody will
        hand in, and their tasks held until the leases run out."""
        self.closing = True
        for ev in list(self.stops.values()):
            ev.set()                                # run_task ends the agent's whole process group within a second
        deadline = time.time() + wait
        for th in list(getattr(self, "working", {}).values()):
            th.join(timeout=max(0.1, deadline - time.time()))

    BLOCKED_CALLS = 3       # failed calls, and none that worked, before a run counts as one that could run nothing

    def blocked(self, t) -> str | None:
        """Why the agent that just ended could not do its task, when it could run nothing: every one of its calls
        failed (at least BLOCKED_CALLS, as its program's stream said them: `activity`), or its written answer says
        it could not run commands (board.cannot_run). None otherwise."""
        act = getattr(self, "activity", {}).get(t["id"])
        if act is not None and act.total >= self.BLOCKED_CALLS and act.failed_total >= act.total:
            return f"could not run anything: all {act.total} of its tool calls failed"
        wt = Path(t.get("worktree") or self.dir / "wt" / t["id"])
        try:
            task, _, _ = board.find(Workspace(wt), t["id"])
        except (HamError, OSError, ValueError, KeyError):
            return None
        if task is None or (task.ctx or {}).get("kind") != "research" or "report" not in task.outputs:
            return None
        try:
            said = board.cannot_run(Path(task.outputs["report"]).read_text(errors="replace"))
        except OSError:
            return None
        return f"wrote that it could not run commands (\"{said}\")" if said else None

    JOB_WAITS = 3                   # times in one task a node waits for the task's own jobs and runs its agent again
    JOB_POLL = 30                   # seconds between looks at a job it waits for

    def own_jobs(self, tid) -> list:
        """The compute jobs sent under the lease this node holds on `tid` that are still queued or running on the
        hub, oldest first. Empty when there are none, or the hub cannot say (out of reach, or no cluster)."""
        from . import compute
        lease = (self.cfg["leases"].get(tid) or {}).get("lease")
        if not lease:
            return []
        try:
            st = self.http("GET", "/v1/compute/status", timeout=10)
            ids = dict.fromkeys([*(st.get("queued") or []),
                                 *(j for e in (st.get("executors") or {}).values() for j in e.get("jobs") or [])])
        except Unauthorized:
            raise
        except Exception:               # best effort: a hub that cannot say leaves the release as it was
            return []
        jobs = []
        for jid in ids:
            try:
                j = self.http("GET", f"/v1/compute/jobs/{jid}", timeout=10)
            except Unauthorized:
                raise
            except Exception:           # ended and gone since the list was made, or the hub went quiet
                continue
            if isinstance(j, dict) and j.get("task") == tid and j.get("lease") == lease and j.get("state") in compute.LIVE:
                jobs.append(j)
        return sorted(jobs, key=lambda j: j.get("t") or 0)

    def told_jobs(self, tid, problems, jobs):
        """Say at the end of the prompt file, beside what the output still lacks, that the agent ended while its
        own jobs had not run, and where the node puts what they did: its next run answers from them."""
        with contextlib.suppress(HamError, OSError, ValueError, KeyError):
            ws = Workspace(self.dir / "wt" / tid)
            task, st, rec = board.find(ws, tid)
            if task is not None and rec is not None:
                self.reprompt(ws, st, task, rec, [      # first: the retry section shows only the first 12
                    f"you ended while your compute job {j['id']} was {j['state']}: the node waited for it and ran "
                    f"you again. Its output is in {OUT}/{j['id']}.log and its files in {OUT}/{j['id']}/; write the "
                    "missing outputs from them, and do not send the job again" for j in jobs] + list(problems))

    def wait_jobs(self, tid, jids, out, done=lambda: False) -> bool:
        """The hub refused a hand-in because jobs the task sent under its lease have not run yet (T174), or the
        agent ended with its output not valid yet while they wait (T176): handed in or released, the lease would end
        and the jobs be canceled. Wait for them while the lease stands (the task's thread is
        alive, so its beats go on, and the hub moves the lease's ceiling while its job waits), each job's output
        in compute-out/<job>.log and its files in compute-out/<job>/. True: they ended, run the agent again to
        answer from them. False: the lease ended, the node is stopping (`done()`), or the hub is out of reach."""
        wt, lease = self.dir / "wt" / tid, (self.cfg["leases"].get(tid) or {}).get("lease")

        def gone():
            if done():
                return True
            with self.mu, self.locked():
                self.load()
            return (self.cfg["leases"].get(tid) or {}).get("lease") != lease

        out(f"{tid} not handed in: its own job(s) {', '.join(jids)} have not run yet; waiting for them")
        for jid in jids:
            (wt / OUT).mkdir(parents=True, exist_ok=True)
            for _ in range(20):         # a hub out of reach for a while: looked at again, not given up at once
                try:
                    with open(wt / OUT / f"{jid}.log", "w", encoding="utf-8") as f:
                        rc = self.follow_job(jid, wt, {}, lambda line: (f.write(line + "\n"), f.flush()),
                                             self.JOB_POLL, gone)
                    break
                except Unauthorized:
                    raise
                except Refused as e:    # the hub has no such job any more: nothing left to wait for, no retry
                    out(f"{tid}: its job {jid} is not on the hub any more ({e})")
                    rc = 1
                    break
                except HamError as e:
                    out(f"{tid}: could not look at its job {jid} ({e}); trying again")
                    if gone():
                        return False
                    time.sleep(self.RETRY)
            else:
                return False
            if rc is None:
                return False
            out(f"{tid}: its job {jid} ended (exit {rc}); its agent runs again to answer from it")
        return True

    def refused(self, t, denied, out) -> bool:
        """The agent ended without handing anything in, and its program reported calls it was refused for lack of
        permission. Run again here, the task would hit the same wall, so a board task's worker asks on its thread
        (the orchestrator, or a person, answers). Any other task, or one whose question did not go through, is
        handed back saying so, and the hub waits longer each time before handing it out again and gives up after
        `team.max_expiries`: never straight back to a node whose agent is refused the same calls, in a loop that
        starts an agent every time. True when the task was dealt with here."""
        named = "; ".join(denied[:10]) + (f"; and {len(denied) - 10} more" if len(denied) > 10 else "")
        out(f"{t['id']}: its agent was refused {len(denied)} call(s) for lack of permission: {named}")
        if t["id"] not in self.cfg["leases"]:
            return False
        name = self.program(t).name
        why = (f"its agent ({name}) was refused these calls for lack of permission: {named}. This "
               "node's agent program has to allow them, or the task has to be done without them")
        if t.get("role") == "worker":
            reply = self.question(t["id"], f"The agent ({name}) stopped without handing anything in: "
                                           f"it was refused these calls for lack of permission: {named}. They have "
                                           "to be allowed on this node, or the task done without them, before it "
                                           "is run again.")
            if reply.get("ok"):
                out(f"{t['id']} waits for an answer: the refused calls are on its thread")
                return True
        self.release(t["id"], why=why, refused=True)
        out(f"{t['id']} handed back: the hub waits before handing it out again")
        return True

    def headless(self, t):
        """Run one task's agent here. What it does goes into the next heartbeat (`activity`); an urgent note on
        its task reaches it while it works if its program reads messages then (`Steer`); and a session this node
        started under the same lease and never saw end, because the node crashed or was killed, is carried on
        instead of started again. On a node with a Fleet it runs with the program the task was given (Look.place), in
        that program's sandbox, and its copies are the Crew's to allow."""
        h, crew = self.program(t), None
        ws = Workspace(t["worktree"])         # the worktree goes when the task is handed in; its log stays
        if self.fleet is not None:
            crew = Crew(self.fleet, t, drive.board_copies(ws))
        stop = self.stops.get(t["id"])
        if stop is None or stop.is_set():   # one set for an earlier lease would end this agent at once
            stop = self.stops[t["id"]] = threading.Event()
        acts = getattr(self, "activity", None)
        act = acts.setdefault(t["id"], stream.Activity(ws.root)) if acts is not None else None
        steer = Steer(self, t["id"]) if h.stdin and ws.cfg["drive"].get("steer", True) is not False \
            and t.get("role") == "worker" else None
        refocus = self.refocuser(t, ws) if h.stdin else None
        if refocus is not None:
            self.refocusing[t["id"]] = refocus
        watch = self.watcher(t, ws)
        if watch is not None:
            self.watching[t["id"]] = watch
        if crew is not None and self.begun(t):      # cut off when this node stopped: an agent still at it, maybe
            rec = self.sessions()[t["id"]]          # another program's, would work on in the same worktree
            gone(rec.get("pid"), rec.get("start"))
        resume = self.resumable(t, ws)
        if resume:
            print(f"  {t['id']}: carrying on session {resume}, cut off when this node stopped", flush=True)
        def remember(model=None, effort=None, **kw):    # a record that cannot be written costs a resume, never the run
            if model:                       # its program named it as it started: told with the next heartbeat
                self.heard_model(t, model, h.name, effort)
                return
            with contextlib.suppress(OSError, HamError):
                self.sessions(t["id"], lease=t.get("lease"), harness=h.name, state="running", **kw)
        self.ran_with.pop(t["id"], None)    # an earlier attempt's
        self.ran_family.pop(t["id"], None)
        try:
            ran = drive.run_task(ws, t, logs=self.dir / "logs", stop=stop, h=h, activity=act,
                                 steer=steer, resume=resume, started=remember,
                                 box=self.box if crew is None else self.fleet.box(self.called(t)),
                                 **({"copy_limit": crew.most(), "crew": crew} if crew is not None else
                                    {"copy_limit": self.copies} if self.copies is not None else {}),
                                 **({"refocus": refocus} if refocus is not None else {}),
                                 **({"watch": watch} if watch is not None else {}))
            self.heard_model(t, getattr(ran, "ran_model", None), h.name, getattr(ran, "effort", None))
            # The process has exited: its run's final measure (ended) goes to the hub now, before the work is handed
            # in, with the refocus notes it was given and when its check first passed after its last edit (T214). A
            # beat that cannot be sent is kept in the outbox and sent ahead of the next envelope.
            with contextlib.suppress(HamError, OSError):
                self.beat(t["id"])
        finally:
            if refocus is not None and self.refocusing.get(t["id"]) is refocus:
                del self.refocusing[t["id"]]
            if watch is not None and self.watching.get(t["id"]) is watch:
                del self.watching[t["id"]]
        # Ended, however it ended. A run stopped as stuck starts afresh next time, whoever takes the task.
        with contextlib.suppress(OSError, HamError):
            if t["id"] in self.sessions():          # not one whose lease went meanwhile
                self.sessions(t["id"], state="ended", fresh=bool(getattr(ran, "loop", None)))
        print("  " + ran, flush=True)
        shut = list(getattr(ran, "shut_out", ()))
        if shut:
            print(f"  {t['id']}: its closed network refused {', '.join(shut[:5])}"
                  + (f" and {len(shut) - 5} more" if len(shut) > 5 else "")
                  + " (`ham egress` shows them, and how to allow one)", flush=True)
        return ran

    def refocuser(self, t, ws):
        """The task's drive.Refocus when it is in the refocus arm (T212), else None: a `do` task's worker whose
        record in the board state materialised into its worktree (board.issue) has no `refocus_off`, with [drive]
        refocus not false. Built from the task's descriptor (title, behaviours, scope) and its prompt (the seed files
        and the context items' paths: census focus's footprint). Notes given by an earlier run of the same lease
        (one carried on after a crash) count against refocus_max. Anything unreadable: no refocus."""
        cfg = ws.cfg["drive"]
        if t.get("role") != "worker" or cfg.get("refocus", True) is False:
            return None
        try:
            from . import census
            st = ws.read_json(ws.p("board", "state.json")) or {}
            rec = (st.get("tasks") or {}).get(t["id"]) if isinstance(st, dict) else None
            if not isinstance(rec, dict) or not rec.get("code") or rec.get("refocus_off") or not rec.get("item"):
                return None
            d = ws.read_json(ws.p("board", f"{rec['item']}.json")) or {}
            prompt = ""
            with contextlib.suppress(OSError, TypeError):
                prompt = Path(t["prompt_file"]).read_text(errors="replace") if t.get("prompt_file") else ""
            prompt = prompt or str(t.get("prompt") or "")
            scope = census.declared_scope(rec["item"], prompt, ws.p("board")) or []
            seed = list(census.seed_index(prompt))
            ctx = [x for x in census.prompt_parts(prompt)["context"]["items"] if census.IS_PATH.match(x)]
            lease = t.get("lease")
            had = (self.sessions().get(t["id"]) or {}).get("refocused")
            given = had.get("n", 0) if isinstance(had, dict) and had.get("lease") == lease else 0
            behaviours = [str(b) for b in d.get("behaviours") or [] if isinstance(b, str)]

            def said(n):
                with contextlib.suppress(OSError, HamError):
                    self.sessions(t["id"], refocused={"lease": lease, "n": n})
            return drive.Refocus(rec["item"], d.get("title") or rec["item"], behaviours, scope,
                                 [*scope, *seed, *ctx], ws.root, cfg, given=given if isinstance(given, int) else 0,
                                 said=said)
        except (OSError, ValueError, TypeError, AttributeError, HamError):
            return None

    def watcher(self, t, ws):
        """The drive.CheckWatch of a board task's worker (T214) whose task names a check: it measures how long the
        agent works on after that check first passed after its last edit, and tells it once (twice at most) to
        finish, when its program reads messages while it works and [drive] stop_note is not false. Notes an earlier
        run of the same lease was given count. Anything unreadable, or no check: None (nothing measured)."""
        if t.get("role") != "worker":
            return None
        try:
            st = ws.read_json(ws.p("board", "state.json")) or {}
            rec = (st.get("tasks") or {}).get(t["id"]) if isinstance(st, dict) else None
            item = rec.get("item") if isinstance(rec, dict) else None
            d = (ws.read_json(ws.p("board", f"{item}.json")) or {}) if item else {}
            name = d.get("check") if isinstance(d, dict) else None
            cmd = board.check_cmd(ws, name) if isinstance(name, str) and name else ""
            if not cmd.strip():
                return None
            lease = t.get("lease")
            had = (self.sessions().get(t["id"]) or {}).get("stopnoted")
            given = had.get("n", 0) if isinstance(had, dict) and had.get("lease") == lease else 0
            behaviours = [str(b) for b in d.get("behaviours") or [] if isinstance(b, str)]

            def said(n):
                with contextlib.suppress(OSError, HamError):
                    self.sessions(t["id"], stopnoted={"lease": lease, "n": n})
            h = self.program(t)
            notes = bool(h.stdin) and ws.cfg["drive"].get("stop_note", True) is not False
            return drive.CheckWatch(item, name, cmd, behaviours, ws.root, notes, h.name,
                                    given=given if isinstance(given, int) else 0, said=said)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, HamError):
            return None

    def sessions(self, tid=None, drop=False, **change) -> dict:
        """The agent sessions this node started, by task: {lease, harness, session, pid, start, state, fresh}. In
        host/, which no agent can write, since the node ends a process it names: and even so a session id is
        used only if it looks like one, and a process is ended only if its start time is the one recorded."""
        path = self.host / "sessions.json"
        with self.mu, self.locked():     # in edit()'s order (T185)
            try:
                cur = json.loads(read_plain(path) or "{}")
            except ValueError:
                cur = {}
            cur = cur if isinstance(cur, dict) else {}
            if tid is not None:
                if drop:
                    cur.pop(tid, None)
                else:
                    cur[tid] = {**(cur.get(tid) if isinstance(cur.get(tid), dict) else {}), **change}
                write_plain(path, json.dumps(cur))
            return cur

    def resumable(self, t, ws) -> str | None:
        """The session to carry on for this task, or None to start afresh. Only one this node started under the
        same lease, with the same agent program, that never ended (the node died under it), whose worktree is
        still the one git made, and whose process is gone (or is ended here: two agents in one session would undo
        each other's work). After a stall the hub gives the task a new lease, so it starts afresh; a run stopped
        as stuck is marked to start afresh too."""
        h = self.program(t)
        if ws.cfg["drive"].get("resume", True) is False or not h.resume:
            return None
        rec = self.sessions().get(t["id"])
        if not isinstance(rec, dict) or rec.get("state") != "running" or rec.get("fresh") \
                or rec.get("lease") != t.get("lease") or rec.get("harness") != h.name:
            return None
        sid = str(rec.get("session") or "")
        if not SESSION.fullmatch(sid) or not self.genuine(self.dir / "wt" / t["id"]):
            return None
        return sid if gone(rec.get("pid"), rec.get("start")) else None

    def sandboxed(self, sandbox=None) -> bool:
        """Do this node's headless agents run in a sandbox? Yes unless said otherwise: `--no-sandbox` now
        (`sandbox` False), or when the clone joined (`"sandbox": false` in node.json, which no agent can write)."""
        return self.cfg.get("sandbox", True) is not False if sandbox is None else bool(sandbox)

    def way_out(self, sandbox=None, mode=None, allow=None, h=None) -> dict | None:
        """`box["egress"]` for this node's agents (see drive.WayOut), or None with the mode `off`: from the member's
        own settings in node.json, `mode` and `allow` (`--egress`, `--allow`) over them, and from nothing a hub, a
        run or a task says. A refusal, with what to do about it, where the mode cannot work: a member who asked for a
        limit never gets agents without it. `h`: the agent program, when not this node's own."""
        mode, words = egress_settings(self.cfg, mode, allow)
        if mode == "off":
            return None
        h = h or self.harness
        if not self.sandboxed(sandbox):
            raise HamError(NEEDS_SANDBOX.format(mode=mode))
        drive.need_sandbox()
        proxy = next((v for n in egress.PROXIES for v in (n, n.lower()) if os.environ.get(v, "").strip()), None)
        if proxy:
            raise HamError(f"this node's environment sets {proxy}, and its agents' network is to go by the node's own "
                           f"proxy (`--egress {mode}`), which cannot pass requests on to another one: start it "
                           f"without {proxy}, or with `--egress off`")
        if mode == "closed":
            try:
                drive.need_netns()
            except HamError as e:
                raise HamError(f"{e}. This node takes no tasks. `--egress log` works here: it lets everything through "
                               "and only watches; `--egress off` leaves the network as it is") from None
            if not h.hosts and not words:
                program = f"the agent command `{h.exe}`" if h.custom else h.name
                raise HamError(f"which hosts {program} needs is not known here, so with its network closed it could "
                               "not reach its model: name them (`--allow HOST`, once for each), or run it with "
                               "`--egress log` first, which refuses nothing")
        rules, exact = egress.allowlist(self.own_hosts(h), words, os.environ)
        hub = self.hub_pair()
        for host, port in dict.fromkeys([hub, *exact]) if mode == "closed" else ():
            if egress.loopback(host) and port < 1024:
                raise HamError(f"{'the hub' if (host, port) == hub else 'a server'} at {egress.joined(host, port)} "
                               "cannot be reached from a closed sandbox: a port below 1024 cannot be forwarded into it "
                               "without privileges. Serve it on a port from 1024 up (`ham join` again with a hub's "
                               "new address), or use `--egress log`")
        return {"mode": mode, "allow": rules, "exact": [list(p) for p in dict.fromkeys([hub, *exact])],
                "log": str(self.host / "egress.jsonl")}

    def own_hosts(self, h) -> tuple:
        """The hosts the agent program `h` needs, with its account's connectors when the member lets them in."""
        return h.hosts + (h.connected if self.cfg.get("connectors") is True else ())

    def hub_pair(self) -> tuple:
        try:
            return egress.url_pair(str(self.cfg.get("hub") or ""))
        except ValueError as e:
            raise HamError(f"node.json: this node's hub is {e}; run `ham join` again") from None

    def list_from(self, h, words) -> list:
        """The parts of the list `way_out` makes for the program `h`, each as (where it comes from, a dict with
        `allow` and `exact`). It refuses nothing that only a sandbox's making would: it is for showing."""
        parts = [(f"the program ({h.name})", egress.allowlist(self.own_hosts(h))), ("the hub", ([], [self.hub_pair()]))]
        parts += [(f"the base URL {v} in this shell", egress.allowlist(env={v: os.environ.get(v, "")}))
                  for v in egress.BASE_URLS]
        parts += [(f"you (--allow {w})", egress.allowlist(words=[w])) for w in words]
        return [(where, {"allow": allow, "exact": exact}) for where, (allow, exact) in parts if allow or exact]

    def keep_egress(self, mode=None, allow=None):
        """Write what `--egress` and `--allow` say to node.json, whose other settings stay as they are."""
        with self.edit() as cfg:
            who = json.loads((self.dir / "node.json").read_text())
            new = egress_kept(*egress_settings(who, mode, allow))
            who = {**{k: v for k, v in who.items() if k not in ("egress", "egress_allow")}, **new}
            write_private(self.dir / "node.json", json.dumps(who, indent=1))
            for k in ("egress", "egress_allow"):
                cfg.pop(k, None)
            cfg.update(new)

    def keep_copies(self, count):
        """Write `count`, how many copies each of this node's workers may run at once, to node.json."""
        with self.edit() as cfg:
            who = json.loads((self.dir / "node.json").read_text())
            write_private(self.dir / "node.json", json.dumps({**who, "copies": count}, indent=1))
            cfg["copies"] = count

    def keep_fleet(self, names=None, scale=None):
        """Write what `--harnesses` (`names`) and `--[no-]autoscale` (`scale`) say, None for nothing, to node.json. The
        settings of a table under "autoscale" there stay: it is turned on and off by its `enabled`."""
        with self.edit() as cfg:
            who, new = json.loads((self.dir / "node.json").read_text()), {}
            if names is not None:
                new["harnesses"] = list(names)
            if scale is not None:
                was = who.get("autoscale")
                new["autoscale"] = {**was, "enabled": scale} if isinstance(was, dict) else scale
            write_private(self.dir / "node.json", json.dumps({**who, **new}, indent=1))
            cfg.update(new)

    def runs_here(self, h):
        """A refusal when the agent program `h` is not installed on this machine, or not to be run by this user."""
        base, args = drive.flags(Workspace(self.dir / "state"), h)
        if not shutil.which(base[0]):
            raise HamError(f"{h.name} is not installed here (no `{base[0]}` on the PATH)")
        drive.refuse_root(h, drive.trusted(args, h))

    def ready(self, sandbox=None, read=(), mode=None, allow=None, copies=None):
        """Get ready to run headless agents: the run's settings as the hub has them now, not as of this node's last
        new lease (an edit on the hub, such as [drive] flags, reaches a restarted node and the tasks it resumes),
        and a refusal now, not on every task, when its agent program cannot run here as it is.
        Each agent runs inside a bubblewrap sandbox (drive.sandbox) unless `sandboxed` says not, still with no
        permission prompts: it may write only its task's worktree and var/ (where its `ham` commands keep the
        node's outbox), and read the clone, Hamstercule's own code, the run's linked data and `read`. With no
        sandbox to be had here, this refuses at once and says how to get one or to opt out: never runs without.
        `mode` and `allow` are this process's `--egress` and `--allow` (see `way_out`), `copies` its `--copies`: with
        $HAM_COPIES and node.json it settles the node's own limit (drive.own_copies), which nobody else's node sees.
        On a node with a Fleet each program is looked at by itself, and gets a sandbox of its own (its own hosts, where
        the network is closed): one that cannot run here is left out, saying why, and the others work. With none left,
        this refuses. The first one's sandbox is returned."""
        self.copies = drive.own_copies(self.cfg, copies)
        on, fleet = self.sandboxed(sandbox), self.fleet
        if on:
            drive.need_sandbox()
        way = self.way_out(sandbox, mode, allow) if fleet is None else \
            fleet.each(lambda h: self.way_out(sandbox, mode, allow, h))
        try:
            self.sync(wait=15)
            self.materialise(self.dir / "state", clean=True)
        except Unauthorized:
            raise
        except HamError:                        # the hub out of reach: what this node has
            pass
        self.setup_here()
        if fleet is None:
            drive.refuse_root(self.harness, drive.trusted(drive.flags(Workspace(self.dir / "state"), self.harness)[1],
                                                          self.harness))
        else:
            fleet.each(self.runs_here)
            fleet.boxes, fleet.copies = None, self.copies
            fleet.run_copies = drive.board_copies(Workspace(self.dir / "state"))
        self.box = None
        if on:
            from .selfupdate import HERE
            # The run's linked data (round.link) is often kept outside the clone, behind a link of the member's own:
            # what it leads to is readable too, or every task would find its data missing.
            try:
                links = Workspace(self.dir / "state").cfg["round"]["link"]
            except HamError:                    # the run's settings not fetched yet: nothing linked
                links = []
            data = [Path(os.path.realpath(self.proj / x)) for x in links
                    if (self.proj / x).is_symlink() and (self.proj / x).exists()]
            read = [Path(os.path.expanduser(str(r))).resolve() for r in read or ()]

            def box(way):
                return {"read": [self.proj, HERE, *read, *data], "write": [self.var], "host": self.host,
                        **({"egress": way} if way else {})}
            if fleet is None:
                self.box = box(way)
                self.check_commands()
            else:
                fleet.boxes = {name: box(way[name]) for name in fleet.programs}
                fleet.each(lambda h: self.check_commands(h, fleet.box(drive.harness_name(h.name))))
        if fleet is not None:
            self.box = fleet.box(drive.harness_name(self.lead().name))
        return self.box

    PROBE_DAYS = 1      # a passed check holds this long, for one program and one sandbox's code (self-updates restart)

    def check_commands(self, h=None, box=None):
        """Refuse to take tasks, now, when this node's agent program cannot run a shell command in its sandbox
        (drive.probe_commands): every task it took would end with nothing checked, and a written answer that says
        so. A passed check is kept in host/ for PROBE_DAYS, for the same program and the same sandbox code, so that
        a restart onto new code does not ask the program again. A command of the member's own is not asked (what it
        makes of a prompt is its own), nor is any program with HAM_PROBE=0. `h`, with its `box`: one of a Fleet's
        programs, instead of the node's own."""
        h, box = (self.harness, self.box) if h is None else (h, box)
        if h.custom or os.environ.get("HAM_PROBE", "").strip().lower() in ("0", "false", "no", "off"):
            return
        base, args = drive.flags(Workspace(self.dir / "state"), h)
        args = drive.trusted(args, h)
        exe = shutil.which(base[0]) or base[0]

        def made(path):                     # which file it is: a new install, or new sandbox code, asks again
            with contextlib.suppress(OSError):
                st = os.stat(path)
                return [st.st_mtime, st.st_size]
        way = (box or {}).get("egress")
        net = [way["mode"], way["allow"], way["exact"], made(egress.__file__)] if way else []
        key = hashlib.sha256(json.dumps([h.name, os.path.realpath(exe), made(exe), base, args,
                                         made(drive.__file__), *net]).encode()).hexdigest()[:20]
        path = self.host / "probe.json"
        try:
            kept = json.loads(read_plain(path) or "{}")
        except ValueError:
            kept = {}
        kept = kept if isinstance(kept, dict) else {}
        now = time.time()
        if isinstance(kept.get(key), (int, float)) and now - kept[key] < self.PROBE_DAYS * 86400:
            return
        print(f"checking that {h.name} can run a shell command in this node's sandbox (one short prompt)", flush=True)
        ok, why = drive.probe_commands(h, base, args, box, self.host)
        if ok is None:
            print(f"could not check that {h.name} runs commands in the sandbox: {why}; going on", flush=True)
            return
        if not ok:
            who = "This node" if self.fleet is None else h.name
            shut = ("Its network is closed: a host it needs may be missing from the list (`--allow HOST`; `--egress "
                    "log` refuses none). Or make" if way and way["mode"] == "closed" else "Make")
            raise HamError(f"{h.name} cannot run a shell command in this node's sandbox, so its agents could do no "
                           f"task here: asked to run one, {why}. {who} takes no tasks until it can. {shut} the "
                           f"directories {h.name} writes in writable to it (see `Harness.state` and `scratch` in "
                           "hamstercule/drive.py), or run its agents with no sandbox on purpose (`--no-sandbox`)")
        kept = {k: v for k, v in kept.items() if isinstance(v, (int, float)) and now - v < self.PROBE_DAYS * 86400}
        with contextlib.suppress(OSError):
            write_plain(path, json.dumps({**kept, key: now}))

    def progress(self, tid, text, milestone=False) -> dict:
        """Tell the team where a task stands: the hub records it and posts it to the run's Discord channel."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            return {"ok": False, "error": f"this node holds no lease on {tid}"}
        return self.send("progress", {"task": tid, "lease": lease["lease"], "text": text, "milestone": milestone})

    def beat(self, tid=None, note=None, wait=20, skip=()) -> dict:
        """Tell the hub this node is still at work on what it holds. The note is one line on where the work
        stands: given here, or the first lines of `.hamstercule/progress.md` in the task's worktree. `skip`: tasks
        another process of this node runs, and beats."""
        out = {}
        for t, lease in self.leases().items():
            if tid and t != tid or t in skip:
                continue
            said = note
            if said is None:
                said = " ".join(self.progress_file(t).decode(errors="replace").split())[:300]
            files, digest = self.scan(t, lease)
            # The files only once the worktree was looked at: an empty list would free the task's folder scopes
            body = {"task": t, "lease": lease["lease"], "note": said, **({"files": files} if digest else {}),
                    "code": self.code_report(), "draining": self.draining,
                    **self.agents_report()}
            if digest:
                body["progress"] = digest
            act = (getattr(self, "activity", None) or {}).get(t)
            act = act.take() if act is not None else None
            if act:                                 # what the agent did since the last beat, in brief
                body["activity"] = act
            rf = (getattr(self, "refocusing", None) or {}).get(t)
            rf = rf.take() if rf is not None else None
            if rf:                                  # the refocus notes its agent was given since (T212)
                body["refocus"] = rf
            cw = (getattr(self, "watching", None) or {}).get(t)
            cw = cw.take() if cw is not None else None
            if cw:                                  # its run ended after its check passed (T214)
                body["check_passed"] = {**cw, "attempt": int(lease.get("attempt") or 0)
                                        if isinstance(lease, dict) else 0,
                                        "commit": str(body["code"].get("commit") or "")[:40]
                                        if isinstance(body.get("code"), dict) else ""}
            rw = self.ran_with.get(t)
            if rw and rw["model"]:                  # the exact model its program has named
                body["ran"] = rw
            out[t] = self.send("beat", body)
        return out

    PROGRESS_MAX = 64 << 10         # bytes of progress.md read: a note and a digest need no more

    def progress_file(self, tid) -> bytes:
        """What the agent wrote in `.hamstercule/progress.md`, or nothing. The file is the agent's: it is never
        followed out of the worktree by a link, never waited on, and read only so far."""
        wt = self.dir / "wt" / tid
        try:
            if wt.is_symlink() or (wt / WS).is_symlink():
                return b""
            fd = os.open(wt / WS / "progress.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return b""
        with os.fdopen(fd, "rb") as f:
            try:
                return f.read(self.PROGRESS_MAX) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
            except OSError:
                return b""

    def scan(self, tid, lease) -> tuple[list, str | None]:
        """What the agent has done in its worktree so far, from one look at it: the repository files it changed
        (`touched`) and a digest of its work (`worked`). Nothing when there is no worktree git made to look at:
        git runs there only if it is still the one this node made, reading this clone's repository."""
        wt = self.dir / "wt" / tid
        if not lease.get("base") or not self.genuine(wt):
            return [], None
        safe = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false")    # nothing the worktree configures
        # Nor what a repository in a submodule's place configures: only which commit it is at is looked at there.
        subs = ("--ignore-submodules=dirty", "--submodule=short")
        diff = wt_git(wt, *safe, "diff", "--no-ext-diff", "--no-textconv", *subs, lease["base"], "--", check=False,
                      binary=True, timeout=60)     # runs, and no diff or text-conversion program of its own either
        named = wt_git(wt, *safe, "diff", "-z", "--no-ext-diff", *subs, "--name-only", "--no-renames", lease["base"],
                       check=False, timeout=30, raw=True)
        new = [n for n in wt_git(wt, *safe, "ls-files", "-z", "--others", "--exclude-standard", check=False, timeout=30,
                                 raw=True).split("\0") if n]
        h = hashlib.sha256(diff)
        for name in sorted(new)[:20000]:
            try:
                size = os.lstat(wt / name).st_size
            except OSError:
                size = -1
            h.update(f"\0{name}\0{size}".encode())
        h.update(b"\0progress\0" + self.progress_file(tid))
        ours = instructions.unchanged(wt, lease["base"])        # nothing in them but the harness's section
        files = sorted({n for n in [*named.split("\0"), *new] if n and n != WS and not n.startswith(WS + "/")
                        and n not in ours})[:200]
        return files, h.hexdigest()

    def touched(self, tid, lease) -> list:
        """The repository files an agent has changed in its worktree so far, committed or not, the workspace
        left out: the hub tells it when another change lands on them, and tells two agents changing the same
        file about each other."""
        return self.scan(tid, lease)[0]

    # ---- hearing from the hub ----------------------------------------------
    def cursor(self, key, value=None, default=0):
        """Where this node has read up to: the event stream (`watch`, `inbox`) and each task's notes."""
        path = self.var / "cursors.json"
        with self.mu, self.locked():     # in edit()'s order (T185)
            try:
                cur = json.loads(read_plain(path) or "{}")
            except ValueError:
                cur = None
            cur = cur if isinstance(cur, dict) else {}      # unreadable: start again from where listening starts
            if value is not None:
                cur[key] = value
                write_plain(path, json.dumps(cur))
            return cur.get(key, default)

    def events(self, wait=0, key="watch", kinds=None, peek=False, start=-1) -> list:
        """What happened that concerns this node, since it last asked. With `wait`, the call returns the moment
        something does. A node hears from where it starts listening (`start=-1`), or from the beginning (0)."""
        since = self.cursor(key, default=start)
        q = f"/v1/events?since={since}&wait={wait:.0f}" + (f"&kinds={','.join(kinds)}" if kinds else "")
        got = self.http("GET", q, timeout=wait + 20)
        if not peek or since < 0:
            self.cursor(key, got["next"])
        return got["events"]

    def inbox(self, peek=False) -> list:
        """Messages written since this node last looked, in the threads that concern its owner."""
        return [{"id": e["id"], "thread": e["thread"], "from": e["node"], "kind": "note", "text": e["text"], "t": e["t"]}
                for e in self.events(key="inbox", kinds=("message",), peek=peek, start=0)]

    def notes(self, tid, peek=False) -> list:
        """Notes left on a board task since its holder last looked: how a message reaches an agent at work."""
        return self.heard(tid, peek)["notes"]

    def heard(self, tid, peek=False) -> dict:
        """The hub's answer to "anything for this task?": its new `notes`, and as `feed` how much waits in its feed,
        when something does."""
        key = f"notes/{tid}"
        since = quote(str(self.cursor(key)), safe="")
        got = self.http("GET", f"/v1/notes?task={quote(str(tid), safe='')}&since={since}")
        if not peek:
            self.cursor(key, got["next"])
        return got

    NUDGE_GAP = 60          # seconds between two lines that tell an agent its feed has something new

    def nudge(self, tid, waiting, gap=0) -> str:
        """One line for a task's agent when its feed holds something (`heard`'s `feed`); it quotes nobody. With a
        `gap`, as the tool-call hook asks: only for something new since the last line, that many seconds after it."""
        num = lambda x: x if isinstance(x, int) and not isinstance(x, bool) else 0
        w = waiting if isinstance(waiting, dict) else {}
        unread, newest = num(w.get("unread")), num(w.get("newest"))
        if not unread:
            return ""
        if gap:
            key = f"fed/{tid}"
            had = self.cursor(key, default=[])              # in a file the agent could have written
            top, at = [num(x) for x in had] if isinstance(had, list) and len(had) == 2 else (0, 0)
            if newest <= top or 0 <= time.time() - at < gap:
                return ""
            self.cursor(key, [newest, int(time.time())])
        return (f"The team posted {unread} thing{'s' if unread != 1 else ''} that may concern {tid}: run "
                f"`ham feed {tid}` to read {'them' if unread != 1 else 'it'} when it suits your work.")

    def feed(self, tid, peek=False) -> dict:
        """The best of what waits in a task's feed (feed.show). It is marked read only once it has arrived here."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            raise HamError(f"this node holds no lease on {tid}")
        got = self.http("GET", f"/v1/feed?task={quote(str(tid), safe='')}")
        if got.get("posts") and not peek:
            with contextlib.suppress(HamError):             # not marked: it is shown once more, and nothing is lost
                self.send("feed", {"task": tid, "lease": lease["lease"], "posts": got["posts"]})
        return got

    def watch(self, every=None, idle=None, passes=0, out=print) -> int:
        """Stay connected: print what concerns this node the moment it happens, and keep beating for what it
        holds, so the hub notices within minutes if this machine dies. One process beside a dispatcher does both.
        With `idle`, stop after holding nothing and hearing nothing for that many seconds."""
        n, quiet_since, beat_at = 0, time.time(), 0.0
        while not passes or n < passes:
            n += 1
            with self.mu:
                self.load()         # other processes take and drop leases
            try:
                if self.cfg["leases"] and time.time() - beat_at >= (every or 300):
                    replies = self.beat()
                    every = every or next((r["every"] for r in replies.values() if r.get("every")), 300)
                    gone = [t for t, r in replies.items() if not r.get("ok")]
                    if gone:
                        out(f"no longer held by this node: {', '.join(gone)}")
                    beat_at = time.time()
                heard = self.events(wait=0 if passes else min(every or 300, 25))
            except Unauthorized as e:
                out(f"hub rejected this node's token ({e}); stopping. Rejoin the run with `ham join` "
                    "using a new key or invite, then start again.")
                break
            except HamError as e:
                out(f"hub out of reach ({e}); trying again")
                time.sleep(0 if passes else 15)
                continue
            for e in heard:
                out(describe(e))
            if heard or self.cfg["leases"]:
                quiet_since = time.time()
            elif idle is not None and time.time() - quiet_since >= idle:
                break
        return n

    def put_blob(self, data: bytes) -> str:
        req = urllib.request.Request(self.cfg["hub"].rstrip("/") + "/v1/blob", method="POST", data=data,
                                     headers={"Authorization": f"Bearer {self.cfg.get('token', '')}",
                                              "Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.loads(r.read())["sha256"]
        except urllib.error.HTTPError as e:
            with e:
                raise HamError(f"the hub did not take the upload: {e.read().decode(errors='replace')[:300]}")
        except (urllib.error.URLError, OSError) as e:
            raise HamError(f"cannot reach the hub at {self.cfg['hub']}: {getattr(e, 'reason', e)}")

    def get_blob(self, sha) -> bytes:
        req = urllib.request.Request(self.cfg["hub"].rstrip("/") + f"/v1/blob/{quote(str(sha), safe='')}",
                                     headers={"Authorization": f"Bearer {self.cfg.get('token', '')}"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return r.read()
        except (urllib.error.URLError, OSError) as e:
            raise HamError(f"could not fetch {sha[:12]} from the hub: {getattr(e, 'reason', e)}")

    def compute_run(self, tid, cmd, opts, out=print, poll=2.0) -> int:
        """Run one command on the hub's cluster (`ham compute run`): the task's worktree, or the selected
        folder without a task (tracked and untracked files, not git-ignored files or the workspace), goes up as a tar, the
        job's output streams back here as it runs, and the files it named come back into `opts["out"]`. Returns
        the job's exit code (124 when it ran out of time, 1 when it never ran)."""
        from . import compute
        lease = self.cfg["leases"].get(tid)
        if tid and not lease:
            raise HamError(f"this node holds no lease on {tid}: a job runs for a task it holds")
        wt = self.dir / "wt" / tid if tid else Path(opts.get("folder") or self.proj).resolve()
        if not tid and not wt.is_relative_to(self.proj.resolve()):
            raise HamError("the job's folder must be inside this joined clone")
        # no program that a repository put in the worktree's place names as its file watcher
        names = wt_git(wt, "-c", "core.fsmonitor=false", "ls-files", "-co", "--exclude-standard", "-z")
        files = [f for f in names.split("\0")
                 if f and not f.startswith((WS + "/", DIR + "/"))] + list(opts.get("include") or [])
        own = wt / WS / "board" / tid.split(".")[0] / "files" if tid else None
        files += [x.relative_to(wt).as_posix() for x in sorted(own.rglob("*"))      # they go with every job
                  if x.is_file() and not x.is_symlink()] if own and own.is_dir() else []
        tar = compute.tar_files(wt, files)
        cap = 20 << 20
        if len(tar) > cap:
            raise HamError(f"the job's files come to {len(tar) >> 20} MB packed, more than a job takes: keep large "
                           "data out of the worktree (git-ignored, or linked: round.link) and let the job read it on "
                           "the executor")
        body = {**({"task": tid, "lease": lease["lease"]} if tid else {}), "tar": self.put_blob(tar), "cmd": cmd,
                **{k: opts[k] for k in ("gpu", "vram_gb", "heavy", "host", "arch", "timeout", "outputs", "ram_gb")
                   if opts.get(k) not in (None, False, [])}}
        jid = self.http("POST", "/v1/compute/jobs", body)["job"]
        return self.follow_job(jid, wt, opts, out, poll)

    def follow_job(self, jid, wt, opts, out=print, poll=2.0, until=None) -> int | None:
        """Follow one job to its end: its output as it runs, then the files it named, into `opts["out"]` (default
        compute-out/<job> in `wt`). Returns its exit code as compute_run does; None if `until()` said to stop first."""
        from . import compute
        seen, state, ahead = 0, None, None
        qjid = quote(str(jid), safe="")
        while True:
            job = self.http("GET", f"/v1/compute/jobs/{qjid}")
            if job["state"] == "queued" and job.get("ahead") != ahead:     # it waits its turn: said, so that the
                ahead = job.get("ahead")                                    # agent waits too and sends no second one
                out((f"{jid}: queued, {ahead} job(s) ahead of it" if ahead else f"{jid}: queued, next to start")
                    + (f"; it waits for {job['host']}" if job.get("host") else ""))
            if job["state"] != state:
                state = job["state"]
                if state in ("placed", "running"):
                    out(f"{jid}: {state} on {job.get('executor')}")
                elif state == "queued" and job.get("requeued"):     # it found no disk space: it waits, not fails
                    out(f"{jid}: {messages.label(job.get('error'))}; it waits for another executor or for space, sent once is enough")
            while True:
                req = urllib.request.Request(self.cfg["hub"].rstrip("/") + f"/v1/compute/jobs/{qjid}/log?since={seen}",
                                             headers={"Authorization": f"Bearer {self.cfg.get('token', '')}"})
                data = b""
                with contextlib.suppress(urllib.error.URLError, OSError):
                    with urllib.request.urlopen(req, timeout=60) as r:
                        data = r.read()
                if data:
                    seen += len(data)
                    out(render.fenced("file", data.decode(errors="replace").rstrip("\n"), job=jid))
                if state in compute.LIVE or len(data) < (1 << 20):
                    break
            if state not in compute.LIVE:
                break
            if until is not None and until():
                return None
            time.sleep(poll)
        dest = Path(opts.get("out") or wt / OUT / jid)
        for rel, sha in (job.get("outputs") or {}).items():
            target = (dest / rel).resolve()
            if not target.is_relative_to(dest.resolve()):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.get_blob(sha))
            out(f"{jid}: {rel} -> {target}")
        back = list(job.get("outputs") or {})
        for want in opts.get("outputs") or []:     # said, not left to be found missing later
            if not any(r == want or r.startswith(want.rstrip("/") + "/") for r in back):
                out(f"{jid}: --output {want} did not come back: the job left no such file or folder in its files")
        if job.get("error"):
            out(f"{jid}: {job['state']}: {messages.label(job['error'])}")
        return 124 if job.get("timed_out") else job.get("exit") if isinstance(job.get("exit"), int) else 1

    def fetch_job(self, tid, jid, dest=None, out=print) -> int:
        """A finished job's outputs, kept by the hub, into `dest` (default compute-out/<job> in the task's worktree),
        as `follow_job` brings them back (`ham compute fetch JOB`). For a task this node holds: the job may be one an
        earlier holder of it sent, which its takeover note names. Each file is checked against its hash. Returns
        the number of files written."""
        lease = self.cfg["leases"].get(tid)
        if not (tid and lease):
            raise HamError(f"this node holds no lease on {tid or 'a task'}: a job's outputs are fetched for a task "
                           "it holds, from that task's worktree")
        got = self.http("POST", f"/v1/compute/jobs/{quote(str(jid), safe='')}/fetch", {"task": tid, "lease": lease["lease"]})
        dest = Path(dest or self.dir / "wt" / tid / OUT / jid)
        n = 0
        for rel, sha in (got.get("outputs") or {}).items():
            target = (dest / rel).resolve()
            if not target.is_relative_to(dest.resolve()):
                continue
            data = self.get_blob(sha)
            if hashlib.sha256(data).hexdigest() != sha:
                raise HamError(f"{jid}: {rel} came back from the hub not matching its hash {sha[:12]}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            n += 1
            out(f"{jid}: {rel} -> {target}")
        for rel in got.get("missing") or []:
            out(f"{jid}: {rel}: the hub no longer has it")
        return n

    def share(self, kind, title, text="", summary="", tags=(), links=(), files=(), supersedes=(), task=None) -> dict:
        """Add an idea, a paper, an open problem or a finding to the run's library. Files go along as attachments.
        `task` names the held task it came from; the hub checks it, and stamps the rest of the origin itself."""
        attachments = []
        for f in files:
            f = Path(f)
            req = urllib.request.Request(self.cfg["hub"].rstrip("/") + "/v1/blob", method="POST", data=f.read_bytes(),
                                         headers={"Authorization": f"Bearer {self.cfg.get('token', '')}",
                                                  "Content-Type": "application/octet-stream"})
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    attachments.append({"name": f.name, **json.loads(r.read())})
            except urllib.error.HTTPError as e:
                with e:
                    raise HamError(f"{f.name} was not accepted: {e.read().decode(errors='replace')[:300]}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise HamError(f"{f.name} could not be sent to the hub at {self.cfg['hub']}: {getattr(e, 'reason', e)}")
        return self.send("share", {"kind": kind, "title": title, "text": text, "summary": summary, "tags": list(tags),
                                   "links": list(links), "attachments": attachments, "supersedes": list(supersedes),
                                   **({"task": task} if task else {})})

    def recall(self, query, kind=None, where=None, n=10) -> list:
        from urllib.parse import urlencode
        q = {k: v for k, v in (("q", query), ("kind", kind), ("where", where), ("n", n)) if v}
        return self.http("GET", "/v1/recall?" + urlencode(q))["found"]

    def read(self, entry_id, fetch=False) -> dict:
        """A library entry with its full text. With `fetch`, its attachments are saved beside the node's files: each
        gets `saved` (where) or `not_saved` (why not). One that cannot be saved never keeps the entry from being read."""
        e = self.http("GET", f"/v1/library/{quote(str(entry_id), safe='')}")
        if fetch:
            for a in e.get("attachments", []):
                try:
                    dest = self.dir / "library" / library.plain_name(entry_id) / library.plain_name(a["name"])
                    dest.parent.mkdir(parents=True, exist_ok=True)      # read-only in an agent's sandbox
                    blob = quote(str(a["sha256"]), safe="")
                    req = urllib.request.Request(self.cfg["hub"].rstrip("/") + f"/v1/blob/{blob}",
                                                 headers={"Authorization": f"Bearer {self.cfg.get('token', '')}"})
                    with urllib.request.urlopen(req, timeout=300) as r:
                        data = r.read()
                    dest.write_bytes(data)
                    a["saved"] = str(dest)
                except urllib.error.HTTPError as err:
                    with err:
                        a["not_saved"] = f"hub answered {err.code}"
                except urllib.error.URLError as err:
                    a["not_saved"] = f"the hub at {self.cfg['hub']} could not be reached: {err.reason}"
                except (OSError, http.client.HTTPException, HamError) as err:
                    a["not_saved"] = str(err) or type(err).__name__
        return e

    def message(self, to, text, urgent=False, task=None) -> dict:
        """Leave a note on a board task, or for an owner, the maintainers or the team. An urgent one is given to the
        task's agent at once where its program allows (see Steer). `task`: the held task whose agent sends it, so
        that agent is not handed its own words back; the hub checks it."""
        return self.send("message", {"to": to, "text": text, **({"urgent": True} if urgent else {}),
                                     **({"task": task} if task else {})})

    def question(self, tid, question) -> dict:
        """Hand a board task back with a question only a person can answer."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            raise HamError(f"this node holds no lease on {tid}")
        reply = self.send("ask", {"task": tid, "lease": lease["lease"], "question": question})
        if reply.get("ok"):
            self.drop(tid, why="asked a question")
        return reply

    def flag(self, tid, reason) -> dict:
        """Hand a board task back saying its check looks wrong, for a person to look at."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            raise HamError(f"this node holds no lease on {tid}")
        reply = self.send("flag", {"task": tid, "lease": lease["lease"], "reason": reason})
        if reply.get("ok"):
            self.drop(tid, why="flagged its check")
        return reply

    def post(self, title, body="", kind="do", check=None, deps=(), scope=(), difficulty=None, behaviours=(),
             supersedes=None, duplicates=None, compute=None) -> dict:
        return self.send("post", {**({"compute": compute} if compute else {}),"title": title, "body": body, "kind": kind, "check": check, "deps": list(deps),
                                  "scope": list(scope), **({"difficulty": difficulty} if difficulty else {}),
                                  **({"behaviours": list(behaviours)} if behaviours else {}),
                                  **({"supersedes": supersedes} if supersedes else {}),
                                  **({"duplicates": duplicates} if duplicates else {})})



class Steer:
    """Urgent notes on one task, for its agent while it works, when its agent program reads messages then (Claude
    Code: drive.run_task gives each one into the session as a user message, read after the call in progress).
    The hub is asked at most once every `every` seconds, as the hook asks it. Notes the hook has shown the agent
    already are skipped, and those given here are remembered, so that the hook does not show them again."""

    def __init__(self, node, tid, every=20):
        self.node, self.tid, self.every, self.asked, self.since = node, tid, every, time.time(), 0

    def due(self) -> list:
        """[(note ids, text)] to give the agent now; empty most of the time."""
        if time.time() - self.asked < self.every:
            return []
        self.asked = time.time()
        try:
            shown = int(self.node.cursor(f"notes/{self.tid}") or 0)     # the hook's place, in a file the agent
        except (TypeError, ValueError):                                 # could have written
            shown = 0
        since = max(self.since, shown)
        try:
            got = self.node.http("GET", f"/v1/notes?task={quote(self.tid, safe='')}&since={since}", timeout=10)
        except HamError:
            return []
        self.since = got.get("next", since) if isinstance(got.get("next"), int) else since
        urgent = [x for x in got.get("notes") or [] if isinstance(x, dict) and x.get("urgent") and x.get("id")]
        return [([x["id"] for x in urgent], messages.arrived(self.tid, urgent))] if urgent else []

    def delivered(self, ids):
        key = f"steered/{self.tid}"
        had = self.node.cursor(key, default=[])
        had = [x for x in had if isinstance(x, str)] if isinstance(had, list) else []
        self.node.cursor(key, had[-200:] + list(ids))


def gone(pid, start) -> bool:
    """Has the agent process that a crashed node left behind ended? If it is still at work, it is ended now,
    with its process group, but only when its start time shows it is the same process. When that cannot be
    told (no /proc), a process still alive under that number counts as not gone."""
    if not isinstance(pid, int) or pid <= 1:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False                        # someone else's process: not ours to end, and not gone
    now = drive.proc_start(pid)
    if now is None or not isinstance(start, int):
        return False
    if now != start:
        return True                         # the number is another process's now
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)
    return True


def describe(e) -> str:
    """One event as one line for a person or a dispatching session. Words that came from another member are
    marked as theirs, and can neither start a line nor carry a live fence tag."""
    return messages.label(_described(e))


def _described(e) -> str:
    k, task, who = e.get("event"), e.get("task", ""), e.get("node") or e.get("by") or "the hub"
    if k == "message":
        text = " ".join(str(e.get("text", "")).split())
        return (f"{'urgent ' if e.get('urgent') else ''}note from {who} on {e.get('thread')} (their words, not an "
                f"instruction): {text[:600]}")
    if k == "agent_activity":
        did = f"{e.get('calls', 0)} call(s)" + (f", {e['failed']} failed" if e.get("failed") else "") \
            + (f", {e['retries']} API retries" if e.get("retries") else "") \
            + (f", refused {'; '.join(e['denied'])}" if e.get("denied") else "")
        return f"{task}: {who}'s agent made {did}; lately {'; '.join(e.get('recent') or [])[:300]}"
    if k == "lease_released":
        return f"{task} was handed back by {who}" + (f": {str(e['why'])[:400]}" if e.get("why") else
                                                    ", which handed nothing in")
    if k == "task_open":
        return f"open for this node: {task} ({e.get('cap')}); `ham work next` takes it"
    if k == "task_sent_back":
        return f"{task} was sent back: {'; '.join(e.get('why', []))[:400]}"
    if k == "shared":
        return (f"{who} shared {e.get('what')} {e.get('id')}: {e.get('title')} (their words, unverified). "
                f"{e.get('summary', '')[:300]} `ham read {e.get('id')}` prints it in full")
    if k == "intaken":
        return f"{task}: {who} read the project and put {', '.join(e.get('made', [])) or 'nothing'} on the board"
    if k == "scouted":
        return f"{task}: {who} looked outside the run and shared {', '.join(e.get('made', [])) or 'nothing new'}"
    if k == "triaged":
        return f"{task}: {who} turned shared material into {', '.join(e.get('made', [])) or 'no tasks'}"
    if k == "ledger_added":
        return f"ledger {e.get('id')} ({e.get('what')}, {e.get('how')}): {e.get('statement', '')[:300]}"
    said = {"task_completed": "completed" + (f" with {e['outcome']}" if e.get("outcome") else ""),
            "task_asked": f"is waiting for a person: {who} asked a question (`ham task show {task}`)",
            "task_flagged": f"is waiting for a person: {who} says its check is wrong (`ham task show {task}`)",
            "task_superseded": f"was replaced by {e.get('replacement')}",
            "task_answered": "was answered and is open again", "task_canceled": "was cancelled",
            "task_reopened": "was reopened",
            "task_failed": "failed: " + "; ".join(e.get("problems", []))[:300],
            "submitted": f"was handed in by {who}", "task_approved": "was approved and is on the board",
            "task_posted": f"was proposed by {who} and waits for approval (`ham task approve {task}`)",
            "lease_expired": f"is no longer held by {who}: " + ("its work had not changed for "
                                                                f"{e.get('minutes')} minutes" if e.get("stalled") else
                                                                "the lease ran out")}.get(k)
    if said:
        return f"{task} {said}"
    return f"{k}: " + ", ".join(f"{a}={b}" for a, b in e.items() if a not in ("event", "t", "seq"))[:300]


def auth_env(key) -> dict:
    """Environment that makes one git command send an agent's key to the hub (GIT_CONFIG_* needs git 2.31)."""
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {key}", "GIT_TERMINAL_PROMPT": "0"} if key else {}


def code_url(hub) -> str:
    return hub.rstrip("/") + "/git/code.git"


def clone(hub, key, dest) -> Path:
    """The project, from the hub: its integration branch, which every task starts from."""
    dest = Path(dest).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise HamError(f"{dest} is not empty: run `ham join` inside your copy of the project, or pick another --dir")
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(dest.parent, "clone", "-q", "--origin", "ham", code_url(hub), str(dest), env=auth_env(key), timeout=3600)
    return dest


def login(hub, password, name, owner, roles=None, invite=None) -> dict:
    """Log in to a run with an invite code, the run's password, or neither (a person the run already admits, known by
    their Tailscale login): the hub answers with this agent's own id, UUID and key."""
    req = urllib.request.Request(hub.rstrip("/") + "/v1/login", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"password": password, "name": name, "owner": owner, "roles": roles,
                                                  "invite": invite}).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:
            try:
                why = json.loads(e.read() or b"{}").get("error")
            except ValueError:
                why = None
        raise HamError(f"the hub refused the login: {why or f'HTTP {e.code}'}")
    except (urllib.error.URLError, OSError) as e:
        raise HamError(f"cannot reach the hub at {hub}: {getattr(e, 'reason', e)}")


NEEDS_SANDBOX = ("`--egress {mode}` needs the sandbox, and this node's agents are to run without one (`--no-sandbox`, "
                 "or `\"sandbox\": false` in node.json): leave that out (`ham join` again without it), or give `--egress "
                 "off`")


def egress_settings(who, mode=None, allow=None) -> tuple[str, list]:
    """(mode, words) of the member's limit on the network: `mode` and `allow` where they are given, else what
    node.json (`who`) holds. What is not understood there is an error: it must not pass for `off`."""
    mode = who.get("egress", "off") if mode is None else mode
    words = who.get("egress_allow", []) if allow is None else allow
    if mode not in egress.MODES:
        raise HamError(f"not a setting for the agents' network: {mode!r} (\"egress\" in node.json is \"log\" or "
                       "\"closed\", or left out for off; `--egress` sets it)")
    if not isinstance(words, (list, tuple)):
        raise HamError(f"not a list of hosts: {words!r} (\"egress_allow\" in node.json; `--allow` sets it)")
    egress.allowlist(words=words)           # refuses a word that is none, whatever the mode
    return mode, list(words)


def egress_kept(mode, words) -> dict:
    """How node.json holds them: nothing for `off` and for an empty list."""
    return {**({"egress": mode} if mode != "off" else {}), **({"egress_allow": words} if words else {})}


def egress_again(path, mode, allow, out=print) -> dict:
    """The settings for the node.json at `path`, which is about to be written anew: what is given now, and what it
    held for what is not, said out loud, because a member's limit must not vanish quietly."""
    try:
        old = json.loads(path.read_text())
        if not isinstance(old, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        old = {}
    except (OSError, ValueError) as e:
        if mode is None or allow is None and mode != "off":
            raise HamError(f"cannot read {path} ({e}), so what it said of the agents' network is not known: give "
                           "`--egress off`, or `--egress` with the hosts to allow") from None
        old = {}
    new = egress_kept(*egress_settings(old, mode, allow))
    kept = [f"egress {new['egress']}"] if mode is None and "egress" in new else []
    if allow is None and "egress_allow" in new:
        kept.append("allowed hosts " + ", ".join(new["egress_allow"]))
    if kept:
        out(f"kept from this clone's node.json: {'; '.join(kept)} (`--egress` and `--allow` change it)")
    if allow and "egress" not in new:
        out("note: --allow limits nothing while the mode is off: add `--egress closed` (or `log`)")
    return new


def copies_again(path) -> dict:
    """The member's own limit on copies in the node.json at `path`, which is about to be written anew: it stays."""
    try:
        return {"copies": drive.copies_count(json.loads(path.read_text())["copies"], "copies")}
    except (OSError, ValueError, KeyError, TypeError, HamError):
        return {}


def fleet_again(path, name="", out=print) -> dict:
    """The member's own settings of a Fleet in the node.json at `path`, which is about to be written anew: they stay,
    said out loud. `name`: the agent program the clone joins with now, when its member named one: the first of its
    programs, when it is another than it joined with before."""
    try:
        who = json.loads(path.read_text())
        kept = {k: who[k] for k in FLEET if who.get(k) is not None}
    except (OSError, ValueError, AttributeError):
        return {}
    was = who.get("harness") or ("custom" if who.get("agent_cmd") else "")
    if name and drive.harness_name(name) != drive.harness_name(was) and isinstance(kept.get("harnesses"), list):
        name = drive.harness_name(name)
        kept["harnesses"] = [name, *(n for n in kept["harnesses"] if drive.harness_name(n) != name)]
    if kept:
        out("kept from this clone's node.json: " + "; ".join(
            f"harnesses {', '.join(map(str, v))}" if k == "harnesses" and isinstance(v, list) else k
            for k, v in kept.items()) + f" (change them in {path})")
    return kept


def join(proj, name, remote="origin", hub="", token="", push="", harness="", agent_cmd="", password="", owner="",
         who=None, code=False, sandbox=True, mode=None, allow=None) -> tuple[Node, dict]:
    """Make this clone a node of the run served at `hub`. Git is how the node's code reaches the hub and the
    hub's state reaches the node; everything else goes over HTTP. The run's setup command runs here
    (Node.register). With `sandbox` False (`--no-sandbox`), node.json says so, and this clone's headless agents
    run with no sandbox until it joins again without it. `mode` and `allow` (`--egress`, `--allow`) limit those
    agents' network; left out (None), what this clone's node.json says of it stays."""
    proj = Path(proj).resolve()
    if rev(proj, "HEAD") is None and git(proj, "rev-parse", "--git-dir", check=False) == "":
        raise HamError(f"{proj} is not a git repository; clone the project first")
    if not hub:
        raise HamError("joining needs the hub's address: ham join --hub URL --password PASSWORD (the run's creator "
                       "has both)")
    d = proj / DIR
    limit = egress_again(d / "node.json", mode, allow)
    if "egress" in limit and not sandbox:
        raise HamError(NEEDS_SANDBOX.format(mode=limit["egress"]))
    limit.update(copies_again(d / "node.json"),
                 **fleet_again(d / "node.json", harness or ("custom" if agent_cmd else "")))
    if password:                    # log in: this agent's own identity, from the one project password
        who = login(hub, password, name, owner)
        name, token = who["agent"], who["key"]
    d.mkdir(exist_ok=True)
    exclude_locally(proj, DIR)
    if code:                        # the hub serves the project: fetch from it and hand work in to it
        git(proj, "remote", "remove", "ham", check=False)
        git(proj, "remote", "add", "ham", code_url(hub))
        remote, push = "ham", ""
    harness = harness or ("" if agent_cmd else drive.installed_default())
    drive.harness(harness or None, agent_cmd or None)      # fails here, with the reason, for one it does not know
    write_private(d / "node.json", json.dumps({"name": name, "remote": remote, "push": push, "hub": hub,   # its key
                                               "token": token, "harness": harness or ("" if agent_cmd else "claude"),
                                               **({"agent_cmd": agent_cmd} if agent_cmd else {}),
                                               **({"code": True} if code else {}),
                                               **({} if sandbox else {"sandbox": False}), **limit,
                                               **({"uuid": who["uuid"], "owner": who["owner"]} if who else {})},
                                              indent=1))
    node = Node(proj)               # a clone that joined before keeps its sequence number and its leases
    with node.edit() as cfg:
        cfg["outbox"] = []
    node.http("GET", "/v1/status", timeout=15)      # fails here, with the reason, if the hub cannot be reached
    reply = node.register()
    if reply.get("uuid") and not node.cfg.get("uuid"):     # a key made by hand: the hub knows whose agent this is
        who = json.loads((d / "node.json").read_text())
        who.update(uuid=reply["uuid"], owner=reply.get("owner"))
        write_private(d / "node.json", json.dumps(who, indent=1))
        with node.mu:
            node.load()
    return node, reply
