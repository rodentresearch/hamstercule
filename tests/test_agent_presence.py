"""Agent presence on the status page and `ham status`: offline vs idle vs stopped, and ordered programs."""
import contextlib
import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import cli, drive, httpd, hub as hubmod, node as nodemod  # noqa: E402
from hamstercule.ws import WS  # noqa: E402
from test_team import Team  # noqa: E402


def _card(**overrides):
    base = {"name": "alice", "agent": "agy", "last_seen_minutes": 1, "doing": [], "code": {},
            "models": {}, "last": None, "last_minutes": None}
    base.update(overrides)
    return base


class AgentCard(unittest.TestCase):
    def test_offline_and_never_seen_are_distinct_from_idle(self):
        old = httpd.agent_card(_card(last_seen_minutes=1440))
        self.assertIn("offline", old)
        self.assertIn("last seen 1 d ago", old)
        self.assertNotIn("waiting for a task it can take", old)
        self.assertIn("agent off", old)

        border_off = httpd.agent_card(_card(last_seen_minutes=httpd.ONLINE_MINUTES + 1))
        self.assertIn("offline", border_off)
        self.assertIn(f"last seen {httpd.ONLINE_MINUTES + 1} min ago", border_off)

        never = httpd.agent_card(_card(last_seen_minutes=None))
        self.assertIn("offline", never)
        self.assertIn("never seen", never)

        border_on = httpd.agent_card(_card(last_seen_minutes=httpd.ONLINE_MINUTES))
        self.assertIn("idle", border_on)
        self.assertIn("waiting for a task it can take", border_on)

    def test_stopped_shows_as_stopped_immediately(self):
        card = httpd.agent_card(_card(last_seen_minutes=6, stopped=True))
        self.assertIn("stopped", card)
        self.assertIn("last seen 6 min ago", card)
        self.assertNotIn("waiting for a task it can take", card)
        self.assertIn("agent off", card)

    def test_an_agent_gone_silent_with_a_task_is_offline_and_holds_it(self):
        d = {"task": "T1.do", "role": "worker", "attempt": 1, "model": None, "title": "t", "held_minutes": 30,
             "minutes_left": 5, "note": "", "note_minutes": None, "beat_minutes": 30, "calls": 0, "failed": 0,
             "recent": [], "denied": [], "activity_minutes": None, "files": []}
        gone = httpd.agent_card(_card(last_seen_minutes=30, doing=[d]))
        self.assertIn("offline", gone)
        self.assertIn(">holds<", gone)
        self.assertNotIn(">working<", gone)
        self.assertIn(">working<", httpd.agent_card(_card(doing=[d])))

    def test_programs_shown_in_order_and_untrusted_filtered_and_escaped(self):
        card = httpd.agent_card(_card(agents=["agy", "claude"]))
        self.assertIn("agy, then claude", card)

        messy = httpd.agent_card(_card(
            agents=["agy", "<script>alert(1)</script>", "not-a-harness", "claude-code", "agy", 42]))
        self.assertIn("agy, then claude", messy)
        self.assertNotIn("<script>", messy)
        self.assertNotIn("not-a-harness", messy)

        fallback = httpd.agent_card(_card(agent="<img src=x onerror=alert(1)>", agents=[]))
        self.assertNotIn("<img", fallback)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", fallback)


