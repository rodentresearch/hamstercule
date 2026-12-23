"""The hub's HTTP surface, the index, the deploy units and the web and Tailscale clients, against what a hostile
caller or a hostile page would try: each fix stays put."""
import http.client
import ipaddress
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import httpd, hubs, tailscale, web  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_team import Team  # noqa: E402


def setUpModule():
    """These tests stand in for `tailscale serve`, sending its header themselves: the hub's check that a
    connection came from tailscaled (peers.from_tailscale) is tested in test_security."""
    from hamstercule import peers
    patch = unittest.mock.patch.object(peers, "from_tailscale", return_value=True)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


HERE = Path(__file__).resolve().parent


class Served(unittest.TestCase):
    """A hub on 127.0.0.1, as `tailscale serve` would reach it, and as anything else on the machine can."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Team(self.tmp.name, names=("alice",), rounds=1)
        self.addCleanup(self.t.close)
        self.token = self.t.tokens["alice"]

    def call(self, method, path, body=None, token=True, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.t.server.server_address[1], timeout=10)
        h = {**({"Authorization": f"Bearer {self.token}"} if token else {}), **(headers or {})}
        if raw is not None:                 # sent as it is: framing a client library would refuse to write
            c.putrequest(method, path, skip_host="Host" in h)
            for k, v in h.items():
                c.putheader(k, v)
            c.endheaders(raw)
        else:
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        out = (r.status, dict(r.getheaders()), r.read())
        c.close()
        return out

    # S2 ---------------------------------------------------------------------------------------------------------
    def test_join_sh_never_puts_a_hostile_host_header_in_its_shell_line(self):
        status, _, body = self.call("GET", "/join.sh", token=False, headers={"Host": "x$(touch /tmp/pwned)"})
        self.assertEqual(status, 400)
        self.assertNotIn(b"$(touch", body)
        self.assertIn(b"ham hub password --url", body)
        status, _, body = self.call("GET", "/join.sh", token=False, headers={"Host": "x';id;'"})
        self.assertEqual(status, 400)
        port = self.t.server.server_address[1]
        status, headers, body = self.call("GET", "/run-a/join.sh", token=False)        # under a proxy's path
        self.assertEqual(status, 200)
        self.assertIn(f'bin/ham" join http://127.0.0.1:{port} "$@"', body.decode())
        self.assertEqual(subprocess.run(["sh", "-n"], input=body).returncode, 0)
        with self.t.ws.lock():
            team = self.t.hub.team()
            team["url"] = "https://hub.example/$(reboot)"
            self.t.hub.save_team(team)
        self.assertEqual(self.call("GET", "/join.sh", token=False)[0], 400)            # the remembered one too
        self._join_sh_is_not_served_to_the_internet_or_at_any_path_that_ends_in_it()

    def _join_sh_is_not_served_to_the_internet_or_at_any_path_that_ends_in_it(self):
        self.assertEqual(self.call("GET", "/join.sh", token=False, headers={"Tailscale-Funnel-Request": "?1"})[0], 403)
        self.assertEqual(self.call("GET", "/v1/library/join.sh", token=False)[0], 401)  # an API path: needs a key

    # S3 ---------------------------------------------------------------------------------------------------------
    def test_a_negative_chunk_size_is_refused_not_subtracted(self):
        env = json.dumps({"proto": 2, "seq": 0, "type": "want", "body": {}}).encode()
        hostile = b"-ffff\r\n\r\n" + b"%x\r\n" % len(env) + env + b"\r\n0\r\n\r\n"
        status, headers, body = self.call("POST", "/v1/envelope", raw=hostile, headers={"Transfer-Encoding": "chunked"})
        self.assertEqual(status, 400)
        self.assertIn("not a hex number", json.loads(body)["error"])
        self.assertEqual(headers.get("Connection"), "close")
        with socket.create_connection(("127.0.0.1", self.t.server.server_address[1]), timeout=10) as s:
            s.sendall(b"POST /v1/envelope HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.token.encode()
                      + b"\r\nTransfer-Encoding: chunked\r\n\r\n" + b"%x\r\n" % len(env) + env)
            s.shutdown(socket.SHUT_WR)                                      # ends without its last chunk
            self.assertIn(b" 400 ", s.makefile("rb").readline())          # an error, not an empty body taken
        self._a_chunked_request_that_is_not_a_push_is_read_whole()

    def _a_chunked_request_that_is_not_a_push_is_read_whole(self):
        env = json.dumps({"proto": 2, "seq": 0, "type": "want", "body": {}}).encode()
        framed = b"%x\r\n" % 10 + env[:10] + b"\r\n" + b"%x\r\n" % (len(env) - 10) + env[10:] + b"\r\n0\r\n\r\n"
        status, _, body = self.call("POST", "/v1/envelope", raw=framed, headers={"Transfer-Encoding": "chunked"})
        self.assertEqual(status, 200, body)
        big = b"%x\r\n" % (httpd.MAX_BODY + 1) + b"x" * (httpd.MAX_BODY + 1) + b"\r\n0\r\n\r\n"
        self.assertEqual(self.call("POST", "/v1/envelope", raw=big, headers={"Transfer-Encoding": "chunked"})[0], 413)

    # S1 ---------------------------------------------------------------------------------------------------------
    def serve(self, **kw):
        """httpd.serve as `ham hub serve` runs it, stopped after its first cycle."""
        said = []

        def stop(*a, **k):
            raise KeyboardInterrupt
        with unittest.mock.patch.object(self.t.hub, "cycle", stop):
            httpd.serve(self.t.hub, "127.0.0.1", 0, every=1, out=said.append, **kw)
        return said

    def test_a_spoofed_tailscale_login_is_not_believed_on_loopback_without_being_told_to(self):
        said = self.serve()
        self.assertFalse(self.t.hub.trust_identity)
        self.assertIn("--trust-tailscale-headers", said[0])
        pw = self.t.hub.password()
        status, _, body = self.call("POST", "/v1/login", {"password": pw, "name": "laptop", "owner": "sam"},
                                    token=False, headers={"Tailscale-User-Login": "alice@github"})
        got = json.loads(body)
        self.assertEqual((status, got["owner"], got["verified"]), (200, "sam", False))   # not alice@github
        status, _, _ = self.call("GET", "/", token=False, headers={"Tailscale-User-Login": "alice@github"})
        self.assertEqual(status, 401)
        self.serve(trust_headers=True)
        self.assertTrue(self.t.hub.trust_identity)
        self.t.hub.ws.cfg["team"]["trust_tailscale_headers"] = True
        self.serve()
        self.assertTrue(self.t.hub.trust_identity)

    # H-Sec2 -----------------------------------------------------------------------------------------------------
    def test_the_sign_in_link_redirects_only_to_this_site_and_keeps_its_cookie_to_its_path(self):
        for path in (f"////evil.example/?token={self.token}", f"/\\evil.example/?token={self.token}",
                     f"//evil.example?token={self.token}"):
            status, headers, _ = self.call("GET", path, token=False)
            self.assertEqual(status, 303, path)
            self.assertRegex(headers["Location"], r"^/[^/\\]", path)
        status, headers, _ = self.call("GET", f"/run-a/?token={self.token}", token=False)
        self.assertEqual(headers["Location"], "/run-a/")
        self.assertIn("Path=/run-a", headers["Set-Cookie"])
        self.assertNotIn("Secure", headers["Set-Cookie"])                     # plain http: it would be dropped
        status, headers, _ = self.call("GET", f"/?token={self.token}", token=False,
                                       headers={"X-Forwarded-Proto": "https"})
        self.assertTrue(headers["Set-Cookie"].endswith("; Secure"))
        for k in ("Referrer-Policy", "X-Content-Type-Options", "X-Frame-Options", "Content-Security-Policy"):
            self.assertIn(k, headers)

    def test_the_status_page_is_not_served_to_the_internet_even_with_a_token(self):
        status, _, _ = self.call("GET", f"/?token={self.token}", token=False,
                                 headers={"Tailscale-Funnel-Request": "?1"})
        self.assertEqual(status, 403)
        self._a_key_carried_to_another_person_does_not_open_the_status_page()

    def _a_key_carried_to_another_person_does_not_open_the_status_page(self):
        self.t.hub.trust_identity = True
        with self.t.ws.lock():
            team = self.t.hub.team()
            team["members"]["alice"]["login"] = "alice@github"
            self.t.hub.save_team(team)
        self.assertEqual(self.call("GET", "/", headers={"Tailscale-User-Login": "alice@github"})[0], 200)
        self.assertEqual(self.call("GET", "/", headers={"Tailscale-User-Login": "bob@github"})[0], 401)

    # medium -----------------------------------------------------------------------------------------------------
    def test_requests_are_routed_by_whole_path_segments_and_delete_reads_nothing(self):
        self.assertEqual(self.call("GET", "/mcp-tools/v1/status")[0], 200)        # a run called mcp-tools
        self.assertEqual(self.call("GET", "/mcp")[0], 405)
        status, headers, _ = self.call("DELETE", "/v1/status")
        self.assertEqual((status, headers.get("Allow")), (405, "GET, POST"))
        status, headers, _ = self.call("GET", "/v1/status", token=False)
        self.assertEqual((status, headers.get("Connection")), (401, "close"))
        # `tailscale serve` sends many agents' requests down one kept-alive connection: a body read whole (a key
        # renewal's `{}`) leaves the next request intact
        c = http.client.HTTPConnection("127.0.0.1", self.t.server.server_address[1], timeout=10)
        for path in ("/v1/token", "/v1/envelope"):
            c.request("POST", path, body=json.dumps({} if path == "/v1/token" else
                                                    {"proto": 2, "seq": 0, "type": "want", "body": {}}).encode(),
                      headers={"Authorization": f"Bearer {self.token}"})
            r = c.getresponse()
            self.assertEqual(r.status, 200, (path, r.read()))
            r.read()
        c.close()

    def test_a_failure_inside_the_hub_is_not_shown_to_the_caller(self):
        with unittest.mock.patch.object(httpd, "status_json", side_effect=RuntimeError("/secret/path broke")), \
                unittest.mock.patch.object(httpd.traceback, "print_exc"):
            status, _, body = self.call("GET", "/v1/status")
        self.assertEqual(status, 500)
        self.assertNotIn(b"/secret/path", body)

    def test_an_attachment_comes_back_whole(self):
        data = os.urandom(300_000)
        status, _, body = self.call("POST", "/v1/blob", raw=data, headers={"Content-Length": str(len(data))})
        sha = json.loads(body)["sha256"]
        status, headers, got = self.call("GET", f"/v1/blob/{sha}")
        self.assertEqual((status, got), (200, data))
        self.assertEqual(self.call("GET", "/v1/blob/" + "0" * 64)[0], 404)


class Bounded(unittest.TestCase):
    def test_the_server_serves_no_more_requests_at_once_than_its_limit(self):
        busy, release, peak, lock = [0], threading.Event(), [0], threading.Lock()

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    busy[0] += 1
                    peak[0] = max(peak[0], busy[0])
                release.wait(5)
                with lock:
                    busy[0] -= 1
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        class Small(httpd.Server):
            max_threads = 3
        server = Small(("127.0.0.1", 0), Slow)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        conns = []
        for _ in range(6):
            c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            c.request("GET", "/")
            conns.append(c)
        for _ in range(50):
            if busy[0] >= 3:
                break
            threading.Event().wait(0.05)
        release.set()
        self.assertEqual([c.getresponse().status for c in conns], [200] * 6)     # the rest waited, none was lost
        self.assertEqual(peak[0], 3)
        server.shutdown()


class Fetch(unittest.TestCase):
    """H-Sec4: an agent's `ham fetch` reads the public web, not this machine or its networks."""

    def test_loopback_metadata_and_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1:9/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
                    "http://100.100.100.100/", "http://10.1.2.3/", "http://0x7f000001/", "http://localhost/"):
            with self.assertRaisesRegex(HamError, "private network", msg=url):
                web.fetch(url)
        for url in ("file:///etc/passwd", "ftp://example.org/", "HTTP:example.org"):
            with self.assertRaisesRegex(HamError, "not a web address"):
                web.fetch(url)

    def test_a_redirect_to_a_private_address_or_another_scheme_is_not_followed(self):
        where = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", where[0])
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        here, real = ipaddress.ip_address("127.0.0.1"), web.allowed
        with unittest.mock.patch.object(web, "allowed", lambda ip: ip == here or real(ip)):   # this test's server
            for to, why in (("http://169.254.169.254/latest/", "private network"), ("ftp://example.org/x", "only http")):
                where[:] = [to]
                with self.assertRaisesRegex(HamError, why):
                    web.fetch(f"http://127.0.0.1:{server.server_address[1]}/")

    def test_a_searxng_address_must_be_a_web_one(self):
        with self.assertRaisesRegex(HamError, "SEARXNG_URL"):
            web.search("x", environ={"SEARXNG_URL": "file:///etc"}, get=lambda *a: (200, "", b"{}"))

    def test_a_page_is_read_safely(self):
        page = ('<html><title>t</title><p>start of the page, long enough to count as content.</p><header><nav>menu'
                '</header><p>kept <a href=" JaVa\tScript:alert(1)">bad</a> <a href="/ok">ok</a></p></nav>'
                '<p>after the stray end tag</p>')
        got = web.fetch("https://example.org/", get=lambda u: (200, "text/html; charset=no-such-codec", page.encode()))
        self.assertIn("after the stray end tag", got["text"])
        self.assertIn("[ok](https://example.org/ok)", got["text"])
        self.assertNotIn("javascript", got["text"].lower())
        import time
        t0 = time.time()
        web.ddg_results('<a class="result__a" ' + "x" * 300_000 + '<a class="result__a" href="u">t</a>')
        self.assertLess(time.time() - t0, 2)
        rows = [{"title": "t", "url": "https://a.example/", "snippet": "s"}]
        with unittest.mock.patch.object(web, "ddg_results", return_value=rows):
            self.assertEqual(len(web.search("x", n=0, environ={}, get=lambda u: (200, "", b"ok"))["results"]), 1)


