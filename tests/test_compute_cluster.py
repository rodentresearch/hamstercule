"""The compute cluster: where the broker places jobs on a mocked inventory of four guests on two physical hosts,
and a job run end to end, from a task's worktree through the hub to an executor and back."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import compute, executor  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import BoardTeam, sh  # noqa: E402

# min_free_gb = 0: real executors work under /tmp here, which may be a tmpfs smaller than the default asks to be free.
CLUSTER = """
[hosts.pve1]
ram_gb = 31
reserve_gb = 4
mutual_exclude_heavy = false    # an older file's: a heavy CPU job has its host to itself whatever it says

[hosts.pve2]
ram_gb = 31

[executors.pve1-cpu]
host = "pve1"
min_free_gb = 0
agent = "{cpu1}"
cpus = 12
cpu_speed = 1.0
ram_gb = 16
slots = 2
hub = true

[executors.pve1-gpu]
host = "pve1"
min_free_gb = 0
agent = "{gpu1}"
cpus = 6
ram_gb = 12
gpus = [{{ name = "RTX 3080", vram_gb = 10, arch = "sm_86", temp_limit_c = 83 }}]

[executors.pve2-cpu]
host = "pve2"
min_free_gb = 0
agent = "{cpu2}"
cpus = 20
cpu_speed = 1.8
ram_gb = 20
slots = 2