class HubPresence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Team(self.tmp.name, names=("alice", "bob", "carol"), rounds=1)
        self.addCleanup(self.t.close)
        self.seq = {}

    def send(self, kind, body, who="alice", seq=None):
        if seq is None:
            acked = self.t.ws.read_json(self.t.ws.p("local", "outbox", f"{who}.json"), {}).get("acked", 0)
            self.seq[who] = max(self.seq.get(who, 0), acked) + 1
            seq = self.seq[who]
        return self.t.hub.handle([{"proto": hubmod.PROTO, "node": who, "seq": seq, "type": kind, "body": body}],
                                 now=self.t.clock)[0]

    def _seen(self, **times):
        seen = {**self.t.ws.read_json(self.t.ws.p("local", "seen.json"), {}), **times}
        self.t.ws.write_json(self.t.ws.p("local", "seen.json"), seen)
        with self.t.hub._seen_guard:
            self.t.hub._seen.clear()

    def test_known_agents_filters_aliases_dupes_and_caps(self):
        raw = ["antigravity", "bogus", "<img src=x>", 123, "claude-code", "agy"] + list(drive.HARNESSES) * 3
        got = hubmod.known_agents(raw)
        self.assertEqual(got[:2], ["agy", "claude"])
        self.assertEqual(len(got), len(set(got)))
        self.assertLessEqual(len(got), hubmod.MAX_AGENTS)
        self.assertTrue(all(n in drive.HARNESSES for n in got))
        self.assertEqual(hubmod.known_agents("claude"), [])

    def test_agents_saved_separately_and_keep_member_agent_and_family(self):
        frozen = self.t.ws.read_json(self.t.ws.p("frozen.json"), {})
        hashes = {p: f.get("sha") for p, f in frozen.items() if not p.startswith(WS + "/")}
        self.send("register", {"hashes": hashes, "agent": "agy", "family": "gemini",
                               "agents": ["antigravity", "claude-code", "evil"]}, "alice")
        member = self.t.hub.team()["members"]["alice"]
        self.assertEqual((member["agent"], member["family"]), ("agy", "gemini"))
        self.assertEqual(self.t.hub.presence_view("alice")["programs"], ["agy", "claude"])

        # Updating via want/ping/beat works even without re-registering.
        self.send("want", {"n": 1, "agents": ["codex", "agy"]}, "alice")
        self.assertEqual(self.t.hub.presence_view("alice")["programs"], ["codex", "agy"])
        self.assertEqual((member["agent"], member["family"]), ("agy", "gemini"))

        # Legacy node sending no agents still works and keeps existing fallback.
        self.t.hub.invite("dave", list(hubmod.WORK_ROLES.split(",")))
        self.send("want", {"n": 1}, "dave")
        self.assertEqual(self.t.hub.presence_view("dave")["programs"], [])

        # One that does not say (an agent's own `ham` command) changes nothing; of unknown names none is kept.
        self.send("ping", {}, "alice")
        self.assertEqual(self.t.hub.presence_view("alice")["programs"], ["codex", "agy"])
        self.send("ping", {"agents": ["<script>", "unknown"]}, "alice")
        self.assertEqual(self.t.hub.presence_view("alice")["programs"], [])

    def test_bye_marks_stopped_across_restart_and_speaking_again_clears_it(self):
        now = self.t.clock
        self.send("ping", {"agents": ["agy", "claude"]}, "alice")
        self.send("ping", {"stopping": True}, "alice", seq=0)
        self.t.hub.flush()

        s = httpd.status_json(self.t.hub)
        self.assertTrue(s["members"]["alice"]["stopped"])
        self.assertTrue(next(a for a in s["agents"] if a["name"] == "alice")["stopped"])

        # Persisted in local/node_presence.json for fresh Hub instances.
        fresh = hubmod.Hub(self.t.ws.root)
        fresh.clock = lambda: now
        self.assertEqual(fresh.presence_view("alice"), {"programs": ["agy", "claude"], "stopped": True, "heard": now})

        # Outbox acked untouched by the seq=0 ping.
        box = self.t.ws.read_json(self.t.ws.p("local", "outbox", "alice.json"), {})
        self.assertEqual(box.get("acked"), self.seq["alice"])

        # A task given back while stopping leaves the mark, and so does a poll that was still under way.
        self.t.clock = now + 30
        self.send("release", {"task": "T0.x", "lease": "none"}, "alice")
        self.t.hub.polled("alice")
        self.assertTrue(self.t.hub.presence_view("alice")["stopped"])
        self.send("want", {"n": 1}, "alice")
        self.assertFalse(self.t.hub.presence_view("alice")["stopped"])
        self.assertFalse(httpd.status_json(self.t.hub)["members"]["alice"]["stopped"])

    def test_status_page_counts_online_only_and_sorts_offline_and_stopped_below(self):
        now = self.t.clock
        # alice: online idle; bob: stopped recently; carol: offline 1 day ago
        self.send("ping", {"agents": ["agy", "claude"]}, "alice")
        self.send("ping", {}, "bob")
        self.send("ping", {"stopping": True}, "bob", seq=0)
        self._seen(alice=now - 60, bob=now - 60, carol=now - 1440 * 60)

        page = httpd.status_html(self.t.hub)
        self.assertIn("0 working of 1 online", page)
        self.assertIn("1 online of 3", page)
        self.assertIn("agy, then claude", page)

        pos_alice = page.index("<h3>alice ")
        pos_bob = page.index("<h3>bob ")
        pos_carol = page.index("<h3>carol ")
        self.assertLess(pos_alice, pos_bob)
        self.assertLess(pos_alice, pos_carol)

        # Stale-code banner ignores stopped member.
        self.t.hub.follow = type("F", (), {"offer": "a" * 40, "status": lambda self: {
            "commit": "a" * 40, "dir": "/hub", "follows": True, "ready": None, "failed": None}})()
        page_stale = httpd.status_html(self.t.hub)
        self.assertNotIn("bob (no code commit", page_stale)
        self.assertIn("alice (no code commit", page_stale)

    def test_a_node_that_only_polls_is_online_but_not_counted_as_seen(self):
        self.send("ping", {}, "alice")
        self.send("ping", {"stopping": True}, "alice", seq=0)
        seen = self.t.hub.seen()["alice"]
        self.t.clock += 3600
        self.t.hub.polled("alice")              # started again, and out of usage: it asks for no work
        m = httpd.status_json(self.t.hub)["members"]["alice"]
        self.assertEqual((m["stopped"], m["last_seen_minutes"]), (False, 0))
        self.assertEqual(self.t.hub.seen()["alice"], seen)      # which decides who a task waits for

    def test_bye_does_not_release_leases(self):
        self.t.ws.write_json(self.t.ws.p("team.json"), self.t.hub.team())
        self.send("want", {"n": 1}, "alice")
        before = dict(self.t.ws.state().get("tasks", {}))
        self.send("ping", {"stopping": True}, "alice", seq=0)
        after = dict(self.t.ws.state().get("tasks", {}))
        self.assertEqual(before, after)

    def test_cli_status_shows_multiple_programs_only_when_several(self):
        self.t.clock = int(time.time())
        self.t.hub.clock = lambda: self.t.clock
        self.send("ping", {"agents": ["agy", "claude"]}, "alice")
        self.send("ping", {"agents": ["claude"]}, "bob")
        self.send("ping", {}, "carol")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["-C", str(self.t.ws.root), "status"])
        self.assertEqual(rc, 0)
        lines = out.getvalue().splitlines()
        alice = next(ln for ln in lines if "member alice:" in ln)
        bob = next(ln for ln in lines if "member bob:" in ln)
        carol = next(ln for ln in lines if "member carol:" in ln)
        self.assertIn("programs agy, then claude", alice)
        self.assertNotIn("programs", bob)
        self.assertNotIn("programs", carol)

        # Joined node reads programs from /v1/status.
        fake_node = type("N", (), {
            "dir": self.t.ws.root / ".ham-node",
            "sync": lambda self: None,
            "materialise": lambda self, dest: self.ws,
            "http": lambda self, m, p, timeout=15: {"members": {
                "alice": {"agents": ["agy", "<script>", "claude"]},
                "bob": {"agents": ["claude"]}}},
        })()
        fake_node.ws = self.t.ws
        out2 = io.StringIO()
        with patch.object(nodemod, "find_node", return_value=self.t.ws.root), \
                patch.object(nodemod, "Node", return_value=fake_node), \
                contextlib.redirect_stdout(out2):
            rc = cli.main(["-C", str(self.t.ws.root), "status"])
        self.assertEqual(rc, 0)
        lines2 = out2.getvalue().splitlines()
        self.assertIn("programs agy, then claude", next(ln for ln in lines2 if "member alice:" in ln))
        self.assertNotIn("<script>", out2.getvalue())


