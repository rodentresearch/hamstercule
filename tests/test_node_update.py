"""Standing worker nodes follow the hub's code: self-update on a clone several node processes share, the hub's code
offer and node records, the node client's drain and restart, prompt localization and stale-node gating."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import selfupdate  # noqa: E402
from test_team import sh  # noqa: E402


# ==== 1. selfupdate core ====


QUIET = (lambda *_: None)


def tmpdir(test) -> Path:
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def hamstercule_project(d: Path):
    """A small project that is Hamstercule (hamstercule/hub.py and bin/ham), and `land(text)`, which commits a new
    hub.py onto it and ham/main and gives the commit."""
    proj = d / "proj"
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
    return proj, land


class SharedClone(unittest.TestCase):
    """Several node processes run from one code clone: they never move it under each other, a process that finds it
    moved already says so, and a rollback that did not happen is said rather than hidden."""

    def setUp(self):
        self.d = d = tmpdir(self)
        self.proj, self.land = hamstercule_project(d)
        self.c1 = self.land("X = 1\n")
        self.code = d / "code"
        sh(d, "clone", "-q", str(self.proj), str(self.code))

    def head(self):
        return sh(self.code, "rev-parse", "HEAD")

    def fetch(self):
        f = self.d / "hub.bundle"
        sh(self.proj, "bundle", "create", str(f), "HEAD")
        return f.read_bytes()

    def test_the_joined_project_clone_or_a_dirty_one_is_never_moved(self):
        c2 = self.land("X = 2\n")
        keep = selfupdate.Keep(self.d / "w", self.code, out=QUIET, proj=self.code)
        self.assertFalse(keep.wants(c2))
        self.assertIn("is the joined project clone itself", keep.report()["unmovable"])
        self.assertIn("is the joined project clone itself", keep.take(c2, self.fetch))
        self.assertEqual(self.head(), self.c1)

        keep = selfupdate.Keep(self.d / "w", self.code, out=QUIET)
        self.assertIsNone(keep.report()["unmovable"])
        self.assertTrue(keep.wants(c2))
        (self.code / "hamstercule" / "hub.py").write_text("X = 9\n")      # a tracked file, changed by hand
        self.assertIn("uncommitted changes", keep.report()["unmovable"])
        self.assertFalse(keep.wants(c2))

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_running_task_holds_off_the_exclusive_lock(self):
        active = selfupdate.Active(self.code)
        active.acquire()
        active.acquire()                                                 # idempotent
        self.assertIsNone(selfupdate.try_exclusive_active(self.code))
        active.release()
        active.release()
        fd = selfupdate.try_exclusive_active(self.code)
        self.assertIsNotNone(fd)
        self.assertIsNone(selfupdate.try_exclusive_active(self.code))    # held exclusively: nobody else gets it
        selfupdate.release_exclusive(fd)
        fd = selfupdate.try_exclusive_active(self.code)
        self.assertIsNotNone(fd)
        os.close(fd)
        with selfupdate.clone_lock(self.code):                           # not a git clone: nothing to lock
            pass
        self.assertIsNone(selfupdate.git_common(self.d))
        os.close(selfupdate.try_exclusive_active(self.d))

    def test_a_sibling_finds_the_clone_moved_and_a_rollback_it_cannot_make_is_said(self):
        c2 = self.land("X = 2\n")
        first = selfupdate.Keep(self.d / "w1", self.code, out=QUIET)
        second = selfupdate.Keep(self.d / "w2", self.code, out=QUIET)
        self.assertEqual((first.commit, second.commit), (self.c1, self.c1))
        self.assertTrue(first.wants(c2) and second.wants(c2))
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                first.take(c2, self.fetch)
            self.assertEqual(self.head(), c2)
            m1 = selfupdate.read(first.path)
            self.assertEqual((m1["phase"], m1["from"], m1["to"], m1["moved_head"]), ("switching", self.c1, c2, True))
            with self.assertRaises(SystemExit):
                second.take(c2, self.fetch)                              # HEAD is at c2 already: nothing merged
        self.assertEqual(self.head(), c2)
        m2 = selfupdate.read(second.path)
        self.assertEqual((m2["phase"], m2["from"], m2["to"], m2["moved_head"]), ("switching", self.c1, c2, False))
        self.assertEqual(selfupdate.read(first.path), m1)

        # the second one's new code fails while starting: it did not move the clone, so it does not move it back
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            selfupdate.back(second.path, "boom", self.code, out=QUIET)
        self.assertEqual(self.head(), c2)
        failed = selfupdate.read(second.path)["failed"]
        self.assertTrue(failed["rollback_failed"])
        self.assertEqual(failed["commit"], c2)
        self.assertIn("boom (rollback failed:", failed["why"])

        # the first one's reset fails: said, not restarted, and shown although c2 is the commit it runs
        real = selfupdate.git_rc

        def no_reset(d, *args, **kw):
            return (1, "", "nope") if args[:1] == ("reset",) else real(d, *args, **kw)
        with patch.object(selfupdate, "git_rc", no_reset), \
                patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            selfupdate.back(first.path, "boom", self.code, out=QUIET)
        self.assertEqual(self.head(), c2)
        again = selfupdate.Keep(self.d / "w1", self.code, out=QUIET)     # the process, still on c2
        self.assertEqual(again.commit, c2)
        shown = again.report()["failed"]
        self.assertEqual((shown["commit"], shown["rollback_failed"]), (c2, True))
        self.assertIn("nope", shown["why"])

        # a marker from before moved_head (the hub, an executor) still rolls back
        selfupdate.write(first.path, {"phase": "starting", "from": self.c1, "to": c2})
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                selfupdate.back(first.path, "boom", self.code, out=QUIET)
        self.assertEqual(self.head(), self.c1)
        self.assertNotIn("rollback_failed", selfupdate.read(first.path)["failed"])

    def test_a_hub_of_another_run_joins_a_moved_clone_once_ok_and_a_failed_start_runs_the_old_commit_copied(self):
        other = self.d / "other"                                          # a run whose project is not Hamstercule
        other.mkdir()
        (other / "a.txt").write_text("a\n")
        sh(other, "init", "-q")
        sh(other, "add", "-A")
        sh(other, "commit", "-qm", "a")
        hub = SimpleNamespace(root=other, cfg=lambda k: True, ws=SimpleNamespace(
            p=lambda *a: self.d.joinpath("wsb", *a), event=lambda *a, **kw: None))
        b = selfupdate.Follow(hub, self.code, out=QUIET)
        self.assertEqual((b.commit, b.why_off, b.offer), (self.c1, "the run's project is not Hamstercule", None))
        self.assertIsNone(b.poll())

        def moved_by_another(c, state):
            sh(self.code, "fetch", "-q", str(self.proj), "ham/main")
            sh(self.code, "merge", "-q", "--ff-only", c)
            with selfupdate.clone_lock(self.code):
                selfupdate._put_commit(self.code, c, state)
        c2 = self.land("X = 2\n")
        moved_by_another(c2, "trying")
        self.assertIsNone(b.poll())                                       # still starting where it was moved
        with selfupdate.clone_lock(self.code):
            selfupdate._put_commit(self.code, c2, "ok")
        self.assertEqual((b.poll(), b.status()["ready"]), (c2, c2))
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                b.move(c2)
        where = self.d / "wsb" / "local" / "code"
        m = selfupdate.read(b.path)
        self.assertEqual((m["phase"], m["from"], m["to"], m["moved_head"], m["copy"]),
                         ("switching", self.c1, c2, False, str(where)))
        selfupdate.boot(b.path, self.code, out=QUIET)                    # the new process starts, and ends before
        with patch.object(selfupdate.os, "execve", side_effect=SystemExit("execve")) as ex:     # it served
            with self.assertRaises(SystemExit):
                selfupdate.boot(b.path, self.code, out=QUIET)
        env = ex.call_args[0][2]
        copy = where / self.c1[:12]
        self.assertEqual(env["PYTHONPATH"].split(os.pathsep)[0], str(copy))
        self.assertEqual(env[selfupdate.COPY], f"{self.code.resolve()}\n{self.c1}")
        self.assertEqual((copy / "hamstercule" / "hub.py").read_text(), "X = 1\n")
        self.assertEqual(self.head(), c2)                                 # the clone stays where it was put
        self.assertEqual(selfupdate.commit_state(self.code, c2)["state"], "ok")
        failed = selfupdate.read(b.path)["failed"]
        self.assertEqual(failed["commit"], c2)
        self.assertNotIn("rollback_failed", failed)

        # the process run from the copy: it runs c1, leaves c2 (failed here), and follows the next good commit
        with patch.multiple(selfupdate, _COPIED=(self.code.resolve(), self.c1), HERE=self.code.resolve()):
            b = selfupdate.Follow(hub, self.code, out=QUIET)
            self.assertEqual(b.commit, self.c1)
            self.assertIsNone(b.poll())
            c3 = self.land("X = 3\n")
            moved_by_another(c3, "ok")
            self.assertEqual(b.poll(), c3)
            self.assertEqual(selfupdate.status(SimpleNamespace(follow=b))["ready"], c3)

    def test_shared_commit_state_stops_siblings_from_retrying_a_broken_commit(self):
        c2 = self.land("X = 2\n")
        lines = []
        first = selfupdate.Keep(self.d / "w1", self.code, out=QUIET)
        second = selfupdate.Keep(self.d / "w2", self.code, out=lines.append)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                first.take(c2, self.fetch)
            self.assertEqual(selfupdate.commit_state(self.code, c2)["state"], "trying")
            with self.assertRaises(SystemExit):
                selfupdate.back(first.path, "boom", self.code, out=QUIET)
        self.assertEqual(self.head(), self.c1)
        st = selfupdate.commit_state(self.code, c2)
        self.assertEqual((st["state"], st["why"]), ("failed", "boom"))
        self.assertFalse(second.wants(c2))
        self.assertEqual(second.report()["failed"]["commit"], c2)
        self.assertEqual(len(lines), 1)
        self.assertFalse(second.wants(c2))
        self.assertEqual(len(lines), 1)
        why = selfupdate.switch(second.path, c2, self.code, running=self.c1)
        self.assertIn("broken", why)
        self.assertIn("boom", why)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(selfupdate.read(second.path)["phase"], "ok")

    def test_healthy_marks_commit_ok_in_shared_state(self):
        c2 = self.land("X = 2\n")
        first = selfupdate.Keep(self.d / "w1", self.code, out=QUIET)
        second = selfupdate.Keep(self.d / "w2", self.code, out=QUIET)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                first.take(c2, self.fetch)
            selfupdate.boot(first.path, self.code, out=QUIET)
            selfupdate.healthy(first.path, self.code)
            self.assertEqual(selfupdate.commit_state(self.code, c2)["state"], "ok")
            with self.assertRaises(SystemExit):
                second.take(c2, self.fetch)
            self.assertEqual(selfupdate.commit_state(self.code, c2)["state"], "ok")

    def test_trial_failure_shares_failed_state_but_fetch_error_does_not(self):
        from hamstercule.ws import HamError
        c2 = self.land("X = 2\n")
        keep = selfupdate.Keep(self.d / "w1", self.code, out=QUIET)
        why = keep.take(c2, lambda: (_ for _ in ()).throw(HamError("offline")))
        self.assertIn("offline", why)
        self.assertIsNone(selfupdate.commit_state(self.code, c2))
        keep2 = selfupdate.Keep(self.d / "w2", self.code, out=QUIET)
        with patch.object(selfupdate, "trial", return_value="it does not import"):
            why = keep2.take(c2, self.fetch)
        self.assertEqual(why, "it does not import")
        st = selfupdate.commit_state(self.code, c2)
        self.assertEqual((st["state"], st["why"]), ("failed", "it does not import"))

    def test_put_commit_keeps_at_most_20_newest_commits(self):
        import json
        t = [1000]
        with patch.object(selfupdate.time, "time", side_effect=lambda: (t.__setitem__(0, t[0] + 1), t[0])[1]):
            with selfupdate.clone_lock(self.code):
                for i in range(25):
                    selfupdate._put_commit(self.code, f"{i:040x}", "ok", f"c{i}")
        raw = json.loads((selfupdate.git_common(self.code) / selfupdate.COMMITS).read_text())
        self.assertEqual(len(raw), 20)
        for i in range(5):
            self.assertIsNone(selfupdate.commit_state(self.code, f"{i:040x}"))
        for i in range(5, 25):
            self.assertEqual(selfupdate.commit_state(self.code, f"{i:040x}")["state"], "ok")

    def test_the_hub_bundle_is_a_file_and_a_failed_rollback_shows_on_its_status(self):
        hub = SimpleNamespace(root=self.proj, cfg=lambda k: True, ws=SimpleNamespace(
            p=lambda *a: self.d.joinpath("ws", *a), event=lambda *a, **kw: None))
        follow = selfupdate.Follow(hub, self.code, out=QUIET)
        self.assertEqual(follow.offer, self.c1)
        f = follow.bundle_path()
        self.assertTrue(f.is_file())
        self.assertEqual(follow.bundle(), f.read_bytes())
        self.assertEqual(follow.bundle_path(), f)

        selfupdate.write(follow.path, {"phase": "ok", "failed": {"commit": self.c1, "why": "x"}})
        self.assertIsNone(follow.status()["failed"])                     # the commit it runs: history
        selfupdate.write(follow.path, {"phase": "ok", "failed": {"commit": self.c1, "why": "x",
                                                                  "rollback_failed": True}})
        self.assertTrue(follow.status()["failed"]["rollback_failed"])


class SiblingHubs(unittest.TestCase):
    """Two hubs run from one clone of Hamstercule: A, on the run that develops it, moves the clone when work lands;
    B, a hub of another run, restarts onto it within a few clock ticks, says so on its status page, and its leases
    stand."""

    def test_a_hub_of_another_run_restarts_onto_the_clone_another_hub_moved_and_keeps_its_lease(self):
        from test_team import Team, stop
        d = tmpdir(self)
        src, tool = HERE.parent, d / "tool"                    # the clone both hubs import from
        for part in ("hamstercule", "bin", "deploy", "skills"):
            if (src / part).is_dir():
                shutil.copytree(src / part, tool / part, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (tool / ".gitignore").write_text("__pycache__/\n")
        sh(tool, "init", "-q")
        sh(tool, "add", "-A")
        sh(tool, "commit", "-qm", "c1")
        c1 = sh(tool, "rev-parse", "HEAD")
        proj_a = d / "a"                                        # A's run: Hamstercule, one commit landed on ham/main
        sh(d, "clone", "-q", str(tool), str(proj_a))
        (proj_a / "hamstercule" / "t178_landed.py").write_text("LANDED = True\n")
        sh(proj_a, "add", "-A")
        sh(proj_a, "commit", "-qm", "landed")
        sh(proj_a, "branch", "-f", "ham/main")
        c2 = sh(proj_a, "rev-parse", "HEAD")

        (d / "b").mkdir()                                       # B's run, with a task leased to alice
        t = Team(d / "b", names=(), rounds=1)
        self.addCleanup(t.close)
        t.clock = int(time.time())                              # B serves on the real clock: invite on it too, or
        t.add("alice")                                          # alice's token has run out at the fake clock's time
        t.play(until=lambda v: v["phase"] == "prove")
        alice = t.nodes["alice"]
        got = alice.next(1)["tasks"]
        self.assertTrue(got)
        tid = got[0]["id"]
        t.close()
        t.server = None
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = d / "b.log"
        env = {**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "HAM_PYTHON": sys.executable}
        with open(log, "w") as out:
            p = subprocess.Popen([str(tool / "bin" / "ham"), "hub", "serve", "--port", str(port), "--every", "1"],
                                 cwd=t.ws.root, stdout=out, stderr=subprocess.STDOUT, env=env)
        self.addCleanup(stop, p)

        def status():
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/status",
                                         headers={"Authorization": f"Bearer {alice.cfg['token']}"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read())
            except (OSError, ValueError):
                return None

        def wait(want, secs):
            deadline = time.monotonic() + secs
            while time.monotonic() < deadline:
                got = status()
                if got and got["code"]["commit"] == want:
                    return got
                self.assertIsNone(p.poll(), log.read_text())
                time.sleep(0.2)
            self.fail(f"B never reported {want[:10]}:\n{log.read_text()}")
        leased = lambda s: [x["node"] for x in s["tasks"] if x["id"] == tid and x["state"] == "leased"]
        before = wait(c1, 60)
        self.assertEqual(leased(before), ["alice"])
        self.assertEqual(before["code"]["off"], "the run's project is not Hamstercule")

        hub_a = SimpleNamespace(root=proj_a, cfg=lambda k: True, ws=SimpleNamespace(
            p=lambda *a: d.joinpath("wsa", *a), event=lambda *a, **kw: None))
        a = selfupdate.Follow(hub_a, tool, out=QUIET)
        self.assertEqual(a.poll(), c2)                          # A fetched ham/main and tried it
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                a.move(c2)                                      # A moves the clone and restarts
        self.assertEqual(sh(tool, "rev-parse", "HEAD"), c2)
        selfupdate.boot(a.path, tool, out=QUIET)                # A's new process is starting: B waits for it
        time.sleep(2.5)
        self.assertEqual(status()["code"]["commit"], c1)
        self.assertEqual(selfupdate.Follow(hub_a, tool, out=QUIET).served(None), "")   # A served a cycle: ok
        after = wait(c2, 30)                                    # B: a few ticks of 1 s
        self.assertIsNone(p.poll())                             # the same process, exec'd
        self.assertEqual(leased(after), ["alice"])
        self.assertIn(f"restarting onto {c2[:10]}, which {tool.resolve()}", log.read_text())
        self.assertEqual(selfupdate.commit_state(tool, c2)["state"], "ok")


# (section end)


# ==== 2. hub: code offer and node records ====


class HubCodeOffer(unittest.TestCase):
    """The hub tells every member the commit it runs, serves it to any member, keeps what each node says it runs,
    and shows the nodes that run something else."""

    OFFER, OLD = "a" * 40, "b" * 40

    def setUp(self):
        import json
        from test_team import Team
        self.json = json
        self.t = Team(tmpdir(self), names=("alice", "bob"), rounds=1)
        self.addCleanup(self.t.close)
        self.bundle = tmpdir(self) / "code.bundle"
        self.bundle.write_bytes(b"bundle bytes \x00\x01")
        self.t.hub.follow = self.follow(self.OFFER)

    def follow(self, offer):
        return SimpleNamespace(offer=offer, bundle_path=lambda: self.bundle,
                               status=lambda: {"commit": offer, "dir": "/hub", "follows": bool(offer), "off": "",
                                               "ready": None, "failed": None})

    def call(self, path, who="alice", body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.t.server.server_address[1], timeout=30)
        c.request("POST" if body is not None else "GET", path, body=None if body is None else self.json.dumps(body),
                  headers={"Authorization": f"Bearer {self.t.tokens[who]}"})
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def send(self, kind, body, who="alice"):
        status, data = self.call("/v1/envelope", who, {"proto": 2, "seq": 0, "type": kind, "body": body})
        self.assertEqual(status, 200)
        return self.json.loads(data)

    def member(self, name):
        return self.json.loads(self.call("/v1/status")[1])["members"][name]["code"]

    def stale_events(self, node):
        return [e for e in self.t.events("node_stale") if e.get("node") == node]

    def test_a_want_with_code_is_told_the_offer_and_the_hub_paths(self):
        from hamstercule import render
        reply = self.send("want", {"n": 1, "code": {"commit": self.OFFER, "failed": None, "unmovable": None},
                                   "draining": False})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["code"], {"commit": self.OFFER})
        self.assertEqual(reply["hub_paths"], {"root": str(self.t.ws.root), "ham": str(render.HAM)})
        code = self.member("alice")
        self.assertEqual((code["commit"], code["short"], code["stale"]), (self.OFFER, self.OFFER[:10], False))
        self.assertEqual(self.send("ping", {})["code"], {"commit": self.OFFER})
        self.assertEqual(self.stale_events("alice"), [])

    def test_a_legacy_want_is_accepted_and_the_member_shows_stale(self):
        # a node from before code reports: the Team fixture's nodes register with their code, so a member that
        # registers without one stands for it
        from hamstercule import hub as hubmod
        self.t.tokens["dave"] = self.t.hub.invite("dave", list(hubmod.WORK_ROLES.split(",")))
        self.t.hub.handle([], now=self.t.clock)
        self.send("register", {"hashes": {}, "agent": "claude"}, who="dave")
        reply = self.send("want", {"n": 1}, who="dave")
        self.assertTrue(reply["ok"])
        code = self.member("dave")
        self.assertTrue(code["stale"])
        self.assertEqual(code["stale_why"], "no code commit reported (pre-update node)")
        self.assertEqual(code["short"], None)
        self.assertEqual(len(self.stale_events("dave")), 1)
        page = self.call("/", who="dave")[1].decode()
        self.assertIn("dave (no code commit reported (pre-update node))", page)
        self.assertIn("unknown</span> <span class='pill p-warn'", page)
        self.assertFalse((self.t.ws.p("local", "node_code.json")).exists() and
                         "dave" in self.t.ws.read_json(self.t.ws.p("local", "node_code.json"), {}))

    def test_repeated_beats_log_one_node_stale_event(self):
        for _ in range(4):
            reply = self.send("beat", {"task": "none", "lease": "x", "code": {"commit": self.OLD}, "draining": True},
                              who="bob")
            self.assertEqual(reply["code"], {"commit": self.OFFER})
        got = self.stale_events("bob")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["why"], f"running {self.OLD[:10]}, hub runs {self.OFFER[:10]}")
        code = self.member("bob")
        self.assertTrue(code["stale"] and code["draining"])
        self.assertEqual(len(self.stale_events("bob")), 1)          # the status page does not log it again

    def test_any_member_fetches_the_code_and_a_hub_without_an_offer_has_none(self):
        status, data = self.call("/v1/code", who="bob")
        self.assertEqual((status, data), (200, self.bundle.read_bytes()))
        tasks = self.json.loads(self.call("/v1/tasks?wait=0")[1])
        self.assertEqual(tasks["code"], {"commit": self.OFFER})
        self.t.hub.follow = self.follow(None)
        status, data = self.call("/v1/code")
        self.assertEqual((status, self.json.loads(data)), (404, {"error": "this hub gives no code"}))
        self.assertNotIn("code", self.json.loads(self.call("/v1/tasks?wait=0")[1]))
        self.assertNotIn("code", self.send("want", {"n": 1}))

    def test_records_go_to_local_and_beats_make_no_state_commit(self):
        from hamstercule.gitio import STATE
        self.t.hub.handle([], now=self.t.clock)
        before = sh(self.t.ws.root, "rev-parse", STATE)
        for _ in range(3):
            self.send("beat", {"task": "none", "lease": "x", "code": {"commit": self.OFFER}})
        self.assertEqual(sh(self.t.ws.root, "rev-parse", STATE), before)
        rec = self.t.ws.read_json(self.t.ws.p("local", "node_code.json"), {})["alice"]
        self.assertEqual((rec["commit"], rec["draining"], rec["unmovable"], rec["failed"]),
                         (self.OFFER, False, None, None))
        weird = {"commit": "not a sha", "unmovable": "x" * 900, "failed": {"commit": self.OLD, "why": "y" * 900}}
        self.assertEqual(self.t.hub.record_code("alice", weird, "yes")["unmovable"], "x" * 300)
        rec = self.t.ws.read_json(self.t.ws.p("local", "node_code.json"), {})["alice"]
        self.assertEqual((rec["commit"], rec["draining"], rec["failed"]["commit"], len(rec["failed"]["why"])),
                         (None, False, self.OLD, 600))


# (section end)


# ==== 3. node client: drain and self-update ====


class StubHub:
    """A hub that runs `offer`: every reply names it, and GET /v1/code gives `bundle`. Keeps what nodes sent."""

    def __init__(self, test, offer, bundle):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.offer, self.bundle, self.got, self.gets = offer, bundle, [], []
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, data, kind="application/json"):
                data = data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def code(self):
                return {"code": {"commit": hub.offer}} if hub.offer else {}

            def do_GET(self):
                hub.gets.append(self.path)
                if self.path == "/v1/code":
                    return self.answer(hub.bundle, "application/octet-stream")
                return self.answer({"open": [], "status": "running", "version": 1, **self.code()})

            def do_POST(self):
                env = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path == "/v1/envelope":
                    hub.got.append((env["type"], env["body"]))
                    return self.answer({"ok": True, "leases": [], "status": "running", **self.code()})
                return self.answer({"ok": True})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def sent(self, kind):
        return [b for k, b in self.got if k == kind]


class NodeFollowsTheHub(unittest.TestCase):
    """A standing node on old code finishes its task, takes no new one, fetches the hub's code and restarts onto
    it; new code whose first cycle fails goes back; a clone it cannot move is said, not drained on forever."""

    def setUp(self):
        import json
        from hamstercule import node as nodemod
        self.nodemod = nodemod
        self.d = d = tmpdir(self)
        self.hubcode, self.land = hamstercule_project(d)            # the hub's code clone
        self.c1 = self.land("X = 1\n")
        self.code = d / "code"                                      # HERE of the node process
        sh(d, "clone", "-q", str(self.hubcode), str(self.code))
        self.c2 = self.land("X = 2\n")
        sh(self.hubcode, "bundle", "create", str(d / "hub.bundle"), "HEAD")
        self.hub = StubHub(self, self.c2, (d / "hub.bundle").read_bytes())
        self.proj = d / "joined"
        (self.proj / nodemod.DIR).mkdir(parents=True)
        (self.proj / nodemod.DIR / "node.json").write_text(json.dumps(
            {"name": "n1", "hub": self.hub.url, "token": "k", "remote": "origin"}))

    def node(self, proj=None):
        n = self.nodemod.Node(self.proj)
        n.keep = selfupdate.Keep(n.host, self.code, out=QUIET, proj=proj or n.proj)
        n.RETRY = 0.05
        return n

    def pool(self, slots=2):
        pool = self.nodemod.Pool(slots)
        pool.active = selfupdate.Active(self.code)
        return pool

    def head(self):
        return sh(self.code, "rev-parse", "HEAD")

    def test_a_running_task_ends_then_the_node_moves_restarts_and_its_first_cycle_keeps_it(self):
        import threading
        import time
        n, pool, asked = self.node(), self.pool(), []

        def ask(k, skip=()):
            asked.append(k)
            return {"tasks": [{"id": "T001.do", "role": "worker", "worktree": "/w", "lease": "L1"}] if
                    len(asked) == 1 else [], "code": None}

        def agent(t):                       # at work until the node has heard of the new code
            deadline = time.time() + 20
            while not pool.draining and time.time() < deadline:
                time.sleep(0.05)
            return "T001.do ok"
        n.ask, n.idle, n.beat_every = ask, (lambda s: time.sleep(0.05)), 0
        n.beat = lambda *a, **k: {"T001.do": {"ok": True, "code": {"commit": self.c2}}}
        lines = []
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                n.serve(parallel=2, agent=agent, out=lines.append, stop=threading.Event(), pool=pool)
        self.assertEqual(asked, [2])                                    # no new lease once the hub named c2
        self.assertIn("/v1/code", self.hub.gets)
        self.assertEqual(self.head(), self.c2)
        m = selfupdate.read(n.host / selfupdate.MARK)
        self.assertEqual((m["phase"], m["from"], m["to"], m["moved_head"]), ("switching", self.c1, self.c2, True))
        ping = self.hub.sent("ping")[-1]                               # nothing at work: said it drains
        self.assertEqual((ping["code"]["commit"], ping["draining"]), (self.c1, True))
        self.assertTrue(any("taking no new task" in x for x in lines), lines)

        # the restarted process: boot, then a first cycle that reaches the hub keeps the new code
        selfupdate.boot(n.host / selfupdate.MARK, self.code, out=QUIET)
        self.assertTrue(selfupdate.starting(n.host / selfupdate.MARK))
        again, stop = self.node(), threading.Event()
        self.assertEqual(again.keep.commit, self.c2)
        again.ask = lambda k, skip=(): (stop.set(), {"tasks": [], "code": self.c2})[1]
        again.idle = lambda s: None
        again.serve(parallel=1, out=QUIET, stop=stop, pool=self.pool(1))
        m = selfupdate.read(n.host / selfupdate.MARK)
        self.assertEqual((m["phase"], m["running"]), ("ok", self.c2))
        self.assertTrue(again.well)

    def test_an_idle_node_wakes_on_the_hubs_commit_with_nothing_open(self):
        n = self.node()
        self.assertTrue(n.idle(30))
        self.assertEqual(n.hub_code, self.c2)
        self.hub.offer = None
        self.assertFalse(n.idle(1.5))
        self.hub.offer = self.c1                                        # the commit it runs: nothing to do
        self.assertFalse(n.idle(1.5))

    def test_new_code_failing_its_first_cycle_goes_back_and_says_so(self):
        import threading
        from hamstercule import cli
        n = self.node()
        mark = n.host / selfupdate.MARK
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                n.keep.take(self.c2, n.get_code)
        selfupdate.boot(mark, self.code, out=QUIET)
        new = self.node()
        new.ask = lambda k, skip=(): (_ for _ in ()).throw(RuntimeError("broken new code"))
        new.idle = lambda s: None
        stop = threading.Event()
        with self.assertRaises(RuntimeError):                            # not retried every 15 s
            new.serve(parallel=1, out=QUIET, stop=stop, pool=self.pool(1))

        # in `ham agent`, the exception reaches the main thread, and the clone goes back to c1
        stop = threading.Event()
        real = selfupdate.crashed
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")), \
                patch.object(selfupdate, "crashed", lambda path, err, out=print: real(path, err, self.code, out)):
            with self.assertRaises(SystemExit):
                cli._serve_nodes([new], lambda x: x.serve(parallel=1, out=QUIET, stop=stop, pool=self.pool(1)),
                                 stop, mark, out=QUIET)
        self.assertEqual(self.head(), self.c1)
        failed = self.node().keep.report()["failed"]                    # what its next request says
        self.assertEqual(failed["commit"], self.c2)
        self.assertIn("broken new code", failed["why"])
        self.assertFalse(self.node().keep.wants(self.c2))                # and it is not tried again

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_sibling_process_at_work_holds_the_move_off_without_failing_it(self):
        import threading
        import time
        sibling = selfupdate.Active(self.code)
        sibling.acquire()
        self.addCleanup(sibling.release)
        n, pool, stop, lines = self.node(), self.pool(1), threading.Event(), []
        n.ask = lambda k, skip=(): {"tasks": [], "code": self.c2}
        n.idle = lambda s: None
        th = threading.Thread(target=n.serve, kwargs={"parallel": 1, "out": lines.append, "stop": stop,
                                                      "pool": pool}, daemon=True)
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            th.start()
            deadline = time.time() + 20
            while not any("waiting for another ham process" in x for x in lines) and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.5)
            stop.set()
            th.join(20)
        self.assertFalse(th.is_alive())
        said = [x for x in lines if "waiting for another ham process" in x]
        self.assertEqual(len(said), 1, lines)                           # said once
        self.assertIn(self.c2[:10], said[0])
        self.assertIn("to finish its task before updating to", said[0])
        self.assertFalse([x for x in lines if "finish updating" in x], lines)
        self.assertEqual(self.head(), self.c1)
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertIsNone(selfupdate.read(n.host / selfupdate.MARK).get("failed"))
        self.assertTrue(n.keep.wants(self.c2))

    def test_a_dirty_or_project_clone_stays_and_says_why_in_its_want(self):
        for case in ("project", "dirty"):
            with self.subTest(case):
                self.hub.got.clear()
                if case == "dirty":
                    (self.code / "hamstercule" / "hub.py").write_text("X = 9\n")
                    n = self.node()
                else:
                    n = self.node(proj=self.code)
                pool = self.pool(1)
                n.serve(parallel=1, out=QUIET, pool=pool, idle=1)        # stops after a second with nothing
                wants = self.hub.sent("want")
                self.assertGreaterEqual(len(wants), 2)                   # asked again: it does not drain
                self.assertIn("joined project clone itself" if case == "project" else "uncommitted changes",
                              wants[-1]["code"]["unmovable"])
                self.assertEqual((wants[-1]["code"]["commit"], wants[-1]["draining"]), (self.c1, False))
                self.assertFalse(pool.draining or n.draining)
                self.assertNotIn("/v1/code", self.hub.gets)
                self.assertEqual(self.head(), self.c1)

    def test_with_follow_clone_a_clean_joined_clone_on_ham_main_moves_and_any_other_stays_and_says_why(self):
        import threading
        why = {"clean": None, "dirty": "uncommitted changes", "branch": "has feature checked out, not ham/main",
               "local": "has commits the hub's"}
        for case, said in why.items():
            with self.subTest(case):
                self.hub.got.clear()
                self.code = self.d / f"code-{case}"                    # the joined clone, which the node runs
                sh(self.d, "clone", "-q", str(self.hubcode), str(self.code), "-b", "ham/main")
                sh(self.code, "reset", "-q", "--hard", self.c1)
                if case == "dirty":
                    (self.code / "hamstercule" / "hub.py").write_text("X = 9\n")
                elif case == "branch":
                    sh(self.code, "checkout", "-q", "-b", "feature")
                elif case == "local":
                    (self.code / "mine.txt").write_text("a local commit\n")
                    sh(self.code, "add", "-A")
                    sh(self.code, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mine")
                start, lines = self.head(), []
                n = self.nodemod.Node(self.proj)
                n.keep = selfupdate.Keep(n.host / case, self.code, out=lines.append, proj=self.code,
                                         follow_clone=True)
                n.RETRY = 0.05
                pool = self.pool(1)
                if case == "clean":
                    with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
                        with self.assertRaises(SystemExit):
                            n.serve(parallel=1, out=QUIET, stop=threading.Event(), pool=pool, idle=5)
                    self.assertEqual(self.head(), self.c2)              # fast-forwarded, then restarted
                    m = selfupdate.read(n.keep.path)
                    self.assertEqual((m["phase"], m["from"], m["to"]), ("switching", self.c1, self.c2))
                    self.assertEqual(sh(self.code, "symbolic-ref", "HEAD"), "refs/heads/ham/main")
                    continue
                n.serve(parallel=1, out=QUIET, pool=pool, idle=1)        # stops after a second with nothing
                self.assertEqual(self.head(), start)
                self.assertIn(said, self.hub.sent("want")[-1]["code"]["unmovable"])
                self.assertTrue(any(said in x for x in lines), lines)
                self.assertFalse(pool.draining or n.draining)

        # without the opt-in, the clean joined clone on ham/main stays as before
        self.code = self.d / "code-clean"
        sh(self.code, "reset", "-q", "--hard", self.c1)
        keep = selfupdate.Keep(self.d / "w", self.code, out=QUIET, proj=self.code)
        self.assertFalse(keep.wants(self.c2))
        self.assertIn("is the joined project clone itself", keep.take(self.c2, self.nodemod.Node(self.proj).get_code))
        self.assertEqual(self.head(), self.c1)

    def test_a_stop_while_starting_does_not_go_back(self):
        import _thread
        import threading
        import time
        from hamstercule import cli
        n = self.node()
        mark = n.host / selfupdate.MARK
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                n.keep.take(self.c2, n.get_code)
        selfupdate.boot(mark, self.code, out=QUIET)
        stop = threading.Event()

        def interrupted(x):
            time.sleep(0.2)
            _thread.interrupt_main()                                    # Ctrl-C, or SIGTERM in a service
            stop.wait(20)
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            cli._serve_nodes([self.node()], interrupted, stop, mark, out=QUIET)
            self.assertEqual((self.head(), selfupdate.read(mark)["phase"]), (self.c2, "switching"))
            selfupdate.boot(mark, self.code, out=QUIET)                 # the next start counts as the first

            def rejected(x):
                raise self.nodemod.Unauthorized("hub answered 401")
            with self.assertRaises(self.nodemod.Unauthorized):
                cli._serve_nodes([self.node()], rejected, threading.Event(), mark, out=QUIET)
        self.assertEqual((self.head(), selfupdate.read(mark)["phase"]), (self.c2, "switching"))
        self.assertNotIn("failed", selfupdate.read(mark))

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_long_task_does_not_idle_the_free_slots_new_code_takes_them_in_a_process_of_its_own(self):
        import threading
        import time
        nm = self.nodemod
        n, pool, lines = self.node(), self.pool(3), []
        n.HANDOFF_AFTER = 0.5
        pool.handoff = nm.Handoff(self.d / "handoff", me="old")
        guard, now, most, handed, asks, queue = threading.Lock(), [0], [0], {}, {"old": [], "new": []}, \
            [f"T00{i}.do" for i in range(2, 6)]
        release, drained, started = threading.Event(), [], []

        def lease(node, tid):
            with node.edit() as cfg:
                cfg["leases"][tid] = {"base": "0" * 40, "attempt": 1, "lease": f"L-{tid}"}
            return {"id": tid, "role": "worker", "worktree": "/w", "lease": f"L-{tid}"}

        def submit(node, who):
            def go(tid):
                with node.edit() as cfg:
                    cfg["leases"].pop(tid, None)
                handed[tid] = (who, node.keep.commit)
                return {"ok": True}
            return go

        def agent(t):                       # at most 3 at once, across both processes
            with guard:
                now[0] += 1
                most[0] = max(most[0], now[0])
            if t["id"] == "T001.do":
                release.wait(60)            # "forever": until the new process has done four tasks
            else:
                time.sleep(0.2)
            with guard:
                now[0] -= 1
            return f"{t['id']} ok"

        def old_ask(k, skip=()):
            asks["old"].append(k)
            return {"tasks": [lease(n, "T001.do")] if len(asks["old"]) == 1 else [], "code": None}

        def successor(want):                # the new process: the same command, on the clone now at `want`
            started.append(time.time())
            self.assertEqual(self.head(), want)
            mark = n.host / selfupdate.MARK
            selfupdate.boot(mark, self.code, out=QUIET)
            again, pool2 = self.node(), self.pool(3)
            pool2.handoff = nm.Handoff(self.d / "handoff", me="new")
            self.assertEqual(again.keep.commit, self.c2)

            def ask(k, skip=()):
                asks["new"].append((k, set(skip)))
                with guard:
                    room = k - len(again.leases())      # the hub counts every lease the node holds
                    got = [queue.pop(0) for _ in range(max(0, min(room, len(queue))))]
                if len([t for t in handed if t != "T001.do"]) >= 4:
                    release.set()
                return {"tasks": [lease(again, t) for t in got], "code": self.c2}
            again.ask, again.idle, again.submit = ask, (lambda s: time.sleep(0.05)), submit(again, "new")
            again.beat = lambda *a, **k: {}
            self.stop2 = threading.Event()
            self.th2 = threading.Thread(target=again.serve, kwargs={"parallel": 3, "agent": agent, "out": QUIET,
                                                                    "stop": self.stop2, "pool": pool2}, daemon=True)
            self.th2.start()
            return {"pid": os.getpid(), "start": None}
        pool.successor = successor
        n.ask, n.idle, n.submit, n.beat_every = old_ask, (lambda s: time.sleep(0.05)), submit(n, "old"), 0
        n.beat = lambda *a, **k: (drained.append(time.time()) if not drained else None,
                                  {"T001.do": {"ok": True, "code": {"commit": self.c2}}})[1]
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            n.serve(parallel=3, agent=agent, out=lines.append, stop=threading.Event(), pool=pool)   # returns once
            self.stop2.set()                                                # T001.do is handed in
            self.th2.join(20)
        self.assertEqual(len(started), 1)
        self.assertLess(started[0] - drained[0], n.HANDOFF_AFTER + 5)      # the drain is bounded
        self.assertEqual(asks["old"], [3])                                  # the old process took nothing new
        k, skip = asks["new"][0]
        self.assertEqual((k, skip), (3, {"T001.do"}))                      # 1 held by the old + 2 free slots
        self.assertEqual(handed["T001.do"], ("old", self.c1))              # the long task, under the old process
        self.assertEqual({t: v for t, v in handed.items() if t != "T001.do"},
                         {f"T00{i}.do": ("new", self.c2) for i in range(2, 6)})
        self.assertEqual(most[0], 3)                                       # 2 free slots used, never more than 3
        self.assertEqual((pool.handed, n.handed, n.code_report()["commit"]), (self.c2, self.c2, self.c2))
        m = selfupdate.read(n.host / selfupdate.MARK)
        self.assertEqual((m["phase"], m["running"]), ("ok", self.c2))      # the new process's first cycle kept it
        self.assertTrue(any("for the free slots" in x for x in lines), lines)

    def test_the_first_process_that_handed_over_waits_for_the_last_and_ends_with_its_code(self):
        import subprocess
        h = self.nodemod.Handoff(self.d / "handoff")
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3); raise SystemExit(3)"])
        h.write({(str(self.proj), "T001.do")}, child={"pid": p.pid, "start": None})
        self.assertEqual(self.nodemod.Handoff(self.d / "handoff", me="other").count(), 1)
        with patch.dict(os.environ, {self.nodemod.Handoff.TOP: ""}):
            self.assertEqual(h.finish(out=QUIET, every=0.05), 3)
        self.assertEqual(h.records(), {})
        with patch.dict(os.environ, {self.nodemod.Handoff.TOP: f"{os.getppid()}::1"}):     # a later one: ends
            self.assertEqual(h.finish(out=QUIET, every=0.05), 0)

    def moved_by_sibling(self, state, ago=0):
        """A sibling process (a marker of its own) moved the clone to c2 and restarted: its start of c2 is `state`
        (`trying` until its first cycle reached the hub, then `ok`), recorded `ago` seconds ago. It is at work again
        (holds `Active`). Returns the node of this process, which still runs c1."""
        import json
        sibling = selfupdate.Active(self.code)
        sibling.acquire()
        self.addCleanup(sibling.release)
        n = self.node()
        self.assertEqual(n.keep.commit, self.c1)                        # read before the clone moves: c1 runs
        sib = selfupdate.Keep(self.d / "sibling", self.code, out=QUIET)
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")):
            with self.assertRaises(SystemExit):
                sib.take(self.c2, lambda: (self.d / "hub.bundle").read_bytes())
        selfupdate.boot(sib.path, self.code, out=QUIET)
        if state == "ok":
            selfupdate.healthy(sib.path, self.code)
        path = selfupdate.git_common(self.code) / selfupdate.COMMITS
        data = json.loads(path.read_text())
        data[self.c2]["at"] -= ago
        path.write_text(json.dumps(data))
        self.assertEqual((self.head(), selfupdate.commit_state(self.code, self.c2)["state"]), (self.c2, state))
        n.ask = lambda k, skip=(): {"tasks": [], "code": self.c2}
        n.idle = lambda s: None
        return n

    def tries_to_move(self, n, times):
        """Serve `n` until it has tried to move `times` times, restarting never: what it said, and exec_again."""
        import threading
        import time
        stop, lines, moves, move = threading.Event(), [], [], n.move
        n.move = lambda *a: (moves.append(1), move(*a))[1]
        th = threading.Thread(target=n.serve, kwargs={"parallel": 1, "out": lines.append, "stop": stop,
                                                      "pool": self.pool(1)}, daemon=True)
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")) as again:
            th.start()
            deadline = time.time() + 20
            while len(moves) < times and time.time() < deadline:
                time.sleep(0.05)
            stop.set()
            th.join(20)
        self.assertFalse(th.is_alive())
        self.assertGreaterEqual(len(moves), times)
        return lines, again

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_an_idle_sibling_restarts_at_once_onto_a_moved_clone_whose_start_went_well(self):
        import threading
        n = self.moved_by_sibling("ok")
        stop, lines, passes, drain = threading.Event(), [], [], n.drain

        def two_passes(*a):                 # a third pass ends serve without moving
            passes.append(1)
            if len(passes) > 2:
                stop.set()
                return 0
            return drain(*a)
        n.drain = two_passes
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")) as again:
            with self.assertRaises(SystemExit):
                n.serve(parallel=1, out=lines.append, stop=stop, pool=self.pool(1))
        again.assert_called_once()
        m = selfupdate.read(n.host / selfupdate.MARK)
        self.assertEqual((m["phase"], m["from"], m["to"], m["moved_head"]), ("switching", self.c1, self.c2, False))
        self.assertFalse([x for x in lines if "waiting for another ham process" in x], lines)
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertEqual(self.head(), self.c2)

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_sibling_still_starting_the_moved_clone_is_waited_for_and_said_once(self):
        n = self.moved_by_sibling("trying")
        lines, again = self.tries_to_move(n, 2)
        again.assert_not_called()
        said = [x for x in lines if "finish starting" in x]
        self.assertEqual(len(said), 1, lines)
        self.assertIn(self.c2[:10], said[0])
        self.assertFalse([x for x in lines if "waiting for another ham process" in x], lines)
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertIsNone(selfupdate.read(n.host / selfupdate.MARK).get("failed"))
        self.assertTrue(n.keep.wants(self.c2))

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_sibling_moving_the_clone_is_said_to_be_updating_not_finishing_a_task(self):
        # the sibling is inside Node.move's keep.take: it holds the exclusive active lock and `moving`, HEAD is c1
        fd = selfupdate.try_exclusive_active(self.code)
        self.assertIsNotNone(fd)
        self.addCleanup(selfupdate.release_exclusive, fd)
        mover = selfupdate.moving(self.code)
        mover.__enter__()
        self.addCleanup(mover.__exit__, None, None, None)
        n = self.node()
        n.ask = lambda k, skip=(): {"tasks": [], "code": self.c2}
        n.idle = lambda s: None
        lines, again = self.tries_to_move(n, 3)
        again.assert_not_called()
        said = [x for x in lines if "finish updating" in x]
        self.assertEqual(len(said), 1, lines)                           # said once
        self.assertIn(f"waiting for a sibling process in {self.code} to finish updating to {self.c2[:10]}", said[0])
        self.assertFalse([x for x in lines if "finish its task" in x], lines)
        self.assertEqual(self.head(), self.c1)
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertIsNone(selfupdate.read(n.host / selfupdate.MARK).get("failed"))
        self.assertTrue(n.keep.wants(self.c2))
        mover.__exit__(None, None, None)                                # the probe sees the move end
        self.assertFalse(selfupdate.sibling_moving(self.code))

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_with_no_hub_offer_a_clone_moved_to_an_ok_commit_drains_the_node_then_restarts_it(self):
        import threading
        import time
        self.hub.offer = None                       # a hub of another run: its replies never name a commit
        n, pool, asked, after = self.node(), self.pool(), [], []
        n.CLONE_EVERY = 0
        self.assertEqual(n.keep.commit, self.c1)

        def ask(k, skip=()):
            asked.append(k)
            return {"tasks": [{"id": "T001.do", "role": "worker", "worktree": "/w", "lease": "L1"}] if
                    len(asked) == 1 else [], "code": None}

        def agent(t):                       # a sibling moves the clone to c2 and starts it well meanwhile
            sib = selfupdate.Keep(self.d / "sibling", self.code, out=QUIET)
            try:
                sib.take(self.c2, lambda: (self.d / "hub.bundle").read_bytes())
            except SystemExit:
                pass
            selfupdate.boot(sib.path, self.code, out=QUIET)
            selfupdate.healthy(sib.path, self.code)
            deadline = time.time() + 20
            while not pool.draining and time.time() < deadline:
                time.sleep(0.05)
            after.append(len(asked))
            time.sleep(0.5)                 # the node goes round while draining, taking nothing
            return "T001.do ok"
        n.ask, n.idle, n.beat_every = ask, (lambda s: time.sleep(0.05)), 0
        n.beat = lambda *a, **k: {"T001.do": {"ok": True}}
        lines = []
        with patch.object(selfupdate, "exec_again", side_effect=SystemExit("exec")) as again:
            with self.assertRaises(SystemExit):
                n.serve(parallel=2, agent=agent, out=lines.append, stop=threading.Event(), pool=pool)
        self.assertEqual(again.call_count, 2)                           # the sibling's start, then this node's
        self.assertTrue(pool.draining)
        self.assertEqual(len(asked), after[0])                          # no task asked for once it drained
        self.assertTrue(any("taking no new task" in x and self.c2[:10] in x for x in lines), lines)
        m = selfupdate.read(n.host / selfupdate.MARK)
        self.assertEqual((m["phase"], m["from"], m["to"], m["moved_head"]), ("switching", self.c1, self.c2, False))
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertEqual(self.head(), self.c2)

    def test_with_no_hub_offer_a_node_whose_clone_did_not_move_keeps_working(self):
        import threading
        self.hub.offer = None
        n, asked, stop = self.node(), [], threading.Event()
        n.CLONE_EVERY = 0

        def ask(k, skip=()):
            asked.append(k)
            if len(asked) >= 3:
                stop.set()
            return {"tasks": [], "code": None}
        n.ask, n.idle = ask, (lambda s: None)
        with patch.object(selfupdate, "exec_again", side_effect=AssertionError("must not restart")):
            n.serve(parallel=1, out=QUIET, stop=stop, pool=self.pool(1))
        self.assertEqual(len(asked), 3)
        self.assertFalse(n.draining)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(selfupdate.read(n.host / selfupdate.MARK), {})

    @unittest.skipIf(selfupdate.fcntl is None, "no flock on this platform")
    def test_a_sibling_start_older_than_the_grace_falls_back_to_the_exclusive_lock(self):
        n = self.moved_by_sibling("trying", ago=selfupdate.SIBLING_GRACE + 1)
        lines, again = self.tries_to_move(n, 2)
        again.assert_not_called()                                       # the sibling at work holds Active
        said = [x for x in lines if "waiting for another ham process" in x]
        self.assertEqual(len(said), 1, lines)
        self.assertIn(self.c2[:10], said[0])
        self.assertFalse([x for x in lines if "finish starting" in x], lines)
        self.assertNotIn("/v1/code", self.hub.gets)
        self.assertIsNone(selfupdate.read(n.host / selfupdate.MARK).get("failed"))


# (section end)


# ==== 4. prompt localization ====


class PromptLocalization(unittest.TestCase):
    """A node keeps the prompt the hub rendered for a board task, sections its own code lacks included, and makes
    only the hub's root and ham paths its own; the task's text is never touched."""

    HUB = {"root": "/hub root/x", "ham": "/hub root/x/bin/ham"}
    EXTRA = "\n## Future Hub Section\n\nOnly the hub's templates have this.\n"

    def test_a_only_the_quoted_paths_outside_the_task_text_change(self):
        from hamstercule import node as nodemod
        task = "<task-text>\nRun cd '/hub root/x' then '/hub root/x/bin/ham' check.\n</task-text>"
        hub = ("# A Hamstercule task\n\n`ham` = `'/hub root/x/bin/ham'`.\n\nRoot: `'/hub root/x'` (run there).\n"
               "cd '/hub root/x' && '/hub root/x/bin/ham' check T1.do\n"
               "raw /hub root/x stands alone, /hub root/x/other and /hub root/xy are other paths\n"
               + self.EXTRA + "\n## The task\n\n" + task + "\n\nEnd.\n")
        out = nodemod.localize_prompt(hub, self.HUB, Path("/node wt/T1.do"), Path("/node code/bin/ham"))
        self.assertEqual(out, hub.replace("'/hub root/x/bin/ham'", "'/node code/bin/ham'", 2)
                         .replace("'/hub root/x'", "'/node wt/T1.do'", 2)
                         .replace("raw /hub root/x stands", "raw /node wt/T1.do stands"))
        self.assertIn(self.EXTRA, out)
        self.assertEqual(out.count(task), 1)                            # byte for byte
        self.assertIn("/hub root/x/other and /hub root/xy", out)

    def take(self):
        """alice takes a board task; the worktree she makes holds the hub's prompt with a section of the hub's own."""
        from hamstercule import node as nodemod
        from test_board import BoardTeam
        self.t = BoardTeam(tmpdir(self), names=("alice",))
        self.addCleanup(self.t.close)
        real = nodemod.Node.materialise

        def materialise(node, dest, clean=False, tar=None):
            ws = real(node, dest, clean, tar)
            if Path(dest).parent.name == "wt":
                for f in ws.p("prompts").glob("*.md"):
                    f.write_text(f.read_text() + self.EXTRA)
            return ws
        self.t.post("add mul", body="Add mul in calc.py.", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        alice = self.t.nodes["alice"]
        with patch.object(nodemod.Node, "materialise", materialise):
            (task,) = alice.next(1)["tasks"]
        return alice, task, materialise

    def test_b_prepare_keeps_the_hubs_prompt_and_falls_back_without_hub_paths(self):
        import shlex
        from hamstercule import node as nodemod
        alice, task, materialise = self.take()
        wt, path = Path(task["worktree"]), Path(task["prompt_file"])
        text = path.read_text()
        self.assertIn(self.EXTRA, text)
        self.assertIn(f"Root: `{shlex.quote(str(wt))}`", text)
        self.assertNotIn(str(self.t.ws.root), text)
        lease = alice.leases()[task["id"]]
        self.assertEqual(alice.localized(task["id"])["lease"], lease["lease"])
        with patch.object(nodemod.Node, "materialise", materialise):     # an older hub names no paths
            alice.prepare(lease)
        text = path.read_text()
        self.assertNotIn("Future Hub Section", text)
        self.assertIn(f"Root: `{shlex.quote(str(wt))}`", text)
        self.assertIsNone(alice.localized(task["id"]))

    def test_c_a_retry_on_a_localized_prompt_keeps_it_and_adds_the_retry_section(self):
        alice, task, _ = self.take()
        path = Path(task["prompt_file"])
        res = alice.submit(task["id"])                                  # nothing written: refused here
        self.assertFalse(res["ok"])
        for _ in range(2):
            text = path.read_text()
            self.assertIn(self.EXTRA, text)
            self.assertEqual(text.count("## This is a retry"), 1)
            self.assertIn("## This is a retry\n\nA previous attempt left output that could not be accepted:\n\n- ",
                          text)
            self.assertTrue(text.endswith("\n\nFix these; earlier files may still be there.\n"))
            alice.submit(task["id"])                                    # a second refusal replaces the section


# (section end)


# ==== 5. stale-node gating ====


class StaleNodeGating(unittest.TestCase):
    """A clean node behind the hub's code updates before it takes new work; dirty, failed-update and legacy nodes
    still get work, after up-to-date idle nodes had the spread window; `ham hub require-code` sets a floor."""

    OFFER, OLD = "a" * 40, "b" * 40
    CLEAN = {"commit": "b" * 40, "failed": None, "unmovable": None}
    DIRTY = {"commit": "b" * 40, "failed": None, "unmovable": "hamstercule/hub.py has changes"}
    DIRTY_AT = {"commit": "a" * 40, "failed": None, "unmovable": "/x has uncommitted changes (hamstercule/gitio.py)"}
    UP = {"commit": "a" * 40, "failed": None, "unmovable": None}

    def setUp(self):
        import json
        from test_board import BoardTeam
        self.json = json
        self.t = BoardTeam(tmpdir(self))
        self.addCleanup(self.t.close)
        self.t.hub.follow = SimpleNamespace(offer=self.OFFER, status=lambda: {
            "commit": self.OFFER, "dir": "/hub", "follows": True, "off": "", "ready": None, "failed": None})

    def call(self, path, who="alice", body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.t.server.server_address[1], timeout=30)
        c.request("POST" if body is not None else "GET", path, body=None if body is None else self.json.dumps(body),
                  headers={"Authorization": f"Bearer {self.t.tokens[who]}"})
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def send(self, kind, body, who):
        status, data = self.call("/v1/envelope", who, {"proto": 2, "seq": 0, "type": kind, "body": body})
        self.assertEqual(status, 200)
        return self.json.loads(data)

    def want(self, who, code=None):
        reply = self.send("want", {"n": 1, **({"code": code, "draining": False} if code else {})}, who)
        self.assertTrue(reply["ok"], reply)
        return reply

    def open_task(self, title):
        self.t.post(title, body=f"{title} in calc.py.", check="tests")
        self.t.hub.cycle(now=self.t.clock)

    def require(self, *arg):
        import contextlib
        import io
        from hamstercule import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["-C", str(self.t.ws.root), "hub", "require-code", *arg])
        return rc, out.getvalue() + err.getvalue()

    def test_a_clean_node_behind_updates_first_and_a_dirty_or_failed_one_works(self):
        self.open_task("add mul")
        self.open_task("add div")
        r = self.want("alice", self.CLEAN)
        self.assertEqual((r["leases"], r["code"]), ([], {"commit": self.OFFER}))
        self.assertEqual(r["reason"], f"updating to the hub's code {self.OFFER[:10]}")
        self.assertIn("hub_paths", r)
        self.assertEqual(len(self.want("alice", self.DIRTY)["leases"]), 1)
        failed = {**self.CLEAN, "failed": {"commit": self.OFFER, "why": "it does not import"}}
        self.assertEqual(len(self.want("bob", failed)["leases"]), 1)
        held = self.want("alice", self.CLEAN)           # behind again: what it holds stays held, nothing new
        self.assertEqual((len(held["leases"]), held["reason"][:12]), (1, "updating to "))

    def test_b_a_legacy_node_works_unless_a_floor_is_required(self):
        from hamstercule import hub as hubmod
        from hamstercule.ws import WS
        self.t.tokens["dave"] = self.t.hub.invite("dave", list(hubmod.WORK_ROLES.split(",")))
        self.t.hub.handle([], now=self.t.clock)
        frozen = self.t.ws.read_json(self.t.ws.p("frozen.json"), {})
        hashes = {p: f.get("sha") for p, f in frozen.items() if not p.startswith(WS + "/")}
        self.assertTrue(self.send("register", {"hashes": hashes, "agent": "claude"}, "dave")["qualified"])
        self.open_task("add mul")
        self.assertEqual(self.require("hub"), (0, "nodes must run the hub's own code or later to take new work\n"))
        r = self.want("dave")
        self.assertEqual(r["leases"], [])
        self.assertEqual(r["reason"], f"this node runs code older than the run requires ({self.OFFER[:10]}): pull "
                                      f"{self.OFFER[:10]} into its Hamstercule clone and restart ham agent")
        status = self.json.loads(self.call("/v1/status")[1])
        self.assertEqual(status["code"]["floor"], {"set": "hub", "commit": self.OFFER})
        self.assertIn("Code floor <b class=id>" + self.OFFER[:10], self.call("/")[1].decode())
        self.assertEqual(self.require("off")[0], 0)
        self.assertIsNone(self.t.ws.read_json(self.t.ws.p("local", "policy.json"))["min_code_commit"])
        self.assertEqual(len(self.want("dave")["leases"]), 1)
        self.assertIsNone(self.json.loads(self.call("/v1/status")[1])["code"]["floor"])

    def test_c_up_to_date_idle_nodes_go_first_and_a_dirty_node_alone_still_works(self):
        self.t.add("carol")
        self.send("ping", {"code": self.UP}, "alice")
        self.t.clock += 200                             # alice, up to date, is no longer online
        self.open_task("add mul")
        self.assertEqual(len(self.want("bob", self.DIRTY)["leases"]), 1)
        self.send("ping", {"code": self.UP}, "alice")   # online, idle and up to date: the next task waits for it
        self.open_task("add div")
        r = self.want("carol", self.DIRTY)
        self.assertEqual(r["leases"], [])
        self.assertEqual(len(self.want("alice", self.UP)["leases"]), 1)

    def test_e_a_dirty_node_on_the_offer_is_stale_and_waits_for_a_clean_one(self):
        dirty_at = {"commit": self.OFFER, "failed": None, "unmovable": "/x has uncommitted changes (hamstercule/gitio.py)"}
        self.t.add("carol")
        self.send("ping", {"code": self.UP}, "alice")
        self.send("ping", {"code": self.UP}, "bob")
        self.open_task("add mul")
        self.assertEqual(self.want("carol", dirty_at)["leases"], [])     # 53bc0b3 nodes send no `dirty`
        self.assertEqual(len(self.want("alice", self.UP)["leases"]), 1)
        self.open_task("add div")
        self.assertEqual(self.want("carol", {**self.UP, "dirty": True})["leases"], [])
        self.assertEqual(len(self.want("bob", self.UP)["leases"]), 1)
        code = self.json.loads(self.call("/v1/status")[1])["members"]["carol"]["code"]
        self.assertEqual((code["stale"], code["dirty"], code["stale_why"]),
                         (True, True, f"uncommitted changes on {self.OFFER[:10]}"))
        self.t.clock += 200                             # no clean idle node online: carol works, never refused
        self.open_task("add sub")
        self.assertEqual(len(self.want("carol", dirty_at)["leases"]), 1)
        got = [e for e in self.t.events("node_stale") if e.get("node") == "carol" and e.get("commit") == self.OFFER]
        self.assertEqual([(e["offer"], e["why"]) for e in got], [(self.OFFER, f"uncommitted changes on {self.OFFER[:10]}")])

    def test_f_a_clean_joined_project_clone_on_the_offer_is_not_stale(self):
        self.send("ping", {"code": {"commit": self.OFFER, "failed": None, "dirty": False,
                                    "unmovable": "/x is the joined project clone itself"}}, "bob")
        code = self.json.loads(self.call("/v1/status")[1])["members"]["bob"]["code"]
        self.assertEqual((code["stale"], code["dirty"]), (False, False))

    def test_g_keep_reports_dirty_only_for_uncommitted_tracked_changes(self):
        d = tmpdir(self)
        proj, land = hamstercule_project(d)
        land("X = 1\n")
        (proj / "untracked.txt").write_text("x\n")
        self.assertFalse(selfupdate.Keep(d / "w", proj, out=QUIET).report()["dirty"])
        joined = selfupdate.Keep(d / "w", proj, out=QUIET, proj=proj).report()
        self.assertEqual((joined["dirty"], "joined project clone" in joined["unmovable"]), (False, True))
        (proj / "hamstercule" / "hub.py").write_text("X = 2\n")
        got = selfupdate.Keep(d / "w", proj, out=QUIET).report()
        self.assertEqual((got["dirty"], "uncommitted changes" in got["unmovable"]), (True, True))

    def test_d_require_code_resolves_a_short_sha_and_refuses_an_unknown_one(self):
        full = sh(self.t.ws.root, "rev-parse", "HEAD")
        self.assertEqual(self.require(), (0, "no code floor: a node on any code takes new work (a clean node behind "
                                             "the hub updates first)\n"))
        rc, out = self.require(full[:8])
        self.assertEqual((rc, out), (0, f"nodes must run {full} or later to take new work\n"))
        self.assertEqual(self.t.ws.read_json(self.t.ws.p("local", "policy.json")), {"min_code_commit": full})
        self.assertEqual(self.require()[1], f"nodes must run {full} or later to take new work\n")
        rc, out = self.require("0123456789abc")
        self.assertEqual(rc, 2)
        self.assertIn("no commit '0123456789abc'", out)
        self.assertEqual(self.t.ws.read_json(self.t.ws.p("local", "policy.json")), {"min_code_commit": full})

    def test_h_hub_status_uses_code_view_shows_stale_why_and_never_logs_node_stale(self):
        import contextlib
        import io
        import time
        from hamstercule import cli, hub as hubmod
        from hamstercule.ws import WS

        # Align the test clock with wall time so fresh CLI Hub instances see active tokens and online members.
        self.t.clock = int(time.time())
        self.t.tokens["dave"] = self.t.hub.invite("dave", list(hubmod.WORK_ROLES.split(",")))
        self.t.hub.handle([], now=self.t.clock)
        frozen = self.t.ws.read_json(self.t.ws.p("frozen.json"), {})
        hashes = {p: f.get("sha") for p, f in frozen.items() if not p.startswith(WS + "/")}
        self.assertTrue(self.send("register", {"hashes": hashes, "agent": "claude"}, "dave")["qualified"])
        self.t.add("carol")
        self.send("ping", {"code": self.DIRTY_AT}, "carol")
        self.assertEqual(self.require("hub")[0], 0)
        seen = {**self.t.ws.read_json(self.t.ws.p("local", "seen.json"), {}),
                "dave": self.t.clock, "carol": self.t.clock}
        self.t.ws.write_json(self.t.ws.p("local", "seen.json"), seen)

        stub = SimpleNamespace(offer=self.OFFER, status=lambda: {
            "commit": self.OFFER, "dir": "/hub", "follows": True, "off": "", "ready": None, "failed": None})
        before = len(self.t.events("node_stale"))

        def run_status(*extra):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["-C", str(self.t.ws.root), "status", *extra])
            self.assertEqual(rc, 0)
            return out.getvalue()

        with patch.object(selfupdate, "Follow", return_value=stub):
            text1 = run_status()
            text2 = run_status()
            raw_json = run_status("--json")

        for text in (text1, text2):
            lines = text.splitlines()
            dave_line = next(line for line in lines if "member dave:" in line)
            carol_line = next(line for line in lines if "member carol:" in line)
            self.assertIn("(stale: no code commit reported (pre-update node))", dave_line)
            self.assertIn(f"(stale: uncommitted changes on {self.OFFER[:10]})", carol_line)
            self.assertIn("(dirty)", carol_line)

        data = self.json.loads(raw_json)
        self.assertEqual((data["members"]["dave"]["code"]["stale"], data["members"]["dave"]["code"]["stale_why"]),
                         (True, "no code commit reported (pre-update node)"))
        self.assertEqual((data["members"]["carol"]["code"]["stale"], data["members"]["carol"]["code"]["stale_why"]),
                         (True, f"uncommitted changes on {self.OFFER[:10]}"))
        self.assertEqual(len(self.t.events("node_stale")), before)


# (section end)


if __name__ == "__main__":
    unittest.main()