[executors.pve2-gpu]
host = "pve2"
min_free_gb = 0
agent = "{gpu2}"
cpus = 6
ram_gb = 12
gpus = [{{ name = "RTX 5070", vram_gb = 12, arch = "sm_120", temp_limit_c = 83 }}]
"""
LOW_DISK = CLUSTER.replace("min_free_gb = 0", "min_free_gb = 5")      # for the tests of a full disk
NAMES = {"cpu1": "pve1-cpu", "gpu1": "pve1-gpu", "cpu2": "pve2-cpu", "gpu2": "pve2-gpu"}


def tmpdir(test) -> Path:
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


class Placement(unittest.TestCase):
    def inv(self):
        ws = type("WS", (), {})()
        d = tmpdir(self)
        ws.p = lambda *a: d.joinpath(*a)
        ws.p("local").mkdir()
        ws.p("local", "cluster.toml").write_text(CLUSTER.format(**{k: k for k in NAMES}))
        return compute.inventory(ws)

    def job(self, n, **kw):
        return {"id": f"J{n:012x}", "state": "queued", "t": n, "gpu": False, "heavy": False, "vram_gb": 0.0,
                "ram_gb": 4.0, "arch": "", "priority": "train", **kw}

    def test_isolation_survives_shared_placement(self):
        inv = self.inv()
        live = {n: {"t": 1000, "runtime": "podman"} for n in NAMES.values()}
        job = compute.slim(self.job(1, container=True, isolated=True))
        jobs = {job["id"]: job}
        self.assertFalse(compute.place(jobs, inv, live, 1000))
        live["pve2-cpu"]["isolated"] = True
        self.assertEqual(compute.place(jobs, inv, live, 1000), [(job["id"], "pve2-cpu", None)])
        for x in live.values():
            x["isolated"] = True
        self.assertFalse(compute.place({"raw": self.job(2)}, inv, live, 1000))

    def test_each_job_goes_where_the_rules_say(self):
        inv, now = self.inv(), 1000
        live = {n: {"t": now} for n in NAMES.values()}
        where = lambda jobs, live=live: {j: (n, i) for j, n, i in compute.place(
            {x["id"]: x for x in jobs}, inv, live, now)}
        small, big, large, new = (self.job(1, gpu=True, vram_gb=6), self.job(2, gpu=True, vram_gb=6, heavy=True),
                                  self.job(3, gpu=True, vram_gb=11), self.job(4, gpu=True, vram_gb=4, arch="sm_120"))
        got = where([small])
        self.assertEqual(got[small["id"]], ("pve1-gpu", 0))             # small: the 10 GB card, keeping the 12 free
        for j in (big, large, new):                                     # heavy, over 10 GB, sm_120: the 12 GB card
            self.assertEqual(where([j])[j["id"]][0], "pve2-gpu", j)
        heavy = self.job(5, heavy=True)
        self.assertEqual(where([heavy])[heavy["id"]][0], "pve2-cpu")   # the fast CPU, never the hub's guest
        # a GPU job and a heavy CPU job are never on one physical host together
        running = {**self.job(6, gpu=True, vram_gb=6, heavy=True), "state": "running", "executor": "pve2-gpu",
                   "gpu_index": 0}
        self.assertEqual(where([running, heavy])[heavy["id"]][0], "pve1-gpu")   # pve2 has a GPU job; pve1-cpu is
        self.assertEqual(where([running, {**heavy, "ram_gb": 13}]), {})          # the hub's; past pve1-gpu's RAM
        got = where([heavy, self.job(12, heavy=True), self.job(13)])    # two heavy CPU jobs: never one host, and
        self.assertEqual(sorted(n for n, _ in got.values()), ["pve1-gpu", "pve2-cpu"])
        self.assertNotIn(self.job(13)["id"], got)                       # both hosts are exclusive
        # the guests on one host reserve no more RAM than it has, less what it keeps
        hog = {**self.job(7, ram_gb=24), "state": "running", "executor": "pve1-cpu"}
        self.assertEqual(where([hog, small])[small["id"]][0], "pve2-gpu")
        # a hot card, or one not heard from, gets nothing
        hot = {**live, "pve1-gpu": {"t": now, "gpus": [{"index": 0, "temp_c": 90}]}}
        self.assertEqual(where([small], hot)[small["id"]][0], "pve2-gpu")
        gone = {**live, "pve1-gpu": {"t": now - 600}}
        self.assertEqual(where([small], gone)[small["id"]][0], "pve2-gpu")
        # a check before training, whatever came first; a card's free memory is shared out, not given twice
        train, check = self.job(8, gpu=True, vram_gb=6), self.job(9, gpu=True, vram_gb=6, priority="check")
        got = where([train, check, self.job(10, gpu=True, vram_gb=6)])
        self.assertEqual(got[check["id"]][0], "pve1-gpu")
        self.assertEqual(got[train["id"]][0], "pve2-gpu")
        self.assertEqual(len(got), 2)                                   # one slot each: the third waits
        self.assertIn("no GPU of the cluster has 16 GB", compute.fits({**self.job(11, gpu=True, vram_gb=16)}, inv))

    def test_a_project_image_is_cached_by_its_inputs_and_runs_only_where_a_runtime_is(self):
        d = tmpdir(self)
        (d / "Dockerfile").write_text('FROM python:3.12\n# COPY notes.txt /\nCOPY --chown=1:1 req.txt \\\n'
                                      '  src/ /app/\nCOPY --from=build /x /y\nADD ["conf/*.toml", "/etc/"]\n')
        for rel, text in {"req.txt": "numpy", "src/a.py": "1", "conf/a.toml": "a", "notes.txt": "n", "x": "x"}.items():
            (d / rel).parent.mkdir(exist_ok=True)
            (d / rel).write_text(text)
        self.assertEqual(executor.copied((d / "Dockerfile").read_text()), ["req.txt", "src/", "conf/*.toml"])
        first = executor.context_hash(d, "Dockerfile")
        (d / "notes.txt").write_text("not copied")
        (d / "x").write_text("not from this context")
        self.assertEqual(executor.context_hash(d, "Dockerfile"), first)
        for rel in ("src/a.py", "conf/b.toml", "req.txt"):                 # a copied file, a new one a glob takes
            (d / rel).write_text("changed")
            self.assertNotEqual(executor.context_hash(d, "Dockerfile"), first, rel)
            first = executor.context_hash(d, "Dockerfile")
        ws = SimpleNamespace(cfg={"compute": {"dockerfile": "", "image": ""}})
        self.assertEqual(compute.container(ws, {"Dockerfile", "a.py"}), {"dockerfile": "Dockerfile"})
        self.assertEqual(compute.container(ws, {"a.py"}), {})
        inv, now = self.inv(), 1000
        live = {n: {"t": now} for n in NAMES.values()}
        boxed = self.job(1, container={"dockerfile": "Dockerfile"})
        self.assertEqual(compute.place({boxed["id"]: boxed}, inv, live, now), [])
        live["pve1-gpu"]["runtime"] = "podman version 5.4.2"
        self.assertEqual(compute.place({boxed["id"]: boxed}, inv, live, now), [(boxed["id"], "pve1-gpu", None)])


    def test_light_slots_host_exclusion_and_one_job_per_card(self):
        inv, now = self.inv(), 1000
        self.assertEqual(inv["executors"]["pve1-gpu"]["slots"], 1)  # six cores, no override
        self.assertEqual(inv["executors"]["pve2-cpu"]["slots"], 2)  # explicit override
        for ex in inv["executors"].values():
            ex["slots"] = 2
        live = {n: {"t": now} for n in NAMES.values()}
        def where(jobs):
            return compute.place({j["id"]: j for j in jobs}, inv, live, now)
        lights = [self.job(n, ram_gb=1) for n in range(1, 10)]
        got = where(lights)
        self.assertEqual([n for _, n, _ in got], ["pve2-cpu"] * 2 +
                         ["pve1-gpu", "pve2-gpu"] * 2 + ["pve1-cpu"] * 2)
        held = {**lights[0], "state": "placed", "executor": "pve2-gpu"}
        heavy = self.job(20, heavy=True)
        self.assertEqual(where([held, heavy])[0][1], "pve1-gpu")
        held = {**heavy, "state": "running", "executor": "pve2-cpu"}
        self.assertTrue(all(inv["executors"][n]["host"] != "pve2" for _, n, _ in where([held, *lights])))
        # a heavy job that light jobs hold up has its host kept: later light jobs go elsewhere, earlier ones do not
        busy = [{**self.job(n, ram_gb=1), "state": "running", "executor": e}
                for n, e in ((40, "pve2-cpu"), (41, "pve1-gpu"))]
        heavy, later, check = self.job(42, heavy=True), self.job(43, ram_gb=1), self.job(44, ram_gb=1, priority="check")
        got = {j: n for j, n, _ in where([*busy, heavy, later, check])}
        self.assertNotIn(heavy["id"], got)
        self.assertEqual(inv["executors"][got[check["id"]]]["host"], "pve2")     # before it in the queue: anywhere
        self.assertEqual(inv["executors"][got[later["id"]]]["host"], "pve1")     # after it: off pve2, kept for it
        second = self.job(45, heavy=True)                                        # one host is kept at a time
        got = {j: n for j, n, _ in where([*busy, heavy, second, later])}
        self.assertEqual(inv["executors"][got[later["id"]]]["host"], "pve1")
        busy[0]["state"] = "done"                                                # its host empties: it starts there
        self.assertEqual({j: n for j, n, _ in where([*busy, heavy, later])}[heavy["id"]], "pve2-cpu")
        gpu_jobs = [self.job(n, gpu=True, vram_gb=0) for n in range(30, 34)]
        self.assertEqual(len(where(gpu_jobs)), 2)  # even zero VRAM jobs reserve their card
        inv["executors"]["pve1-gpu"]["gpus"] *= 2
        self.assertEqual({(n, i) for _, n, i in where(gpu_jobs)},
                         {("pve1-gpu", 0), ("pve1-gpu", 1), ("pve2-gpu", 0)})


    def test_a_job_that_names_its_executor_goes_there_or_nowhere(self):
        inv, now = self.inv(), 1000
        live = {n: {"t": now} for n in NAMES.values()}
        where = lambda jobs: {j: n for j, n, _ in compute.place({x["id"]: x for x in jobs}, inv, live, now)}
        held = {**self.job(1, heavy=True), "state": "running", "executor": "pve2-cpu"}
        pinned, plain = self.job(2, heavy=True, host="pve2-cpu"), self.job(3, heavy=True)
        self.assertEqual(where([held, pinned]), {})                     # the fast CPU is busy: it waits
        self.assertEqual(where([held, pinned, plain]), {plain["id"]: "pve1-gpu"})   # without --host: as before
        held["state"] = "done"                                          # it frees up: there, never on pve1-gpu
        self.assertEqual(where([held, pinned, plain]), {pinned["id"]: "pve2-cpu", plain["id"]: "pve1-gpu"})
        light = self.job(4, host="pve1-gpu")                            # a light job's first choice is pve2-cpu
        self.assertEqual(where([light]), {light["id"]: "pve1-gpu"})
        self.assertEqual(where([{**self.job(5), "state": "running", "executor": "pve1-gpu"}, light]), {})
        busy, later = {**self.job(6, ram_gb=1), "state": "running", "executor": "pve2-gpu"}, self.job(7, ram_gb=1)
        got = where([busy, pinned, later])                              # only light jobs hold it up: its host kept
        self.assertNotIn(pinned["id"], got)
        self.assertEqual(inv["executors"][got[later["id"]]]["host"], "pve1")
        self.assertIn("no executor named 'pve9'", compute.fits(self.job(8, host="pve9"), inv))
        self.assertIn("hub's own guest", compute.fits(self.job(9, heavy=True, host="pve1-cpu"), inv))
        self.assertIn("has no GPU", compute.fits(self.job(10, gpu=True, vram_gb=4, host="pve2-cpu"), inv))
        self.assertEqual(compute.fastest(inv), "pve2-cpu")

class Cluster(unittest.TestCase):
    def cluster(self, names=("alice",), concurrent=False):
        """A hub with the four guests in its cluster.toml, and pve1-gpu's executor serving it."""
        t = BoardTeam(tmpdir(self), names=names)
        self.addCleanup(t.close)
        keys = {k: t.hub.issue("lab", name=n) for k, n in NAMES.items()}
        t.hub.ws.p("local", "cluster.toml").write_text(CLUSTER.format(**{k: v["agent"] for k, v in keys.items()}))
        if concurrent:
            path = t.hub.ws.p("local", "cluster.toml")
            path.write_text(path.read_text().replace('cpus = 6', 'cpus = 8'))
        t.hub.ws.write_json(t.hub.ws.p("cluster.json"), compute.published(t.hub.ws))    # as a hub does on start
        stop = threading.Event()
        self.addCleanup(stop.set)
        lines = []
        ex = executor.Executor(t.url, keys["gpu1"]["key"], tmpdir(self), wrap="sh -c {cmd}", out=lines.append)
        if concurrent:
            ex.wrap = None
            ex.tsp = shutil.which("tsp")
            ex.env["TS_SOCKET"] = str(ex.dir / "tsp.sock")
            print(f"Overlap executor uses: {ex.tsp or 'direct subprocesses'}", flush=True)
            if ex.tsp:
                import subprocess
                self.addCleanup(lambda: subprocess.run([ex.tsp, "-K"], env=ex.env, capture_output=True))
        worker = threading.Thread(target=ex.serve, kwargs={"stop": stop, "every": 0.2}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(stop.set)
        return t, lines

    def test_two_light_jobs_overlap_and_status_shows_slots(self):
        from hamstercule import cli
        t, lines = self.cluster(concurrent=True)
        broker = t.hub.compute
        source = tmpdir(self)
        # The first job cannot finish until the second starts: a serial executor fails this check.
        rendezvous = tmpdir(self)
        (source / "overlap.py").write_text(
            "import os, pathlib, time\n"
            f"root = pathlib.Path({str(rendezvous)!r})\n"
            "(root / os.environ['HAM_JOB']).touch()\n"
            "end = time.monotonic() + 10\n"
            "while len(list(root.iterdir())) < 2 and time.monotonic() < end: time.sleep(.05)\n"
            "assert len(list(root.iterdir())) == 2, 'jobs did not overlap'\n"
            "print('overlap confirmed', flush=True)\n"
            "time.sleep(1)\n")
        blob = t.nodes["alice"].put_blob(compute.tar_files(source, ["overlap.py"]))
        jobs = [broker.submit("alice", {"cmd": "python3 overlap.py", "tar": blob, "ram_gb": 1}) for _ in range(2)]
        deadline = time.monotonic() + 15
        while len(list(rendezvous.iterdir())) < 2 and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(len(list(rendezvous.iterdir())), 2, lines)
        status = broker.status()
        self.assertEqual((status["executors"]["pve1-gpu"]["slots"],
                          status["executors"]["pve1-gpu"]["slots_used"]), (2, 2))
        said = io.StringIO()
        def http(method, path):
            self.assertEqual(method, "GET")
            if path == "/v1/compute/status":
                return status
            self.assertTrue(path.startswith("/v1/compute/jobs/"), path)
            return broker.get(path.rsplit("/", 1)[1])
        with patch("hamstercule.node.find_node"), patch("hamstercule.node.Node") as node, contextlib.redirect_stdout(said):
            node.return_value.http.side_effect = http
            self.assertEqual(cli.cmd_compute(SimpleNamespace(C=None, action="status")), 0)
        self.assertIn("slots: 2/2 used", said.getvalue())
        for job in jobs:
            self.assertEqual(broker.wait(job["id"], 20)["exit"], 0, lines)
            self.assertIn(b"overlap confirmed", broker.log(job["id"]))
        self.assertEqual(broker.status()["executors"]["pve1-gpu"]["slots_used"], 0)

    def test_a_job_runs_on_an_executor_for_a_task_its_node_holds_and_its_files_come_back(self):
        t, lines = self.cluster()
        tid = t.post("train it")
        t.hub.cycle(now=t.clock)
        alice = t.nodes["alice"]
        (task,) = alice.next(1)["tasks"]
        wt = Path(task["worktree"])
        own = wt / ".hamstercule" / "board" / task["id"].split(".")[0] / "files"
        own.mkdir(parents=True, exist_ok=True)
        (own / "probe.txt").write_text("mine")                       # the task's own files go with the job
        (wt / "train.py").write_text("import os\nprint('epoch 1', os.environ['HAM_JOB'][:1])\n"
                                     f"print(open('.hamstercule/board/{task['id'].split('.')[0]}/files/probe.txt').read())\n"
                                     "open('model.txt', 'w').write('weights')\n"
                                     "os.makedirs('ckpt/sub'); open('ckpt/sub/best.pt', 'w').write('b')\n")
        said, dest = [], tmpdir(self) / "back"
        rc = alice.compute_run(task["id"], "python3 train.py", {"gpu": True, "vram_gb": 6, "outputs": [
            "model.txt", "ckpt", "nothing.txt"], "out": str(dest)}, out=said.append, poll=0.2)
        self.assertEqual(rc, 0, said)
        self.assertIn("epoch 1 J", "\n".join(said))                     # its output, as it ran
        self.assertIn("mine", "\n".join(said))
        self.assertTrue(any("on pve1-gpu" in s for s in said))
        self.assertTrue((dest / "model.txt").exists(), (said, lines, t.hub.compute.load()["jobs"]))
        self.assertEqual((dest / "model.txt").read_text(), "weights")
        self.assertEqual((dest / "ckpt" / "sub" / "best.pt").read_text(), "b")     # a folder: the files in it
        self.assertTrue(any("--output nothing.txt did not come back" in x for x in said), said)
        rc = alice.compute_run(task["id"], "exit 3", {}, out=said.append, poll=0.2)
        self.assertEqual(rc, 3)
        # only for a task it holds; and a job whose lease ends is stopped
        with self.assertRaisesRegex(HamError, "no lease"):
            alice.compute_run("T999.do", "true", {}, out=said.append)
        broker = t.hub.compute
        job = broker.submit("alice", {"cmd": "sleep 60", "tar": "0" * 64}, task=task["id"], lease="old")
        reply = broker.beat("pve2-cpu", {"running": []}, (), {task["id"]: "new"})
        self.assertEqual(broker.get(job["id"])["state"], "canceled")
        self.assertEqual(reply["start"], [])
        self.assertEqual(t.board()["items"][tid]["state"], "open")
        status = alice.http("GET", "/v1/compute/status")
        self.assertTrue(status["executors"]["pve1-gpu"]["online"])
        self.assertFalse(status["executors"]["pve2-gpu"]["online"])
        self.assertEqual(json.loads(json.dumps(status))["queued"], [])
        os.environ.pop("HAM_JOB", None)

    def test_a_takeover_names_the_ended_leases_finished_jobs_and_the_next_holder_fetches_their_outputs(self):
        from hamstercule import messages
        t, lines = self.cluster(names=("alice", "bob"))
        item = t.post("measure it")
        t.hub.cycle(now=t.clock)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        (task,) = alice.next(1)["tasks"]
        wt = Path(task["worktree"])
        (wt / "evaluate.py").write_text("open('eval.log', 'wb').write(bytes(range(256)) * 40 + b'score 7\\n')\n")
        said = []
        self.assertEqual(alice.compute_run(task["id"], "python3 evaluate.py", {"gpu": True, "vram_gb": 1, "outputs": ["eval.log"]},
                                           out=said.append, poll=0.2), 0, (said, lines))
        (job,) = t.hub.compute.kept(task["id"])
        sha = job["outputs"]["eval.log"]
        t.clock += 4 * 3600                                         # alice is gone: the lease runs to its end
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["tasks"][task["id"]]["state"], "open")
        (note,) = [m["text"] for m in messages.read(t.ws, item) if m["kind"] == "takeover"]
        for part in (job["id"], "`python3 evaluate.py`", "with exit 0", f"`eval.log` (blob {sha})",
                     "ham compute fetch JOB", "but with the outputs of its finished compute jobs"):
            self.assertIn(part, note)
        t.clock += 400
        (got,) = bob.next(1)["tasks"]
        self.assertEqual(got["id"], task["id"])
        self.assertIn(f"`eval.log` (blob {sha})", Path(got["prompt_file"]).read_text())
        self.assertEqual(bob.fetch_job(got["id"], job["id"], out=said.append), 1)
        back = Path(got["worktree"]) / "compute-out" / job["id"] / "eval.log"
        self.assertEqual(back.read_bytes(), bytes(range(256)) * 40 + b"score 7\n")     # byte for byte
        # a holder of another task cannot; nor can the node whose lease ended
        other = t.post("something else")
        t.hub.cycle(now=t.clock)
        (task2,) = alice.next(1)["tasks"]
        self.assertEqual(task2["id"], f"{other}.do")
        with self.assertRaisesRegex(HamError, f"not a job of {other}.do"):
            alice.fetch_job(task2["id"], job["id"], out=said.append)
        with self.assertRaisesRegex(HamError, "holds no lease"):
            alice.http("POST", f"/v1/compute/jobs/{job['id']}/fetch", {"task": task["id"], "lease": "old"})
        os.environ.pop("HAM_JOB", None)

    def test_a_job_whose_lease_ends_or_that_the_hub_forgot_is_killed_on_its_executor(self):
        t, lines = self.cluster()
        t.post("build it")
        t.hub.cycle(now=t.clock)
        alice, broker = t.nodes["alice"], t.hub.compute
        (task,) = alice.next(1)["tasks"]
        pids = tmpdir(self)
        # the job's shell and a child it started (a compiler, say) leave their pids, then wait
        cmd = f"sleep 120 & echo $! > {pids}/$HAM_JOB.kid; echo $$ > {pids}/$HAM_JOB.sh; wait"
        blob = alice.put_blob(compute.tar_files(pids, []))

        def alive(pid):
            try:
                return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
            except (OSError, IndexError):
                return False

        def started(jid):
            files = [pids / f"{jid}.{k}" for k in ("sh", "kid")]
            end = time.monotonic() + 30
            while time.monotonic() < end and not all(f.exists() and f.read_text().strip() for f in files):
                time.sleep(.05)
            got = [int(f.read_text()) for f in files]
            self.assertTrue(all(map(alive, got)), (got, lines))
            return got

        def killed(procs, within=15):
            end = time.monotonic() + within
            while time.monotonic() < end and any(map(alive, procs)):
                time.sleep(.05)
            return not any(map(alive, procs))

        # the task's lease ends (handed back): the job and what it started are killed on the executor
        a = broker.submit("alice", {"cmd": cmd, "tar": blob}, task=task["id"],
                          lease=alice.cfg["leases"][task["id"]]["lease"])["id"]
        procs = started(a)
        alice.release(task["id"], why="this node is stopping")
        t.hub.cycle(now=t.clock)
        self.assertTrue(killed(procs), (procs, lines, broker.get(a)))
        self.assertEqual(broker.get(a)["state"], "canceled")
        # a stop is said again at every beat while the executor still names the job
        self.assertIn(a, broker.beat("pve1-gpu", {"running": [a], "own": [a]})["stop"])
        # a running job the hub does not know (its record lost): killed at the executor's next beat
        b = broker.submit("alice", {"cmd": cmd, "tar": blob})["id"]
        procs = started(b)
        with t.hub.ws.lock():
            st = broker.load()
            del st["jobs"][b]
            broker.save(st)
        self.assertTrue(killed(procs), (procs, lines))
        self.assertIsNone(broker.get(b))
        # and a job the hub has running there that the executor no longer names failed, lost
        c = "J0000000000c0"
        with t.hub.ws.lock():
            st = broker.load()
            st["jobs"][c] = {**st["jobs"][a], "id": c, "state": "running", "executor": "pve2-cpu", "task": None,
                             "lease": None, "stopped": False}
            broker.save(st)
        for _ in range(compute.LOST_BEATS - 1):
            broker.beat("pve2-cpu", {"running": [], "own": []})
        self.assertEqual(broker.get(c)["state"], "running")         # a late beat is not enough
        broker.beat("pve2-cpu", {"running": [], "own": []})
        self.assertEqual(broker.get(c)["state"], "failed")
        self.assertIn("no longer runs it", broker.get(c)["error"])

    def test_a_folder_candidate_gets_the_score_on_the_cluster_that_it_gets_on_the_hub(self):
        from hamstercule import board, gate
        t, _ = self.cluster()
        ws, art = t.hub.ws, ".hamstercule/rounds/R001/P1/sol"
        at = ws.root / art
        (at / "sub" / "deep").mkdir(parents=True)
        (at / "empty").mkdir()
        (at / "a.txt").write_text("1")
        (at / "sub" / "deep" / "b.txt").write_text("41")
        # the sum of the numbers in the files, and 100 for each folder
        (ws.root / "sum.py").write_text("import pathlib, sys\nfs = list(pathlib.Path(sys.argv[1]).rglob('*'))\n"
                                        "print('score', sum(100 if f.is_dir() else int(f.read_text()) for f in fs))\n")
        sh(ws.root, "add", "sum.py")
        ws.cfg["eval"]["cmd"] = "python3 sum.py {artifact}"
        here = gate.run_eval(ws, art)
        self.assertEqual((here["score"], here.get("executor")), (342.0, None), here)
        ws.cfg["eval"]["compute"] = "gpu"
        away = gate.run_eval(ws, art)
        self.assertEqual((away["score"], away.get("executor")), (342.0, "pve1-gpu"), away)
        # a job that ended before the evaluator could run says nothing about the folder
        lost = {"ok": False, "exit": None, "tail": "", "log": "", "error": "OSError: [Errno 28] No space left on device"}
        with patch.object(board, "run_remote", return_value=lost), self.assertRaisesRegex(gate.NoVerdict, "No space"):
            gate.run_eval(ws, art)
        with patch.object(board, "run_remote", return_value={**lost, "timed_out": 9}):      # but it can hang
            self.assertIn("timed out after 9s", gate.run_eval(ws, art)["error"])

    def test_an_evaluator_that_reads_ham_artifact_gives_the_same_score_on_the_cluster(self):
        from hamstercule import gate
        t, _ = self.cluster()
        ws, slot = t.hub.ws, ".hamstercule/rounds/R001/P1"
        odd = f"{slot}/it's $(echo 9) & \"b\"; x"             # refused by run_eval, but quoted all the same
        for d in ("sol", odd.rsplit("/", 1)[1]):
            (ws.root / slot / d).mkdir(parents=True)
            (ws.root / slot / d / "n.txt").write_text("42")
        (ws.root / slot / "n.txt").write_text("7")
        (ws.root / f"{odd}.txt").write_text("8")
        (ws.root / "env.py").write_text(                      # the length: the value itself is the same, too
            "import os, pathlib\np = pathlib.Path(os.environ['HAM_ARTIFACT'])\n"
            "print('score', int((p / 'n.txt' if p.is_dir() else p).read_text()) + 1000 * len(str(p)))\n")
        sh(ws.root, "add", "env.py")
        cmd = ws.cfg["eval"]["cmd"] = 'test -e "$HAM_ARTIFACT" && python3 env.py'
        arts = {f"{slot}/n.txt": 7, f"{slot}/sol": 42}
        here = {a: gate.run_eval(ws, a) for a in arts}
        ws.cfg["eval"]["compute"] = "cpu-heavy"
        for a, n in arts.items():
            away = gate.run_eval(ws, a)
            self.assertEqual((here[a]["score"], here[a].get("executor")), (n + 1000.0 * len(a), None), here[a])
            self.assertEqual((away["score"], away.get("executor")), (here[a]["score"], "pve1-gpu"), away)
        for a, n in ((f"{odd}.txt", 8), (odd, 42)):
            got = t.hub.offload_eval(cmd, a)
            self.assertEqual((got["exit"], gate.parse_score(got["log"], ws.cfg["eval"])), (0, n + 1000.0 * len(a)), got)

    def test_a_folder_candidate_with_a_link_is_not_scored_and_the_hub_says_why(self):
        import fake_agent
        from hamstercule import board, hub as hubmod
        from test_team import Team
        t = Team(tmpdir(self), names=("alice",), rounds=1)
        self.addCleanup(t.close)
        t.play(until=lambda v: v["phase"] == "prove")
        t.hub.inline = False                                # as served: score() is called apart from the cycle
        for _ in range(10):
            for task in t.nodes["alice"].next(1)["tasks"]:
                fake_agent.act(task["prompt_file"][:-3] + ".json")
                self.assertTrue(t.nodes["alice"].submit(task["id"])["ok"])
            t.hub.cycle(now=t.clock)
        self.assertTrue(t.ws.state()["gates_due"])
        slot = lambda n: t.ws.p("rounds", "R001", f"P{n}")
        art = t.ws.read_json(slot(1) / "claim.json")["candidate"]["artifact"]
        (t.ws.root / art).unlink()
        (t.ws.root / art).mkdir()
        (t.ws.root / art / "x.json").symlink_to(t.ws.root / "base.json")
        ran = {"ok": True, "exit": 0, "tail": "score 1", "log": "score 1", "executor": "pve1-gpu"}
        with patch.object(board, "offloaded", return_value=True), \
                patch.object(board, "run_remote", return_value=ran) as remote:
            t.hub.score(t.clock)
        self.assertEqual(remote.call_count, 2)              # the other two candidates
        self.assertEqual([(slot(n) / "gate.json").exists() for n in (1, 2, 3)], [False, True, True])
        (said,) = t.events("score_infra")
        self.assertIn("holds a link or special file", hubmod.log_line(said))
        self.assertIn("nothing is held against the candidate", hubmod.log_line(said))

    def test_checks_evaluations_gpu_tasks_and_mcp_agents_use_the_cluster(self):
        from hamstercule import board, gate, mcp
        t, _ = self.cluster(names=("alice", "bob"))
        ws, main = t.hub.ws, sh(t.ws.root, "rev-parse", "ham/main")
        ws.cfg["board"]["checks"]["gpu"] = {"cmd": "python3 check.py", "compute": "gpu", "vram_gb": 4, "timeout": 120}
        res = board.run_check(t.hub, "gpu", main)
        self.assertEqual((res["ok"], res["executor"]), (True, "pve1-gpu"), res)
        ws.cfg["board"]["checks"]["bad"] = {"cmd": "echo broken; exit 1", "compute": "gpu", "timeout": 60}
        res = board.run_check(t.hub, "bad", main)
        self.assertFalse(res["ok"])
        self.assertIn("broken", res["tail"])
        ws.cfg["eval"]["compute"] = "gpu"                            # the evaluator too, on the cluster
        got = t.hub.offload_eval("python3 -c \"print('score', 7)\"", "calc.py")
        self.assertEqual((got["exit"], gate.parse_score(got["log"], ws.cfg["eval"])), (0, 7.0))
        # a task that needs a GPU goes first to the node that has one
        team = t.hub.team()
        team["members"]["bob"]["hardware"] = {"cpus": 8, "gpus": [{"name": "RTX 5070", "vram_gb": 12, "arch": ""}]}
        t.hub.save_team(team)
        g = t.post("train the model", compute="gpu")
        t.hub.cycle(now=t.clock)
        t.nodes["bob"].next(0)                                       # bob is around
        self.assertEqual(t.nodes["alice"].next(1)["tasks"], [])
        (task,) = t.nodes["bob"].next(1)["tasks"]
        self.assertEqual(task["id"], f"{g}.do")
        said = Path(task["prompt_file"]).read_text()
        self.assertIn("compute run --gpu", said)
        self.assertIn("No run happens on this machine", said)         # every agent runs its code on the cluster
        self.assertNotIn("really minor", said)
        # an agent at work gets a second task only when no idle agent is around for it
        x = t.post("tidy calc.py")
        t.hub.cycle(now=t.clock)
        self.assertEqual([k["id"] for k in t.nodes["bob"].next(2)["tasks"]], [f"{g}.do"])
        self.assertEqual([k["id"] for k in t.nodes["alice"].next(1)["tasks"]], [f"{x}.do"])
        # an agent with no clone, over MCP: a job on the commit its task started from
        job = mcp.tool_compute_run(t.hub, "bob", task["id"], "cat calc.py | head -1", gpu=True)["job"]
        t.hub.compute.wait(job, 60)
        said = mcp.tool_compute_job(t.hub, "bob", job)
        self.assertEqual((said["state"], said["exit"]), ("done", 0))
        self.assertIn("def add", said["output"])
        # the setup: keys for executors that have none, known by the inventory and not by the run; then the doctor
        path = ws.p("local", "cluster.toml")
        path.write_text(path.read_text() + '\n[executors.extra]\nhost = "pve2"\ncpus = 4\n')
        made = compute.give_keys(ws, out=lambda *a: None)
        self.assertEqual([n for n, _ in made], ["extra"])
        self.assertEqual(t.hub.token_member(made[0][1]), ("extra", None))
        self.assertNotIn("extra", t.hub.team()["members"])
        self.assertEqual(compute.give_keys(ws, out=lambda *a: None), [])
        said = compute.doctor(ws, t.hub.compute)
        self.assertIn(("OK", "pve1-gpu: online"), [(lv, ln.split(",")[0]) for lv, ln in said
                                                   if ln.startswith("pve1-gpu:")])
        self.assertTrue([1 for lv, ln in said if lv == "FAIL" and ln.startswith("pve2-gpu: not heard from")])
        from hamstercule import httpd
        page = httpd.status_html(t.hub)
        self.assertIn("Compute cluster", page)
        self.assertIn("RTX 3080", page)

    def test_a_full_disk_gets_no_job_and_a_job_that_found_none_waits_in_the_queue(self):
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        ws = t.hub.ws
        ws.p("local", "cluster.toml").write_text(LOW_DISK.format(**{k: k for k in NAMES}))
        broker = compute.Broker(ws)
        where = "/home/ham/.cache/hamstercule/executor"
        full = {"disk": {"path": where, "free_gb": 1.0, "total_gb": 40.0, "used_pct": 97.5}}
        roomy = {"disk": {"path": where, "free_gb": 30.0, "total_gb": 40.0, "used_pct": 25.0}}
        started = lambda name, seen, **kw: [j["id"] for j in broker.beat(name, seen, **kw)["start"]]
        submit = lambda: broker.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1})["id"]
        a = submit()
        self.assertEqual(started("pve2-cpu", full), [])           # the light job's first choice, but 1 GB free
        self.assertEqual(started("pve1-gpu", roomy), [a])         # so it goes to the other
        b = submit()                                              # only the full one has a slot: b waits
        self.assertEqual(started("pve2-cpu", full), [])
        self.assertEqual(broker.get(b)["state"], "queued")
        said = compute.doctor(ws, broker)
        self.assertIn(("WARN", "pve2-cpu: low disk: 1 GB free at " + where), [(lv, ln.split(", under")[0])
                                                                               for lv, ln in said])
        self.assertFalse([1 for lv, ln in said if lv == "WARN" and ln.startswith("pve1-gpu: low disk")])
        self.assertEqual(started("pve2-cpu", roomy), [b])         # it has space again: b starts there
        # b finds no space before it starts: back in the queue, and not given to that executor again meanwhile
        nospace = {"id": b, "exit": None, "nospace": True,
                   "error": f"OSError: [Errno 28] No space left on device: '{where}/ham-job-x'"}
        self.assertEqual(started("pve2-cpu", {"disk": {**roomy["disk"], "nospace": True}}, finished=[nospace]), [])
        got = broker.get(b)
        self.assertEqual((got["state"], got["executor"], got["requeued"]), ("queued", None, 1))
        self.assertIn("No space left", got["error"])
        self.assertEqual(started("pve2-cpu", roomy), [b])
        broker.beat("pve2-cpu", roomy, finished=[{"id": b, "exit": 0}])
        self.assertEqual((broker.get(b)["state"], broker.get(b)["error"]), ("done", ""))
        # an executor on older code says only the error: the same
        broker.beat("pve1-gpu", roomy, finished=[{"id": a, "exit": None, "error": nospace["error"]}])
        got = broker.get(a)                                       # back in the queue, and placed again at once
        self.assertEqual((got["state"], got["requeued"]), ("placed", 1))
        broker.beat(got["executor"], roomy, finished=[{"id": a, "exit": None, "error": "OSError: [Errno 5] I/O"}])
        self.assertEqual(broker.get(a)["state"], "failed")        # any other error fails as before
        # on the executor: a job that cannot unpack its files says so, and the next beats say the disk is full
        import errno
        ex = executor.Executor("http://127.0.0.1:9", "k", tmpdir(self), wrap="sh -c {cmd}", out=lambda *x: None)
        self.assertFalse((ex.disk() or {}).get("nospace"))
        ex.running["J000000000001"] = {"proc": None, "stopped": False, "hub": ex.hub}
        ex.http = lambda *a, **kw: b""
        with patch("hamstercule.compute.untar", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            ex.run({"id": "J000000000001", "tar": "0" * 64, "cmd": "true", "timeout": 10})
        (res,) = ex.finished[ex.hub]
        self.assertTrue(res["nospace"] and compute.nospace(res), res)
        self.assertTrue(ex.disk()["nospace"])
        self.assertIn("just now", compute.low_disk({"disk": ex.disk()}))

    def test_a_starting_executor_kills_the_jobs_a_dead_one_left_and_leaves_a_live_ones_alone(self):
        import signal
        import subprocess
        work, marks = tmpdir(self), tmpdir(self)
        # an executor in a process of its own runs one job (a shell and a child it started), then waits
        script = (
            "import sys, threading, time\n"
            "from hamstercule import compute, executor\n"
            "work, jid, marks = sys.argv[1:4]\n"
            "ex = executor.Executor('http://127.0.0.1:9', 'k', work, wrap='sh -c {cmd}', out=print)\n"
            "tar = compute.tar_files(marks, [])\n"
            "ex.http = lambda m, path, *a, **kw: tar if path.startswith('/v1/blob/') else {}\n"
            "ex.running[jid] = {'proc': None, 'stopped': False, 'hub': ex.hub}\n"
            "cmd = f'sleep 120 & echo $! > {marks}/{jid}.kid; echo $$ > {marks}/{jid}.sh; wait'\n"
            "threading.Thread(target=ex.run, args=({'id': jid, 'tar': '0' * 64, 'cmd': cmd, 'timeout': 300},),"
            " daemon=True).start()\n"
            "time.sleep(600)\n")
        env = {**os.environ, "PYTHONPATH": str(HERE.parent)}

        def end_pid(x):
            with contextlib.suppress(ProcessLookupError):       # it may end by itself after the look: its child was
                if executor.Executor.born(x):                   # ended just before
                    os.kill(x, signal.SIGKILL)

        def executor_with_a_job(jid):
            proc = subprocess.Popen([sys.executable, "-c", script, str(work), jid, str(marks)], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
            files = [marks / f"{jid}.{k}" for k in ("sh", "kid")]
            end = time.monotonic() + 30
            while time.monotonic() < end and not (all(f.exists() and f.read_text().strip() for f in files)
                                                  and (work / "jobs" / f"{jid}.json").exists()):
                time.sleep(.05)
            pids = [int(f.read_text()) for f in files]
            for x in pids:
                self.addCleanup(end_pid, x)
            return proc, pids

        def running(pids, within=0.0):
            end = time.monotonic() + within
            while time.monotonic() < end and not all(executor.Executor.born(x) is None for x in pids):
                time.sleep(.05)
            return [x for x in pids if executor.Executor.born(x) is not None]

        dead, left = executor_with_a_job("J0000000000d1")
        dead.kill()
        dead.wait()
        time.sleep(0.5)
        self.assertEqual(running(left), left)          # the executor died; its job runs on, untracked
        live, kept = executor_with_a_job("J0000000000l1")
        said = []
        new = executor.Executor("http://127.0.0.1:9", "k", work, wrap="sh -c {cmd}", out=said.append)
        stop = threading.Event()
        stop.set()
        new.serve(stop)                                # starting, before it takes any job
        self.assertEqual(running(left, within=10), [], said)
        self.assertTrue(any("J0000000000d1: killed process group" in x for x in said), said)
        self.assertFalse((work / "jobs" / "J0000000000d1.json").exists())
        # the live executor's job is left alone, and its record kept
        self.assertEqual(running(kept), kept, said)
        self.assertTrue((work / "jobs" / "J0000000000l1.json").exists())
        self.assertIsNone(live.poll())
        self.assertFalse(any("J0000000000l1" in x for x in said), said)

    def test_a_full_image_store_gets_no_job_and_a_beat_without_one_is_judged_as_before(self):
        roomy = {"path": "/home/ham/.cache/hamstercule/executor", "free_gb": 30.0, "total_gb": 40.0, "used_pct": 25.0}
        store = {"path": "/var/lib/containers/storage", "free_gb": 2.0, "total_gb": 100.0, "used_pct": 98.0}
        why = compute.low_disk({"disk": roomy, "image_disk": store}, {"min_free_gb": 5, "full_pct": 99.5})
        self.assertTrue(why.startswith("image storage: 2 GB free at /var/lib/containers/storage, under 5 GB"), why)
        self.assertIn("image storage: 98% full", compute.low_disk({"disk": roomy, "image_disk": store},
                                                                  {"min_free_gb": 1, "full_pct": 95}))
        self.assertEqual(compute.low_disk({"disk": roomy, "image_disk": {**store, "free_gb": 50.0, "used_pct": 50.0}}),
                         "")
        self.assertEqual(compute.low_disk({"disk": roomy}), "")                      # no image report: as before
        self.assertIn("1 GB free at", compute.low_disk({"disk": {**roomy, "free_gb": 1.0}}))
        # the broker: a full image store keeps the job off that executor, and the hub keeps the field
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        t.hub.ws.p("local", "cluster.toml").write_text(LOW_DISK.format(**{k: k for k in NAMES}))
        broker = compute.Broker(t.hub.ws)
        started = lambda name, seen: [j["id"] for j in broker.beat(name, seen)["start"]]
        a = broker.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1})["id"]
        self.assertEqual(started("pve2-cpu", {"disk": roomy, "image_disk": store}), [])
        self.assertTrue([1 for lv, ln in compute.doctor(t.hub.ws, broker)
                         if lv == "WARN" and ln.startswith("pve2-cpu: low disk: image storage: 2 GB free")])
        self.assertEqual(started("pve1-gpu", {"disk": roomy}), [a])
        # on the executor: a store on the work folder's own filesystem, or none the runtime names, is not reported
        ex = executor.Executor("http://127.0.0.1:9", "k", tmpdir(self), wrap="sh -c {cmd}", out=lambda *x: None)
        self.assertIsNone(ex.image_disk())                                          # no runtime
        ex.runtime, ex.store = "podman", str(ex.dir)
        self.assertIsNone(ex.image_disk())                                          # same filesystem
        ex.store = None
        with patch("subprocess.run", side_effect=OSError("no podman")):
            self.assertIsNone(ex.image_disk())                                      # the call fails
        ex.store = "/"
        with patch("os.stat", side_effect=lambda p: SimpleNamespace(st_dev=1 if str(p) == "/" else 2)):
            self.assertEqual(ex.image_disk()["path"], "/")                          # another filesystem: reported


