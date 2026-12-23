"""A member's own limit on worker copies (`ham copy`): --copies, HAM_COPIES, "copies" in node.json, else board.copies."""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import cli, drive, node as nodemod, service  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402


class LocalCopies(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = unittest.mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HAM_COPIES", None)

    def node(self, name="a", **cfg):
        """A joined clone with no hub behind it."""
        proj = self.tmp / name
        (proj / ".ham-node").mkdir(parents=True)
        (proj / ".ham-node" / "node.json").write_text(json.dumps(
            {"name": name, "hub": "http://127.0.0.1:9999", "token": "t", "harness": "codex", **cfg}))
        (proj / ".ham-node" / "state" / ".hamstercule").mkdir(parents=True)
        (proj / ".ham-node" / "state" / ".hamstercule" / "config.toml").write_text("")
        n = nodemod.Node(proj)
        n.sync = n.materialise = n.setup_here = lambda *a, **k: None
        return n

    def kept(self, n):
        return json.loads((n.dir / "node.json").read_text())

    def ws(self, board=2):
        fake = self.tmp / "agent.py"
        fake.write_text("import json, os, subprocess, sys\n"
                        "p = subprocess.run([sys.executable, '-m', 'hamstercule', 'copy', '--prompt', 'part'], "
                        "capture_output=True, text=True) if 'HAM_COPY_SOCKET' in os.environ else None\n"
                        "print(json.dumps({'result': 'done', 'argv': sys.argv[1:], 'copy': p and p.stdout + p.stderr}))\n")
        os.environ["PYTHONPATH"] = str(HERE.parent)
        return SimpleNamespace(root=self.tmp, cfg={"board": {"copies": board}, "drive": {
            "task_timeout": 30, "stream": False, "codex": {"exe": [sys.executable, str(fake)]}}})

    def run_task(self, ws, **kw):
        task = {"id": "T1.do", "attempt": 1, "role": "worker", "prompt": "go",
                "difficulty": kw.pop("difficulty", "hard")}
        done = drive.run_task(ws, task, logs=self.tmp / "logs", h=drive.harness("codex"), **kw)
        return json.loads(done.log.read_text())

    def test_precedence(self):
        n = self.node(copies=5)
        os.environ["HAM_COPIES"] = "7"
        n.ready(False, copies=9)
        self.assertEqual(n.copies, 9)
        n.ready(False)
        self.assertEqual(n.copies, 7)
        os.environ["HAM_COPIES"] = " "
        n.ready(False)
        self.assertEqual(n.copies, 5)
        n = self.node("b")
        n.ready(False)
        self.assertIsNone(n.copies)
        for limit, want in ((None, 4), (0, 0), (9, 9)):
            pool = drive.WorkerCopies(self.ws(board=4), {}, None, None, time.time() + 9, limit=limit)
            self.addCleanup(pool.close)
            self.assertEqual(pool.limit, want)

    def test_wrong_values_are_refused(self):
        for bad in (-1, 33, True, 2.5, "x", "-1", "33", "1.5", [3]):
            with self.subTest(bad=bad), self.assertRaisesRegex(HamError, "from 0 to 32"):
                drive.own_copies({"copies": bad}, env={})
        for good in (0, 32):
            self.assertEqual(drive.own_copies({"copies": good}, env={}), good)
            self.assertEqual(drive.own_copies({}, env={"HAM_COPIES": str(good)}), good)
        os.environ["HAM_COPIES"] = "-3"
        with self.assertRaisesRegex(HamError, "HAM_COPIES"):
            self.node().ready(False)
        for bad in ("-1", "33", "many"):
            with self.subTest(flag=bad), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                cli.main(["agent", f"--copies={bad}"])
            self.assertIn("from 0 to 32", err.getvalue())

    def test_zero_turns_copies_off_and_the_run_is_the_default(self):
        self.assertIn("turned off here", self.run_task(self.ws(), copy_limit=0)["copy"])
        self.assertIn("done", self.run_task(self.ws())["copy"])
        self.assertIn("turned off here", self.run_task(self.ws(board=0))["copy"])

    def test_the_worker_is_told_its_number_on_a_medium_or_hard_task(self):
        for difficulty, limit, told in (("hard", 8, True), ("medium", 3, True), ("easy", 8, False), (None, 8, False),
                                        ("hard", 2, False), ("hard", None, False)):
            with self.subTest(difficulty=difficulty, limit=limit):
                said = " ".join(self.run_task(self.ws(), difficulty=difficulty, copy_limit=limit)["argv"])
                self.assertEqual(f"up to {limit} `ham copy` subagents" in said, told, said)
        said = " ".join(self.run_task(self.ws(), copies=False, copy_limit=8)["argv"])
        self.assertNotIn("subagents", said)             # a copy starts none

    def test_the_nodes_own_limit_reaches_its_agents_and_no_other_node(self):
        a, b, got = self.node("a"), self.node("b"), {}
        a.keep_copies(12)
        self.assertEqual(self.kept(a)["token"], "t")
        self.assertNotIn("copies", self.kept(b))
        for n in (a, b):
            n.ready(False)
            n.beat = lambda *x, **k: None
            n.watcher = n.refocuser = n.resumable = lambda *x, **k: None
            wt = n.dir / "wt" / "T1.do"
            (wt / ".hamstercule").mkdir(parents=True)
            (wt / ".hamstercule" / "config.toml").write_text("[board]\ncopies = 3\n")

            def ran(ws, t, n=n, **kw):
                got[n.proj.name] = (kw.get("copy_limit"), drive.board_copies(ws))
                raise HamError("enough")
            with unittest.mock.patch.object(drive, "run_task", ran), self.assertRaisesRegex(HamError, "enough"):
                n.headless({"id": "T1.do", "attempt": 1, "role": "worker", "worktree": str(wt), "lease": "l"})
        self.assertEqual(got, {"a": (12, 3), "b": (None, 3)})

    def background(self, n, *flags):
        with unittest.mock.patch.object(service, "start", lambda *a, **k: os.environ.get("HAM_COPIES", "unset")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["-C", str(n.proj), "agent", "--background", "--no-sandbox", *flags]) or 0, 0)
        return out.getvalue()

    def test_background_keeps_it_in_node_json(self):
        n = self.node()
        self.background(n)
        self.assertNotIn("copies", self.kept(n))
        os.environ["HAM_COPIES"] = "5"
        self.assertIn("unset", self.background(n, "--copies", "6"))     # what the process inherits cannot outrank it
        self.assertEqual(self.kept(n)["copies"], 6)
        (n.dir / "agent.env").write_text('HAM_PARALLEL="1"\nHAM_COPIES="4"\n')      # written anew by the start
        self.background(n)
        self.assertEqual(self.kept(n)["copies"], 4)

    def test_joining_again_keeps_it(self):
        path = self.node(copies=6).dir / "node.json"
        self.assertEqual(nodemod.copies_again(path), {"copies": 6})
        path.write_text('{"copies": 99}')
        self.assertEqual(nodemod.copies_again(path), {})


if __name__ == "__main__":
    unittest.main()
