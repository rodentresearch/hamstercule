"""`runner.require_wrap`: nothing of the run's runs on this machine outside a wrap, and no change without it."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import actions, board, compute, gate, node  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_rounds import make_repo  # noqa: E402

WRAP = "env WRAPPED=1 sh -c {cmd}"


class RequireWrap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = make_repo(tmp.name)
        self.ws.cfg["board"]["checks"] = {"t": "echo wrapped=$WRAPPED"}

    def require(self, wrap=""):
        self.ws.cfg["runner"].update(require_wrap=True, wrap=wrap)

    def hub(self, **kw):
        return SimpleNamespace(root=self.root, ws=self.ws, **kw)

    def commit(self):
        run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.root,
                                        check=True, capture_output=True, text=True).stdout.strip()
        run("init", "-q")
        run("add", "score.py")
        run("commit", "-q", "-m", "x")
        return run("rev-parse", "HEAD")

    def test_eval_is_refused_without_a_usable_wrap(self):
        for wrap in ("", "  ", "sh -c"):
            self.require(wrap)
            with self.subTest(wrap=wrap), mock.patch.object(gate.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(gate.NoVerdict, "require_wrap"):
                    gate.run_eval(self.ws, "base.json")
                popen.assert_not_called()

    def test_eval_runs_with_a_wrap_and_by_default(self):
        self.assertTrue(gate.run_eval(self.ws, "base.json")["ok"])
        self.require(WRAP)
        self.assertEqual(gate.run_eval(self.ws, "base.json", "echo score $WRAPPED")["score"], 1.0)

    def test_eval_sent_elsewhere_needs_no_wrap_but_a_private_one_does(self):
        self.require()
        self.ws.cfg["eval"]["heldout_cmd"] = "echo score 2"
        self.ws.offload = lambda cmd, artifact, private=False: None if private else {
            "exit": 0, "log": "score 5", "tail": "score 5", "executor": "GitHub Actions"}
        self.assertEqual(gate.run_eval(self.ws, "base.json")["score"], 5.0)
        with self.assertRaises(gate.NoVerdict):
            gate.run_eval(self.ws, "base.json", "echo score 2")

    def test_check_is_refused_as_no_verdict_on_the_change(self):
        self.require()
        with mock.patch.object(board.subprocess, "Popen") as popen:
            res = board.run_check(self.hub(), "t", "HEAD")
        popen.assert_not_called()
        self.assertIs(res["ok"], False)
        self.assertIn("require_wrap", res["tail"])
        self.assertEqual(board.infra(res), gate.NO_WRAP)

    def test_check_runs_with_a_wrap_and_by_default(self):
        sha = self.commit()
        res = board.run_check(self.hub(), "t", sha)
        self.assertEqual((res["ok"], res["tail"]), (True, "wrapped=\n"))
        self.require(WRAP)
        res = board.run_check(self.hub(), "t", sha)
        self.assertEqual((res["ok"], res["tail"]), (True, "wrapped=1\n"))

    def test_check_on_github_needs_no_wrap(self):
        self.require()
        with mock.patch.object(actions, "run", return_value={"ok": True, "exit": 0}) as run:
            res = board.run_check(self.hub(team=lambda: {"check_on": "github"}), "t", "HEAD")
        run.assert_called_once()
        self.assertTrue(res["ok"])

    def member(self):
        n = node.Node.__new__(node.Node)
        n.proj, n.dir, n.cfg = self.root, self.root / node.DIR, {}
        n.edit = lambda: contextlib.nullcontext(n.cfg)
        return n

    def setup(self, n, allow=None):
        said = []
        with mock.patch.dict(os.environ):
            os.environ.pop("HAM_ALLOW_SETUP", None)
            if allow is not None:
                os.environ["HAM_ALLOW_SETUP"] = allow
            return n.setup_here(self.ws, said.append), "\n".join(said)

    def test_setup_is_not_run_unless_allowed(self):
        self.ws.cfg["team"]["setup_cmd"] = "echo x >> ran"
        self.require(WRAP)
        n, ran = self.member(), self.root / "ran"
        for allow in (None, "0"):
            n.setup_refused = None
            ok, said = self.setup(n, allow)
            self.assertFalse(ok)
            self.assertIn("HAM_ALLOW_SETUP=1", said)
        self.assertEqual(self.setup(n), (False, ""))        # said once
        self.assertFalse(ran.exists())
        self.assertNotIn("setup_done", n.cfg)
        self.assertTrue(self.setup(n, "1")[0])
        self.assertTrue(self.setup(n)[0])                   # done: nothing left to refuse
        self.assertEqual(ran.read_text(), "x\n")

    def test_setup_runs_by_default(self):
        self.ws.cfg["team"]["setup_cmd"] = "echo x >> ran"
        self.assertTrue(self.setup(self.member())[0])
        self.assertTrue((self.root / "ran").exists())

    def test_join_goes_on_when_the_champion_cannot_be_scored_here(self):
        self.require()
        n, out = self.member(), io.StringIO()
        n.worktree = n.discard = lambda *a: None
        n.materialise = lambda *a: self.ws
        with mock.patch.object(node, "rev", return_value="0" * 40), contextlib.redirect_stdout(out):
            self.assertIsNone(n.score_here(self.ws, "base.json"))
        self.assertIn("require_wrap", out.getvalue())


CLUSTER = """
[executors.cpu]
cpus = 8
ram_gb = 16
[executors.gpu]
cpus = 8
ram_gb = 64
gpus = [{ name = "RTX", vram_gb = 12, arch = "sm_120" }]
"""
BOXED, RAW = {"runtime": "podman", "isolated": True}, {"runtime": "podman", "isolated": False}


class RequireWrapCompute(unittest.TestCase):
    """The jobs sent to executors, those queued before the run asked for isolation included."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = make_repo(tmp.name)
        self.ws.p("local").mkdir(exist_ok=True)
        self.ws.p("local", "cluster.toml").write_text(CLUSTER)
        self.ws.cfg["compute"] = {"image": "python:3.11"}
        self.now = 1000
        self.b = compute.Broker(self.ws, clock=lambda: self.now)

    def require(self):
        self.ws.cfg["runner"]["require_wrap"] = True
        self.b = compute.Broker(self.ws, clock=lambda: self.now)        # the hub, started again

    def send(self, **kw):
        return self.b.submit("alice", {"cmd": "true", "tar": "0" * 64, **kw})["id"]

    def beat(self, name, seen, **kw):
        return [j["id"] for j in self.b.beat(name, {**seen, **kw})["start"]]

    def get(self, jid):
        return self.b.load()["jobs"][jid]

    def register(self, **seen):
        for name, x in seen.items():
            self.beat(name, x)

    def test_a_job_queued_before_goes_only_to_an_isolated_executor(self):
        self.register(gpu=RAW)
        jid = self.send()
        self.require()
        self.assertEqual(self.beat("gpu", RAW), [])
        self.assertEqual((self.get(jid)["state"], self.get(jid)["isolated"]), ("queued", True))
        self.assertEqual(self.beat("cpu", BOXED), [jid])

    def test_by_default_it_goes_anywhere(self):
        self.register(gpu=RAW)
        jid = self.send()
        self.assertEqual(self.beat("gpu", RAW), [jid])

    def test_a_job_queued_before_with_no_container_fails(self):
        self.ws.cfg["compute"] = {}
        jid, other = self.send(), self.send()
        self.require()
        self.assertEqual(self.b.get(jid)["state"], "failed")        # said with no executor to beat, too
        self.assertEqual(self.beat("cpu", RAW), [])
        self.assertEqual(self.beat("gpu", BOXED), [])
        for x in (jid, other):
            self.assertEqual(self.get(x)["state"], "failed")
            self.assertIn("runner.require_wrap requires a container on an isolated executor", self.get(x)["error"])

    def placed_untold(self, jid):
        """The job placed on gpu at another executor's beat: gpu has not been handed it."""
        st = self.b.load()
        st["jobs"][jid].update(state="placed", executor="gpu", placed=self.now, told=False)
        self.b.save(st)

    def test_a_job_placed_before_is_not_handed_to_a_raw_executor(self):
        self.register(gpu=RAW)
        jid = self.send()
        self.placed_untold(jid)
        self.require()
        self.assertEqual(self.beat("gpu", RAW), [])
        j = self.get(jid)
        self.assertEqual((j["state"], j["executor"], j["requeued"]), ("queued", None, 1))
        self.assertEqual(self.beat("cpu", BOXED), [jid])

    def test_a_job_placed_before_with_no_container_fails(self):
        self.ws.cfg["compute"] = {}
        jid = self.send()
        self.placed_untold(jid)
        self.require()
        self.assertEqual(self.beat("gpu", RAW), [])
        self.assertEqual(self.get(jid)["state"], "failed")

    def test_a_raw_place_another_run_gave_it_is_not_taken(self):
        self.register(gpu=RAW)
        jid = self.send()
        machine = compute.Machine(compute.inventory_path(self.ws))
        rec = machine.load()
        rec["runs"][os.path.realpath(self.ws.root)] = {"wall": 0, "jobs": {
            jid: {**compute.slim(self.get(jid)), "state": "placed", "executor": "gpu"}}}
        machine.save(rec)
        self.require()
        self.assertEqual(self.beat("cpu", BOXED), [jid])

    def test_an_isolated_job_holds_no_raw_host_for_itself(self):
        inv = compute.inventory(self.ws)
        job = {"ram_gb": 4, "heavy": True, "container": True}
        kinds = {"cpu": {"light"}, "gpu": set()}
        go = lambda **kw: compute.reserve({**job, **kw}, inv["executors"], inv["hosts"], kinds,
                                          {"cpu": {**RAW, "t": 1000}}, 1000)
        self.assertEqual(go(), "cpu")
        self.assertIsNone(go(isolated=True))

    def test_a_job_is_taken_only_if_an_isolated_executor_can_run_it(self):
        self.require()
        with self.assertRaisesRegex(HamError, "no isolated executor .* has registered"):
            self.send()
        self.register(cpu=BOXED, gpu=RAW)
        self.send()
        self.send(host="cpu")
        for kw in ({"gpu": True}, {"gpu": True, "vram_gb": 8, "arch": "sm_120"}, {"ram_gb": 32}, {"host": "gpu"}):
            with self.subTest(kw=kw), self.assertRaisesRegex(HamError, "no isolated executor can take it"):
                self.send(**kw)
        self.assertEqual(len(self.b.load()["jobs"]), 2)
        self.register(gpu={"isolated": True})                       # isolated, with no runtime
        with self.assertRaises(HamError):
            self.send(gpu=True)
        self.register(gpu=BOXED)
        self.send(gpu=True, vram_gb=8, arch="sm_120", host="gpu", ram_gb=32)
        self.ws.cfg["runner"]["require_wrap"] = False
        self.register(gpu=RAW)
        self.send(gpu=True)


if __name__ == "__main__":
    unittest.main()
