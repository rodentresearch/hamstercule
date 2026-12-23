"""Isolated jobs on an executor (HAM_ISOLATED_JOBS): what its containers are given, and that nothing runs without one."""
import os
import shlex
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import compute, executor  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

FAKE = """#!/bin/sh
[ "$1" = --version ] && { echo fake 1; exit 0; }
echo "$*" >> "$0.calls"
case "$1" in
  image) [ -e "$0.built" ] && echo '[{"Id": "abc"}]' ;;
  build) [ ! -e "$0.broken" ] && : > "$0.built" ;;
  run) exit 9 ;;
esac
"""


class Isolation(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        self.wt, self.data = self.d / "job", self.d / "data"
        self.wt.mkdir()
        self.data.mkdir()
        (self.wt / "Dockerfile").write_text("FROM python:3.11\nRUN true\n")

    def executor(self, on="1", name="podman", **kw):
        rt = self.d / name
        rt.write_text(FAKE)
        rt.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("HAM_ISOLATED_JOBS", "DOCKER_HOST", "CONTAINER_HOST")}
        env.update({"HAM_ISOLATED_JOBS": on} if on is not None else {})
        kw = {"runtime": str(rt), **kw}
        with patch.dict(os.environ, env, clear=True):
            ex = executor.Executor("http://127.0.0.1:9", "k", self.d / "work", out=lambda *x: None, **kw)
        ex.tsp = None
        return ex

    def job(self, **kw):
        return {"id": "J1", "cmd": "echo hi", "container": {"dockerfile": "Dockerfile"}, "ram_gb": 2, "timeout": 30, **kw}

    def script(self, ex, **kw):
        return ex.in_container(self.job(**kw), self.wt, self.d, self.data)

    def run_args(self, script):
        return shlex.split(script.splitlines()[-1])

    def after(self, args, flag):
        return args[args.index(flag) + 1]

    def run_job(self, ex, **kw):
        """Run a job whose command would leave a file here; its result, and whether it did."""
        mark = self.d / "ran-raw"
        tar = compute.tar_files(self.wt, ["Dockerfile"])
        ex.running["J1"] = {"proc": None, "stopped": False, "hub": ex.hub}
        with patch.object(ex, "http", side_effect=lambda method, *a, **k: tar if method == "GET" else {}) as http:
            ex.run(self.job(cmd=f"touch {shlex.quote(str(mark))}", tar="0" * 64, **kw))
        return ex.finished[ex.hub][0], mark.exists(), http

    def test_default_is_unchanged(self):
        for off in (None, "", "0"):
            ex = self.executor(on=off)
            script = self.script(ex)
            args = self.run_args(script)
            self.assertEqual(self.after(args, "--network"), "host")
            self.assertIn("build --network host", script)
            self.assertIn(f"{self.data}:{self.data}", args)
            for flag in ("--cap-drop", "--memory", "--pids-limit", "--no-cache", "isolated-"):
                self.assertNotIn(flag, script)
            self.assertEqual(ex.line({"id": "J1", "cmd": "echo raw"}, self.wt, self.d)[-1].splitlines()[-1], "echo raw")

    def test_isolated_flags(self):
        for name in ("podman", "docker"):
            script = self.script(self.executor(name=name), cpus=0.5, pids=99)
            args = self.run_args(script)
            for flag, want in (("--network", "none"), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
                               ("--pids-limit", "99"), ("--cpus", "0.5"), ("--memory", "2048m"),
                               ("--memory-swap", "2048m")):
                self.assertEqual(self.after(args, flag), want, flag)
            self.assertIn(f"{self.data}:{self.data}:ro", args)
            self.assertIn("build --network none", script)
            self.assertIn("--no-cache", script)
            self.assertIn("--cpu-quota 50000", script)
            self.assertNotIn("--network host", script)

    def test_isolated_images_are_their_own(self):
        host, own = (self.run_args(self.script(self.executor(on=on)))[-4] for on in (None, "1"))
        self.assertTrue(own.startswith("ham-env:isolated-"))
        self.assertNotIn(host.split(":")[1], own)
        ex = self.executor()
        for ref in ("ham-env:abc", "localhost/ham-env:abc", "sha256:abc123", "abc123", "--privileged", "oci:/etc/x",
                    "docker://python"):
            with self.assertRaises(HamError, msg=ref):
                self.script(ex, container={"image": ref})
        for ref in ("python:3.11", "localhost:5000/a/b:1", "ghcr.io/a/b@sha256:" + "a" * 64):
            self.assertIn(ref, self.script(ex, container={"image": ref}))

    def test_limits(self):
        with patch("os.cpu_count", return_value=16):
            self.assertEqual(executor.limits({}), (executor.PIDS, 4, 4096))
            self.assertEqual(executor.limits({"heavy": True, "pids": 1e9, "ram_gb": 1}), (executor.PIDS_MAX, 16, 1024))
            self.assertEqual(executor.limits({"cpus": 99})[1], 16)
        for bad in ({"cpus": 0}, {"pids": -1}, {"ram_gb": "x"}, {"ram_gb": float("nan")}, {"cpus": float("inf")}):
            with self.assertRaises(HamError, msg=bad):
                executor.limits(bad)

    def test_dockerfiles_that_reach_the_network_are_refused(self):
        for bad in ("ADD http://x/y /y", "add a /b", "ONBUILD ADD a /b", "A\\\nDD a /b", "RUN --network=host true",
                    "RUN \\\n\n# c\n  --network=default true", "RUN --net\\\n# c\nwork=host true",
                    "RUN --network=none --security=insecure true", "RUN echo \\\\\nRUN true",
                    "RUN cat <<#E\nx \\\n#E\nRUN true", '{"syntax": "x/y"}', "# syntax=x/y\nFROM a", "# escape=`\nFROM a"):
            with self.assertRaises(HamError, msg=bad):
                executor.check_dockerfile(bad)
        executor.check_dockerfile("# a comment\nFROM a AS b\nCOPY . /src\nRUN --network=none make \\\n  && git add .\n"
                                  "RUN <<EOF\necho hi\nEOF\nCOPY --from=b /x /y\n")
        (self.wt / "Dockerfile.in").write_text("FROM a\n")
        with self.assertRaises(HamError):
            self.script(self.executor(), container={"dockerfile": "Dockerfile.in"})

    def test_data_that_shares_the_host_is_refused(self):
        ex = self.executor()
        for bad in ("/", "/run", "/var/run", "/etc", str(self.d), str(ex.dir)):
            with self.assertRaises(HamError, msg=bad):
                ex.isolate(self.job(), self.wt, Path(bad))
        link = self.d / "link"
        link.symlink_to("/run")
        with self.assertRaises(HamError):
            ex.isolate(self.job(), self.wt, link)
        ex.isolate(self.job(), self.wt, self.data)

    @unittest.skipUnless(Path("/proc/net/unix").exists(), "needs /proc/net/unix")
    def test_data_with_a_socket_is_refused(self):
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(self.data / "s"))
            with self.assertRaisesRegex(HamError, "socket"):
                executor.check_data(self.data, [])

    def test_no_runtime_no_start(self):
        for kw in ({"runtime": ""}, {"runtime": str(self.d / "missing")}, {"wrap": "sh -c {cmd}"}):
            with self.assertRaises(HamError, msg=kw):
                self.executor(**kw)
        self.executor(on=None, runtime="")

    def test_a_raw_job_is_refused_before_anything_is_fetched(self):
        for priority in ("check", "train"):
            res, raw, http = self.run_job(self.executor(), container={}, priority=priority)
            self.assertIn("HAM_ISOLATED_JOBS", res["error"])
            self.assertIsNone(res["exit"])
            self.assertFalse(raw)
            http.assert_not_called()
        ex = self.executor()
        ex.runtime = None
        self.assertFalse(self.run_job(ex)[1])
        with self.assertRaises(HamError):
            ex.line({"id": "J1", "cmd": "true"}, self.wt, self.d)

    def test_the_hub_cannot_name_the_data(self):
        self.assertIn("--data", self.run_job(self.executor(), data="/srv")[0]["error"])

    def test_a_job_runs_in_the_container_only(self):
        res, raw, _ = self.run_job(self.executor())
        self.assertEqual((res["exit"], raw), (9, False))
        self.assertIn("run --rm", (self.d / "podman.calls").read_text())

    def test_a_failed_build_runs_nothing(self):
        ex = self.executor()
        (self.d / "podman.broken").touch()
        res, raw, _ = self.run_job(ex)
        self.assertEqual((res["exit"], raw), (125, False))
        calls = (self.d / "podman.calls").read_text()
        self.assertIn("build --network none", calls)
        self.assertNotIn("run --rm", calls)

    BAD_LINKS = ("../escape", "/tmp/escape", "a/../../escape", "a/../b", "./a", "a//b", "a/", ".", "..", "", "a\0b", 7, None)

    def test_a_bad_link_is_refused_before_anything_is_touched(self):
        (self.d / "escape").mkdir()
        (self.data / "good").mkdir()
        for on in ("1", None):
            for bad in self.BAD_LINKS:
                ex = self.executor(on=on, data=self.data)
                before = sorted(self.d.rglob("*"))
                with self.subTest(on=on, bad=bad), patch.object(Path, "symlink_to") as link:
                    res, raw, http = self.run_job(ex, links=["good", bad])
                    self.assertIn("HamError", res["error"])
                    self.assertFalse(raw)
                    http.assert_not_called()
                    link.assert_not_called()
                    self.assertEqual(sorted(self.d.rglob("*")), before)
        ex = self.executor(data=self.data)
        self.assertIn("a list", self.run_job(ex, links="good")[0]["error"])

    def test_the_data_is_checked_before_any_link(self):
        ex = self.executor(data="/etc")
        with patch.object(Path, "symlink_to") as link:
            res, _, http = self.run_job(ex, links=["hostname"])
        self.assertIn("cannot mount", res["error"])
        http.assert_not_called()
        link.assert_not_called()

    def test_links_through_symlinks_that_lead_out_are_refused(self):
        ex, out = self.executor(data=self.data), self.d / "outside"
        out.mkdir()
        (out / "x").touch()
        (self.data / "good").mkdir()
        (self.data / "dir").mkdir()
        (self.data / "dir" / "x").touch()
        (self.data / "leak").symlink_to(out)
        (self.wt / "dir").symlink_to(out)
        for bad, why in (("leak", "data folder"), ("leak/x", "data folder"), ("dir/x", "job's folder"),
                         ("dir/new/y", "job's folder")):
            with self.subTest(bad=bad), self.assertRaisesRegex(HamError, why):
                ex.link_data(["good", bad], self.wt, self.data)
            self.assertFalse((self.wt / "good").exists())       # the good one before it was not made either
        self.assertEqual([p.name for p in out.iterdir()], ["x"])

    def test_good_links_are_made(self):
        ex = self.executor(data=self.data)
        (self.data / "sets" / "a").mkdir(parents=True)
        (self.data / "same").symlink_to(self.data / "sets")     # a link that stays inside
        (self.data / "Dockerfile").touch()
        ex.link_data(["sets/a", "same", "missing", "Dockerfile"], self.wt, self.data)
        self.assertEqual((self.wt / "sets" / "a").resolve(), self.data / "sets" / "a")
        self.assertTrue((self.wt / "same").is_symlink())
        self.assertFalse(os.path.lexists(self.wt / "missing"))
        self.assertFalse((self.wt / "Dockerfile").is_symlink())     # the job's own file stays
        ex.link_data(["sets"], self.wt, None)

    def test_the_hub_sends_only_links_that_stay_inside(self):
        def links(*names):
            ws = SimpleNamespace(cfg={"round": {"link": list(names)}})
            return compute.request({"cmd": "true", "tar": "0" * 64}, ws)["links"]
        self.assertEqual(links("data/", "./a/b", ".venv"), ["data", "a/b", ".venv"])
        for bad in ("../escape", "/tmp/escape", "a/../b", ".", "", "a\0b", 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(HamError, "link"):
                links(bad)

    def test_a_result_says_how_long_the_job_ran(self):
        self.assertEqual(self.run_job(self.executor())[0]["run_seconds"], 1)
        ex = self.executor(on=None)
        self.assertEqual(self.run_job(ex, container={}, timeout=30)[0]["run_seconds"], 1)
        self.assertNotIn("run_seconds", self.run_job(self.executor(), container={})[0])      # nothing ran

    def test_a_wait_in_the_machines_queue_is_not_time_it_ran(self):
        tsp = self.d / "tsp"
        tsp.write_text("#!/bin/sh\nsleep 2.5\nshift 4\nexec \"$@\"\n")
        tsp.chmod(0o755)
        ex = self.executor(on=None)
        ex.tsp = str(tsp)
        res, ran, _ = self.run_job(ex, container={})
        self.assertEqual((res["exit"], ran, res["run_seconds"]), (0, True, 1))


if __name__ == "__main__":
    unittest.main()
