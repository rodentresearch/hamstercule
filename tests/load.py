#!/usr/bin/env python3
"""Load test: one real hub (`ham hub serve`, serving its code) and N scripted agents, each its own person with its
own clone, working a board of `do` tasks that each pass a check and land without review.

    python3 tests/load.py --agents 30 --tasks 200

Prints one JSON object: throughput, how long agents wait to be given a task and to hand one in, how long a
hand-in takes to land, and what the hub process used. The agents are scripted (no model), so this measures the
hub, the git transport and the landing pipeline, not anyone's agent program."""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, engine, node as nodemod  # noqa: E402
from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402

GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]


def sh(cwd, *a):
    return subprocess.run([*GIT, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def project(tmp, tasks):
    root = tmp / "hub"
    root.mkdir()
    sh(root, "init", "-q", "-b", "main")
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "check.py").write_text("import calc\nassert calc.add(2, 3) == 5\n")
    ws = engine.init(root, "load", "none", "")
    cfg = ws.p("config.toml").read_text()
    cfg = cfg.replace("# [board.checks]\n", '[board.checks]\ntests = "python3 check.py"\n', 1)
    cfg = cfg.replace("[runner]\n", '[runner]\nwrap = "sh -c {cmd}"\n', 1)
    cfg = cfg.replace("[team]\n", "[team]\nmax_leases = 100000\nallow_unverified = true\nmessages_per_hour = 100000\n"
                                  "progress_per_hour = 100000\n", 1)
    cfg = cfg.replace("[board]\n", '[board]\ntriage = false\nreview = "unchecked"\n', 1)
    ws.p("config.toml").write_text(cfg)
    ws.p("problem.md").write_text("# load\n\nA calculator, to measure the hub.\n")
    ws = Workspace(root)
    ws.freeze()
    sh(root, "add", "-A")
    sh(root, "commit", "-qm", "project")
    h = hubmod.init(root)
    with ws.lock():
        st = board.load(ws)
        for i in range(tasks):
            board.post(ws, st, f"note {i}", body=f"write notes/{i}", kind="do", check="tests", now=int(time.time()))
        board.save(ws, st)
    return ws, h


def cpu_seconds(pid):
    with open(f"/proc/{pid}/stat") as f:
        parts = f.read().split()
    return (int(parts[13]) + int(parts[14])) / os.sysconf("SC_CLK_TCK")


def rss_kb(pid):
    with open(f"/proc/{pid}/status") as f:
        return int(next(ln.split()[1] for ln in f if ln.startswith("VmRSS")))


def pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 3) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", type=int, default=10)
    ap.add_argument("--tasks", type=int, default=100)
    ap.add_argument("--limit", type=float, default=900, help="seconds before giving up")
    ap.add_argument("--work", type=float, default=0.0, help="seconds each scripted agent spends on a task")
    args = ap.parse_args()
    phases, pguard = {}, threading.Lock()
    if os.environ.get("HAM_LOAD_PHASES"):          # where an agent's wait for a task goes
        for name in ("send", "sync", "materialise", "prepare"):
            orig = getattr(nodemod.Node, name)

            def timed(self, *a, _orig=orig, _name=name, **k):
                t = time.time()
                try:
                    return _orig(self, *a, **k)
                finally:
                    with pguard:
                        phases.setdefault(_name, []).append(time.time() - t)
            setattr(nodemod.Node, name, timed)

        def rec(name, value):
            with pguard:
                phases.setdefault(name, []).append(value)

        def sync(self, gen=0, wait=90):                 # the same as Node.sync, with each part timed
            from hamstercule.gitio import NET, git
            from hamstercule.ws import WS
            deadline, fetches, fetching, sleeping = time.time() + wait, 0, 0.0, 0.0
            t = time.time()
            if gen:
                self.wait_published(gen, deadline)
            rec("sync: waiting for the publish over HTTP", time.time() - t)
            while True:
                t = time.time()
                git(self.proj, "fetch", "-q", "--no-tags", self.cfg["remote"], "+refs/heads/ham/state:refs/ham/state",
                    "+refs/heads/ham/champion:refs/ham/champion", "+refs/heads/ham/draft/*:refs/ham/draft/*",
                    "+refs/heads/ham/main:refs/ham/main", "+refs/heads/ham/try/*:refs/ham/try/*", check=False,
                    timeout=NET, env=self.net())
                fetching += time.time() - t
                fetches += 1
                rec("one fetch", time.time() - t)
                have = int(git(self.proj, "show", f"refs/ham/state:{WS}/gen", check=False) or 0)
                if have >= gen:
                    rec("fetches per new task", fetches)
                    rec("sync: fetching", fetching)
                    rec("sync: asleep, waiting for the publish", sleeping)
                    return
                if time.time() > deadline:
                    raise RuntimeError("publish never came")
                time.sleep(0.5)
                sleeping += 0.5
        nodemod.Node.sync = sync
    tmp = Path(tempfile.mkdtemp(prefix="ham-load-"))
    ws, h = project(tmp, args.tasks)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with h.ws.lock():
        team = h.team()
        team["url"] = url
        h.save_team(team)
    pw = h.password()
    log = open(tmp / "serve.log", "w")
    prefix = os.environ.get("HAM_LOAD_PREFIX", "").split()       # e.g. a profiler: py-spy record -o out --
    serve = subprocess.Popen([*prefix, *([sys.executable, "-m", "hamstercule"] if prefix else [str(HERE.parent / "bin" / "ham")]),
                              "hub", "serve", "--port", str(port), "--every", "1"],
                             cwd=ws.root, stdout=log, stderr=subprocess.STDOUT)
    try:
        result = measure(args, ws, url, pw, tmp, serve, prefix)
    finally:                                    # the hub goes, whatever happened to the measuring
        if serve.poll() is None:
            serve.terminate()
            try:
                serve.wait(10)
            except subprocess.TimeoutExpired:
                serve.kill()
                serve.wait()
        log.close()
    print(json.dumps({**result, **({"phases": {k: {"calls": len(v), "p50": pct(v, .5), "p95": pct(v, .95),
                                                   "total": round(sum(v), 1)} for k, v in phases.items()}}
                                   if phases else {})}, indent=1))


