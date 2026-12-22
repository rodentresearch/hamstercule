"""The closed sandbox: egress.Proxy decides what an agent may reach, and drive.run_task gives a run of an agent whose
network is closed that proxy as its only way out."""
import contextlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive, egress  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

PROXY_VARS = [v for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") for v in (n, n.lower())]


def netns() -> bool:
    try:
        drive.need_netns()
        return True
    except HamError:
        return False


def until(what, seconds=5):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(0.02)
    return what()


def running(word) -> list:
    """The processes whose command line has `word` in it."""
    out = []
    for f in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            if word.encode() in f.read_bytes():
                out.append(f.parent.name)
    return out


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ham-t-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # The suite may itself run in a sandbox with a proxy; and no test touches the member's own home directory.
        env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS + ["HAM_EGRESS", "HAM_COPY_SOCKET",
                                                                             "CLAUDE_CONFIG_DIR"]}
        (self.tmp / "home").mkdir()
        patch = unittest.mock.patch.dict(os.environ, {**env, "HOME": str(self.tmp / "home")}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def server(self, text=b"hello"):
        """A web server on this machine's loopback; it keeps the requests it got as (path, headers)."""
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.got.append((self.path, dict(self.headers)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(text)

            def log_message(self, *a):
                pass
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        s.got = []
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s

    def listener(self):
        s = socket.create_server(("127.0.0.1", 0))
        s.settimeout(5)
        self.addCleanup(s.close)
        return s, s.getsockname()[1]


class ProxyAlone(Case):
    def proxy(self, *a, **kw):
        self.path = str(self.tmp / f"s{time.monotonic_ns()}")
        p = egress.Proxy(self.path, *a, **kw)
        self.addCleanup(p.close)
        return p

    def client(self, data=b""):
        c = socket.socket(socket.AF_UNIX)
        self.addCleanup(c.close)
        c.settimeout(10)
        c.connect(self.path)
        c.sendall(data)
        return c

    def ask(self, data) -> tuple:
        """(status, all that came back)."""
        c, out = self.client(data), b""
        while d := c.recv(65536):
            out += d
        return int(out.split(b" ")[1]), out.decode()

    def connect(self, target):
        return self.ask(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())

    @contextlib.contextmanager
    def names(self, table):
        """What names resolve to; yields the list of those that were asked for."""
        asked = []

        def look(host, port, *a, **kw):
            asked.append(host)
            if host not in table:
                raise socket.gaierror(-2, "Name or service not known")
            return [(socket.AF_INET6 if ":" in x else socket.AF_INET, socket.SOCK_STREAM, 6, "", (x, port))
                    for x in table[host]]
        with unittest.mock.patch.object(egress.socket, "getaddrinfo", look):
            yield asked

    def test_an_empty_list_refuses_everything_and_resolves_nothing(self):
        s = self.server()
        p = self.proxy()
        with self.names({}) as asked:
            code, said = self.connect("secret.example.com:443")
            self.assertEqual(code, 403)
            self.assertIn("this sandbox's list of allowed hosts does not have secret.example.com:443", said)
            self.assertEqual(self.connect(f"127.0.0.1:{s.server_port}")[0], 403)
            self.assertEqual(self.ask(b"GET http://a.example/ HTTP/1.1\r\n\r\n")[0], 403)
        self.assertEqual(asked, [])
        self.assertEqual(p.seen, {("secret.example.com", 443, "refused"): 1, ("a.example", 80, "refused"): 1,
                                  ("127.0.0.1", s.server_port, "refused"): 1})

    def test_rules_match_the_name_and_the_port(self):
        rules = [egress.parse_rule(r) for r in ("Name.com", "*.wild.com", "other.com:8443", "[2606:4700::1111]:443")]
        ok = lambda host, port=443: any(egress.matches(r, host, port) for r in rules)
        for host, port in (("name.com", 443), ("a.wild.com", 443), ("a.b.wild.com", 443), ("other.com", 8443),
                           ("2606:4700::1111", 443)):
            self.assertTrue(ok(host, port), host)
        for host, port in (("name.com", 80), ("a.name.com", 443), ("wild.com", 443), ("evilwild.com", 443),
                           ("other.com", 443), ("name.com.evil.com", 443)):
            self.assertFalse(ok(host, port), host)
        for bad in ("*", "*.", "", "a b", "http://a.com", "a.com:x", "a.com:0", "a.*.com", None):
            with self.assertRaisesRegex(HamError, "not a host"):
                egress.parse_rule(bad)

    def test_only_plain_hosts_and_ports_are_taken(self):
        self.proxy(["*.google.com", "ok.com"])
        with self.names({}) as asked:
            for target in ("evil.com\0.google.com:443", "a%00.google.com:443", "user@ok.com:443", "ok.com", "ok.com:0",
                           "ok.com:4_43", "ok.com:+443", "ok.com:99999", "[::1:443", "[ok.com]:443", "[::1]443",
                           "::1:443", ":443", "[fe80::1%eth0]:443", "ok.com\t:443"):
                self.assertEqual(self.connect(target)[0], 400, target)
            for data in (b"GET / HTTP/1.1\r\nHost: ok.com\r\n\r\n", b"GET https://ok.com/ HTTP/1.1\r\n\r\n",
                         b"GET http://u@ok.com/ HTTP/1.1\r\n\r\n", b"\x05\x01\x00\r\n\r\n",
                         b"GET http://ok.com/ HTTP/1.1\r\nHost : evil.com\r\n\r\n",
                         b"GET http://ok.com/ HTTP/1.1\r\nA: b\nHost: evil.com\r\n\r\n",
                         b"GET http://ok.com/ HTTP/1.1\r\nA: b\r\n Host: evil.com\r\n\r\n"):
                self.assertEqual(self.ask(data)[0], 400, data)
        self.assertEqual(asked, [])

    def test_ipv6_literals(self):
        p = self.proxy(["[2606:4700::1111]:443"], [["::1", 8000]])
        for target, code in (("[::1]:8001", 403), ("[::ffff:127.0.0.1]:443", 403)):
            self.assertEqual(self.connect(target)[0], code, target)
        with unittest.mock.patch.object(egress.Proxy, "addresses", side_effect=egress.Refused("seen")) as asked:
            self.connect("[0:0:0:0:0:0:0:1]:8000")
        asked.assert_called_once_with("::1", 8000)                  # one spelling, whichever was sent
        self.assertIn(("::1", 8000), p.exact)

    def test_a_listed_name_at_a_private_address_is_refused(self):
        s = self.server()
        port = s.server_port
        private = ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "::ffff:127.0.0.1", "fd00::1",
                   "224.0.0.1", "0.0.0.0"]
        p = self.proxy([f"in{i}.com:{port}" for i in range(len(private))], [("hub.local", port)])
        with self.names({"hub.local": ["127.0.0.1"], **{f"in{i}.com": [a] for i, a in enumerate(private)}}):
            for i, a in enumerate(private):
                code, said = self.connect(f"in{i}.com:{port}")
                self.assertEqual(code, 403, a)
                self.assertIn(f"in{i}.com", said)
            self.assertEqual(s.got, [])
            code, said = self.ask(f"GET http://hub.local:{port}/x HTTP/1.1\r\n\r\n".encode())     # the pair itself may be
        self.assertEqual((code, said[-5:]), (200, "hello"))
        self.assertEqual(p.seen[("hub.local", port, "allowed")], 1)
        self.assertEqual(p.seen[("in0.com", port, "refused")], 1)

    def test_a_plain_request_goes_on_with_the_checked_host(self):
        s = self.server()
        self.proxy(exact=[["localhost", s.server_port]])
        with self.names({"localhost": ["127.0.0.1"]}):
            code, _ = self.ask(f"GET http://LOCALHOST:{s.server_port}/a?b=1#c HTTP/1.1\r\nHost: evil.com\r\nX-A: 1\r\n"
                               "Proxy-Authorization: secret\r\nConnection: keep-alive\r\n\r\n".encode())
        self.assertEqual(code, 200)
        self.assertEqual(s.got, [("/a?b=1", {"Host": f"localhost:{s.server_port}", "Connection": "close", "X-A": "1"})])

    def test_an_oversized_head_is_refused(self):
        self.proxy()
        self.assertEqual(self.ask(b"CONNECT a.com:443 HTTP/1.1\r\nX: " + b"a" * egress.HEAD_MAX)[0], 400)

    def test_a_half_closed_connection_carries_the_rest_and_two_full_directions_do_not_block(self):
        s, port = self.listener()
        self.proxy(exact=[["127.0.0.1", port]])
        c = self.client(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
        self.assertIn(b" 200 ", c.recv(1000))
        up, _ = s.accept()
        self.addCleanup(up.close)
        up.settimeout(10)
        big, got = b"x" * 8_000_000, {}

        def send(k, to):
            to.sendall(big)
            to.shutdown(socket.SHUT_WR)

        def read(k, of):
            n = 0
            while d := of.recv(65536):
                n += len(d)
            got[k] = n
        send_c = threading.Thread(target=send, args=("c", c), daemon=True)
        send_up = threading.Thread(target=send, args=("up", up), daemon=True)
        send_c.start()
        send_up.start()                         # both ways are full before anybody reads
        time.sleep(0.3)
        self.assertTrue(send_c.is_alive() and send_up.is_alive())
        read("up", up)                          # to the client's end, passed on
        read("c", c)
        self.assertEqual(got, {"up": len(big), "c": len(big)})

    def test_log_only_refuses_nothing_and_notes_what_closed_would(self):
        s = self.server()
        port = s.server_port
        p = self.proxy([f"listed.com:{port}"], [["hub.com", port]], log_only=True)
        with self.names({h: ["127.0.0.1"] for h in ("hub.com", "listed.com", "other.com")}):
            for host in ("hub.com", "listed.com", "other.com"):
                self.assertEqual(self.ask(f"GET http://{host}:{port}/ HTTP/1.1\r\n\r\n".encode())[0], 200, host)
            self.assertEqual(self.connect("nowhere.com:443")[0], 502)
            self.assertEqual(self.connect("a\0b:443")[0], 400)
        self.assertEqual(p.seen, {("hub.com", port, "allowed"): 1, ("listed.com", port, "would refuse"): 1,
                                  ("other.com", port, "would refuse"): 1, ("nowhere.com", 443, "would refuse"): 1})

    def test_the_names_kept_and_the_connections_are_limited_and_close_ends_them(self):
        s, port = self.listener()
        p = self.proxy(exact=[["127.0.0.1", port]])
        for i in range(egress.SEEN_MAX + 20):
            p.note(f"h{i}.com", 443, "refused")
        self.assertEqual(len(p.seen), egress.SEEN_MAX)
        self.assertEqual(p.seen[egress.OTHERS], 21)
        with unittest.mock.patch.object(egress, "LIVE_MAX", 2):
            p = self.proxy(exact=[["127.0.0.1", port]])
        ask = f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode()
        live = [self.client(ask) for _ in range(2)]
        for c in live:
            self.assertIn(b" 200 ", c.recv(1000))
        c = self.client()                       # refused before it has asked for anything
        self.assertIn(b" 503 ", c.recv(1000))
        p.close()
        for c in live:
            self.assertEqual(c.recv(10), b"")
        with self.assertRaises(OSError):
            self.client()


AGENT = r'''
import json, os, socket, subprocess, sys, time, urllib.error, urllib.request
good, bad = int(sys.argv[1]), int(sys.argv[2])
out = {"env": {k: v for k, v in os.environ.items() if "PROXY" in k.upper() or k == "HAM_EGRESS"}, "pid": os.getpid()}
def note(name, f):
    t = time.monotonic()
    try: r = f()
    except urllib.error.HTTPError as e: r = [e.code, e.read().decode()]
    except OSError as e: r = "failed"
    out[name] = r
    out[name + " took"] = time.monotonic() - t
def through(port):
    o = urllib.request.build_opener(urllib.request.ProxyHandler({"http": os.environ["http_proxy"]}))
    os.environ["no_proxy"] = ""
    return o.open(f"http://127.0.0.1:{port}/", timeout=10).read().decode()
def direct(host, port):
    socket.create_connection((host, port), 10).close()
    return "connected"
note("allowed", lambda: urllib.request.urlopen(f"http://127.0.0.1:{good}/", timeout=10).read().decode())
note("allowed, proxy", lambda: through(good))
note("other, proxy", lambda: through(bad))
note("other, direct", lambda: direct("127.0.0.1", bad))
note("internet, direct", lambda: direct("1.1.1.1", 443))
def replace():
    d = [d for d in os.listdir("/tmp") if d.startswith("ham-egress-")][0]
    os.unlink(f"/tmp/{d}/socket")
    return "replaced"
note("socket", replace)
if os.environ.get("HAM_COPY_SOCKET"):
    p = subprocess.run([sys.executable, "-m", "hamstercule", "copy", "--prompt", "part"], capture_output=True, text=True)
    out["copy"] = p.stdout + p.stderr
open(f"out.{'worker' if 'copy' in out else 'one'}.json", "w").write(json.dumps(out))
sys.exit(7)
'''


class Closed(Case):
    def setUp(self):
        super().setUp()
        self.wt = self.tmp / "wt"
        (self.wt / ".hamstercule").mkdir(parents=True)
        (self.tmp / "host").mkdir()
        self.ws = SimpleNamespace(root=self.wt, p=lambda *a: self.wt.joinpath(".hamstercule", *a),
                                  cfg={"drive": {"task_timeout": 60}, "board": {"copies": 2}})
        self.task = {"id": "T1.do", "attempt": 1, "prompt": "do it"}
        # As a node with TMPDIR unset would: the agent script looks for the socket in the sandbox's /tmp.
        patch = unittest.mock.patch.object(tempfile, "tempdir", "/tmp")
        patch.start()
        self.addCleanup(patch.stop)

    def box(self, mode="closed", allow=(), exact=()):
        way = {"egress": {"mode": mode, "allow": list(allow), "exact": [list(x) for x in exact], "log": None}}
        return {"read": [HERE.parent], "write": [], "host": self.tmp / "host", **(way if mode else {})}

    def run_agent(self, script, *words, box=None, **task):
        (self.wt / "agent.py").write_text(script)
        h = drive.harness(cmd=" ".join([sys.executable, "agent.py", *map(str, words), "{prompt}"]))
        return drive.run_task(self.ws, {**self.task, **task}, logs=self.tmp / "logs", h=h, box=box)

    @contextlib.contextmanager
    def level(self, i):
        with unittest.mock.patch.object(drive, "_probed", [drive.Probe(*drive.LEVELS[i])]):
            yield

    def proxies(self):
        """Every proxy a run opens, as it opens them."""
        made, real = [], egress.Proxy

        def proxy(*a, **kw):
            made.append(real(*a, **kw))
            made[-1].path = str(a[0])
            return made[-1]
        patch = unittest.mock.patch.object(egress, "Proxy", proxy)
        patch.start()
        self.addCleanup(patch.stop)
        return made

    def closed_well(self, made):
        for p in made:
            self.assertTrue(p.closed)
            self.assertFalse(os.path.exists(os.path.dirname(p.path)))
            self.assertTrue(until(lambda: not running(p.path)), "a relay is left")

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_the_agent_reaches_the_listed_server_and_nothing_else(self):
        good, bad = self.server(b"the good one"), self.server(b"the bad one")
        made = self.proxies()
        done = self.run_agent(AGENT, good.server_port, bad.server_port,
                              box=self.box(exact=[["127.0.0.1", good.server_port], ["localhost", good.server_port]]))
        self.assertIn(" exit 7", done, done.log.with_suffix(".err").read_text() if " exit 7" not in done else "")
        got = json.loads((self.wt / "out.one.json").read_text())
        self.assertEqual(got["allowed"], "the good one")            # at its own address, by the forward
        self.assertEqual(got["allowed, proxy"], "the good one")
        self.assertEqual(got["other, proxy"][0], 403)
        self.assertIn(f"127.0.0.1:{bad.server_port}", got["other, proxy"][1])
        for name in ("other, direct", "internet, direct"):
            self.assertEqual(got[name], "failed", name)
            self.assertLess(got[name + " took"], 2, name)
        self.assertEqual(got["socket"], "failed")                   # the agent cannot put its own in its place
        self.assertEqual(bad.got, [])
        self.assertEqual(got["env"]["HAM_EGRESS"], "closed")
        self.assertEqual({got["env"][k] for k in PROXY_VARS if "no" not in k.lower()}, {got["env"]["http_proxy"]})
        self.assertEqual({got["env"][k] for k in ("NO_PROXY", "no_proxy")}, {"localhost,127.0.0.1,::1"})
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0].seen, {("127.0.0.1", good.server_port, "allowed"): 2,
                                        ("127.0.0.1", bad.server_port, "refused"): 1})
        self.closed_well(made)

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_a_copy_gets_a_proxy_of_its_own(self):
        good, bad = self.server(), self.server()
        made = self.proxies()
        with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": str(HERE.parent), "HAM_AGENT_ENV": "PYTHONPATH"}):
            self.run_agent(AGENT, good.server_port, bad.server_port, role="worker",
                           box=self.box(exact=[["127.0.0.1", good.server_port]]))
        worker = json.loads((self.wt / "out.worker.json").read_text())
        self.assertIn(".copy-", worker["copy"])
        copy = json.loads((self.wt / "out.one.json").read_text())
        for got in (worker, copy):
            self.assertEqual((got["allowed"], got["other, proxy"][0], got["other, direct"], got["internet, direct"]),
                             ("hello", 403, "failed", "failed"))
        self.assertEqual(len({p.path for p in made}), 2)
        for p in made:
            self.assertEqual(p.seen[("127.0.0.1", bad.server_port, "refused")], 1)
        self.closed_well(made)

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_a_streaming_program_gets_its_prompt_on_stdin(self):
        ws = self.wt / ".hamstercule"
        (ws / "prompts").mkdir()
        (ws / "state.json").write_text("{}")
        (ws / "prompts" / "T1.do.json").write_text(json.dumps({
            "id": "T1.do", "role": "worker", "attempt": 1, "ctx": {"item": "T1", "kind": "do"},
            "outputs": {"report": "report.md"}}))
        made = self.proxies()
        h = drive.harness("claude")
        self.ws.cfg["drive"]["claude"] = [sys.executable, str(HERE / "fake_agent.py")]
        with unittest.mock.patch.object(drive, "refuse_root"):
            done = drive.run_task(self.ws, {**self.task, "prompt": f"Read {ws}/prompts/T1.do.md and follow it."},
                                  logs=self.tmp / "logs", h=h, box=self.box())
        self.assertIn(" ok", done, done.log.read_text())
        self.assertEqual((self.wt / "notes" / "T1.txt").read_text(), "done by T1.do\n")
        self.closed_well(made)

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_no_relay_outlives_an_agent_killed_at_its_time_limit(self):
        self.ws.cfg["drive"]["task_timeout"] = 2
        # AppArmor (Ubuntu's profile for bwrap) takes from the agent the signal that ends it with bwrap: so does this.
        alone = "import ctypes\nctypes.CDLL(None).prctl(1, 0, 0, 0, 0)\n"
        stays = "import time\nopen('up', 'w').close()\ntime.sleep(60)\n"
        for i, script, says in ((0, stays, "timed out"),            # with process numbers of its own
                                (2, alone + stays, "timed out"),    # and without
                                (2, "open('up', 'w').close()\n", " ok")):       # the relay ends by itself
            with self.subTest(level=drive.LEVELS[i][0], says=says), self.level(i):
                if subprocess.run([*drive.confine(), "--unshare-net", "true"], capture_output=True).returncode:
                    self.skipTest("this machine cannot make this sandbox")
                made = self.proxies()
                (self.wt / "up").unlink(missing_ok=True)
                word = f"agent-{time.monotonic_ns()}"
                done = self.run_agent(script, word, box=self.box())
                self.assertIn(says, done)
                self.assertTrue((self.wt / "up").exists())
                self.assertEqual(len(made), 1)
                self.assertTrue(until(lambda: not running(word)), "the agent is left")
                self.closed_well(made)

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_the_start_up_check_runs_in_the_closed_box(self):
        fake = self.tmp / "wt" / "p.py"
        fake.write_text("import os, re, subprocess, sys\n"
                        "assert os.environ['HAM_EGRESS'] == 'closed'\n"
                        "subprocess.run(re.search(r'printf .*', sys.argv[-1])[0], shell=True, check=True)\n")
        made = self.proxies()
        h = drive.harness(cmd="p {prompt}")
        self.assertEqual(drive.probe_commands(h, [sys.executable, str(fake)], ["{prompt}"],
                                              {**self.box(), "read": [self.wt]}, self.tmp, timeout=30), (True, ""))
        self.assertEqual(len(made), 1)
        self.closed_well(made)

    @unittest.skipUnless(drive.probe_sandbox().level, "no bubblewrap sandbox on this machine")
    def test_log_mode_keeps_the_network_and_forwards_nothing(self):
        good, bad = self.server(), self.server(b"the other")
        made = self.proxies()
        self.run_agent(AGENT, good.server_port, bad.server_port,
                       box=self.box("log", exact=[["127.0.0.1", good.server_port]]))
        got = json.loads((self.wt / "out.one.json").read_text())
        self.assertEqual((got["allowed"], got["other, proxy"], got["other, direct"], got["env"]["HAM_EGRESS"]),
                         ("hello", "the other", "connected", "log"))
        self.assertEqual(made[0].seen, {("127.0.0.1", good.server_port, "allowed"): 1,
                                        ("127.0.0.1", bad.server_port, "would refuse"): 1})
        self.closed_well(made)

    def test_closed_starts_nothing_where_no_namespace_can_be_made(self):
        def popen(*a, **kw):
            raise AssertionError("started")
        made = self.proxies()
        no = SimpleNamespace(returncode=1, stderr="bwrap: Creating new namespace failed: No space left on device\n")
        with unittest.mock.patch.object(drive, "_netns", []), self.level(0), \
                unittest.mock.patch.object(drive.subprocess, "run", return_value=no) as tried, \
                unittest.mock.patch.object(drive.subprocess, "Popen", popen):
            for _ in range(2):
                with self.assertRaisesRegex(HamError, "Creating new namespace failed"):
                    self.run_agent("", box=self.box())
            with self.assertRaisesRegex(HamError, "Creating new namespace failed"):
                drive.probe_commands(drive.harness("codex"), ["codex"], [], self.box(), self.tmp)
        self.assertEqual(tried.call_count, 1)                       # once per process
        self.assertEqual(tried.call_args[0][0][-2:], ["--unshare-net", "true"])
        self.assertEqual(made, [])
        self.assertFalse((self.tmp / "logs").exists())
        for way in ({}, {"mode": "of"}, "closed"):                  # not understood: never an open network
            with self.assertRaises(HamError):
                self.run_agent("", box={**self.box(None), "egress": way})

    def test_off_is_the_command_and_environment_of_before(self):
        seen = {}

        def popen(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"])
            raise OSError("not started")
        made = self.proxies()
        box = self.box(None)
        with self.level(0), unittest.mock.patch.object(drive.subprocess, "Popen", popen), \
                unittest.mock.patch.dict(os.environ, {"HAM_EGRESS": "closed", "HTTPS_PROXY": "http://mine:1"}):
            self.run_agent("", box=box)
            h = drive.harness(cmd=f"{sys.executable} agent.py {{prompt}}")
            prefix = drive.sandbox(self.wt, [*box["read"], *(p for exe in (sys.executable, "rsrc", "yt-dlp", "deno", "ham")
                                                            for p in drive.installed(exe))],
                                   h=h, cache=self.tmp / "host" / "caches" / "T1.do")
        self.assertEqual(seen["cmd"], [*prefix, sys.executable, "agent.py", "do it"])
        self.assertNotIn("--unshare-net", seen["cmd"])
        self.assertNotIn("HAM_EGRESS", seen["env"])                 # the node's own sandbox's, if it is in one
        self.assertEqual(seen["env"]["HTTPS_PROXY"], "http://mine:1")
        self.assertEqual(made, [])

    def test_the_relay_says_that_a_command_cannot_be_started(self):
        p = subprocess.run([sys.executable, "-I", egress.__file__, "relay", "/nowhere", "--", "no-such-program"],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual((p.returncode, p.stdout, p.stderr.count("\n")), (127, "", 1), p.stderr)
        self.assertIn("no-such-program", p.stderr)

    def test_the_relay_leaves_signals_as_a_program_expects_them(self):
        p = subprocess.run([sys.executable, "-I", egress.__file__, "relay", "/nowhere", "--", "sh", "-c",
                            "yes | head -1; kill -TERM $$"], capture_output=True, text=True, timeout=20)
        # Python ignores SIGPIPE: left so, `yes` would complain of a broken pipe instead of ending in silence.
        self.assertEqual((p.returncode, p.stdout, p.stderr), (-15, "y\n", ""))


if __name__ == "__main__":
    unittest.main()
