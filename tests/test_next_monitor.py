"""Unit tests for the advisory event alerts in hamstercule/monitor.py."""
import contextlib
import copy
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import audits, cli, metrics, monitor, replay  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_rounds import make_repo  # noqa: E402

NOW = 100000


def ev(t, event, **kw):
    return {"t": t, "event": event, **kw}


def row(name, n, what):
    return {"kind": "activity", "source": name, "reason": f"{n} {what} in the last hour", "node": name, "count": n}


def job_run(job, by, exit_code, t=NOW - 60):
    return [ev(t, "compute_job", job=job, by=by, task="T1.do", gpu=0, heavy=False),
            ev(t, "compute_done", job=job, executor="x1", exit=exit_code)]


class AlertsTest(unittest.TestCase):
    def test_three_refusals_alert(self):
        events = [ev(NOW - 10 * i, "compute_refused", node="alice") for i in range(3)]
        self.assertEqual(monitor.alerts(events, NOW), [row("alice", 3, "compute_refused")])

    def test_two_refusals_quiet(self):
        events = [ev(NOW - 10 * i, "compute_refused", node="alice") for i in range(2)]
        self.assertEqual(monitor.alerts(events, NOW), [])

    def test_submitted_clears_refusals_for_its_node(self):
        events = [ev(NOW - 300, "compute_refused", node="alice"), ev(NOW - 200, "compute_refused", node="alice"),
                  ev(NOW - 150, "submitted", node="alice", task="T1.do", sha="0" * 40),
                  ev(NOW - 100, "compute_refused", node="alice"), ev(NOW - 50, "compute_refused", node="alice")]
        self.assertEqual(monitor.alerts(events, NOW), [])
        events.append(ev(NOW - 10, "compute_refused", node="alice"))
        self.assertEqual(monitor.alerts(events, NOW), [row("alice", 3, "compute_refused")])

    def test_submit_for_other_node_does_not_clear(self):
        events = [ev(NOW - 300, "lease_expired", node="bob"), ev(NOW - 200, "lease_expired", node="bob"),
                  ev(NOW - 150, "submitted", node="alice", task="T1.do"), ev(NOW - 100, "lease_expired", node="bob")]
        self.assertEqual(monitor.alerts(events, NOW), [row("bob", 3, "lease_expired")])

    def test_lease_expired_alert(self):
        events = [ev(NOW - 10 * i, "lease_expired", node="bob", task="T2.do", lapsed=True) for i in range(3)]
        self.assertEqual(monitor.alerts(events, NOW), [row("bob", 3, "lease_expired")])

    def test_only_the_last_hour_counts(self):
        old = [ev(NOW - 3601, "compute_refused", node="alice"), ev(NOW - 3700, "lease_expired", node="bob"),
               ev(NOW - 4000, "lease_expired", node="bob")]
        self.assertEqual(monitor.alerts(old, NOW), [])
        self.assertEqual(monitor.alerts(old + [ev(NOW - 3600, "lease_expired", node="bob")], NOW), [])
        self.assertEqual(monitor.alerts(old + [ev(NOW - 5, "lease_expired", node="bob")], NOW), [])

    def test_hub_is_ignored(self):
        events = [ev(NOW - 10, "compute_refused", node="hub"), ev(NOW - 10, "lease_expired", node="hub")] * 2
        events += job_run("J9", "hub", 1) * 3
        self.assertEqual(monitor.alerts(events, NOW), [])

    def test_compute_failures_by_member(self):
        events = job_run("J1", "carol", 1) + job_run("J2", "carol", 2) + job_run("J3", "carol", 127)
        self.assertEqual(monitor.alerts(events, NOW),
                         [row("carol", 3, "compute_job failed (nonzero compute_done exit)")])

    def test_missing_finish_and_zero_exit_are_not_failures(self):
        events = job_run("J1", "carol", 1) + job_run("J2", "carol", 1) + job_run("J3", "carol", 0)
        events.append(ev(NOW - 60, "compute_job", job="J4", by="carol", task="T1.do", gpu=0, heavy=False))
        self.assertEqual(monitor.alerts(events, NOW), [])

    def test_old_compute_failures_not_counted(self):
        events = job_run("J1", "carol", 1, NOW - 7000) + job_run("J2", "carol", 1, NOW - 8000) \
            + job_run("J3", "carol", 1, NOW - 9000)
        self.assertEqual(monitor.alerts(events, NOW), [])

    def test_future_and_malformed_rows_skipped(self):
        events = [ev(NOW + 1, "compute_refused", node="alice")] * 3
        events += [{"event": "compute_refused", "node": "alice"}, "junk", None, ev(NOW - 1, "lease_expired", node=["x"])]
        self.assertEqual(monitor.alerts(events, NOW), [])

    def test_times_that_are_no_time_are_skipped(self):
        for t in (float("nan"), float("inf"), float("-inf"), True, False):
            for now in (NOW, 1):                # at 1, True and False are within the hour
                with self.subTest(t=t, now=now):
                    bad = [ev(t, kind, node="alice") for kind in ("compute_refused", "lease_expired")] * 3
                    bad += [r for j in ("J1", "J2", "J3") for r in job_run(j, "carol", 1, t)]
                    self.assertEqual(monitor.alerts(bad, now), [])
                    good = [ev(now, "compute_refused", node="alice")] * 3
                    self.assertEqual(monitor.alerts(good + [ev(t, "submitted", node="alice")], now),
                                     [row("alice", 3, "compute_refused")])     # nor does it clear anything

    def test_finite_floats_and_huge_integers_are_times(self):
        self.assertEqual(monitor.alerts([ev(NOW - 0.5, "compute_refused", node="alice")] * 3, NOW),
                         [row("alice", 3, "compute_refused")])
        self.assertEqual(monitor.alerts([ev(10 ** 400, "compute_refused", node="alice")] * 3, NOW), [])

    def test_a_boolean_exit_is_not_a_failure(self):
        for code in (True, False):
            with self.subTest(exit=code):
                events = [r for j in ("J1", "J2", "J3") for r in job_run(j, "carol", code)]
                self.assertEqual(monitor.alerts(events, NOW), [])

    def test_malformed_submitted_rows_clear_nothing(self):
        events = [ev(NOW - 20, "compute_refused", node="alice")] * 3 + [ev(NOW - 20, "lease_expired", node="bob")] * 3
        for node in (["x"], {"a": 1}):
            with self.subTest(node=node):
                self.assertEqual(monitor.alerts(events + [ev(NOW - 10, "submitted", node=node)], NOW),
                                 [row("alice", 3, "compute_refused"), row("bob", 3, "lease_expired")])

    def test_deterministic_order_and_input_untouched(self):
        events = [ev(NOW - 10, "lease_expired", node="bob")] * 3 + [ev(NOW - 10, "compute_refused", node="alice")] * 3
        events += job_run("J1", "carol", 1) + job_run("J2", "carol", 1) + job_run("J3", "carol", 1)
        before = copy.deepcopy(events)
        first = monitor.alerts(events, NOW)
        self.assertEqual(first, monitor.alerts(events, NOW))
        self.assertEqual(events, before)
        self.assertEqual([r["source"] for r in first], ["alice", "bob", "carol"])