class NodePresence(unittest.TestCase):
    def _make_node(self, tmp):
        n = nodemod.Node.__new__(nodemod.Node)
        n.proj = Path(tmp)
        n.dir = n.proj / ".ham-node"
        n.dir.mkdir(parents=True, exist_ok=True)
        n.cfg = {"name": "alice", "hub": "http://127.0.0.1:1", "token": "tok", "seq": 5, "outbox": [], "leases": {}}
        n.harness = drive.HARNESSES["agy"]
        n.fleet = None
        n.closing = False
        n.handed = None
        n.working = {}
        n.stops = {}
        return n

    def test_agents_report_respects_fleet_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            n = self._make_node(tmp)
            self.assertEqual(n.agents_report(), {})             # an agent's own `ham` command: it cannot know
            n.serving = True
            self.assertEqual(n.agents_report(), {"agents": ["agy"]})
            n.fleet = nodemod.Fleet({"agy": drive.HARNESSES["agy"], "claude": drive.HARNESSES["claude"]})
            self.assertEqual(n.agents_report(), {"agents": ["agy", "claude"]})

    def test_bye_bypasses_outbox_uses_short_timeout_and_skips_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            n = self._make_node(tmp)
            calls = []
            n.http = lambda method, path, body=None, timeout=60: calls.append((method, path, body, timeout)) or {"ok": True}
            n.bye()
            self.assertEqual(len(calls), 1)
            method, path, body, timeout = calls[0]
            self.assertEqual((method, path, body["type"], body["seq"], body["body"]),
                             ("POST", "/v1/envelope", "ping", 0, {"stopping": True}))
            self.assertLessEqual(timeout, 5)
            self.assertEqual(n.cfg["outbox"], [])

        # Restart/handoff onto new code is not a stop.
        with tempfile.TemporaryDirectory() as tmp:
            n = self._make_node(tmp)
            n.handed = "b" * 40
            calls = []
            n.http = lambda *a, **kw: calls.append(a)
            n.bye()
            self.assertEqual(calls, [])

        # A hub that never answers holds it up for no longer than its limit.
        with tempfile.TemporaryDirectory() as tmp:
            n, hang = self._make_node(tmp), threading.Event()
            self.addCleanup(hang.set)
            n.BYE_TIMEOUT, n.http = 0.1, lambda *a, **kw: hang.wait(30)
            t0 = time.time()
            n.bye()
            self.assertLess(time.time() - t0, 5)

        # Unreachable hub never raises.
        with tempfile.TemporaryDirectory() as tmp:
            n = self._make_node(tmp)
            def boom(*a, **kw):
                raise OSError("network unreachable")
            n.http = boom
            n.bye()

    def test_serve_nodes_keyboard_interrupt_calls_shutdown_for_idle_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            n = self._make_node(tmp)
            byes = []
            n.http = lambda method, path, body=None, timeout=60: byes.append(body) or {"ok": True}
            stop = threading.Event()
            started = threading.Event()

            def run(node):
                started.set()
                stop.wait(10)

            # Patch Thread.join to raise KeyboardInterrupt once the node thread is running.
            real_join = threading.Thread.join
            raised = [False]

            def fake_join(self_th, timeout=None):
                if not raised[0] and started.is_set() and timeout == 1:
                    raised[0] = True
                    raise KeyboardInterrupt
                return real_join(self_th, timeout=timeout)

            with patch.object(threading.Thread, "join", fake_join):
                cli._serve_nodes([n], run, stop)

            self.assertEqual(len(byes), 1)
            self.assertEqual((byes[0]["type"], byes[0]["body"]), ("ping", {"stopping": True}))
            self.assertTrue(n.closing)

    def test_a_failure_is_not_a_stop_and_a_resting_node_polls(self):
        with tempfile.TemporaryDirectory() as tmp:
            n, calls = self._make_node(tmp), []
            n.http = lambda method, path, body=None, timeout=60: calls.append((method, path)) or {"ok": True}

            def fails(node):
                raise RuntimeError("new code fails")
            with self.assertRaises(RuntimeError):
                cli._serve_nodes([n], fails, threading.Event())
            self.assertEqual(calls, [])

            n.closing, n.paused, stop = False, time.time() + 600, threading.Event()
            threading.Timer(0.5, stop.set).start()
            n.renew = lambda: False
            n.serve(parallel=1, out=lambda line: None, stop=stop)
            self.assertEqual(calls, [("GET", "/v1/tasks?wait=0")])


if __name__ == "__main__":
    unittest.main()