ONE_HOST = """
[hosts.box]
ram_gb = 64

[executors.cpu]
host = "box"
min_free_gb = 0
key_sha256 = "{cpu}"
cpus = 16
slots = {slots}

[executors.gpu]
host = "box"
min_free_gb = 0
key_sha256 = "{gpu}"
cpus = 8
ram_gb = 8
slots = 2
gpus = [{{ name = "card", vram_gb = 12, arch = "sm_86", temp_limit_c = 83 }}]
"""
KEYS = {"cpu": "key-of-the-cpu-guest", "gpu": "key-of-the-gpu-guest"}


def one_host(d, slots=2) -> Path:
    """The machine's inventory (~/.config/hamstercule/cluster.toml): one physical host, a CPU and a GPU guest."""
    import hashlib
    path = d / "cluster.toml"
    path.write_text(ONE_HOST.format(slots=slots, **{k: hashlib.sha256(v.encode()).hexdigest()
                                                    for k, v in KEYS.items()}))
    return path


class SharedPlacement(unittest.TestCase):
    """The hubs of two runs on one machine place on one record (compute.Machine): its rules and the priority order
    hold across runs, and a run not heard from holds nobody up."""

    def test_a_job_that_names_an_executor_is_refused_or_fails_when_it_is_not_there(self):
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        ws = t.hub.ws
        ws.p("local", "cluster.toml").write_text(CLUSTER.format(**{k: k for k in NAMES}))
        clock = [10_000]
        broker = compute.Broker(ws, clock=lambda: clock[0])
        started = lambda name, **kw: [j["id"] for j in broker.beat(name, {}, **kw)["start"]]
        submit = lambda **kw: broker.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1, **kw})["id"]
        with self.assertRaisesRegex(HamError, "no executor named 'pve9-cpu'"):
            submit(heavy=True, host="pve9-cpu")
        clock[0] += compute.HOST_WAIT + 1                              # the host wait has passed since start
        with self.assertRaisesRegex(HamError, "pve2-cpu has not been heard from yet"):
            submit(heavy=True, host="pve2-cpu")
        for name in NAMES.values():
            started(name)
        first = submit(heavy=True)
        self.assertEqual(started("pve2-cpu"), [first])
        pinned, plain = submit(heavy=True, host="fastest"), submit(heavy=True)
        self.assertEqual(broker.get(pinned)["host"], "pve2-cpu")
        self.assertEqual(started("pve1-gpu"), [plain])
        self.assertEqual((broker.get(pinned)["state"], broker.get(pinned)["executor"]), ("queued", None))
        self.assertEqual(started("pve2-cpu", finished=[{"id": first, "exit": 0}]), [pinned])
        late = submit(heavy=True, host="pve2-cpu")                     # pve2-cpu busy, then silent for too long
        clock[0] += compute.HOST_WAIT + 1
        started("pve1-gpu")
        self.assertEqual(broker.get(late)["state"], "failed")
        self.assertIn("pve2-cpu, the executor it named, has not been heard from", broker.get(late)["error"])
        with self.assertRaisesRegex(HamError, "pve2-cpu has not been heard from for 5 minutes"):
            submit(heavy=True, host="pve2-cpu")

    def test_a_hub_that_just_started_queues_a_pinned_job_until_the_host_wait_has_passed_since_start(self):
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        ws = t.hub.ws
        ws.p("local", "cluster.toml").write_text(CLUSTER.format(**{k: k for k in NAMES}))
        clock = [10_000]
        broker = compute.Broker(ws, clock=lambda: clock[0])            # the hub restarted: no beat since
        submit = lambda **kw: broker.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1, **kw})["id"]
        clock[0] += compute.HOST_WAIT - 1
        job = submit(heavy=True, host="pve2-cpu")
        self.assertEqual(broker.get(job)["state"], "queued")
        self.assertEqual([j["id"] for j in broker.beat("pve2-cpu", {})["start"]], [job])
        with self.assertRaisesRegex(HamError, "no executor named 'pve9-cpu'"):
            submit(heavy=True, host="pve9-cpu")
        fresh = compute.Broker(ws, clock=lambda: clock[0])
        clock[0] += compute.HOST_WAIT + 1
        with self.assertRaisesRegex(HamError, "pve2-gpu has not been heard from yet"):
            fresh.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1, "heavy": True, "host": "pve2-gpu"})

    def test_a_long_host_wait_queues_pinned_jobs_through_an_outage_and_a_silent_executor_loses_its_jobs(self):
        from hamstercule import messages
        t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(t.close)
        ws = t.hub.ws
        ws.p("local", "cluster.toml").write_text(CLUSTER.format(**{k: k for k in NAMES}))
        clock = [10_000]
        broker = compute.Broker(ws, clock=lambda: clock[0])
        beat = lambda name, ran=(): [j["id"] for j in broker.beat(name, {"running": list(ran)})["start"]]
        submit = lambda **kw: broker.submit("alice", {"cmd": "true", "tar": "0" * 64, "ram_gb": 1, **kw})["id"]
        state = lambda jid: (broker.get(jid)["state"], broker.get(jid)["error"])

        def silent(seconds):                # only pve1-cpu beats, every 10 seconds
            for _ in range(seconds // 10 + 1):
                clock[0] += 10
                beat("pve1-cpu")

        def hush(*names):                   # placement.json goes by the machine's clock: silent there too
            machine = compute.Machine(compute.inventory_path(ws))
            rec = machine.load()
            for name in names:
                rec["executors"][name]["wall"] -= 3600
            machine.save(rec)

        for name in NAMES.values():
            beat(name)
        hush("pve1-gpu", "pve2-gpu")
        silent(600)                                                     # the default wait: refused, as before
        with self.assertRaisesRegex(compute.HostDown, "pve1-gpu has not been heard from for 10 minutes"):
            submit(heavy=True, host="pve1-gpu")
        ws.cfg["compute"]["host_wait_minutes"] = 60                     # a run with one heavy host
        pinned = submit(heavy=True, host="pve1-gpu")
        silent(600)
        self.assertEqual(state(pinned)[0], "queued")
        self.assertEqual(beat("pve1-gpu"), [pinned])                    # back: it runs there
        beat("pve1-gpu", ran=[pinned])
        self.assertEqual(state(pinned)[0], "running")
        ws.cfg["compute"]["host_wait_minutes"] = 5
        big = submit(gpu=True, vram_gb=11)                              # only pve2-gpu has the VRAM
        self.assertEqual(beat("pve2-gpu"), [big])
        hush("pve1-gpu", "pve2-gpu")
        silent(compute.HOST_WAIT - 60)                                  # both GPU guests silent
        self.assertEqual(state(pinned)[0], "running")                   # not yet: within the wait
        silent(120)
        self.assertEqual(state(pinned)[0], "failed")
        self.assertIn("executor pve1-gpu went silent", state(pinned)[1])
        self.assertEqual(state(big), ("queued", "back in the queue: executor pve2-gpu went silent before it "
                                                "started"))                     # never said it ran it
        self.assertEqual(broker.beat("pve1-gpu", {"running": [pinned], "own": [pinned]})["stop"], [pinned])
        self.assertEqual(beat("pve2-gpu"), [big])
        beat("pve2-gpu", ran=[big])
        clock[0] += 3600                                                # the hub heard nobody for an hour: its own
        beat("pve1-cpu")                                                # outage, so pve2-gpu's job is not lost
        self.assertEqual(state(big)[0], "running")
        silent(compute.HOST_WAIT + 10)                                  # counted from when it heard again
        self.assertEqual(state(big)[0], "failed")
        why = "pve1-gpu has not been heard from for 12 minutes: a job that names it would wait for it"
        for _ in range(2):                                              # said on the task's thread, once
            t.hub.refused_compute("T001.do", "alice", why)
        notes = [m for m in messages.read(ws, "T001") if m["kind"] == "compute_refused"]
        self.assertEqual(len(notes), 1)
        self.assertIn(why, notes[0]["text"])

    def test_rules_and_priority_hold_across_runs(self):
        path = one_host(tmpdir(self), slots=1)
        inv, machine, now = compute.read_inventory(path), compute.Machine(path), 1000
        job = lambda n, **kw: Placement.job(None, n, **kw)
        runs = {"A": {"jobs": {}, "executors": {}}, "B": {"jobs": {}, "executors": {}}}

        def turn(run, name, *add, ran=()):
            st = runs[run]
            st["jobs"].update({j["id"]: j for j in add})
            st["executors"][name] = {"t": now}
            got = machine.place(run, st, inv, name, set(ran), now)
            for jid, n, i in got:
                st["jobs"][jid].update(state="placed", executor=n, gpu_index=i)
            return [(jid, n) for jid, n, _ in got]

        heavy, gpu = job(1, heavy=True), job(2, gpu=True, vram_gb=4, priority="check")
        turn("A", "gpu")                                     # both guests heard from
        self.assertEqual(turn("A", "cpu", heavy), [(heavy["id"], "cpu")])
        self.assertEqual(turn("B", "gpu", gpu), [])          # run A's heavy CPU job has the host
        runs["A"]["jobs"][heavy["id"]]["state"] = "done"
        self.assertEqual(turn("A", "cpu"), [])
        self.assertEqual(turn("B", "gpu"), [(gpu["id"], "gpu")])
        # one CPU slot: run B's check goes before run A's training, though A's hub places and A's job came first
        old = job(3, state="running", executor="cpu")       # (10 GB: more than the GPU guest has)
        train, check = job(4, ram_gb=10), job(5, priority="check", ram_gb=10)
        turn("A", "cpu", old)
        self.assertEqual(turn("B", "cpu", check), [])        # the slot is taken
        runs["A"]["jobs"][old["id"]]["state"] = "done"
        self.assertEqual(turn("A", "cpu", train), [])        # placed for B, at A's turn
        self.assertEqual(turn("B", "gpu"), [(check["id"], "cpu")])
        self.assertEqual(turn("A", "cpu", ran=[check["id"]]), [])
        # run B's hub goes quiet: its queued jobs no longer hold A's back, the job it still runs does
        late = job(6, priority="check", ram_gb=10)
        runs["B"]["jobs"][check["id"]]["state"] = "running"
        turn("B", "gpu", late)
        rec = machine.load()
        rec["runs"]["B"]["wall"] -= 600
        machine.save(rec)
        self.assertEqual(turn("A", "cpu", ran=[check["id"]]), [])               # B's check still has the slot
        self.assertEqual(turn("A", "cpu", ran=[]), [(train["id"], "cpu")])      # it ended: A's turn, not B's
        self.assertNotIn(late["id"], json.dumps(machine.load()))


class Front:
    """One address for the hubs of several runs, as `tailscale serve` gives them: /<run>/... to that run's hub,
    and the index's /v1/compute/runs (hubs.py) at the root. A run whose hub is down answers 502."""

    def __init__(self, test, root):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import urllib.error
        import urllib.request
        from hamstercule import hubs
        self.targets = {}
        targets = self.targets

        class Handler(BaseHTTPRequestHandler):
            def go(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else None
                if self.path.split("?")[0] == "/v1/compute/runs":
                    auth = self.headers.get("Authorization", "")
                    got = hubs.index_runs(auth[7:] if auth.startswith("Bearer ") else "", root)
                    return self.answer(200 if got is not None else 401, json.dumps({"runs": got}).encode())
                name, _, rest = self.path.lstrip("/").partition("/")
                if name not in targets:
                    return self.answer(404, b"not found")
                req = urllib.request.Request(f"{targets[name]}/{rest}", data=body, method=self.command, headers={
                    k: self.headers[k] for k in ("Authorization", "Content-Type") if self.headers.get(k)})
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        code, data = r.status, r.read()
                except urllib.error.HTTPError as e:
                    code, data = e.code, e.read()
                except (urllib.error.URLError, OSError):
                    code, data = 502, b"bad gateway"
                self.answer(code, data)

            do_GET = do_POST = go

            def answer(self, code, data):
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


class SeveralRuns(unittest.TestCase):
    """Two runs hosted on one machine, each its own hub at /<run> of one address, and the cluster's executors
    serving both with their one key."""

    def setUp(self):
        self.machine = tmpdir(self)
        patcher = patch.object(compute, "HOME_INVENTORY", one_host(self.machine))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = tmpdir(self)                     # ~/ham-hub: one folder per run
        self.front = Front(self, self.root)
        self.teams = {}

    def run_here(self, name, person):
        t = BoardTeam(tmpdir(self), names=(person,))
        self.addCleanup(t.close)
        self.front.targets[name] = t.url
        (self.root / name).symlink_to(t.ws.root)            # now listed by the index
        self.teams[name] = (t, person)
        return t

    def executor(self, key, lines=None):
        lines, stop = [] if lines is None else lines, threading.Event()
        ex = executor.Executor(self.front.url, KEYS[key], tmpdir(self), wrap="sh -c {cmd}",
                               out=lambda line: lines.append(f"{key}: {line}"))
        ex.discover_every = 0.3
        worker = threading.Thread(target=ex.serve, kwargs={"stop": stop, "every": 0.2}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 10)
        self.addCleanup(stop.set)
        return lines

    def submit(self, run, cmd, **kw):
        t, person = self.teams[run]
        src = tmpdir(self)
        (src / "job.sh").write_text(cmd + "\n")
        blob = t.nodes[person].put_blob(compute.tar_files(src, ["job.sh"]))
        return t.hub.compute.submit(person, {"cmd": "sh job.sh", "tar": blob, "ram_gb": 1, **kw})["id"]

    def done(self, run, jid, lines, timeout=30):
        got = self.teams[run][0].hub.compute.wait(jid, timeout)
        self.assertEqual((got.get("state"), got.get("exit")), ("done", 0), (got, lines))
        return got

    def test_one_executor_runs_the_jobs_of_both_runs_and_a_down_hub_holds_nobody_up(self):
        a = self.run_here("runa", "alice")
        lines = self.executor("gpu")
        self.done("runa", self.submit("runa", "echo from a"), lines)
        b = self.run_here("runb", "bob")                    # a run added while the executor runs: taken up
        jobs = [("runa", self.submit("runa", "echo a again")), ("runb", self.submit("runb", "echo from b")),
                ("runb", self.submit("runb", "echo gpu b", gpu=True, vram_gb=2))]
        for run, jid in jobs:
            got = self.done(run, jid, lines)
            self.assertEqual(got["executor"], "gpu")
        self.assertIn(b"from b", b.hub.compute.log(jobs[1][1]))
        # run B's hub goes down: said once, and run A's jobs still run
        b.close()
        deadline = time.monotonic() + 10
        while not any("hub out of reach" in x for x in lines) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(sum("hub out of reach" in x for x in lines), 1, lines)
        for _ in range(2):
            self.done("runa", self.submit("runa", "echo while b is down"), lines)
        # run B is removed from the machine: dropped without a restart
        (self.root / "runb").unlink()
        deadline = time.monotonic() + 10
        while not any("no longer served" in x for x in lines) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(any("runb is no longer served" in x for x in lines), lines)
        self.assertIn(b"still here", a.hub.compute.log(self.done("runa", self.submit("runa", "echo still here"),
                                                                 lines)["id"]))

    def test_a_heavy_cpu_job_of_one_run_and_a_gpu_job_of_another_never_share_the_host(self):
        self.run_here("runa", "alice")
        self.run_here("runb", "bob")
        marks = tmpdir(self)
        lines = self.executor("cpu")
        self.executor("gpu", lines)                         # two guests of one host, each serving both runs
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(
                e["online"] for run in ("runa", "runb") for e in self.teams[run][0].hub.compute.status()["executors"].values()):
            time.sleep(0.1)
        step = (f"python3 -c \"import os, time; p = '{marks}/' + os.environ['HAM_JOB']; "
                "open(p + '.start', 'w').write(repr(time.time())); time.sleep(0.6); "
                "open(p + '.end', 'w').write(repr(time.time()))\"")
        heavy = [self.submit("runa", step, heavy=True) for _ in range(2)]
        gpu = [self.submit("runb", step, gpu=True, vram_gb=4) for _ in range(2)]
        for jid in heavy:                                   # on either guest: both are on the one host
            self.done("runa", jid, lines, 60)
        for jid in gpu:
            self.assertEqual(self.done("runb", jid, lines, 60)["executor"], "gpu")
        span = lambda j: (float((marks / f"{j}.start").read_text()), float((marks / f"{j}.end").read_text()))
        for h in heavy:
            for g in gpu:
                (h0, h1), (g0, g1) = span(h), span(g)
                self.assertTrue(h1 <= g0 or g1 <= h0, f"heavy {h} {span(h)} and GPU {g} {span(g)} overlapped")


class SelfUpdate(unittest.TestCase):
    """The run that develops Hamstercule: what lands on ham/main reaches the hub's own clone and an executor's,
    and new code that does not import, or ends before it has served, leaves the old code running."""

    def test_landed_work_reaches_the_hub_and_an_executor_and_a_failed_start_goes_back(self):
        from hamstercule import selfupdate
        d, quiet = tmpdir(self), (lambda *_: None)
        proj, tool, ex = d / "proj", d / "tool", d / "ex"
        (proj / "hamstercule").mkdir(parents=True)
        (proj / "bin").mkdir()
        (proj / "bin" / "ham").write_text("#!/bin/sh\n")
        (proj / "hamstercule" / "__init__.py").write_text("")
        (proj / "hamstercule" / "cli.py").write_text("def main(argv=None):\n    raise SystemExit(0)\n")
        sh(proj, "init", "-q")

        def land(text):
            (proj / "hamstercule" / "hub.py").write_text(text)
            sh(proj, "add", "-A")
            sh(proj, "commit", "-qm", text)
            sh(proj, "branch", "-f", "ham/main")
            return sh(proj, "rev-parse", "HEAD")
        old = land("X = 1\n")
        sh(d, "clone", "-q", str(proj), str(tool))
        sh(d, "clone", "-q", str(proj), str(ex))
        events = []
        hub = SimpleNamespace(root=proj, cfg=lambda k: True, ws=SimpleNamespace(
            p=lambda *a: d.joinpath("ws", *a), event=lambda *a, **kw: events.append(a)))
        head = lambda c: sh(c, "rev-parse", "HEAD")

        follow = selfupdate.Follow(hub, tool, out=quiet)
        self.assertEqual((follow.why_off, follow.offer), ("", old))
        self.assertIsNone(follow.poll())                    # ham/main is what it runs
        bad = land("X = (\n")
        self.assertIsNone(follow.poll())                    # does not import: not taken, and said
        self.assertEqual(head(tool), old)
        self.assertEqual(follow.status()["failed"]["commit"], bad)
        self.assertIn("does not import", follow.status()["failed"]["why"])
        self.assertEqual(events, [("self_update_failed",)])

        good = land("X = 2\n")
        self.assertEqual(follow.poll(), good)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                selfupdate.switch(follow.path, good, tool)
            self.assertEqual(head(tool), good)
            selfupdate.boot(follow.path, tool, out=quiet)         # the new process starts...
            self.assertTrue(selfupdate.starting(follow.path))
            with self.assertRaises(SystemExit):                 # ...ends before it served, and is started again
                selfupdate.boot(follow.path, tool, out=quiet)
        self.assertEqual(head(tool), old)                       # back on the old code, and the page says why
        self.assertEqual(selfupdate.read(follow.path)["failed"]["commit"], good)

        third = land("X = 3\n")
        follow = selfupdate.Follow(hub, tool, out=quiet)        # the old process again
        self.assertEqual(follow.poll(), third)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                selfupdate.switch(follow.path, third, tool)
            selfupdate.boot(follow.path, tool, out=quiet)
            follow = selfupdate.Follow(hub, tool, out=quiet)    # the new process serves a cycle: it stays
            self.assertEqual(follow.served(None), "")
            self.assertFalse(selfupdate.starting(follow.path))
            self.assertEqual((head(tool), follow.offer, follow.status()["failed"]), (third, third, None))

            keep = selfupdate.Keep(d / "exwork", ex, out=quiet)  # an executor on the old code fetches the hub's
            self.assertTrue(keep.wants(third))
            with self.assertRaises(SystemExit):
                keep.take(third, follow.bundle)
        self.assertEqual(head(ex), third)

    def test_unmovable_names_every_uncommitted_path_whole(self):
        from hamstercule import selfupdate
        d = tmpdir(self)
        (d / "hamstercule").mkdir()
        for f in ("gitio.py", "hub.py"):
            (d / "hamstercule" / f).write_text("X = 1\n")
        sh(d, "init", "-q")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "one")
        self.assertEqual(selfupdate.unmovable(d), "")
        (d / "hamstercule" / "gitio.py").write_text("X = 2\n")       # unstaged: the line starts " M"
        self.assertEqual(selfupdate.unmovable(d), f"{d} has uncommitted changes (hamstercule/gitio.py)")
        sh(d, "add", "hamstercule/gitio.py")                          # staged, then staged and changed again
        (d / "hamstercule" / "gitio.py").write_text("X = 3\n")
        (d / "hamstercule" / "hub.py").write_text("X = 2\n")
        self.assertEqual(selfupdate.unmovable(d),
                         f"{d} has uncommitted changes (hamstercule/gitio.py, hamstercule/hub.py)")


if __name__ == "__main__":
    unittest.main()