class CliTest(unittest.TestCase):
    """The alerts in `ham audits` and `ham metrics`, run through cli.main."""
    EVIL = "eve\x1b[31m\n\u202ex"
    SAFE = "eve\\x1b[31m\\x0a\\u202ex"
    HEAD = "Activity alerts (last hour):"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = make_repo(tmp.name)

    def ham(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(cli.main(["-C", str(self.ws.root), *argv]))
        return out.getvalue()

    def refuse(self, name, n=3, ago=10):
        for _ in range(n):
            self.ws.append_jsonl(self.ws.p("events.jsonl"), ev(int(time.time()) - ago, "compute_refused", node=name))

    def record(self, **kw):
        self.ws.append_jsonl(self.ws.p("record.jsonl"), {
            "round": 1, "slot": "P1", "status": "scored", "gate_ok": True, "gate_score": -38.0, **kw})

    def assertClean(self, text):
        self.assertEqual([c for c in text if c != "\n" and not c.isprintable()], [])

    def test_audits_without_rows(self):
        self.refuse("alice", 2)
        self.refuse("alice", 5, ago=2 * monitor.WINDOW)
        self.assertEqual(self.ham("audits"),
                         "no audits yet: no samples, deferred dead ends, signals, activity alerts or replays\n")
        self.assertEqual(json.loads(self.ham("audits", "--json")), [])

    def test_audits_lists_alerts_beside_the_other_rows(self):
        self.record(audit_sample=True, node="bob")
        self.record(slot="P2", investigate=True)
        self.ws.append_jsonl(self.ws.p("events.jsonl"), ev(1, "dead_end_deferred", source="R001/P2:1", reason="held"))
        self.ws.p("local").mkdir(exist_ok=True)
        self.ws.append_jsonl(self.ws.p("local", "audit-results.jsonl"),
                             {"source": "R001/P1", "status": "matched", "reason": "same", "rerun_score": -38.0})
        self.refuse("alice")
        with mock.patch("hamstercule.signals.report", return_value={"groups": [], "investigate": ["R001/P2"]}):
            plain, rows = self.ham("audits"), json.loads(self.ham("audits", "--json"))
        self.assertEqual([r["kind"] for r in rows], ["sample", "dead_end_deferred", "signal", "activity", "replay"])
        self.assertEqual(rows[3], row("alice", 3, "compute_refused"))
        lines = plain.splitlines()
        at = lines.index("activity alert for alice: 3 compute_refused in the last hour")
        self.assertEqual(lines[at + 1], "R001/P1 replay: same")       # one line: the node is not said twice
        self.assertIn("  node bob; gate_score -38.0", lines)

    def test_audits_skips_malformed_replay_rows(self):
        good = {"source": "R001/P1", "status": "matched", "reason": "same"}
        self.ws.p("local").mkdir(exist_ok=True)
        for r in (["x"], "junk", 7, None, True, good):
            self.ws.append_jsonl(self.ws.p("local", "audit-results.jsonl"), r)
        self.assertEqual(json.loads(self.ham("audits", "--json")), [{**good, "kind": "replay"}])
        self.assertEqual(self.ham("audits"), "R001/P1 replay: same\n  status matched\n")

    def test_audits_skips_records_that_name_no_attempt(self):
        good = {"round": 1, "slot": "P1", "audit_sample": True}
        bad = [["x"], "junk", 7, None, {}, {"round": 1}, {"slot": "P1"}, {**good, "round": "1"}, {**good, "round": True},
               {**good, "round": 1.5}, {**good, "slot": None}, {**good, "slot": ["P1"]}, {**good, "slot": ""}]
        self.assertEqual([r["source"] for r in audits.review_rows([*bad, good], [])], ["R001/P1"])
        for r in ({"slot": "P1", "audit_sample": True}, {**good, "round": "1"}):
            self.ws.append_jsonl(self.ws.p("record.jsonl"), r)
        self.record(audit_sample=True)
        self.assertEqual([r["source"] for r in json.loads(self.ham("audits", "--json"))], ["R001/P1"])

    def test_audits_escapes_names(self):
        self.refuse(self.EVIL)
        out = self.ham("audits")
        self.assertEqual(out, f"activity alert for {self.SAFE}: 3 compute_refused in the last hour\n")
        self.assertClean(out)
        self.assertEqual(json.loads(self.ham("audits", "--json")), [row(self.EVIL, 3, "compute_refused")])

    def test_audits_reads_the_events_once_and_changes_nothing(self):
        self.refuse("alice")
        files = [self.ws.p(n) for n in ("state.json", "record.jsonl", "events.jsonl")]
        before, read = [f.read_bytes() if f.exists() else None for f in files], []
        real = Workspace.read_jsonl

        def counted(path):
            read.append(Path(path).name)
            return real(path)
        with mock.patch.object(Workspace, "read_jsonl", staticmethod(counted)):
            self.ham("audits")
        self.assertEqual(read.count("events.jsonl"), 1)
        self.assertEqual([f.read_bytes() if f.exists() else None for f in files], before)

    def run_one(self, result, *argv):
        with mock.patch.object(replay, "blocked", return_value=""), \
                mock.patch.object(replay, "run_once", return_value=result) as ran:
            out = self.ham("audits", "--run-one", *argv)
        ran.assert_called_once()
        return out

    def test_run_one(self):
        self.refuse("alice")        # an alert is no part of a replay's answer
        got = {"source": "R001/P1", "status": "matched", "original_score": -38.0, "rerun_score": -38.0,
               "reason": "the scores differ by 0 (tolerance 0)", "fingerprint": "f" * 64, "t": 1}
        self.assertEqual(self.run_one(got), "R001/P1 replay matched: the scores differ by 0 (tolerance 0)\n"
                                            "  original_score -38.0; rerun_score -38.0\n")
        self.assertEqual(json.loads(self.run_one(got, "--json")), got)

    def test_run_one_without_a_score_and_with_control_characters(self):
        got = {"source": self.EVIL, "status": "inconclusive", "original_score": 0, "rerun_score": None,
               "reason": "no\x07\nscore"}
        out = self.run_one(got)
        self.assertEqual(out, f"{self.SAFE} replay inconclusive: no\\x07\\x0ascore\n"
                              "  original_score 0; rerun_score none\n")
        self.assertClean(out)
        self.assertEqual(json.loads(self.run_one(got, "--json")), got)

    def test_run_one_with_nothing_ready(self):
        self.assertEqual(self.run_one(None), "no replay ready within budget\n")
        self.assertIsNone(json.loads(self.run_one(None, "--json")))

    def test_metrics(self):
        self.assertNotIn(self.HEAD, self.ham("metrics"))
        self.assertEqual(json.loads(self.ham("metrics", "--json"))["activity"], [])
        self.refuse("alice")
        self.refuse(self.EVIL, 4)
        out = self.ham("metrics")
        self.assertIn(f"{self.HEAD}\n  alice: 3 compute_refused in the last hour\n"
                      f"  {self.SAFE}: 4 compute_refused in the last hour\n", out)
        self.assertClean(out)
        self.assertEqual(json.loads(self.ham("metrics", "--json"))["activity"],
                         [row("alice", 3, "compute_refused"), row(self.EVIL, 4, "compute_refused")])

    def test_metrics_reuses_the_events_it_has(self):
        with mock.patch.object(monitor, "alerts", return_value=[]) as alerts, \
                mock.patch.object(metrics, "newcomers", return_value={}) as other:
            metrics.compute(self.ws)
        alerts.assert_called_once()
        self.assertIs(alerts.call_args.args[0], other.call_args.args[0])
        self.assertIsInstance(alerts.call_args.args[1], int)


if __name__ == "__main__":
    unittest.main()