def measure(args, ws, url, pw, tmp, serve, prefix) -> dict:
    """Join the agents, let them work the board until it is done or the time is up, and say how it went."""
    for _ in range(100):
        if url in (tmp / "serve.log").read_text():
            break
        time.sleep(0.1)
    nodes, join_s = [], []
    for i in range(args.agents):
        a = time.time()
        who = nodemod.login(url, pw, f"a{i}", f"person{i}")
        proj = nodemod.clone(url, who["key"], tmp / "agents" / f"a{i}")
        n, _ = nodemod.join(proj, who["agent"], "ham", url, who["key"], code=True, who=who)
        nodes.append(n)
        join_s.append(time.time() - a)
    joined_at = time.time()
    lease_s, submit_s, done, errors, guard = [], [], [0], [], threading.Lock()
    stop = threading.Event()

    def agent(n):
        while not stop.is_set():
            a = time.time()
            try:
                got = n.next(1, 5)
            except Exception as e:                      # the hub was out of reach: that is a result too
                with guard:
                    errors.append(f"next: {type(e).__name__}: {e}"[:200])
                continue
            if not got["tasks"]:                # next() waited for one; the main loop says when it is over
                continue
            with guard:
                lease_s.append(time.time() - a)
            for t in got["tasks"]:
                if args.work:
                    time.sleep(args.work)
                fake_agent.act(t["prompt_file"][:-3] + ".json")
                b = time.time()
                try:
                    res = n.submit(t["id"])
                except Exception as e:
                    with guard:
                        errors.append(f"submit: {type(e).__name__}: {e}"[:200])
                    continue
                with guard:
                    submit_s.append(time.time() - b)
                    if not res.get("ok"):
                        errors.append(f"refused: {res.get('error')}"[:200])
                    done[0] += 1

    threads = [threading.Thread(target=agent, args=(n,), daemon=True) for n in nodes]
    cpu0 = cpu_seconds(serve.pid)
    for th in threads:
        th.start()
    while time.time() - joined_at < args.limit:
        st = board.load(ws)
        landed = sum(1 for x in st["items"].values() if x["state"] == "completed")
        if landed >= args.tasks:
            break
        time.sleep(1)
    wall = max(time.time() - joined_at, 1e-3)
    stop.set()
    cpu = cpu_seconds(serve.pid) - cpu0
    st = board.load(ws)
    landed = sum(1 for x in st["items"].values() if x["state"] == "completed")
    ev = ws.read_jsonl(ws.p("events.jsonl"))
    sub_t = {e["task"].split(".")[0]: e["t"] for e in ev if e.get("event") == "submitted"}
    land_t = {e["task"]: e["t"] for e in ev if e.get("event") == "task_completed"}
    lag = [land_t[i] - sub_t[i] for i in land_t if i in sub_t]
    rss = rss_kb(serve.pid)
    if prefix:                                  # a profiler writes what it saw when interrupted, not when killed
        import signal
        serve.send_signal(signal.SIGINT)
        serve.wait(60)

    return {
        "agents": args.agents, "tasks": args.tasks, "landed": landed, "seconds": round(wall, 1),
        "landed_per_minute": round(landed / wall * 60, 1),
        "join_seconds_p50": pct(join_s, .5), "join_seconds_p95": pct(join_s, .95),
        "get_task_seconds_p50": pct(lease_s, .5), "get_task_seconds_p95": pct(lease_s, .95),
        "hand_in_seconds_p50": pct(submit_s, .5), "hand_in_seconds_p95": pct(submit_s, .95),
        "hand_in_to_landed_seconds_p50": pct(lag, .5), "hand_in_to_landed_seconds_p95": pct(lag, .95),
        "hub_cpu_seconds": round(cpu, 1), "hub_cpu_share_of_one_core": round(cpu / wall, 2), "hub_memory_mb": rss // 1024,
        "errors": len(errors), "first_errors": errors[:5], "dir": str(tmp)}


if __name__ == "__main__":
    main()