class Tailscale(unittest.TestCase):
    """H-Sec5."""

    def setUp(self):
        from test_agents import FakeTailscale
        self.ts = FakeTailscale()
        self.addCleanup(self.ts.close)
        self.cfg = tempfile.TemporaryDirectory()
        self.addCleanup(self.cfg.cleanup)
        env = unittest.mock.patch.dict(os.environ, {"HAM_TAILSCALE_API": self.ts.url, "HAM_CONFIG_DIR": self.cfg.name})
        env.start()
        self.addCleanup(env.stop)

    def test_a_token_that_is_not_one_is_refused_before_anything_is_asked(self):
        from test_agents import OWN_TOKEN
        for bad in ("tskey-api-", "tskey-api-abc", "tskey-auth-k1-x", "nope", "tskey-api-k/../x-y"):
            with self.assertRaisesRegex(HamError, "not a Tailscale access token"):
                tailscale.key_info(bad)
        self.assertEqual(self.ts.calls, [])
        self.assertFalse(tailscale.key_info(OWN_TOKEN)["scoped"])

    def test_an_answer_about_another_key_is_not_taken_for_this_one(self):
        from test_agents import OWN_TOKEN
        with unittest.mock.patch.object(tailscale, "_request", return_value={"keys": []}):
            with self.assertRaisesRegex(HamError, "did not describe"):
                tailscale.key_info(OWN_TOKEN)

    def test_the_token_goes_only_to_an_https_address_and_ids_stay_one_segment(self):
        with unittest.mock.patch.dict(os.environ, {"HAM_TAILSCALE_API": "http://evil.example/api"}):
            with self.assertRaisesRegex(HamError, "https://"):
                tailscale.api_base()
        self.assertEqual(tailscale.part("../../tailnet/-/keys"), "..%2F..%2Ftailnet%2F-%2Fkeys")

    def test_expiry_is_read_in_the_timezone_it_is_written_in(self):
        tailscale.save_credentials("tskey-api-k1-x", "2030-01-01T02:00:00+02:00")
        self.assertEqual(os.stat(tailscale.cred_path()).st_mode & 0o777, 0o600)
        self.assertAlmostEqual(tailscale.days_left(now=1893456000), 0, places=6)      # 2030-01-01T00:00:00Z
        tailscale.save_credentials("tskey-api-k1-x", "2030-01-01T00:00:00Z")
        self.assertAlmostEqual(tailscale.days_left(now=1893456000), 0, places=6)
        tailscale.cred_path().write_text(json.dumps({"expires": "2030-01-01"}))
        self.assertFalse(tailscale.configured())                                       # no token in it


