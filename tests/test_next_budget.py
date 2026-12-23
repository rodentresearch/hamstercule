"""The compute budget of one node: seconds a UTC day and jobs at once, held when a job is sent."""
import contextlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import compute  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

DAY = 86400


class FakeWS:
    """What the broker needs of a workspace."""

    def __init__(self, root, **cfg):
        self.root, self.cfg = root, {"round": {"link": []}, "compute": cfg}
        self.p("local").mkdir(exist_ok=True)
        self.p("local", "cluster.toml").write_text("[executors.box]\ncpus = 4\n")

    def p(self, *a):
        return self.root.joinpath(*a)

    def lock(self):
        return contextlib.nullcontext()

    def read_json(self, path, default):
        return json.loads(path.read_text()) if path.exists() else default

    def write_json(self, path, obj):
        path.write_text(json.dumps(obj))

    def event(self, *a, **kw):
        pass


class Budget(unittest.TestCase):
    def broker(self, **cfg):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        self.now = 10 * DAY + 100
        self.ws = FakeWS(root, **cfg)
        return compute.Broker(self.ws, clock=lambda: self.now)

    def send(self, broker, by="alice", timeout=100, priority="train", **kw):
        return broker.submit(by, {"cmd": "true", "tar": "0" * 64, "timeout": timeout}, priority, **kw)["id"]

    def set(self, broker, jid, **kw):
        st = broker.load()
        st["jobs"][jid].update(kw)
        broker.save(st)

    def test_no_limit_by_default(self):
        b = self.broker()
        for _ in range(5):
            self.send(b, timeout=7 * DAY)
        self.assertEqual(b.usage("alice"), {"active": 5, "seconds": 35 * DAY})
        self.assertNotIn("spent", b.load())

    def test_jobs_at_once_across_leases_and_restarts(self):
        b = self.broker(node_jobs=2)
        first = self.send(b, task="T1", lease="a")
        self.send(b, task="T2", lease="b")
        b = compute.Broker(self.ws, clock=lambda: self.now)
        with self.assertRaisesRegex(HamError, "node_jobs"):
            self.send(b)
        self.assertEqual(len(b.load()["jobs"]), 2)
        self.send(b, by="bob")
        b.cancel(first, "alice")
        self.send(b)

    def test_a_live_job_reserves_its_timeout_and_an_ended_one_counts_what_it_ran(self):
        b = self.broker(node_seconds_per_day=150)
        jid = self.send(b)
        with self.assertRaisesRegex(HamError, "50s left of 150s"):
            self.send(b)
        self.set(b, jid, state="done", placed=self.now, started=self.now + 5, ended=self.now + 35)
        self.assertEqual(b.usage("alice"), {"active": 0, "seconds": 35})    # `started` is only when a beat named it
        self.set(b, jid, run_seconds=30)                    # what its executor measured
        self.assertEqual(b.usage("alice"), {"active": 0, "seconds": 30})
        self.set(b, jid, started=None, run_seconds=None)    # it ended before a beat named it
        self.assertEqual(b.usage("alice")["seconds"], 35)
        self.set(b, jid, ended=self.now + 9000)             # its executor went silent: never more than reserved
        self.assertEqual(b.usage("alice")["seconds"], 100)
        self.set(b, jid, state="canceled", placed=None)     # it never ran
        self.assertEqual(b.usage("alice")["seconds"], 0)

    def test_the_day_is_the_utc_day_a_job_was_sent(self):
        b = self.broker(node_seconds_per_day=100)
        self.send(b)
        self.now = 11 * DAY - 1
        with self.assertRaises(HamError):
            self.send(b)
        self.now += 1
        self.send(b)
        self.assertEqual(b.usage("alice"), {"active": 2, "seconds": 100})

    def test_only_the_hubs_checks_and_evaluations_are_exempt(self):
        b = self.broker(node_seconds_per_day=100, node_jobs=1)
        for priority in ("check", "eval", "check"):
            self.send(b, by="hub", priority=priority)
        self.assertEqual(b.usage("hub"), {"active": 0, "seconds": 0})
        for by, priority in (("alice", "check"), ("hub", "train")):
            self.send(b, by=by, priority=priority)
            with self.assertRaises(HamError):
                self.send(b, by=by, priority=priority)

    def test_a_job_no_longer_kept_still_counts_that_day(self):
        b = self.broker(node_seconds_per_day=150)
        jid = self.send(b)
        with patch.object(compute, "KEEP_JOBS", 0):
            self.set(b, jid, state="done", placed=self.now, started=self.now, ended=self.now + 80)
        self.assertEqual(b.load()["jobs"], {})
        self.assertEqual(b.usage("alice")["seconds"], 80)
        with self.assertRaisesRegex(HamError, "70s left"):
            self.send(b)
        self.now += DAY
        self.assertEqual(b.usage("alice")["seconds"], 0)

    def test_a_bad_limit_is_said(self):
        for bad in (-1, 1.5, True, "9"):
            with self.assertRaisesRegex(HamError, "whole numbers"):
                self.send(self.broker(node_jobs=bad))

    def test_a_job_first_seen_running_as_it_ends_is_charged(self):
        job = {"state": "done", "timeout": 100, "placed": 100, "started": 105, "ended": 105}
        self.assertEqual(compute.charged(job), 5)
        for said, want in ((3, 3), (4.2, 5), (0, 0), (9999, 100), (-1, 5), (float("nan"), 5), (float("inf"), 5),
                           (True, 5), ("3", 5)):
            self.assertEqual(compute.charged({**job, "run_seconds": said}), want, said)
        self.assertEqual(compute.charged({**job, "timeout": 2}), 2)

    def test_the_seconds_an_executor_reports_are_what_is_charged(self):
        b = self.broker(node_seconds_per_day=1000)
        for said, want in ((3, 3), (2.1, 3), (5000, 100), (None, 5), ("x", 5)):
            jid, before = self.send(b), b.usage("alice")["seconds"] - 100
            self.assertEqual([j["id"] for j in b.beat("box", {})["start"]], [jid])
            self.now += 5
            b.beat("box", {"running": [jid], "own": [jid]})
            b.beat("box", {"own": []}, [{"id": jid, "exit": 0, "run_seconds": said}])
            j = b.load()["jobs"][jid]
            self.assertEqual((j["state"], j["started"], j["ended"]), ("done", self.now, self.now))
            self.assertEqual(b.usage("alice")["seconds"] - before, want, said)


if __name__ == "__main__":
    unittest.main()
