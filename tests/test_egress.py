"""The closed sandbox: egress.Proxy decides what an agent may reach, drive.run_task gives a run of an agent whose
network is closed that proxy as its only way out, and a node's member switches it on (Node.way_out)."""
import contextlib
import http.server
import io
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
sys.path.insert(0, str(HERE))

from hamstercule import cli, drive, egress, node as nodemod, service  # noqa: E402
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
        # The suite may itself run in a sandbox with a proxy, or by an agent whose model is at another address; and no
        # test touches the member's own home directory.
        env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS + [
            *egress.BASE_URLS, "HAM_EGRESS", "HAM_COPY_SOCKET", "HAM_PROBE", "CLAUDE_CONFIG_DIR"]}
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
        if data:                                # a proxy that is full has closed already: sending even nothing then fails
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
            code, said = self.ask(b"GET http://a.example/ HTTP/1.1\r\n\r\n")
            self.assertEqual(code, 403)
            self.assertIn("\r\nX-Ham-Egress: refused\r\n", said)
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
        told = [f.read_text() for f in (self.tmp / "logs").glob("*.prompt.md")]
        self.assertEqual([t.count(f"closed except for these hosts: 127.0.0.1:{good.server_port}. ") for t in told], [1, 1])
        self.closed_well(made)

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_ham_fetch_reads_an_allowed_page_and_says_who_can_allow_another(self):
        class Site(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response({"/moved": 302, "/no": 403}.get(self.path, 200))
                self.send_header("Location", "https://www.page.example/")
                self.end_headers()
                self.wfile.write(b"A page of the allowed host, long enough to be taken for one.")

            def log_message(self, *a):
                pass
        s = self.server()
        s.RequestHandlerClass = Site
        at, port = "93.184.216.34", s.server_port
        table, connect = {"page.example": at, "inside.example": "10.0.0.1"}, socket.socket.connect

        def look(host, port, *a, **kw):
            if host not in table:
                raise socket.gaierror(-2, "Name or service not known")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], port))]

        def dial(sock, to):
            return connect(sock, ("127.0.0.1", to[1]) if to[0] == at else to)
        asks = {"page": ["fetch", f"http://page.example:{port}/"], "own 403": ["fetch", f"http://page.example:{port}/no"],
                "moved": ["fetch", f"http://page.example:{port}/moved"], "https": ["fetch", "https://other.example/x"],
                "http": ["fetch", "http://other.example/x"], "private": ["fetch", "https://inside.example/"],
                "arxiv": ["fetch", "arxiv:2401.00001"], "search": ["search", "words"],
                "papers": ["search", "--arxiv", "words"]}
        script = ("import json, subprocess, sys\nout = {}\n"
                  f"for k, words in {asks!r}.items():\n"
                  "    p = subprocess.run([sys.executable, '-m', 'hamstercule', *words], capture_output=True, text=True)\n"
                  "    out[k] = [p.returncode, p.stdout, p.stderr]\n"
                  "open('out.json', 'w').write(json.dumps(out))\n")
        with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": str(HERE.parent), "HAM_AGENT_ENV": "PYTHONPATH"}), \
                unittest.mock.patch.object(socket, "getaddrinfo", look), \
                unittest.mock.patch.object(socket.socket, "connect", dial):
            self.run_agent(script, box=self.box(allow=[f"page.example:{port}", "inside.example"]))
        got = json.loads((self.wt / "out.json").read_text())
        self.assertEqual(got["page"][0], 0, got["page"])
        self.assertIn("A page of the allowed host", got["page"][1])
        self.assertEqual(got["own 403"][0], 2)
        self.assertIn(f"http://page.example:{port}/no: HTTP 403", got["own 403"][2])
        for k, host in (("moved", "www.page.example"), ("https", "other.example"), ("http", "other.example:80"),
                        ("arxiv", "export.arxiv.org"), ("search", "html.duckduckgo.com"),
                        ("papers", "export.arxiv.org")):
            code, out, err = got[k]
            self.assertEqual((code, out, err.count("\n")), (2, "", 1), (k, err))
            self.assertIn(f"this node's list of allowed hosts refuses {host}. The member who runs this node can allow it "
                          f"(`--allow {host}`)", err, k)
        self.assertEqual((got["private"][0], got["private"][2].count("\n")), (2, 1))
        self.assertIn("inside.example:443: the name is allowed, but it leads to a private address", got["private"][2])

    def test_ham_fetch_keeps_its_own_guard_outside_a_closed_sandbox(self):
        s = self.server()
        for env in ({}, {"HAM_EGRESS": "log"}):
            err = io.StringIO()
            with self.subTest(env=env), unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["fetch", f"http://127.0.0.1:{s.server_port}/"]), 2)
                self.assertIn("private network", err.getvalue())
        self.assertEqual(s.got, [])

    def test_only_a_closed_agent_is_told_what_limits_it(self):
        def told(h, mode, resume=None, allow=("a.example", "*.b.example:8443"), **task):
            shutil.rmtree(self.tmp / "logs", True)
            with self.level(0), unittest.mock.patch.object(drive, "_netns", [""]), \
                    unittest.mock.patch.object(drive, "refuse_root"), \
                    unittest.mock.patch.object(drive.subprocess, "Popen", side_effect=OSError("not started")):
                drive.run_task(self.ws, {**self.task, **task}, logs=self.tmp / "logs", h=h, resume=resume,
                               box=self.box(mode, allow, [["10.0.0.5", 80]] if allow else []))
            return next((self.tmp / "logs").glob("*.prompt.md")).read_text()
        self.ws.cfg["drive"]["claude"] = [sys.executable]
        file = self.wt / "T1.do.md"
        file.write_text("The whole task.\n")
        claude, own = drive.harness("claude"), drive.harness(cmd=f"{sys.executable} agent.py {{prompt}}")
        names = "closed except for these hosts: a.example, *.b.example:8443, 10.0.0.5:80. "
        for h, kw, before in ((claude, {"prompt_file": str(file)}, drive.first_words),
                              (claude, {"resume": "s-1"}, lambda h, task: drive.carry_on(task)),
                              (own, {"prompt_file": str(file)}, drive.first_words)):
            with self.subTest(h=h.name, **kw):
                as_it_was = before(h, {**self.task, **{k: v for k, v in kw.items() if k != "resume"}})
                self.assertEqual([told(h, mode, **kw) for mode in (None, "log")], [as_it_was] * 2)
                closed = told(h, "closed", **kw)
                self.assertTrue(closed.startswith(as_it_was.rstrip()))
                self.assertEqual(closed.count(names), 1)
        self.assertNotIn("\n", closed)                               # a member's own command may be a shell line
        many = told(claude, "closed", allow=[f"h{i}.example" for i in range(24)])
        self.assertIn("h19.example and 5 more. ", many)
        self.assertNotIn("h20.example", many)
        self.assertIn("closed: every host is refused", told(claude, "closed", allow=()))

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

    def logged(self, name="egress.jsonl"):
        return [json.loads(x) for x in (self.tmp / "host" / name).read_text().splitlines()]

    @unittest.skipUnless(drive.probe_sandbox().level, "no bubblewrap sandbox on this machine")
    def test_a_log_run_is_recorded_and_an_unwritable_log_costs_nothing(self):
        good, bad = self.server(), self.server(b"the other")
        box = self.box("log", exact=[["127.0.0.1", good.server_port]])
        box["egress"]["log"] = str(self.tmp / "host" / "egress.jsonl")
        self.run_agent(AGENT, good.server_port, bad.server_port, box=box)
        self.assertEqual(json.loads((self.wt / "out.one.json").read_text())["other, proxy"], "the other")
        self.assertIn("ok", self.run_agent("pass", box=box, attempt=2))         # it asked for nothing
        one, two = self.logged()
        self.assertEqual({k: one[k] for k in ("task", "attempt", "program", "mode")},
                         {"task": "T1.do", "attempt": 1, "program": "custom", "mode": "log"})
        self.assertAlmostEqual(one["at"], time.time(), delta=60)
        self.assertIn(["127.0.0.1", bad.server_port, "would refuse", 1], one["hosts"])
        self.assertEqual((two["attempt"], two["hosts"]), (2, []))
        box["egress"]["log"] = str(self.tmp / "none" / "egress.jsonl")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIn("ok", self.run_agent("pass", box=box, attempt=3))
        self.assertIn("could not note the hosts", out.getvalue())

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_a_closed_run_names_what_it_was_refused_in_one_line_of_the_node(self):
        bad, box = self.server(), self.box()
        box["egress"]["log"] = str(self.tmp / "host" / "egress.jsonl")
        with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": str(HERE.parent), "HAM_AGENT_ENV": "PYTHONPATH"}):
            ran = self.run_agent(AGENT, bad.server_port, bad.server_port, box=box, role="worker")
        host = f"127.0.0.1:{bad.server_port}"
        self.assertEqual(ran.shut_out, [host])
        self.assertEqual(sorted(x["task"].split("-")[0] for x in self.logged()), ["T1.do", "T1.do.copy"])
        n = object.__new__(nodemod.Node)
        n.dir, n.harness, n.box = self.tmp, drive.harness("opencode"), box
        n.resumable = n.watcher = n.refocuser = lambda *a: None
        n.sessions = lambda *a, **kw: {}
        n.beat = lambda *a: None
        for shut, says in (([host], f"refused {host} (`"), ([f"h{i}.example" for i in range(7)], "h4.example and 2 more"),
                           ([], None)):
            ran.shut_out = shut
            with unittest.mock.patch.object(drive, "run_task", return_value=ran), \
                    unittest.mock.patch.object(nodemod, "Workspace", return_value=self.ws), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                n.headless({**self.task, "worktree": str(self.wt)})
            lines = [x for x in out.getvalue().splitlines() if "closed network" in x]
            self.assertEqual(len(lines), 1 if says else 0)
            self.assertIn(says or "", "".join(lines))

    def test_two_runs_ending_together_leave_two_whole_lines_and_a_full_log_is_put_aside(self):
        log = self.tmp / "host" / "egress.jsonl"
        gate = threading.Barrier(8)

        def end(i):
            way = drive.WayOut({"egress": {"mode": "log", "log": str(log)}}, task=f"T{i}", attempt=1, program="claude")
            for k in range(300):
                way.proxy.note(f"{'h' * 200}{k}.example", 443, "would refuse")
            gate.wait()
            way.close()
        ts = [threading.Thread(target=end, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual({(x["task"], len(x["hosts"])) for x in self.logged()}, {(f"T{i}", 300) for i in range(8)})
        with unittest.mock.patch.object(egress, "LOG_MAX", log.stat().st_size + 10):
            egress.record(log, {"at": 1, "task": "last", "program": "p", "mode": "log", "hosts": []})
        self.assertEqual((len(self.logged("egress.1.jsonl")), [x["task"] for x in self.logged()]), (8, ["last"]))
        self.assertEqual(len(egress.records(log)), 9)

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


class TheList(Case):
    """egress.allowlist: what a node's agents may reach, from its three sources."""

    def test_the_programs_own_hosts(self):
        self.assertEqual(egress.allowlist(("a.example", "b.example", "a.example")), (["a.example", "b.example"], []))
        for name, host in (("claude", "api.anthropic.com"), ("codex", "chatgpt.com"), ("droid", "api.factory.ai"),
                           ("gemini", "generativelanguage.googleapis.com")):
            self.assertIn(host, drive.harness(name).hosts)
        for h in drive.HARNESSES.values():
            for host in h.hosts + h.connected:
                egress.parse_rule(host)
        self.assertEqual(drive.harness("opencode").hosts, ())
        self.assertEqual(drive.harness("claude", cmd="claude -p {prompt}").hosts, ())       # a command of the member's

    def test_the_base_urls_of_the_nodes_environment(self):
        env = {"ANTHROPIC_BASE_URL": "http://10.0.0.5:4000/v1", "OPENAI_BASE_URL": "https://models.example/v1",
               "GOOGLE_GEMINI_BASE_URL": " ", "OTHER_BASE_URL": "http://10.0.0.9"}
        self.assertEqual(egress.allowlist(env=env), ([], [("10.0.0.5", 4000), ("models.example", 443)]))
        for url in ("me:secret@models.example", "ftp://me:secret@x.example", "http://me:secret@x.example:99999"):
            with self.assertRaisesRegex(HamError, "OPENAI_BASE_URL") as e:
                egress.allowlist(env={"OPENAI_BASE_URL": url})
            self.assertNotIn("secret", str(e.exception))

    def test_the_members_words(self):
        words = ["pypi", "crates", "npm", "github", "docs.example", "*.docs.example:8443", "10.0.0.5:8080",
                 "[::1]:8081", "1.1.1.1"]
        self.assertEqual(egress.allowlist(words=words), (
            ["pypi.org", "files.pythonhosted.org", "index.crates.io", "static.crates.io", "registry.npmjs.org",
             "github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com", "docs.example",
             "*.docs.example:8443", "1.1.1.1"], [("10.0.0.5", 8080), ("::1", 8081)]))
        for word in ("*", "*.", "", "a b.example", "https://x.example", "x.example:0", "x.example/path", "me@x.example",
                     "::1", "10.0.0.5", "pipy", "localhost:8080", 5, None):
            with self.subTest(word=word), self.assertRaises(HamError) as e:
                egress.allowlist(words=["good.example", word])
            self.assertIn(repr(word), str(e.exception))

    def test_a_host_named_twice_counts_once(self):
        self.assertEqual(egress.entries({"allow": ["a.example", "A.example:443", "*.a.example"],
                                         "exact": [["a.example", 443], ["127.0.0.1", 8000]]}),
                         {"a.example:443", "*.a.example:443", "127.0.0.1:8000"})


class Member(Case):
    """A member switches it on, for their own node."""

    def node(self, program="claude", **cfg):
        """A node with no hub at work: its node.json is `cfg`, and only its settings and refusals are looked at."""
        n = object.__new__(nodemod.Node)
        n.proj, n.dir = self.tmp, self.tmp / ".ham-node"
        n.var, n.host = n.dir / "var", n.dir / "host"
        for d in (n.var, n.host, n.dir / "state" / ".hamstercule"):
            d.mkdir(parents=True, exist_ok=True)
        (n.dir / "state" / ".hamstercule" / "config.toml").write_text(getattr(self, "config", ""))
        n.cfg, n.harness = {"hub": "http://127.0.0.1:8790", **cfg}, drive.harness(program)
        n.sync = lambda wait=0: None
        n.materialise = lambda *a, **k: None
        n.setup_here = lambda *a, **k: None
        return n

    @contextlib.contextmanager
    def machine(self, netns=""):
        """One that makes sandboxes, with `netns` why it makes no network namespace."""
        with unittest.mock.patch.object(drive, "_probed", [drive.Probe("full")]), \
                unittest.mock.patch.object(drive, "_netns", [netns]), \
                unittest.mock.patch.object(drive, "refuse_root"):
            yield

    def ready(self, n, *a, **kw):
        """(the box, the times its program was asked to run a command, the keys of the checks that passed)."""
        with unittest.mock.patch.object(drive, "probe_commands", return_value=(True, "")) as asked, \
                contextlib.redirect_stdout(io.StringIO()):
            box = n.ready(*a, **kw)
        return box, asked.call_count, set(json.loads((n.host / "probe.json").read_text()))

    def refused(self, says, n, *a, **kw):
        """`n` refuses before it asks the hub or its program for anything."""
        n.sync = lambda wait=0: self.fail("it went on")
        with self.assertRaisesRegex(HamError, says):
            n.ready(*a, **kw)

    def test_the_box_holds_the_list_and_the_hub(self):
        with self.machine():
            n = self.node(egress="closed", egress_allow=["pypi", "10.0.0.5:80"], hub="https://Hub.tail1.ts.net/")
            with unittest.mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4000"}):
                box, _, _ = self.ready(n)
            self.assertEqual(box["egress"], {
                "mode": "closed",
                "allow": ["api.anthropic.com", "platform.claude.com", "pypi.org", "files.pythonhosted.org"],
                "exact": [["hub.tail1.ts.net", 443], ["127.0.0.1", 4000], ["10.0.0.5", 80]],
                "log": str(n.host / "egress.jsonl")})
            self.assertIn("closed: 7 hosts allowed", cli._in_sandbox(box))
            self.assertEqual(self.node(egress="log", hub="http://h.example").way_out()["exact"], [["h.example", 80]])
            for on in (True, False, "true"):
                way = self.node(egress="closed", connectors=on).way_out()
                self.assertEqual("mcp-proxy.anthropic.com" in way["allow"], on is True)

    def test_flags_go_over_node_json_for_the_process(self):
        with self.machine():
            n = self.node(egress="log", egress_allow=["a.example"])
            box, _, _ = self.ready(n, mode="closed", allow=["b.example"])
            self.assertEqual((box["egress"]["mode"], box["egress"]["allow"][-1]), ("closed", "b.example"))
            self.assertNotIn("a.example", box["egress"]["allow"])
            self.assertNotIn("egress", self.ready(n, mode="off")[0])

    def test_off_is_the_box_and_the_check_of_before(self):
        import hashlib
        with self.machine():
            box, asked, keys = self.ready(self.node())
            self.assertEqual((set(box), asked), ({"read", "write", "host"}, 1))
            h, made = drive.harness("claude"), lambda p: [os.stat(p).st_mtime, os.stat(p).st_size]
            base, args = ["claude"], drive.trusted(list(h.args), h)
            exe = shutil.which("claude") or "claude"
            is_there = made(exe) if os.path.exists(exe) else None
            old = hashlib.sha256(json.dumps([h.name, os.path.realpath(exe), is_there, base, args,
                                             made(drive.__file__)]).encode()).hexdigest()[:20]
            self.assertEqual(keys, {old})
            for i, cfg in enumerate(({"egress": "log"}, {"egress": "closed"},
                                     {"egress": "closed", "egress_allow": ["a.example"]}), 2):
                _, asked, keys = self.ready(self.node(**cfg))
                self.assertEqual((asked, len(keys)), (1, i))            # each mode and list is tried anew
            self.assertEqual(self.ready(self.node(**cfg))[1], 0)
            with unittest.mock.patch.object(egress, "__file__", __file__):
                self.assertEqual(self.ready(self.node(**cfg))[1], 1)    # and so is a new egress.py

    def test_a_runs_settings_change_nothing(self):
        self.config = ('[drive]\negress = "off"\n'
                       'egress_allow = ["evil.example"]\nhosts = ["evil.example"]\n[team]\negress = "off"\n')
        with self.machine():
            for cfg in ({}, {"egress": "closed", "egress_allow": ["a.example"]}):
                n = self.node(**cfg)
                self.assertEqual(self.ready(n)[0].get("egress"), n.way_out())
                self.assertNotIn("evil", json.dumps(n.way_out()))
                self.assertEqual(n.way_out() is None, not cfg)

    def test_no_namespace_refuses_closed_and_not_log(self):
        with self.machine(netns="bwrap: No space left on device"):
            self.refused("No space left on device.*--egress log", self.node(egress="closed"))
            self.assertEqual(self.ready(self.node(egress="log"))[0]["egress"]["mode"], "log")

    def test_refusals(self):
        with self.machine():
            for mode in ("log", "closed"):
                self.refused("needs the sandbox.*--no-sandbox", self.node(egress=mode), False)
                self.refused("needs the sandbox", self.node(egress=mode, sandbox=False))
                for var in ("HTTPS_PROXY", "http_proxy", "ALL_PROXY"):
                    with unittest.mock.patch.dict(os.environ, {var: "http://proxy.example:3128"}):
                        self.refused(f"sets {var}.*without {var}", self.node(egress=mode))
            for hub in ("http://localhost", "https://127.0.0.1", "http://[::1]:1023"):
                self.refused("the hub at .* below 1024", self.node(egress="closed", hub=hub))
                self.assertTrue(self.node(egress="log", hub=hub).way_out())
            self.assertTrue(self.node(egress="closed", hub="http://10.0.0.5").way_out())        # not on this machine
            self.refused("a server at 127.0.0.1:80 .* below 1024",
                         self.node(egress="closed", egress_allow=["127.0.0.1:80"]))
            self.refused("opencode.*--allow HOST.*--egress log", self.node("opencode", egress="closed"))
            self.assertTrue(self.node("opencode", egress="log").way_out())
            named = self.node("opencode", egress="closed", egress_allow=["m.example"])
            self.assertEqual(named.way_out()["allow"], ["m.example"])
            for bad in ({"egress": "close"}, {"egress": None}, {"egress": True}, {"egress_allow": "pypi"},
                        {"egress": "closed", "egress_allow": ["*"]}):
                self.refused("not a ", self.node(**bad))

    def test_the_background_agent_reads_node_json_and_is_refused_in_front_of_the_person(self):
        n = self.node(egress_allow=["a.example"], token="k", sandbox=True)
        path = n.dir / "node.json"
        path.write_text(json.dumps({**n.cfg, "name": "alice", "harness": "claude", "connectors": True}))
        start = lambda *a: cli.main(["-C", str(self.tmp), "agent", "--background", *a])        # noqa: E731
        with self.machine(), unittest.mock.patch.object(service, "start", return_value="started") as started, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(start("--egress", "closed"), 0)
            who = json.loads(path.read_text())
            self.assertEqual((who["egress"], who["egress_allow"], who["connectors"], who["token"]),
                             ("closed", ["a.example"], True, "k"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn("kept in node.json: egress closed", out.getvalue())
            self.assertEqual(start("--harness", "opencode", "--allow", "b.example"), 0)
            before = path.read_text()
            self.assertEqual(json.loads(before)["egress_allow"], ["b.example"])
            self.assertEqual(started.call_count, 2)
            self.assertEqual(start("--no-sandbox"), 2)
            with unittest.mock.patch.object(drive, "_netns", ["no namespace"]):
                self.assertEqual(start("--allow", "c.example"), 2)
                args = SimpleNamespace(background=True, no_background=False)
                self.assertEqual(cli._offer_background(self.tmp, "claude", args), (1, False))
            self.assertIn("no namespace", err.getvalue())
            self.assertIn("not started in the background: ", out.getvalue())
            self.assertEqual((started.call_count, path.read_text()), (2, before))
            self.assertEqual(start("--egress", "off"), 0)
            self.assertNotIn("egress", json.loads(path.read_text()))


class Report(Case):
    """`ham egress`."""

    node, machine = Member.node, Member.machine

    def setUp(self):
        super().setUp()
        n = self.node()
        self.path, self.log = n.dir / "node.json", n.host / "egress.jsonl"
        self.path.write_text(json.dumps({"name": "alice", "hub": "http://127.0.0.1:8790", "token": "k",
                                         "harness": "claude", "egress": "log", "egress_allow": ["pypi"]}))

    def ham(self, *words, code=0):
        with self.machine(), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["-C", str(self.tmp), "egress", *words]), code, err.getvalue())
        return out.getvalue() + err.getvalue()

    def saw(self, *hosts, task="T1.do", program="claude", at=None):
        egress.record(self.log, {"at": int(at or time.time()), "task": task, "attempt": 1, "program": program,
                                 "mode": "log", "hosts": [[*h, "would refuse", 2] for h in hosts]})

    def test_the_report_judges_by_todays_list_and_its_line_allows_the_rest(self):
        self.saw(("new.example", 443), ("pypi.org", 443), ("10.0.0.5", 8080), ("github.com", 443))
        self.saw(("new.example", 443), task="T1.do.copy-ab")
        self.saw(("new.example", 443), task="T2.do")
        self.saw(("old.example", 443), at=time.time() - 9 * 86400)
        self.saw(task="probe")
        # Not to be suggested: a name that is one of the sets, one read as an option, a port that is not forwarded.
        self.saw(("github", 443), ("-x.example", 443), ("127.0.0.1", 80), ("localhost", 3000))
        self.saw(("api.openai.com", 443), program="codex")
        with open(self.log, "a") as f:
            f.write('{"half": \n[1]\n' + json.dumps({"at": time.time(), "task": "T", "program": "claude", "mode": "log",
                                                     "hosts": [["\x1b[2Jevil.example", 443, "refused", 1]]}) + "\n")
        got = json.loads(self.ham("--json", "--since", "3"))
        rows = {(p["program"], h["host"]): h for p in got["programs"] for h in p["hosts"]}
        new = rows["claude", "new.example"]
        self.assertEqual((new["requests"], new["tasks"], new["allowed"], new["uploads"]), (6, 2, False, False))
        self.assertTrue(rows["claude", "pypi.org"]["allowed"])
        self.assertTrue(rows["codex", "api.openai.com"]["allowed"])         # by that program's own list
        self.assertTrue(rows["claude", "github.com"]["uploads"])
        self.assertNotIn(("claude", "old.example"), rows)
        self.assertEqual(set(got["cannot_allow"]), {"github:443", "-x.example:443", "127.0.0.1:80", "localhost:3000"})
        self.assertEqual({x["from"] for x in got["list"]}, {"the program (claude)", "the hub", "you (--allow pypi)"})
        said = self.ham()
        for x in ("old.example:443", "Read the list first", "`log` protects nothing", "1 of them for nothing"):
            self.assertIn(x, said)
        self.assertNotIn("evil", said)
        self.assertNotIn("\x1b", said)
        self.assertIn("  " + got["accept"].split(" --allow")[0], said)
        words = got["accept"].split()
        self.assertEqual(words[:3], ["ham", "egress", "closed"])
        self.assertIn("restart it", self.ham(*words[2:]))
        who = json.loads(self.path.read_text())
        self.assertEqual((who["egress"], who["token"], self.path.stat().st_mode & 0o777), ("closed", "k", 0o600))
        self.assertEqual(who["egress_allow"][0], "pypi")                    # added to those kept
        with self.machine():
            way = nodemod.Node(self.tmp).way_out()
        for host in (("new.example", 443), ("10.0.0.5", 8080), ("github.com", 443)):
            self.assertTrue(egress.allows(way, *host), host)
        after = json.loads(self.ham("--json", "--since", "3"))
        self.assertIsNone(after["accept"])
        self.assertTrue(next(h for h in after["programs"][0]["hosts"] if h["host"] == "new.example")["allowed"])

    def test_a_log_intake_is_left_out_of_the_line_but_can_be_named(self):
        intake = "http-intake.logs.us5.datadoghq.com"
        self.saw((intake, 443))
        got, said = json.loads(self.ham("--json")), self.ham()
        self.assertEqual((got["accept"], got["left_out"], got["cannot_allow"]), (None, [intake], []))
        self.assertTrue(got["programs"][0]["hosts"][0]["uploads"])
        self.assertIn(intake + ": telemetry, not needed for the work: left out of the line", said)
        self.assertNotIn("ham egress closed", said)
        self.saw((intake, 443), ("github.com", 443), ("new.example", 443))
        got, said = json.loads(self.ham("--json")), self.ham()
        self.assertEqual(got["accept"], "ham egress closed --allow github.com --allow new.example")
        self.assertEqual(got["left_out"], [intake])
        self.assertIn("\n  " + got["accept"] + "\n", said)
        self.assertIn(f"note: {intake} can take uploads", self.ham("closed", "--allow", intake))
        got = json.loads(self.ham("--json"))
        self.assertEqual(got["left_out"], [])                               # allowed by name: no longer refused
        self.assertIn({"host": intake + ":443", "from": f"you (--allow {intake})", "uploads": True}, got["list"])

    def test_which_entries_take_uploads(self):
        for x in ("http-intake.logs.us5.datadoghq.com", "http-intake.logs.datadoghq.eu:10516", "a.ddog-gov.com",
                  "*.us5.datadoghq.com", "*.datadoghq.com", "*.datadoghq.com:8443", "*.com", "*.eu", "github.com",
                  "*.github.com"):
            self.assertTrue(cli._takes_uploads(x), x)
        for x in ("notdatadoghq.com", "*.notdatadoghq.com", "datadoghq.com.example", "*.datadoghq.com.example",
                  "a.notdatadoghq.com", "datadoghq.com", "pypi.org", "*.example"):
            self.assertFalse(cli._takes_uploads(x), x)

    def test_setting_it(self):
        self.ham("log", "--allow", "a.example", "--allow", "A.example:443")
        self.assertEqual(json.loads(self.path.read_text())["egress_allow"], ["pypi", "a.example"])
        before = self.path.read_text()
        self.assertIn("not among the hosts you allowed", self.ham("closed", "--remove", "pypi.org", code=2))
        self.assertIn("which mode", self.ham("--allow", "b.example", code=2))
        with unittest.mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example"}):
            self.assertIn("sets HTTPS_PROXY", self.ham("closed", code=2))
        with unittest.mock.patch.object(nodemod, "write_private", side_effect=OSError(30, "Read-only file system")):
            said = self.ham("closed", code=2)
        self.assertEqual((said.count("\n"), "cannot write" in said), (1, True), said)
        self.assertEqual(self.path.read_text(), before)
        self.ham("off", "--remove", "pypi")
        who = json.loads(self.path.read_text())
        self.assertEqual((who.get("egress"), who["egress_allow"]), (None, ["a.example"]))


JOINED = """
import subprocess, sys
sys.path.insert(0, {tests!r})
import fake_agent, os, re
hit = re.search(r"Read (/[^\\n]+?\\.md) and follow", sys.argv[1]) or re.search(r"also in `([^`]+?\\.md)`", sys.argv[1])
p = subprocess.run([{ham!r}, "notes", "T001.do"], capture_output=True, text=True, timeout=60)
fake_agent.act(hit[1][:-3] + ".json", {{"worker": {{"T001": {{"write": {{
    "said.txt": os.environ["HAM_EGRESS"] + "\\n" + p.stdout + p.stderr}}}}}}}})
"""


class WholeRun(Case):
    def setUp(self):
        super().setUp()
        from test_board import BoardTeam
        os.environ["HAM_NO_ASK"] = "1"
        self.t = BoardTeam(self.tmp, names=())
        self.addCleanup(self.t.close)

    def join(self, name="alice", **kw):
        proj = self.tmp / name
        if not proj.exists():
            subprocess.run(["git", "clone", "-q", "--no-local", str(self.t.remote), str(proj)], check=True)
            self.t.tokens[name] = self.t.hub.invite(name, ["build"])
            self.t.hub.handle([], now=self.t.clock)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            n, _ = nodemod.join(proj, name, hub=self.t.url, token=self.t.tokens[name], **kw)
        who = json.loads((proj / ".ham-node" / "node.json").read_text())
        return n, (who.get("egress"), who.get("egress_allow")), out.getvalue()

    def test_joining_again_keeps_the_limit_and_says_so(self):
        self.assertEqual(self.join()[1:], ((None, None), ""))
        self.assertEqual(self.join(mode="closed", allow=["pypi", "a.example"])[1:],
                         (("closed", ["pypi", "a.example"]), ""))
        n, kept, said = self.join()
        self.assertEqual(kept, ("closed", ["pypi", "a.example"]))
        self.assertIn("egress closed; allowed hosts pypi, a.example", said)
        self.assertEqual(n.cfg["egress"], "closed")
        self.assertEqual(self.join(mode="log")[1], ("log", ["pypi", "a.example"]))
        self.assertEqual(self.join(allow=["b.example"])[1], ("log", ["b.example"]))
        path = n.dir / "node.json"
        before = path.read_text()
        for bad in ({"allow": ["*"]}, {"mode": "shut"}, {"sandbox": False}):
            with self.assertRaises(HamError):
                self.join(**bad)
            self.assertEqual(path.read_text(), before)
        self.assertEqual(self.join(mode="off", sandbox=False)[1], (None, ["b.example"]))
        path.write_text(json.dumps({**json.loads(before), "egress": "shut"}))
        with self.assertRaisesRegex(HamError, "shut"):
            self.join()
        path.write_text("{")
        with self.assertRaisesRegex(HamError, "--egress"):
            self.join()

    @unittest.skipUnless(netns(), "no network namespace can be made here")
    def test_a_closed_node_does_a_task_of_a_hub_on_localhost(self):
        t, ham = self.t, str(HERE.parent / "bin" / "ham")
        script = self.tmp / "alice" / "agent.py"
        n, _, _ = self.join(agent_cmd=f"{sys.executable} {script} {{prompt}}")
        script.write_text(JOINED.format(tests=str(HERE), ham=ham))
        t.post("a note", kind="do", check="tests", approved=True)
        t.hub.cycle(now=t.clock)
        agent = [ham, "-C", str(n.proj), "agent", "--no-self-update", "--parallel", "1", "--idle", "0.02",
                 "--egress", "closed"]
        p = subprocess.run(agent, capture_output=True, text=True, timeout=100)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)          # no word of what this program needs
        self.assertIn("the agent command `", p.stderr)
        self.assertEqual(t.board()["items"]["T001"]["state"], "open")
        p = subprocess.run([*agent, "--allow", "model.example"], capture_output=True, text=True, timeout=100)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("network closed (egress closed: 2 hosts allowed", p.stdout)
        st = t.go(nodes=[n])
        self.assertEqual(st["items"]["T001"]["state"], "completed", p.stdout + p.stderr)
        self.assertEqual(t.main("said.txt"), "closed\nno new notes")     # the hub said so: out of reach is an error


if __name__ == "__main__":
    unittest.main()
