"""Tests for sequential retry of failed tests in tests/run.py."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
RUN_PY = HERE / "run.py"
sys.path.insert(0, str(HERE))
import run as runner  # noqa: E402


PROBE_SOURCE = '''
import os, time, unittest
from pathlib import Path

STATE = Path(os.environ["PROBE_STATE"])


def bump(name):
    p = STATE / name
    n = int(p.read_text()) if p.exists() else 0
    n += 1
    p.write_text(str(n))
    return n


def mark(name, tag):
    with open(STATE / f"{name}.log", "a") as f:
        f.write(f"{tag} {time.monotonic():.6f}\\n")


class Probe(unittest.TestCase):
    def test_flaky(self):
        n = bump("flaky")
        mark("flaky", f"start-{n}")
        if n == 1:
            raise AssertionError("first flaky boom")
        mark("flaky", f"pass-{n}")

    def test_always_fail(self):
        n = bump("always_fail")
        raise AssertionError(f"fail attempt {n}")

    def test_fail_1(self):
        bump("fail_1")
        raise AssertionError("fail_1 boom")

    def test_fail_2(self):
        bump("fail_2")
        raise AssertionError("fail_2 boom")

    def test_fail_3(self):
        bump("fail_3")
        raise AssertionError("fail_3 boom")

    def test_fail_4(self):
        bump("fail_4")
        raise AssertionError("fail_4 boom")

    def test_slow_pass(self):
        mark("slow_pass", "start")
        time.sleep(0.25)
        mark("slow_pass", "end")

    def test_hang(self):
        bump("hang")
        time.sleep(30)
'''


class RunRetry(unittest.TestCase):
    def _run_cli(self, state, *args):
        mod = Path(state) / "_retry_probe_mod.py"
        if not mod.exists():
            mod.write_text(PROBE_SOURCE)
        env = dict(os.environ)
        env["PROBE_STATE"] = str(state)
        env["PYTHONPATH"] = str(state) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run(
            [sys.executable, str(RUN_PY), *args],
            capture_output=True, text=True, env=env, timeout=60,
        )

    def _count(self, state, name):
        p = Path(state) / name
        return int(p.read_text()) if p.exists() else 0

    def test_flaky_passes_on_solo_retry(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._run_cli(d, "-j", "2", "_retry_probe_mod.Probe.test_flaky",
                              "_retry_probe_mod.Probe.test_slow_pass")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self._count(d, "flaky"), 2)
            self.assertIn("FLAKY", p.stdout)
            self.assertIn("first flaky boom", p.stdout)
            self.assertIn("FLAKY (1): _retry_probe_mod.Probe.test_flaky", p.stdout)
            self.assertTrue(p.stdout.rstrip().endswith("OK"), p.stdout)
            # Retry started only after the parallel test finished.
            flaky_log = dict(line.split() for line in (Path(d) / "flaky.log").read_text().splitlines())
            slow_log = dict(line.split() for line in (Path(d) / "slow_pass.log").read_text().splitlines())
            self.assertGreaterEqual(float(flaky_log["start-2"]), float(slow_log["end"]))

    def test_failing_twice_fails_and_shows_both_errors(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._run_cli(d, "_retry_probe_mod.Probe.test_always_fail")
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertEqual(self._count(d, "always_fail"), 2)
            self.assertIn("fail attempt 1", p.stdout)
            self.assertIn("fail attempt 2", p.stdout)
            self.assertIn("---- retry errors", p.stdout)
            self.assertTrue(p.stdout.rstrip().endswith("FAILED (1)"), p.stdout)

    def test_four_failures_do_not_retry(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._run_cli(
                d, "-j", "4",
                "_retry_probe_mod.Probe.test_fail_1",
                "_retry_probe_mod.Probe.test_fail_2",
                "_retry_probe_mod.Probe.test_fail_3",
                "_retry_probe_mod.Probe.test_fail_4",
            )
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            for i in range(1, 5):
                self.assertEqual(self._count(d, f"fail_{i}"), 1)
            self.assertNotIn("retrying", p.stdout)
            self.assertTrue(p.stdout.rstrip().endswith("FAILED (4)"), p.stdout)

    def test_no_retry_flag_disables_retry(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._run_cli(d, "--no-retry", "_retry_probe_mod.Probe.test_flaky")
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertEqual(self._count(d, "flaky"), 1)
            self.assertNotIn("FLAKY", p.stdout)
            self.assertTrue(p.stdout.rstrip().endswith("FAILED (1)"), p.stdout)

    def test_timeout_not_retried_but_other_failure_is(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._run_cli(
                d, "-j", "2", "--timeout", "2.0",
                "_retry_probe_mod.Probe.test_hang",
                "_retry_probe_mod.Probe.test_flaky",
            )
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertEqual(self._count(d, "hang"), 1)
            self.assertEqual(self._count(d, "flaky"), 2)
            self.assertIn("FLAKY (1): _retry_probe_mod.Probe.test_flaky", p.stdout)
            self.assertIn("timed out", p.stdout)
            self.assertTrue(p.stdout.rstrip().endswith("FAILED (1)"), p.stdout)

    def test_retry_budget_limits_retries(self):
        with tempfile.TemporaryDirectory() as d:
            mod = Path(d) / "_retry_probe_mod.py"
            mod.write_text(PROBE_SOURCE)
            calls = []
            now = [100.0]

            def fake_run(cmd, **kw):
                name = cmd[-1]
                calls.append((name, kw.get("timeout")))
                if len(calls) <= 2:
                    return subprocess.CompletedProcess(cmd, 1, "", f"first error for {name}")
                # Retry of first failed test consumes the remaining budget and times out.
                now[0] += kw["timeout"] + 0.1
                raise subprocess.TimeoutExpired(cmd, kw["timeout"], output="", stderr="partial retry")

            buf = io.StringIO()
            saved_path = list(sys.path)
            sys.modules.pop("_retry_probe_mod", None)
            sys.path.insert(0, d)
            try:
                with (mock.patch.dict(os.environ, {"PROBE_STATE": d}),
                      mock.patch.object(runner, "RETRY_BUDGET", 5.0),
                      mock.patch.object(runner, "RETRY_DEADLINE", 580.0),
                      mock.patch.object(runner.time, "time", side_effect=lambda: now[0]),
                      mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                      mock.patch.object(sys, "argv", [
                          "run.py", "-j", "1",
                          "_retry_probe_mod.Probe.test_fail_1",
                          "_retry_probe_mod.Probe.test_fail_2",
                      ]),
                      contextlib.redirect_stdout(buf)):
                    rc = runner.main()
            finally:
                sys.path[:] = saved_path
                sys.modules.pop("_retry_probe_mod", None)
            out = buf.getvalue()
            self.assertEqual(rc, 1, out)
            self.assertEqual([c[0] for c in calls], [
                "_retry_probe_mod.Probe.test_fail_1",
                "_retry_probe_mod.Probe.test_fail_2",
                "_retry_probe_mod.Probe.test_fail_1",
            ])
            self.assertLessEqual(calls[2][1], 5.0)
            self.assertIn("did not fit in retry budget", out)
            self.assertIn("not retried: retry time budget exhausted", out)
            self.assertTrue(out.rstrip().endswith("FAILED (2)"), out)

    def test_past_suite_deadline_skips_all_retries(self):
        with tempfile.TemporaryDirectory() as d:
            mod = Path(d) / "_retry_probe_mod.py"
            mod.write_text(PROBE_SOURCE)
            buf = io.StringIO()
            pp = d + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
            with mock.patch.dict(os.environ, {"PROBE_STATE": d, "PYTHONPATH": pp}):
                saved_path = list(sys.path)
                sys.modules.pop("_retry_probe_mod", None)
                sys.path.insert(0, d)
                try:
                    with (mock.patch.object(runner, "RETRY_DEADLINE", 0),
                          mock.patch.object(sys, "argv", [
                              "run.py", "-j", "1",
                              "_retry_probe_mod.Probe.test_flaky",
                          ]),
                          contextlib.redirect_stdout(buf)):
                        rc = runner.main()
                finally:
                    sys.path[:] = saved_path
                    sys.modules.pop("_retry_probe_mod", None)
            out = buf.getvalue()
            self.assertEqual(rc, 1, out)
            self.assertEqual(self._count(d, "flaky"), 1)
            self.assertIn("retry budget exhausted", out)
            self.assertTrue(out.rstrip().endswith("FAILED (1)"), out)


if __name__ == "__main__":
    unittest.main()
