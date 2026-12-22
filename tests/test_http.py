"""The hub's HTTP face under bad input: every request gets an answer, and a bad one costs nothing but itself."""
import http.client
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import gate  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_team import Team  # noqa: E402


class BadInput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Team(self.tmp.name, names=("alice",), rounds=1)
        self.addCleanup(self.t.close)
        self.token = self.t.tokens["alice"]

    def call(self, method, path, body=None, token=True, raw=None, extra=None):
        c = http.client.HTTPConnection("127.0.0.1", self.t.server.server_address[1], timeout=10)
        headers = {"Authorization": f"Bearer {self.token}"} if token else {}
        headers.update(extra or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        out = (r.status, dict(r.getheaders()), r.read())
        c.close()
        return out

    def test_a_number_that_is_not_one_is_refused_at_once(self):
        t0 = time.time()
        for path in ("/v1/events?since=0&wait=nan", "/v1/tasks?since=abc", "/v1/published?gen=x",
                     "/v1/recall?q=a&n=many", "/v1/events?since=0&wait=inf"):
            status, _, body = self.call("GET", path)
            self.assertEqual(status, 400, path)
            self.assertIn("not a number", json.loads(body)["error"])
        self.assertLess(time.time() - t0, 5)                    # wait=nan used to hold the thread for ever

    def test_an_envelope_that_is_not_an_object_is_refused(self):
        status, _, body = self.call("POST", "/v1/envelope", [1, 2])
        self.assertEqual(status, 400)
        status, _, body = self.call("POST", "/v1/envelope", {"proto": 2, "seq": "x", "type": "want", "body": {}})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["ok"])
        status, _, body = self.call("POST", "/v1/envelope", {"proto": 2, "seq": 0, "type": "want", "body": [1]})
        self.assertFalse(json.loads(body)["ok"])

    def test_a_handler_that_fails_answers_and_the_turn_is_kept(self):
        status, _, body = self.call("POST", "/v1/envelope", {"proto": 2, "seq": 0, "type": "want", "body": {"n": "x"}})
        self.assertEqual(status, 200)
        self.assertIn("could not apply", json.loads(body)["error"])
        status, _, body = self.call("GET", "/v1/status")      # and the hub goes on serving
        self.assertEqual(status, 200)

    def test_the_sign_in_link_sets_only_a_real_token(self):
        status, headers, _ = self.call("GET", "/?token=x%0d%0aSet-Cookie:%20evil=1", token=False)
        self.assertEqual(status, 401)
        self.assertNotIn("evil", json.dumps(headers))
        status, headers, _ = self.call("GET", f"/?token={self.token}", token=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Set-Cookie"], f"ham_token={self.token}; HttpOnly; SameSite=Strict; Path=/")

    def test_the_status_and_index_pages_ship_a_dark_theme_toggle_allowed_by_csp(self):
        import base64
        import hashlib
        import re
        from hamstercule import hubs
        status, headers, body = self.call("GET", "/")
        self.assertEqual(status, 200)
        page = body.decode()
        csp = headers["Content-Security-Policy"]
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{digest}'", csp)
        self.assertNotIn("script-src 'unsafe-inline'", csp)
        for html_page in (page, hubs.index_html([], "box.example.ts.net")):
            self.assertIn("id=theme-toggle", html_page)
            self.assertIn(":root[data-theme=dark]", html_page)
            self.assertIn("prefers-color-scheme:dark", html_page)
            self.assertIn(f"<script>{scripts[0]}</script>", html_page)

    def test_the_page_an_invite_link_opens(self):
        import base64
        import hashlib
        import re
        from unittest import mock
        from hamstercule import peers
        kept = lambda: {p: p.read_bytes() for p in self.t.ws.p("local").rglob("*") if p.is_file()}
        before = kept()
        for path in ["/join", "/run/join"] * 25:
            status, headers, body = self.call("GET", path, token=False)
            self.assertEqual(status, 200, path)
        self.assertEqual(kept(), before)
        page, csp = body.decode(), headers["Content-Security-Policy"]
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 2)
        for script in scripts:
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode("ascii")
            self.assertRegex(csp, rf"script-src [^;]*'sha256-{re.escape(digest)}'")
        self.assertIn("form-action 'none'", csp)
        plain = re.sub(r"<[^>]+>", "", re.sub(r"<(script|style)>.*?</\1>", "", page, flags=re.S))
        self.assertRegex(plain, r"install\.sh \| HAM_INVITE=CODE sh -s -- join http://127\.0\.0\.1:\d+ --background\n")
        self.assertIn("put it in place of CODE", plain)
        self.assertNotIn("signed in as", plain)
        for path in ("/join", "/run/join"):
            self.assertEqual(self.call("GET", path, token=False, extra={"Tailscale-Funnel-Request": "?1"})[0], 403)
        status, _, body = self.call("GET", "/join", token=False, extra={"Host": "x<script>alert(1)</script>"})
        self.assertEqual(status, 400)
        self.assertNotIn(b"<script", body)
        self.assertEqual(self.call("GET", "/v1/library/join", token=False)[0], 401)
        self.t.hub.trust_identity = True
        with mock.patch.object(peers, "from_tailscale", return_value=True):
            _, _, body = self.call("GET", "/join", token=False, extra={"Tailscale-User-Login": "<img src=x>@x.com"})
        self.assertIn(b"signed in as <b>&lt;img src=x&gt;@x.com</b>", body)
        self.assertNotIn(b"<img", body)


class Evaluator(unittest.TestCase):
    def test_a_timeout_ends_everything_the_evaluator_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            from test_rounds import make_repo
            ws = make_repo(Path(tmp))
            ws = Workspace(ws.root if hasattr(ws, "root") else ws)
            ws.cfg["eval"]["timeout"] = 1
            mark, pid = Path(tmp) / "alive", Path(tmp) / "pid"
            t0 = time.time()
            res = gate.run_eval(ws, "x", cmd=f"sleep 3 & echo $! > {pid}; wait; touch {mark}")
            self.assertIn("timed out", res["error"])
            self.assertLess(time.time() - t0, 2.5)
            child, deadline = int(pid.read_text()), time.time() + 2
            while alive(child) and time.time() < deadline:     # the shell's child went with it: no need to wait
                time.sleep(0.05)                                # out the 3 s it would have slept
            self.assertFalse(alive(child))
            self.assertFalse(mark.exists())


def alive(pid) -> bool:
    """A process still running (a zombie waiting to be reaped has ended)."""
    if Path("/proc/self/stat").exists():
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


if __name__ == "__main__":
    unittest.main()
