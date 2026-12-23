"""Regressions for the node and the driver: the flags agents run with, what the node trusts, what it sends, and
what it unpacks."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import drive, node as nodemod, stream  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402


def tmpdir(test) -> Path:
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def make_node(test, hub="http://127.0.0.1:9") -> "nodemod.Node":
    proj = tmpdir(test)
    (proj / ".ham-node").mkdir()
    (proj / ".ham-node" / "node.json").write_text(json.dumps({"name": "n1", "remote": "origin", "hub": hub,
                                                               "token": "x", "harness": "claude"}))
    return nodemod.Node(proj)


class Flags(unittest.TestCase):
    def test_flags_the_bypass_replaces_go_in_either_spelling_and_bypass_pairs_stay_whole(self):
        h = drive.harness("claude")
        self.assertEqual(drive.strip(["--permission-mode=acceptEdits", "--x", "--permission-mode", "plan"], h), ["--x"])
        cursor = drive.harness("cursor")
        self.assertEqual(drive.bypassing(["--model", "disabled"], cursor), ["--force", "--sandbox", "disabled"])
        self.assertEqual(drive.bypassing(["--force", "--sandbox", "disabled"], cursor), [])
        gemini = drive.harness("gemini")
        self.assertEqual(drive.bypassing(["--foo", "yolo"], gemini), ["--approval-mode", "yolo"])

    def test_an_agent_command_is_run_as_given_whatever_program_it_is_named_after(self):
        h = drive.harness("codex", "my-codex --go {prompt}")

        class WS:
            cfg = {"drive": {"claude": "claude", "args": ["--permission-mode", "acceptEdits"]}}
        self.assertEqual(drive.flags(WS(), h), (["my-codex"], ["--go", "{prompt}"]))
        self.assertEqual(drive.flags(WS(), drive.harness("claude", "mine {prompt}"))[0], ["mine"])
        mine = drive.harness(cmd="a --model {model} {prompt}")
        self.assertEqual(drive.command(mine, ["a"], list(mine.args), "use {model} here", "m1"),
                         ["a", "--model", "m1", "use {model} here"])
        with unittest.mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/x"}):     # the agent keeps the node's environment
            self.assertEqual(drive.agent_env(drive.harness("claude"), "/w")["SSH_AUTH_SOCK"], "/x")


class UsageLimit(unittest.TestCase):
    def test_a_reset_time_is_believed_only_so_far_and_in_milliseconds_too(self):
        now = 1_800_000_000
        far = json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{now + 10 * 86400}"})
        self.assertEqual(drive.usage_limit(far, "", 1, now=now)["until"], now + drive.LIMIT_WAIT)
        ms = json.dumps({"is_error": True, "result": f"Usage LIMIT reached|{(now + 600) * 1000}"})
        self.assertEqual(drive.usage_limit(ms, "", 1, now=now)["until"], now + 600)

    def test_only_how_a_run_ended_is_read_not_what_it_worked_on(self):
        now = 1_800_000_000
        work = "\n".join(json.dumps(e) for e in (
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "quota exceeded"}},
            {"type": "turn.failed", "error": {"message": "stream disconnected"}}))
        self.assertIsNone(drive.usage_limit(work, "", 0, now=now))
        hit = "\n".join(json.dumps(e) for e in (
            {"type": "turn.started"}, {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}))
        self.assertIsNotNone(drive.usage_limit(hit, "", 0, now=now))        # Codex exits 0 and says so


class Secrets(unittest.TestCase):
    def test_new_kinds_of_credential_are_taken_out(self):
        for text in ("git clone https://bob:pa55word@example.com/r.git", "deploy --password hunter2!",
                     "x --token abcdef123456", "tskey-auth-kAbCdE1CNTRL-abcdefghijk", "ASIAABCDEFGHIJKLMNOP",
                     "npm_" + "a1" * 18, "pypi-AgEIcHlwaS5vcmc" + "x" * 30, "hf_" + "Ab" * 17):
            said = stream.scrub(text)
            self.assertIn("…", said, text)
            for secret in ("pa55word", "hunter2", "abcdef123456", "kAbCdE1CNTRL", "ABCDEFGHIJKLMNOP", "a1a1a1",
                           "AgEIcHlwaS5vcmc", "AbAbAb"):
                self.assertNotIn(secret, said)
        for text in ("sort --key option file", "see https://example.com/a@b", "npm_config_cache", "hf_hub_download",
                     "the ASIA region", "pypi-mirror"):
            self.assertEqual(stream.scrub(text), text)

    def test_refused_calls_go_to_the_hub_without_their_credentials(self):
        d = {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer abcdefghijk' https://x"}}
        self.assertNotIn("abcdefghijk", drive.called(d))
        line = "Bash(git push https://me:s3cretpass@host/r) required approval that headless mode cannot prompt for"
        self.assertNotIn("s3cretpass", " ".join(drive.soft_denials(line)))


class Stream(unittest.TestCase):
    def feed(self, kind, *events):
        s = stream.Stream(kind)
        s.feed(b"".join(json.dumps(e).encode() + b"\n" for e in events))
        return s

    def test_fields_of_an_unexpected_kind_are_ignored_not_fatal(self):
        s = self.feed("claude", {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": {"x": 1}}]}},
                      {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ["a"]}]}},
                      {"type": "system", "subtype": "permission_denied", "tool_use_id": {}, "tool_name": 3})
        self.assertIsNone(s.loop)

    def test_a_refused_call_is_not_left_open_and_a_write_is_not_kept(self):
        body = "x" * 100_000
        s = self.feed("claude",
                      {"type": "assistant", "message": {"content": [
                          {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "a.py", "content": body}}]}},
                      {"type": "system", "subtype": "permission_denied", "tool_use_id": "t1"})
        self.assertEqual(s.pending, {})
        self.assertNotIn(body, repr(s.__dict__))
        self.assertEqual(s.activity.take()["denied"], ["Write: a.py"])

    def test_antigravity_steps_without_a_number_and_codex_results_said_twice(self):
        agy = self.feed("agy", *[{"type": "step_update", "step_type": "tool", "state": "DONE",
                                  "tool_info": {"name": "run", "parameters": {"cmd": c}}} for c in ("ls", "pwd")],
                        {"type": "step_update", "step_type": "tool", "state": "ERROR",
                         "tool_info": {"name": "run", "parameters": {"cmd": "make"}}})
        got = agy.activity.take()
        self.assertEqual((got["calls"], got.get("failed")), (3, 1))
        done = {"type": "item.completed", "item": {"id": "i1", "type": "mcp_tool_call", "server": "s", "tool": "t",
                                                   "status": "completed", "error": {"message": "boom"}}}
        codex = self.feed("codex", done, done)
        got = codex.activity.take()
        self.assertEqual((got["calls"], got.get("failed")), (1, 1))


class NodeState(unittest.TestCase):
    def test_a_malformed_state_file_is_read_as_far_as_it_makes_sense(self):
        n = make_node(self)
        (n.var / "state.json").write_text(json.dumps({"seq": "many", "outbox": [1, {"seq": "2"}, {"seq": 3, "type": "beat",
                                                                                                  "body": {}}],
                                                      "leases": {"T1.do": {"base": "a" * 40, "attempt": True, "lease": "x"},
                                                                 "T2.do": {"base": "b" * 40, "attempt": 1, "lease": "y"}}}))
        n.load()
        self.assertEqual((n.cfg["seq"], [x["seq"] for x in n.cfg["outbox"]], list(n.cfg["leases"])), (0, [3], ["T2.do"]))
        (n.var / "state.json").unlink()
        (n.var / "state.json").mkdir()                          # a directory where the file goes
        with n.edit() as cfg:
            cfg["seq"] = 5
        self.assertEqual(json.loads((n.var / "state.json").read_text())["seq"], 5)

    def test_a_lock_held_for_good_is_an_error_not_a_hang(self):
        n = make_node(self)
        n.LOCK_WAIT = 0.3
        held = threading.Event()

        def hold():
            other = nodemod.Node(n.proj)
            with other.locked():
                held.set()
                time.sleep(2)
        threading.Thread(target=hold, daemon=True).start()
        held.wait(5)
        t0 = time.time()
        with self.assertRaisesRegex(HamError, "held for over"):
            with n.locked():
                pass
        self.assertLess(time.time() - t0, 1.5)

    def test_a_node_made_before_host_moves_its_caches_and_forgets_sessions_an_agent_could_write(self):
        n = make_node(self)
        (n.var / "home-cache" / "cache").mkdir(parents=True)
        (n.var / "home-cache" / "cache" / "x").write_text("kept")
        (n.var / "sessions.json").write_text(json.dumps({"T1.do": {"pid": 1234, "start": 5, "state": "running"}}))
        shutil.rmtree(n.host)
        n = nodemod.Node(n.proj)
        self.assertEqual((n.host / "home-cache" / "cache" / "x").read_text(), "kept")
        self.assertFalse((n.var / "sessions.json").exists() or (n.host / "sessions.json").exists())

class Sending(unittest.TestCase):
    def test_parallel_sends_each_get_their_own_reply_and_post_each_envelope_once(self):
        posted, lock = [], threading.Lock()

        class Hub(BaseHTTPRequestHandler):
            def do_POST(self):
                env = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    posted.append(env["seq"])
                time.sleep(0.02)
                data = json.dumps({"ok": True, "seq": env["seq"], "kind": env["type"]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        n = make_node(self, f"http://127.0.0.1:{srv.server_port}")
        replies = [None] * 8

        def send(i):
            replies[i] = n.send("message", {"to": "team", "text": str(i)})
        threads = [threading.Thread(target=send, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertTrue(all(isinstance(r, dict) and r.get("ok") for r in replies), replies)
        self.assertEqual(sorted(r["seq"] for r in replies), list(range(1, 9)))
        self.assertEqual(sorted(posted), list(range(1, 9)))         # none twice

    def test_a_worktree_in_use_by_a_thread_is_taken_away_only_once_it_is_done(self):
        n = make_node(self)
        wt = n.dir / "wt" / "T1.do"
        wt.mkdir(parents=True)
        done = threading.Event()
        worker = threading.Thread(target=done.wait, args=(10,))
        worker.start()
        n.working = {"T1.do": worker}
        n.cfg["leases"] = {}
        n.unlink("T1.do")                       # the lease went while its thread was still at work
        self.assertTrue(wt.exists())
        done.set()
        worker.join()
        n.done_with("T1.do")
        self.assertFalse(wt.exists())


class Unpacking(unittest.TestCase):
    def tar(self, *members) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, kind, target in members:
                info = tarfile.TarInfo(name)
                if kind == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, target
                    tf.addfile(info)
                else:
                    info.size = len(target)
                    tf.addfile(info, io.BytesIO(target))
        return buf.getvalue()

    def test_a_published_state_that_would_land_outside_is_refused_whole(self):
        root = tmpdir(self)
        dest = root / "dest"
        dest.mkdir()
        for bad in (self.tar((".hamstercule/ok", "file", b"x"), ("../evil", "file", b"x")),
                    self.tar(("/tmp/evil-abs", "file", b"x")),
                    self.tar((".hamstercule/l", "link", "/etc/passwd")),
                    self.tar((".hamstercule/l", "link", "../../x"))):
            with self.assertRaises(HamError):
                nodemod.unpack(bad, dest)
        self.assertFalse((root / "evil").exists())
        self.assertFalse((dest / ".hamstercule" / "ok").exists())        # nothing of it, not the half before
        nodemod.unpack(self.tar((".hamstercule/a/b.json", "file", b"{}"), (".hamstercule/l", "link", "a/b.json")), dest)
        self.assertEqual((dest / ".hamstercule" / "l").read_text(), "{}")

    def test_round_links_stay_inside_the_project_and_the_checkout(self):
        proj, wt = tmpdir(self), tmpdir(self)
        (proj / "data").mkdir()
        (proj.parent / f"{proj.name}-secret").mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, proj.parent / f"{proj.name}-secret", True)
        made = nodemod.link_into(proj, wt, ["data", "../" + f"{proj.name}-secret", "/etc", "a/../../x"])
        self.assertEqual(made, ["data"])
        self.assertTrue((wt / "data").is_symlink())
        # a link of the member's own to data kept elsewhere is followed; one a commit put there is not
        elsewhere = tmpdir(self)
        (proj / "mine").symlink_to(elsewhere)
        (proj / "theirs").symlink_to(elsewhere)
        for a in (["init", "-q"], ["add", "theirs"]):
            subprocess.run(["git", *a], cwd=proj, check=True, capture_output=True)
        self.assertEqual(nodemod.link_into(proj, wt, ["mine", "theirs"]), ["mine"])


class Adopting(unittest.TestCase):
    def test_a_check_that_fails_is_left_out_and_a_bad_name_is_refused(self):
        from hamstercule import adopt

        def repo():
            root = tmpdir(self)
            (root / "a.py").write_text("x = 1\n")
            for a in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
                subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
            return root
        root = repo()
        tried, lines = [], []

        def trial(root, name, cmd, links, timeout=600):
            tried.append(name)
            return {"ok": False, "tail": "no"}
        with unittest.mock.patch.object(adopt, "trial", trial):
            found = adopt.adopt(root, extra_checks=["evil=sh -c 'exit 1'", "x='a'"], out=lines.append)
        self.assertEqual(sorted(tried), ["evil", "x"])
        self.assertEqual(set(found["dropped"]), {"evil", "x"})
        with self.assertRaisesRegex(HamError, "a check's name"):
            adopt.adopt(repo(), extra_checks=['a"]\nb = "c=true'], out=lines.append)


if __name__ == "__main__":
    unittest.main()
