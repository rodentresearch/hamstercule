"""Regression tests for the hub's logic: the event log, logins, secrets, MCP arguments, shutdown, the Discord relay."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import discord, hub as hubmod, mcp  # noqa: E402
from hamstercule.ws import HamError, Workspace  # noqa: E402
from test_board import BoardTeam, sh  # noqa: E402


class EventLog(unittest.TestCase):
    def test_a_tail_taken_while_others_append_loses_and_repeats_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.touch()
            log, n = hubmod.Events(path), 3000

            def write(start):
                for i in range(start, n, 3):
                    Workspace.append_jsonl(path, {"event": "x", "i": i})
            writers = [threading.Thread(target=write, args=(k,)) for k in range(3)]
            for w in writers:
                w.start()
            got, since = [], 0
            while any(w.is_alive() for w in writers) or since < n:
                items, nxt = log.tail(since)
                self.assertEqual(len(items), nxt - since)       # what it says it gave is what it gave
                got += items
                since = nxt
            self.assertEqual(sorted(e["i"] for e in got), list(range(n)))
            copy = log.read()
            copy.clear()                                        # a reader's copy is its own
            self.assertEqual(log.count(), n)
            self.assertEqual(log.tail(n), ([], n))


class Roster(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name, names=("alice",))
        self.addCleanup(self.t.close)
        self.hub = self.t.hub

    def test_a_login_header_is_believed_only_when_the_hub_was_told_to(self):
        self.hub.trust_identity = True
        _, code, _ = self.hub.add_person("erin@example.com")
        self.assertTrue(self.hub.enroll(None, "laptop", login="erin@github", invite=code)["verified"])
        self.hub.trust_identity = False                     # a hub not behind `tailscale serve`
        with self.assertRaisesRegex(HamError, "invite code"):
            self.hub.enroll(None, "laptop", login="erin@github")   # the header alone mints nothing
        with self.assertRaisesRegex(HamError, "belongs to the Tailscale account"):
            self.hub.enroll(None, "laptop", login="erin@github", invite=code)  # nor does the code without that login
        self.hub.trust_identity = True
        self.assertEqual(self.hub.enroll(None, "desk", login="Erin@GitHub")["owner"], "Erin@GitHub")  # any case
        self._a_bound_invite_refusal_counts_as_a_wrong_guess()

    def test_wrong_logins_lock_out_the_caller_who_made_them_not_everyone(self):
        pw = self.hub.password()
        for _ in range(hubmod.LOGIN_TRIES):
            with self.assertRaises(HamError):
                self.hub.enroll("guess", "eve", caller="10.0.0.66")
        with self.assertRaisesRegex(HamError, "too many"):
            self.hub.enroll(pw, "eve", caller="10.0.0.66")
        self.assertTrue(self.hub.enroll(pw, "sam", caller="10.0.0.7")["key"])     # someone else gets in

    def _a_bound_invite_refusal_counts_as_a_wrong_guess(self):
        self.hub.trust_identity = True
        _, code, _ = self.hub.add_person("erin@example.com")
        self.hub.enroll(None, "laptop", login="erin@github", invite=code)
        for _ in range(hubmod.LOGIN_TRIES):
            with self.assertRaises(HamError):
                self.hub.enroll(None, "x", login="mallory@github", invite=code)
        with self.assertRaisesRegex(HamError, "too many"):
            self.hub.enroll(None, "x", login="mallory@github", invite=code)

    def test_removing_a_person_while_their_agents_log_in_leaves_no_key_working(self):
        self.hub.trust_identity = True
        _, code, _ = self.hub.add_person("erin@example.com")
        keys, go = [], threading.Barrier(9)

        def join(i):
            go.wait()
            try:
                keys.append(self.hub.enroll(None, f"m{i}", login="erin@github", invite=code)["key"])
            except HamError:
                pass

        def remove():
            go.wait()
            time.sleep(0.01)
            self.hub.remove_person("erin")
        threads = [threading.Thread(target=join, args=(i,)) for i in range(8)] + [threading.Thread(target=remove)]
        for x in threads:
            x.start()
        for x in threads:
            x.join(60)
        self.assertEqual([k for k in keys if self.hub.token_member(k)[0]], [])

    def test_an_agent_name_with_an_underscore_logs_in(self):
        pw = self.hub.password()
        self.assertRegex(self.hub.enroll(pw, "my_laptop")["agent"], r"^my-laptop-[0-9a-f]{8}$")
        self.assertRegex(self.hub.issue("sam", "ci_box")["agent"], r"^ci-box-[0-9a-f]{8}$")

    def test_secret_files_are_never_readable_by_others(self):
        made = []
        real = os.open

        def watch(path, flags, mode=0o777, *a, **k):
            made.append((os.path.basename(str(path)), mode))
            return real(path, flags, mode, *a, **k)
        with unittest.mock.patch("os.open", watch):
            self.hub.password(new=True)
            self.hub.add_person("erin@example.com")
            self.hub.invite("zed", ["review"])
            discord.configure(self.hub.ws, url="https://discord.com/api/webhooks/1/abc")
        local = self.hub.ws.p("local")
        for name in ("password.json", "people.json", "tokens.json", "discord.json"):
            self.assertEqual(oct(os.stat(local / name).st_mode & 0o777), "0o600", name)
            created = [m for f, m in made if f.startswith(f".{name}.")]      # the temporary file it was written as
            self.assertTrue(created and all(m == 0o600 for m in created), (name, created))
        self.assertEqual(oct(os.stat(local).st_mode & 0o777), "0o700")


class Leases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name, names=("alice",))
        self.addCleanup(self.t.close)

    def env(self, kind, body, seq=0):
        return {"proto": hubmod.PROTO, "node": "alice", "seq": seq, "type": kind, "body": body}

    def _a_task_given_back_cannot_be_handed_in_later_and_its_heartbeat_goes(self):
        t = self.t
        t.post("add mul", kind="research")
        t.hub.cycle(now=t.clock)
        (lease,) = t.hub.handle([self.env("want", {"n": 1})], now=t.clock)[0]["leases"]
        tid = lease["task"]
        t.hub.handle([self.env("beat", {"task": tid, "lease": lease["lease"]})], now=t.clock)
        self.assertIn(tid, t.hub.live())
        self.assertTrue(t.hub.handle([self.env("release", {"task": tid, "lease": lease["lease"]})], now=t.clock)[0]["ok"])
        self.assertNotIn(tid, t.hub.live())
        said = t.hub.handle([self.env("submit", {"task": tid, "lease": lease["lease"], "sha": "0" * 40})], now=t.clock)[0]
        self.assertIn("not leased", said["error"])

    def test_a_want_that_got_nothing_is_not_told_to_wait_for_a_generation(self):
        t = self.t
        t.hub.start_publisher()
        self.addCleanup(t.hub.shutdown, 5)
        reply = t.hub.handle([self.env("want", {"n": 1})], now=t.clock)[0]
        self.assertEqual((reply["ok"], reply["leases"]), (True, []))
        self.assertNotIn("gen", reply)

    def test_a_bad_attempt_or_commit_is_refused_before_anything_is_written(self):
        t = self.t
        t.post("add mul", kind="research")
        t.hub.cycle(now=t.clock)
        (lease,) = t.hub.handle([self.env("want", {"n": 1})], now=t.clock)[0]["leases"]
        head = sh(t.ws.root, "rev-parse", "HEAD").strip()
        for body, why in (({"sha": "--output=/tmp/x"}, "full commit id"), ({"sha": head, "attempt": "1/../x"}, "attempt")):
            said = t.hub.handle([self.env("submit", {"task": lease["task"], "lease": lease["lease"], **body})],
                                now=t.clock)[0]
            self.assertIn(why, said["error"])
        self.assertEqual(t.board()["tasks"][lease["task"]]["state"], "leased")
        self.assertEqual(sh(t.ws.root, "for-each-ref", "refs/ham/kept/"), "")
        self._a_task_given_back_cannot_be_handed_in_later_and_its_heartbeat_goes()

    def test_a_handler_failure_tells_the_caller_no_internals(self):
        said = self.t.hub.handle([self.env("want", {"n": "/srv/secret"})], now=self.t.clock)[0]
        self.assertIn("could not apply", said["error"])
        self.assertNotIn("/srv/secret", said["error"])

    def test_a_draft_ref_the_hub_did_not_name_does_not_stop_the_hub(self):
        t = self.t
        head = sh(t.ws.root, "rev-parse", "HEAD").strip()
        sh(t.ws.root, "update-ref", "refs/heads/ham/draft/odd", head)
        st = t.ws.state()
        st.update(round=3, drafts_pruned=0)
        t.ws.save_state(st)
        t.hub.cycle(now=t.clock)                              # move_refs runs, and keeps going
        self.assertEqual(t.ws.state()["drafts_pruned"], 2)

    def test_shutdown_stops_the_hubs_threads_and_publishes(self):
        t = self.t
        t.hub.ws.cfg["team"]["publish_seconds"] = 0.1
        t.hub.start_publisher()
        stop = discord.start(t.hub, out=lambda *a: None)
        self.assertIs(stop, t.hub.stop)
        t.post("add mul", kind="research")
        t.hub.handle([self.env("ping", {})], now=t.clock)
        state = t.hub.shutdown(timeout=10)
        self.assertTrue(all(not x.is_alive() for x in t.hub.threads))
        self.assertEqual(state, sh(t.ws.root, "rev-parse", "refs/heads/ham/state").strip())
        self.assertIn("add mul", sh(t.ws.root, "show", "ham/state:.hamstercule/board/T001.json"))


class Mcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name, names=("alice",))
        self.addCleanup(self.t.close)
        self.t.hub.invite("robo", ["review", "research"])

    def call(self, name, member="robo", **args):
        status, body = mcp.dispatch(self.t.hub, member, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                         "params": {"name": name, "arguments": args}})
        self.assertEqual(status, 200, body)
        r = body["result"]
        return r["content"][0]["text"], r["isError"]

    def test_arguments_of_the_wrong_type_range_or_choice_are_a_tool_error(self):
        for name, args, why in (("task_next", {"n": "two"}, "`n` must be an integer"),
                                ("task_next", {"n": True}, "`n` must be an integer"),
                                ("task_next", {"n": 9}, "at most 4"),
                                ("library_read", {"id": "K001", "at": -1}, "at least 0"),
                                ("task_post", {"title": "x", "kind": "bogus"}, "must be one of"),
                                ("task_post", {"title": "x", "after": ["T001", 7]}, "item 1 must be a string"),
                                ("task_show", {"task": ["T001"]}, "must be a string"),
                                ("skill_propose", {"files": {"SKILL.md": 3}}, "'SKILL.md' must be a string"),
                                ("message_send", {"to": "team", "text": "hi", "idempotency_key": "k" * 201},
                                 "at most 200")):
            said, err = self.call(name, **args)
            self.assertTrue(err, (name, args))
            self.assertIn(why, said)
        self.assertFalse(self.call("task_next", n=None)[1])     # null is an argument left out
        self._task_show_looks_up_only_board_ids()
        self._the_server_says_the_plugins_version()

    def test_idempotency_keys_are_kept_per_member(self):
        self.t.hub.invite("other", ["review", "research"])
        self.t.hub.ws.cfg["team"]["messages_per_hour"] = 1000
        self.addCleanup(setattr, mcp, "KEYS_KEPT", mcp.KEYS_KEPT)
        mcp.KEYS_KEPT = 5
        said, err = self.call("message_send", to="team", text="first", idempotency_key="k")
        self.assertFalse(err)
        for i in range(mcp.KEYS_KEPT + 3):                   # another member's calls push out nothing of robo's
            self.call("message_send", member="other", to="team", text="x", idempotency_key=f"o{i}")
        again, _ = self.call("message_send", to="team", text="second", idempotency_key="k")
        self.assertEqual(again, said)
        keys = self.t.ws.read_json(self.t.ws.p("local", "mcp_keys.json"))
        self.assertEqual(len(keys["other"]), mcp.KEYS_KEPT)
        self.assertTrue(all(len(k) < 80 for m in keys.values() for k in m))

    def test_a_read_only_call_that_hears_nothing_writes_nothing(self):
        path = self.t.ws.p("local", "mcp_heard.json")
        self.call("status")
        self.t.ws.event("noise", node="alice")
        self.call("task_list")
        self.assertFalse(path.exists())

    def _task_show_looks_up_only_board_ids(self):
        said, err = self.call("task_show", task="../../local/tokens")
        self.assertTrue(err)
        self.assertIn("no such task", said)

    def test_a_long_file_is_read_only_as_far_as_it_is_shown(self):
        t = self.t
        t.ws.p("big.md").write_text("é" * (mcp.CHARS * 3))
        sh(t.ws.root, "add", "-f", ".hamstercule/big.md")
        t.hub.publish(push=False)
        said, err = self.call("read_file", path=".hamstercule/big.md")
        self.assertFalse(err)
        self.assertTrue(said.startswith('<file path=".hamstercule/big.md">\n' + "é" * 100))
        self.assertIn("only its first", said)
        self.assertLessEqual(len(said), mcp.CHARS + 150)

    def _the_server_says_the_plugins_version(self):
        plugin = json.loads((HERE.parent / ".claude-plugin" / "plugin.json").read_text())
        self.assertEqual(mcp.SERVER["version"], plugin["version"])


class Discord(unittest.TestCase):
    URL = "https://discord.com/api/webhooks/1/abc"

    def test_a_wait_asked_for_as_a_date_or_a_broken_answer_does_not_end_the_relay(self):
        self.assertEqual(discord.seconds("2.5"), 2.5)
        soon = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 30))
        self.assertTrue(20 < discord.seconds(soon) <= 31)
        self.assertEqual(discord.seconds("whenever"), 0.0)

        def dated(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "slow", {"Retry-After": soon}, io.BytesIO(b"<html>"))
        self.assertEqual(discord.post(self.URL, {}, dated)[0], 429)

        def broken(req, timeout=None):
            import http.client
            raise http.client.IncompleteRead(b"")
        self.assertEqual(discord.post(self.URL, {}, broken), (0, 5.0))

    def test_every_field_fits_discords_limits(self):
        e = discord.fit({"title": "t" * 999, "description": "d" * 9999, "footer": {"text": "f" * 5000},
                         "author": {"name": "a" * 999}, "fields": [{"name": "n" * 999, "value": "v" * 9999}]})
        self.assertEqual((len(e["title"]), len(e["description"]), len(e["footer"]["text"]), len(e["author"]["name"])),
                         (256, 4096, 2048, 256))
        self.assertEqual((len(e["fields"][0]["name"]), len(e["fields"][0]["value"])), (256, 1024))
        msg = discord.message({"event": "progress", "task": "T001.do", "node": "x" * 400, "text": "hi", "t": 1},
                              {"members": {}}, run="r" * 3000)
        self.assertLessEqual(len(msg["embeds"][0]["author"]["name"]), 256)
        self.assertLessEqual(len(msg["embeds"][0]["footer"]["text"]), 2048)

    def test_a_relay_stopped_mid_stretch_goes_on_from_the_next_message_and_off_stops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = BoardTeam(tmp, names=("alice",))
            self.addCleanup(t.close)
            discord.configure(t.ws, url=self.URL)
            for i in range(30):                         # each its own embed: three messages of ten
                t.ws.event("task_failed", task=f"T{i:03}.do", problems=["x"])
            got, stop = [], threading.Event()

            class R:
                status, headers = 204, {}

                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    return False

            def once_then_stop(req, timeout=None):
                got.append(json.loads(req.data))
                stop.set()                              # the hub goes down after the first message
                return R()
            discord.relay(t.hub, stop, out=lambda *a: None, opener=once_then_stop, once=True, spacing=0)
            self.assertEqual(len(got), 1)
            rest = []

            def collect(req, timeout=None):
                rest.append(json.loads(req.data))
                return R()
            discord.relay(t.hub, threading.Event(), out=lambda *a: None, opener=collect, once=True, spacing=0)
            sent = [e["description"] for m in got + rest for e in m["embeds"]]
            self.assertEqual(len(sent), len(set(sent)))         # nothing posted twice
            self.assertEqual(sum("FAILED" in x or "T0" in x for x in sent), 30)
            discord.configure(t.ws, off=True)
            t.ws.event("task_failed", task="T099.do", problems=["x"])
            late = []
            discord.relay(t.hub, threading.Event(), out=lambda *a: None, opener=lambda r, timeout=None: late.append(r),
                          once=True, spacing=0)
            self.assertEqual(late, [])


if __name__ == "__main__":
    unittest.main()