class Hubs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def run_dir(self, name, members=None, people=None, public=False):
        d = self.tmp / name / ".hamstercule"
        (d / "local").mkdir(parents=True)
        (d / "team.json").write_text(json.dumps({"members": members or {}, "url": f"https://box.example/{name}"}))
        (d / "state.json").write_text(json.dumps({"status": "running"}))
        (d / "local" / "people.json").write_text(json.dumps(people or {}))
        (d / "local" / "tokens.json").write_text(json.dumps({"h1": {"member": "a1"},
                                                              "h2": {"member": "a2", "expires": 1}}))
        (d / "config.toml").write_text(f"[team]\npublic_status = {'true' if public else 'false'}\n")
        (self.tmp / f"{name}.env").write_text("HAM_PORT=8791\n" if name == "one" else "HAM_PORT=oops\n")

    def test_the_index_shows_each_caller_only_their_runs_and_no_ports(self):
        self.run_dir("one", members={"a1": {"login": "sam@github"}, "a2": {}})
        self.run_dir("two", people={"p": {"login": "kim@github"}, "q": {"login": "sam@github", "removed": True}})
        self.run_dir("pub", public=True)
        items = hubs.runs(self.tmp)
        self.assertEqual({r["name"]: r["port"] for r in items}, {"one": 8791, "two": None, "pub": None})  # oops
        self.assertEqual(next(r for r in items if r["name"] == "one")["members"], 1)    # a2's key expired
        names = lambda login: sorted(r["name"] for r in hubs.visible(items, login, "owner@github"))
        self.assertEqual(names("owner@github"), ["one", "pub", "two"])
        self.assertEqual(names("sam@github"), ["one", "pub"])
        self.assertEqual(names("kim@github"), ["pub", "two"])
        self.assertEqual(names(""), ["pub"])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with unittest.mock.patch.object(hubs, "tailnet_name", return_value=None), \
                unittest.mock.patch.object(tailscale, "self_login", return_value="owner@github"):
            threading.Thread(target=hubs.serve_index, args=(self.tmp, "127.0.0.1", port), daemon=True).start()
            import time
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    break
                except OSError:
                    time.sleep(0.05)

        def get(path, login=""):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", path, headers={"Tailscale-User-Login": login} if login else {})
            r = c.getresponse()
            out = (r.status, r.getheader("Content-Type"), r.read())
            c.close()
            return out
        status, ctype, body = get("/runs.json?x=1", "sam@github")
        self.assertEqual((status, ctype), (200, "application/json"))
        listed = json.loads(body)
        self.assertEqual(sorted(r["name"] for r in listed), ["one", "pub"])
        self.assertFalse(any("port" in r or "dir" in r for r in listed))
        self.assertEqual(get("/?x=1")[0], 200)
        self.assertEqual(get("/nope.json")[:2], (404, "text/plain; charset=utf-8"))

    def test_a_link_on_the_index_is_a_web_address_or_no_link(self):
        page = hubs.index_html([{"name": "a", "url": "javascript:alert(1)", "pr": "data:text/html,x", "status": "s",
                                 "members": 1, "open": 0, "working": 0, "done": 0, "upstream": "u"}])
        self.assertNotIn("javascript:", page)
        self.assertNotIn("data:", page)

    def test_a_run_is_not_called_index_and_a_clone_takes_no_options_from_its_url(self):
        with self.assertRaisesRegex(HamError, "--run-name"):
            hubs.new("https://example.org/x.git", name="index", root=self.tmp, service=False, publish=False)
        ran = []
        with unittest.mock.patch.object(hubs.subprocess, "run",
                                        lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")), \
                unittest.mock.patch.object(hubs.shutil, "which", return_value=None):
            hubs.clone("--upload-pack=touch /tmp/x", self.tmp / "d")
        self.assertEqual(ran[0][-3:], ["--", "--upload-pack=touch /tmp/x", str(self.tmp / "d")])

    def test_a_service_setting_is_written_so_systemd_reads_it_back_unchanged(self):
        self.assertEqual(hubs.env_value("/usr/bin:/home/x/.local/bin"), "/usr/bin:/home/x/.local/bin")
        self.assertEqual(hubs.env_value('/a b/$x"`\\'), '"/a b/\\$x\\"\\`\\\\"')
        with self.assertRaises(HamError):
            hubs.env_value("a\nHAM_PORT=1")
        lines = hubs._where('/r"oot%', "x.env", "/r/x")
        self.assertEqual(lines[1:], ['Environment="HAM_HUB_ROOT=/r\\"oot%%"', "EnvironmentFile=",
                                     'EnvironmentFile=-/r"oot%%/x.env'])
        with self.assertRaises(HamError):
            hubs._where("/r\n[Service]", "x.env", None)

    def test_setup_runs_its_commands_without_a_shell_as_the_system_says_you_are(self):
        ran = []
        steps = [("a step", False, ["sudo", "loginctl", "enable-linger", "me; rm -rf ~"])]
        with unittest.mock.patch.object(hubs, "setup_steps", return_value=steps), \
                unittest.mock.patch.object(hubs.subprocess, "run",
                                           lambda cmd, **kw: ran.append((cmd, kw)) or subprocess.CompletedProcess(cmd, 0)), \
                unittest.mock.patch.object(tailscale, "status", return_value={}):
            hubs.setup(lambda *a, **k: "y", out=lambda *a: None)
        self.assertEqual(ran, [(["sudo", "loginctl", "enable-linger", "me; rm -rf ~"], {})])
        with unittest.mock.patch.dict(os.environ, {"USER": "x; reboot"}):
            self.assertNotIn("reboot", hubs._user())


class Units(unittest.TestCase):
    def test_flags_from_an_env_file_are_split_but_never_matched_against_files(self):
        for unit, var in (("ham-agent@.service", "HAM_AGENT_FLAGS"), ("ham-node@.service", "HAM_AGENT_FLAGS"),
                          ("ham-up@.service", "HAM_UP_FLAGS")):
            text = (HERE.parent / "deploy" / unit).read_text()
            self.assertIn("ExecStart=/bin/sh -c 'set -f; exec ", text, unit)
            self.assertIn(f" ${var}'", text, unit)

    def test_the_hub_unit_trusts_tailscale_only_on_loopback(self):
        text = (HERE.parent / "deploy" / "ham-hub@.service").read_text()
        script = next(ln for ln in text.splitlines() if ln.startswith("ExecStart="))
        script = script.split("-c '", 1)[1].rstrip("'")
        for host, trusted in (("127.0.0.1", True), ("100.64.0.9", False)):
            argv = subprocess.run(["sh", "-c", script.replace("exec ", "printf '%s\\n' "), "sh"], capture_output=True,
                                  text=True, env={"HAM_HOST": host, "HAM_PORT": "1", "HAM_BIN": "ham"}).stdout.split()
            self.assertEqual("--trust-tailscale-headers" in argv, trusted, host)
        self.assertNotIn("\nNoNewPrivileges=", text)
        self.assertNotIn("\nPrivateTmp=", text)
        node = (HERE.parent / "deploy" / "ham-node@.service").read_text()
        for line in ("KillMode=mixed", "TimeoutStopSec=60", "Environment=PATH=%h/.local/bin:"):
            self.assertIn(line, node)
        self.assertIn("Wants=network-online.target", (HERE.parent / "deploy" / "ham-index.service").read_text())
        readme = (HERE.parent / "deploy" / "README.md").read_text()
        self.assertIn("--invite <code> --no-background", readme)
        self.assertNotIn("Claude credentials", readme)


if __name__ == "__main__":
    unittest.main()
