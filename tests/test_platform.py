"""Publishing as a GitHub App (githubapp.py) and checks in GitHub Actions (actions.py), against a stand-in GitHub:
an API that checks each signature and token, with a real git repository behind it that runs what is dispatched."""
from __future__ import annotations

import base64
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from hamstercule import actions, board, engine, gate, githubapp, hubs  # noqa: E402
from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.ws import WS, HamError, Workspace  # noqa: E402
import fake_agent  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402
from test_team import Team, sh  # noqa: E402

REPO = "acme/app"


def no_shell(cmd, *a, real=subprocess.Popen, **kw):
    """In place of the hub's Popen: git runs, a check's command does not."""
    if kw.get("shell"):
        raise AssertionError("a check ran on the hub")
    return real(cmd, *a, **kw)


ID = {"GIT_AUTHOR_NAME": "p", "GIT_AUTHOR_EMAIL": "p@x", "GIT_COMMITTER_NAME": "p", "GIT_COMMITTER_EMAIL": "p@x"}


class GitHub:
    """What the hub asks of api.github.com, and a runner that runs a dispatched check for real."""

    def __init__(self, tmp, pem):
        self.tmp, self.bare, self.pem = Path(tmp), Path(tmp) / "github.git", pem
        sh(self.tmp, "init", "-q", "--bare", str(self.bare))
        hook = self.bare / "hooks" / "post-receive"         # every push is on record, also of a ref deleted later
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ncat >> '{self.tmp}/pushed'\n")
        hook.chmod(0o755)
        self.on = True                      # is the App installed on the repository?
        self.calls, self.runs, self.pulls, self.minted, self.leaked = [], {}, [], 0, []
        self.fail = None                    # a step that fails before the check
        self.conclude = None                # what a run ends as instead of running
        self.hang = False
        self.unreadable = False             # a finished job's log is not given
        self.fires = False                  # does a ref that is no branch or tag start workflows?
        self.shown = 0                      # looks at a commit before the runs its push started are listed; None: never
        self.late = 0                       # times each log is refused before it is given
        self.refuse = 0                     # this many dispatches are refused
        self.serial = False                 # one machine only: no two runs at one moment
        self.garble = lambda log: log       # what becomes of a log
        self.looks, self.asked = {}, {}     # looks at each commit; times each log was asked for
        self.numbers = threading.Lock()     # dispatches come side by side
        self.life = 3600
        hub = self

        class Api(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def say(self, code, data=None, **headers):
                body = data if isinstance(data, bytes) else json.dumps(data).encode() if data is not None else b""
                self.send_response(code)
                for k, v in {"Content-Length": str(len(body)), **headers}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def answer(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                hub.calls.append((self.command, self.path, body))
                hub.answer(self, self.command, self.path.split("?")[0], body, self.headers.get("Authorization") or "")
            do_GET = do_POST = answer

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def signed(self, auth) -> bool:
        """Is this a JWT the App's key signed, for now and for no longer than GitHub takes?"""
        head, claims, sig = auth.removeprefix("Bearer ").split(".")
        raw = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        (self.tmp / "sig").write_bytes(raw(sig))
        pub = subprocess.run(["openssl", "pkey", "-in", str(self.pem), "-pubout", "-out", str(self.tmp / "pub")])
        ok = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.tmp / "pub"), "-signature",
                             str(self.tmp / "sig")], input=f"{head}.{claims}".encode(), capture_output=True)
        c = json.loads(raw(claims))
        return pub.returncode == ok.returncode == 0 and c["iss"] == "42" and c["iat"] <= time.time() < c["exp"] \
            and c["exp"] - time.time() <= 600

    def answer(self, h, method, path, body, auth):
        if path.startswith("/blob/"):
            if auth:
                self.leaked.append(path)
            return h.say(200, self.runs[int(path.split("/")[2])]["log"].encode())
        if path.startswith("/users/"):
            return h.say(200, {"type": "Organization" if path.endswith("acme") else "User"})
        if path == "/app-manifests/thecode/conversions":
            return h.say(201, {"id": 42, "slug": "hamstercule-acme", "owner": {"login": "acme"},
                               "pem": self.pem.read_text(), "client_secret": "never kept"})
        if path in (f"/repos/{REPO}/installation", "/app/installations") or path.startswith("/app/installations/"):
            if not self.signed(auth):
                return h.say(401, {"message": "bad signature"})
            if path == "/app/installations":
                return h.say(200, [{"id": 7, "account": {"login": "acme"}}] if self.on else [])
            if not self.on:
                return h.say(404, {"message": "Not Found"})
            if method == "GET":
                return h.say(200, {"id": 7})
            self.minted += 1
            ends = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self.life))
            return h.say(201, {"token": f"ghs_{self.minted}", "expires_at": ends})
        if auth != f"Bearer ghs_{self.minted}":
            return h.say(401, {"message": "Bad credentials"})
        path = path.removeprefix(f"/repos/{REPO}")
        if path == "":
            return h.say(200, {"default_branch": "main"})
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(h.path).query))
        if path == "/actions/runs":
            sha = query["head_sha"]
            self.looks[sha] = self.looks.get(sha, 0) + 1
            return h.say(200, {"workflow_runs": self.push_runs(sha) if self.shown is not None and
                               self.looks[sha] > self.shown else []})
        if path in (f"/contents/{actions.PATH}", f"/contents/{actions.PROBE_PATH}"):
            got = subprocess.run(["git", "show", f"{query.get('ref', 'main')}:{path.removeprefix('/contents/')}"],
                                 cwd=self.bare, capture_output=True)
            return h.say(200, {"content": base64.encodebytes(got.stdout).decode()}) if got.returncode == 0 \
                else h.say(404, {"message": "Not Found"})
        if path == "/pulls":
            if method == "POST":
                self.pulls.append({**body, "html_url": "https://github.com/acme/app/pull/1"})
                return h.say(201, self.pulls[-1])
            return h.say(200, self.pulls)
        if path.endswith("/dispatches"):
            with self.numbers:
                if self.refuse:
                    self.refuse -= 1
                    return h.say(403, {"message": "secondary rate limit"})
                n = len(self.runs) + 1
                self.runs[n] = {}
            self.runs[n] = self.work(n, body)
            return h.say(200, {"workflow_run_id": n})
        m = re.fullmatch(r"/actions/runs/(\d+)(/jobs|/cancel)?", path)
        if m and m[2] == "/cancel":
            self.runs[int(m[1])]["canceled"] = True
            return h.say(202, {})
        if m:
            r = self.runs[int(m[1])]
            return h.say(200, {"jobs": [r["job"]]} if m[2] else {"status": "queued" if self.hang else "completed"})
        m = re.fullmatch(r"/actions/jobs/(\d+)/logs", path)
        if m and self.unreadable:
            return h.say(503, {"message": "Service Unavailable"})
        if m:
            self.asked[m[1]] = self.asked.get(m[1], 0) + 1
            if self.asked[m[1]] <= self.late:
                return h.say(404, {"message": "Not Found"})
        if m:
            return h.say(302, None, Location=f"{self.url}/blob/{m[1]}")
        h.say(404, {"message": f"nothing at {path}"})

    def work(self, n, body) -> dict:
        """The runner: a fresh checkout of the commit, the command, and GitHub's own words around its output."""
        said, inputs, tree = [], body["inputs"], self.tmp / f"runner{n}"
        steps = [("Set up job", "success"), ("Get the change", "success")]
        result = self.conclude or "success"
        if self.fail:
            steps = [(k, "failure" if k == self.fail else c) for k, c in steps if k != self.fail] + [(self.fail, "failure")]
            result = "failure"
        elif not self.conclude:
            sh(self.tmp, "clone", "-q", "-n", str(self.bare), str(tree))
            sh(tree, "fetch", "-q", "origin", inputs["commit"])
            sh(tree, "checkout", "-q", inputs["commit"])
            p = subprocess.run(["timeout", inputs["seconds"], "sh", "-c", inputs["command"]], cwd=tree,
                               capture_output=True, text=True)
            said = ["##[group]Run actions/checkout@v7", "[command]/usr/bin/git version", "##[endgroup]",
                    '##[group]Run timeout --kill-after=10 "$HAM_SECONDS" sh -c "$HAM_COMMAND"', "env:",
                    f"  HAM_COMMAND: {inputs['command']}", f"  HAM_SECONDS: {inputs['seconds']}", "##[endgroup]",
                    *(p.stdout + p.stderr).splitlines()]
            steps.append((actions.STEP, "failure" if p.returncode else "success"))
            result = "failure" if p.returncode else "success"
            if p.returncode:                # a signal's as the shell around the command gives it: 137 for a kill
                code = p.returncode if p.returncode > 0 else 128 - p.returncode
                said.append(f"##[error]Process completed with exit code {code}.")
        said.append("Post job cleanup.")
        began, ended = (f"2026-12-22T10:{n:02}:04Z", f"2026-12-22T10:{n:02}:11Z") if self.serial else \
            ("2026-12-22T10:00:04Z", "2026-12-22T10:00:11Z")
        return {"inputs": inputs, "ref": body["ref"], "refs": self.refs(),
                "log": self.garble("\n".join(f"2026-12-22T10:00:00.1234567Z {ln}" for ln in said)),
                "job": {"id": n, "conclusion": result, "html_url": f"https://github.com/acme/app/actions/runs/{n}",
                        "created_at": "2026-12-22T10:00:00Z", "started_at": began, "completed_at": ended,
                        "steps": [{"name": k, "conclusion": c} for k, c in steps]}}

    def push_runs(self, sha) -> list:
        """The runs that pushes of this commit started: GitHub takes the workflows from the pushed commit."""
        record, out = self.tmp / "pushed", []
        for ln in record.read_text().splitlines() if record.exists() else []:
            _, new, ref = ln.split()
            if new != sha or not (ref.startswith(("refs/heads/", "refs/tags/")) or self.fires):
                continue
            for name in sh(self.bare, "ls-tree", "-r", "--name-only", sha, githubapp.WORKFLOWS).split():
                if re.search(r"^on: push$", sh(self.bare, "show", f"{sha}:{name}"), re.M):
                    out.append({"head_sha": sha, "event": "push", "path": name,
                                "html_url": f"https://github.com/{REPO}/actions/runs/99"})
        return out

    def refs(self) -> list:
        return sh(self.bare, "for-each-ref", "--format=%(refname)").split()


class Platform(unittest.TestCase):
    pem = None

    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.keys.cleanup)
        cls.pem = Path(cls.keys.name) / "app.pem"
        subprocess.run(["openssl", "genrsa", "-traditional", "-out", str(cls.pem), "2048"], check=True, capture_output=True)

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        (self.tmp / "gh").mkdir()
        self.gh = GitHub(self.tmp / "gh", self.pem)
        self.addCleanup(self.gh.close)
        for p in (unittest.mock.patch.dict(os.environ, {"HAM_CONFIG_DIR": str(self.tmp / "config")}),
                  unittest.mock.patch.object(githubapp, "API", self.gh.url),
                  unittest.mock.patch.multiple(actions, POLL=0.02, TRIAL_SLEEP=0, TRIAL_LOG=5.0, SEEN=5.0, GRACE=0.2)):
            p.start()
            self.addCleanup(p.stop)
        githubapp._TOKENS.clear()

    def app(self):
        return githubapp.save({"id": 42, "slug": "hamstercule-acme", "owner": {"login": "acme"},
                               "pem": self.pem.read_text()})

    def team(self, mirror=True, workflow=True, new=BoardTeam, **kw):
        """A run whose project is on the stand-in GitHub. git is sent there by an address rewrite."""
        (self.tmp / "t").mkdir()
        t = new(str(self.tmp / "t"), **kw)
        self.addCleanup(t.close)
        root = t.hub.root
        sh(root, "config", f"url.{self.gh.bare}.insteadOf", f"https://github.com/{REPO}.git")
        sh(root, "remote", "add", "github", f"git@github.com:{REPO}.git")
        sh(root, "push", "-q", str(self.gh.bare), "main:main")
        if workflow:
            self.commit({actions.PATH: actions.template()})
        if mirror:
            hubmod.set_mirror(root, "github", out=lambda *a: None)
        return t

    def commit(self, files, branch="main") -> str:
        """A person's push to the project's branch on GitHub."""
        with tempfile.TemporaryDirectory(dir=self.tmp) as d:
            sh(Path(d), "clone", "-q", "-b", branch, str(self.gh.bare), "c")
            c = Path(d) / "c"
            for name, text in files.items():
                (c / name).parent.mkdir(parents=True, exist_ok=True)
                (c / name).write_text(text)
            sh(c, "add", "-A")
            subprocess.run(["git", "commit", "-qm", "by hand"], cwd=c, check=True, env={**os.environ, **ID})
            sh(c, "push", "-q", "origin", branch)
            return sh(c, "rev-parse", "HEAD")

    def on_github(self, t):
        with t.hub.ws.lock():
            team = t.hub.team()
            team["check_on"] = "github"
            t.hub.save_team(team)


class App(Platform):
    def test_the_key_is_private_and_a_token_is_for_one_repository_and_used_again(self):
        self.assertFalse(githubapp.installed(REPO))                 # no App here: GitHub is not even asked
        self.assertEqual(self.gh.calls, [])
        self.app()
        self.assertEqual(os.stat(githubapp.key_path()).st_mode & 0o777, 0o600)
        self.assertTrue(githubapp.installed(REPO))
        self.assertEqual(githubapp.token("Acme/App".lower()), "ghs_1")
        asked = [c for c in self.gh.calls if c[0] == "POST"]
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0][2], {"repositories": ["app"], "permissions": githubapp.PERMISSIONS})
        self.assertNotIn("workflows", githubapp.PERMISSIONS)

    def test_a_token_about_to_end_or_taken_back_is_replaced(self):
        self.app()
        self.gh.life = 60
        self.assertNotEqual(githubapp.token(REPO), githubapp.token(REPO))
        self.gh.life = 3600
        githubapp.token(REPO)
        self.gh.minted += 1                                         # GitHub no longer takes the one held here
        self.assertEqual(githubapp.call(REPO, "GET", "")["default_branch"], "main")

    def test_not_installed_is_a_no_and_a_github_that_is_away_is_not(self):
        self.app()
        self.gh.on = False
        self.assertFalse(githubapp.installed(REPO))
        with unittest.mock.patch.object(githubapp, "API", "http://127.0.0.1:9"), \
                self.assertRaisesRegex(HamError, "cannot reach GitHub"):
            githubapp.installed(REPO)

    def test_git_gets_the_token_in_its_environment_and_no_login_of_a_person(self):
        self.app()
        self.team(mirror=False)
        env = githubapp.auth_env(REPO)
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertIn(("credential.helper", ""), pairs)
        self.assertEqual(pairs[-1][0], "http.https://github.com/.extraHeader")
        self.assertEqual(base64.b64decode(pairs[-1][1].split()[-1]).decode(), "x-access-token:ghs_1")

    def test_the_app_is_made_with_the_persons_browser(self):
        seen = {}

        def get(url):
            class Stay(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **kw):
                    return None
            try:
                with urllib.request.build_opener(Stay).open(url, timeout=10) as r:
                    return r.status, r.read().decode(), r.headers
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.read().decode(), e.headers

        def person(address):
            root = address.rsplit("/", 1)[0]
            seen["guess"] = get(root + "/")[0]
            page = get(address)[1]
            seen["form"] = re.search(r"action='([^']+)'", page)[1]
            seen["manifest"] = json.loads(re.search(r'name=manifest value="([^"]+)"', page)[1].replace("&quot;", '"'))
            state = seen["form"].split("state=")[1]
            seen["forged"] = get(f"{address}/done?code=thecode&state=other")[0]
            seen["back"] = get(f"{address}/done?code=thecode&state={state}")

        app = githubapp.create("acme", out=lambda *a: None, host="127.0.0.1", opened=person, wait=10)
        self.assertEqual((seen["guess"], seen["forged"], seen["back"][0]), (404, 404, 302))
        self.assertEqual(seen["back"][2]["Location"], "https://github.com/apps/hamstercule-acme/installations/new")
        self.assertTrue(seen["form"].startswith("https://github.com/organizations/acme/settings/apps/new?state="))
        self.assertEqual(seen["manifest"]["default_permissions"], githubapp.PERMISSIONS)
        self.assertFalse(seen["manifest"]["hook_attributes"]["active"])
        self.assertEqual(githubapp.load(), app)
        self.assertNotIn("never kept", (githubapp.folder() / "github-app.json").read_text())
        lines = []
        self.assertEqual(githubapp.command(None, out=lines.append), 0)      # there is one: said, not made again
        self.assertIn("installed for acme", lines[0])

    def test_hub_new_clones_as_the_app(self):
        self.app()
        self.team(mirror=False)
        conf = self.tmp / "gitconfig"
        conf.write_text(f'[url "{self.gh.bare}"]\n\tinsteadOf = https://github.com/{REPO}.git\n')
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(conf)}), \
                unittest.mock.patch.object(hubs.shutil, "which", lambda x, real=shutil.which: None if x == "gh" else real(x)):
            hubs.clone(REPO, self.tmp / "cloned")
        self.assertTrue((self.tmp / "cloned" / "calc.py").exists())
        self.assertNotIn("ghs_", (self.tmp / "cloned" / ".git" / "config").read_text())


class Publishing(Platform):
    def test_only_landed_work_is_published_and_the_pull_request_is_opened(self):
        self.app()
        t = self.team()
        self.assertTrue(t.hub.team()["github_app"])
        good, bad = t.post("add mul", check="tests"), t.post("break it", check="tests")
        t.go({"worker": {good: {"append": {"calc.py": MUL}}, bad: {"write": {"BROKEN": "x"}}}},
             until=lambda st: st["items"][good]["state"] == "completed" and st["items"][bad]["attempt"] > 1)
        t.hub.push()
        self.assertEqual(t.hub.mirror_error, "")
        self.assertIn("def mul", sh(self.gh.bare, "show", "ham/main:calc.py"))
        self.assertTrue(sh(t.hub.root, "for-each-ref", "refs/heads/ham/try/"))      # the hub has the failed attempt
        self.assertEqual([r for r in self.gh.refs() if re.search(r"tasks|try|draft|sub", r)], [])
        t.hub.track_upstream()
        self.assertTrue(self.gh.pulls)
        self.assertEqual((self.gh.pulls[0]["head"], self.gh.pulls[0]["base"]), ("ham/main", "main"))
        self.assertEqual(t.hub.team()["pr_url"], "https://github.com/acme/app/pull/1")

    def test_with_the_app_gone_nothing_is_published_with_another_login(self):
        self.app()
        t = self.team()
        self.gh.on = False
        githubapp._TOKENS.clear()
        before = sh(self.gh.bare, "for-each-ref")
        a = t.post("add mul", check="tests")
        t.go({"worker": {a: {"append": {"calc.py": MUL}}}})
        t.hub.push()
        self.assertIn("404", t.hub.mirror_error)
        self.assertEqual(sh(self.gh.bare, "for-each-ref"), before)
        self.assertIn("def mul", t.main())                          # the run itself goes on

    def test_a_run_without_the_app_publishes_as_before(self):
        t = self.team(mirror=False)
        sh(t.hub.root, "remote", "set-url", "github", str(self.gh.bare))
        hubmod.set_mirror(t.hub.root, "github", out=lambda *a: None)
        self.assertNotIn("github_app", t.hub.team())
        a = t.post("add mul", check="tests")
        t.go({"worker": {a: {"append": {"calc.py": MUL}}}})
        t.hub.push()
        self.assertTrue([r for r in self.gh.refs() if r.startswith("refs/heads/ham/tasks/")])
        self.assertEqual(self.gh.calls, [])

    def test_an_agent_cannot_change_a_workflow_and_a_persons_change_comes_in(self):
        self.app()
        t = self.team()
        a = t.post("add ci", check="tests")
        with self.assertRaisesRegex(AssertionError, "ci.yml: agents may not change workflows"):     # refused at hand-in
            t.go({"worker": {a: {"write": {".github/workflows/ci.yml": "on: push\n"}, "append": {"calc.py": MUL}}}})
        self.assertNotIn("ci.yml", sh(t.hub.root, "ls-tree", "-r", "--name-only", board.MAIN))
        root = t.hub.root
        self.commit({".github/workflows/ci.yml": "on: pull_request\n"})
        t.hub._upstream_at = 0
        t.hub.track_upstream()
        theirs = sh(root, "rev-parse", "refs/ham/upstream")
        self.assertIn("ci.yml", sh(root, "ls-tree", "-r", "--name-only", board.MAIN))
        old = sh(root, "rev-parse", f"{theirs}^")
        self.assertEqual(githubapp.workflow_edits(root, old, theirs, theirs), [])           # taken in from GitHub
        self.assertEqual(githubapp.workflow_edits(root, old, theirs, None), [".github/workflows/ci.yml"])
        self.assertEqual(githubapp.workflow_edits(root, theirs, old, theirs), [".github/workflows/ci.yml"])     # taken out


class Checks(Platform):
    def test_a_check_runs_on_github_and_never_on_the_hub(self):
        self.app()
        t = self.team()
        self.on_github(t)
        a = t.post("add mul", check="tests")
        with unittest.mock.patch.object(board.subprocess, "Popen", no_shell):
            st = t.go({"worker": {a: {"append": {"calc.py": MUL}}}})
        self.assertEqual(st["items"][a]["state"], "completed")
        run = self.gh.runs[1]
        self.assertEqual(run["ref"], actions.BRANCH)
        self.assertEqual((run["inputs"]["name"], run["inputs"]["command"]), ("tests", "python3 check.py"))
        cand = run["inputs"]["commit"]
        self.assertIn(f"refs/ham/check/{cand}", run["refs"])                    # there to be fetched, on no branch
        self.assertEqual([r for r in run["refs"] if r.startswith("refs/heads/") and
                          sh(self.gh.bare, "rev-parse", r) == cand and r != "refs/heads/ham/main"], [])
        self.assertFalse([r for r in self.gh.refs() if "/check/" in r])         # and gone afterwards
        self.assertEqual(sh(self.gh.bare, "ls-tree", "-r", "--name-only", actions.BRANCH), actions.PATH)
        self.assertEqual(sh(self.gh.bare, "rev-list", "--count", actions.BRANCH), "1")
        chk = t.ws.read_json(t.ws.p("board", a, "check.1.json"))
        self.assertEqual((chk["ok"], chk["seconds"], chk["queued"]), (True, 7.0, 4.0))
        self.assertEqual(self.gh.leaked, [])                                    # a log is fetched without the token

    def result(self, t, cmd="exit 0", timeout=20):
        return actions.run(t.hub, "tests", sh(t.hub.root, "rev-parse", board.MAIN), cmd, timeout)

    def test_a_failure_carries_its_exit_code_and_its_last_words(self):
        self.app()
        t = self.team()
        got = self.result(t, "echo '##[endgroup]'; echo the sum is wrong; exit 3")      # none of GitHub's own lines
        self.assertEqual((got["ok"], got["exit"], got["tail"]), (False, 3, "##[endgroup]\nthe sum is wrong"))
        self.assertEqual(board.infra(got), "")
        got = self.result(t, "sleep 5", timeout=1)
        self.assertEqual((got["ok"], got["exit"], got["timed_out"]), (False, None, 1))
        self.assertEqual(board.infra(got), "")
        self.gh.fail = "Install"                                    # a step of the project's own: the change's doing
        got = self.result(t)
        self.assertEqual((got["exit"], board.infra(got)), (1, ""))
        self.assertIn("'Install'", got["tail"])

    def test_what_github_could_not_run_is_no_verdict_and_the_change_waits(self):
        self.app()
        t = self.team()
        for attr, value in (("fail", "Get the change"), ("conclude", "cancelled")):
            setattr(self.gh, attr, value)
            self.assertEqual(board.infra(self.result(t)), actions.NOT_RUN, attr)
            setattr(self.gh, attr, None)
        self.on_github(t)
        self.gh.conclude = "cancelled"
        a = t.post("add mul", check="tests")
        with unittest.mock.patch.object(board.subprocess, "Popen", no_shell):
            st = t.go({"worker": {a: {"append": {"calc.py": MUL}}}},
                      until=lambda st: st["items"][a]["state"] == "checking")
            self.assertEqual((st["items"][a]["state"], st["items"][a]["attempt"]), ("checking", 1))
            self.gh.conclude = None
            t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["items"][a]["state"], "completed")

    def test_a_run_that_never_starts_is_canceled(self):
        self.app()
        t = self.team()
        self.gh.hang = True
        with unittest.mock.patch.object(actions, "QUEUE", 0):
            got = self.result(t, timeout=0.2)
        self.assertEqual(board.infra(got), actions.NOT_RUN)
        self.assertTrue(self.gh.runs[1]["canceled"])
        t.hub.stop.set()                                            # the hub stops: no verdict either way
        self.assertEqual((self.result(t)["ok"], self.gh.runs[2]["canceled"]), (None, True))
        t.hub.stop.clear()

    def test_a_workflow_that_could_leak_is_refused(self):
        self.assertEqual(actions.unfit(actions.template()), "")
        t = actions.template()
        for text, why in ((t + "        env: {K: '${{ secrets.KEY }}'}\n", "a secret"),
                          (t + "    secrets: inherit\n", "a secret"),
                          (t.replace("contents: read", "contents: write"), "to write"),
                          (t.replace("  contents: read", "  id-token: write"), "to write"),
                          (t.replace("permissions:\n  contents: read\n", ""), "limit its token"),
                          (t.replace("name: Run the check", "name: Other"), "no step named")):
            self.assertIn(why, actions.unfit(text))

    def test_turning_it_on_asks_for_the_workflow_then_tries_it(self):
        self.app()
        t = self.team(workflow=False)
        lines = []
        self.assertEqual(actions.turn_on(t.hub, lines.append), 1)
        self.assertIn(f"https://github.com/{REPO}/new/main?filename=", lines[0])
        self.assertNotIn("check_on", t.hub.team())
        self.commit({actions.PATH: actions.template()})
        self.gh.conclude = "cancelled"
        self.assertEqual(actions.turn_on(t.hub, lines.append), 1)
        self.assertNotIn("check_on", t.hub.team())
        self.gh.conclude = None
        self.assertEqual(actions.turn_on(t.hub, lines.append), 0)
        self.assertEqual(t.hub.team()["check_on"], "github")
        actions.switch(t.hub, "hub")
        self.assertNotIn("check_on", t.hub.team())

    def test_without_the_app_it_cannot_be_turned_on(self):
        t = self.team(mirror=False)
        with self.assertRaisesRegex(HamError, "ham hub app"):
            actions.turn_on(t.hub, lambda *a: None)
        self.on_github(t)
        self.assertEqual(board.infra(board.run_check(t.hub, "tests", sh(t.hub.root, "rev-parse", board.MAIN))),
                         actions.NOT_RUN)


class Trial(Platform):
    """`ham hub checks github`: the trial, its report, and what it decides."""
    GOOD = dict(run="works", score="works", together="works", log="works", push="not known")

    def setUp(self):
        super().setUp()
        self.app()
        self.t = self.team()

    def probe(self, text=None):
        """What the hub and then a person do, once."""
        root = self.t.hub.root
        sh(root, "push", "-q", str(self.gh.bare), f"{actions.alone(root, b'x')}:refs/heads/{actions.PROBE}")
        self.commit({actions.PROBE_PATH: text or actions.PROBE_TEXT}, actions.PROBE)

    def tidy(self, dispatches=4):
        self.assertEqual(len([c for c in self.gh.calls if c[1].endswith("/dispatches")]), dispatches)
        self.assertEqual([r for r in self.gh.refs() if "/ham/check/" in r or f"{actions.PROBE}-" in r], [])

    def go(self, **want) -> dict:
        self.gh.calls.clear()
        parts = actions.trial(self.t.hub, REPO)
        self.assertEqual({k: p["state"] for k, p in parts.items()}, {**self.GOOD, **want}, parts)
        self.tidy()
        return {k: p["text"] for k, p in parts.items()}

    def turn(self, code, on, *words, **want) -> str:
        """`ham hub checks github` ends with `code`; it said `words`, and the report holds the five results."""
        self.gh.calls.clear()
        self.t.ws.p(actions.REPORT).unlink(missing_ok=True)
        lines = []
        self.assertEqual(actions.turn_on(self.t.hub, lines.append), code, lines)
        said, page = "\n".join(lines), self.t.ws.p(actions.REPORT).read_text()
        self.assertEqual(self.t.hub.team().get("check_on"), "github" if on else None)
        for word in words:
            self.assertIn(word, said)
        self.assertIn("4 short runs", lines[0])
        for k, state in {**self.GOOD, **want}.items():
            self.assertIn(f"  {actions.TITLES[k]}: {state}. ", said)
            self.assertIn(f"| {actions.TITLES[k]} | {state} | ", page)
        self.assertIn(REPO, page)
        self.assertIn(self.gh.url, page)                            # a stand-in's report cannot pass for GitHub's
        self.assertIn(time.strftime("%Y-", time.gmtime()), page)
        self.tidy()
        return said

    def test_all_good_with_the_probe_though_runs_are_listed_late(self):
        self.probe()
        self.gh.shown = 3
        text = self.go(push="none")
        self.assertIn("all 229003 characters on stdout and 3 on stderr", text["score"])
        self.assertIn("4 of 4 passed, 4 at one moment", text["together"])
        self.assertRegex(text["push"], r"starts no workflow: .* listed after \d+\.\d s")
        self.assertIn(f"refs/heads/{actions.PROBE}", self.gh.refs())
        pushed = [ln.split()[2] for ln in (self.gh.tmp / "pushed").read_text().splitlines()
                  if set(ln.split()[1]) != {"0"}]                   # the ref goes first, so its run has the longer time
        self.assertRegex(" ".join(pushed[-2:]), rf"^refs/ham/check/\w+ refs/heads/{actions.PROBE}-\w+$")

    def test_the_first_time_the_probes_branch_is_made_and_the_second_gives_an_answer(self):
        said = self.turn(0, True, "still not known: Workflows started by a push")
        self.assertEqual(sh(self.gh.bare, "ls-tree", "-r", "--name-only", actions.PROBE), actions.PATH)
        url = urllib.parse.urlsplit(re.search(r"https://\S+/new/\S+", said)[0])
        self.assertEqual(url.path, f"/{REPO}/new/{actions.PROBE}")
        form = dict(urllib.parse.parse_qsl(url.query))
        self.assertEqual(form, {"filename": actions.PROBE_PATH, "value": actions.PROBE_TEXT})
        self.assertIn(url.query, self.t.ws.p(actions.REPORT).read_text())
        made = sh(self.gh.bare, "rev-parse", actions.PROBE)
        self.go()                                                   # not pressed yet: asked for again, nothing made
        self.assertEqual(sh(self.gh.bare, "rev-parse", actions.PROBE), made)
        self.commit({form["filename"]: form["value"].replace("\n", "\r\n")}, actions.PROBE)      # as a browser sends it
        self.assertNotIn("not known", self.turn(0, True, push="none"))

    def test_a_push_that_starts_a_workflow_keeps_checks_off_github(self):
        self.probe()
        self.gh.fires, self.gh.shown = True, 3
        self.turn(1, False, "checks stay where they are: a push to refs/ham/check/ starts workflows", "ham-probe.yml",
                  push="started")

    def test_the_projects_own_workflow_starts(self):
        self.commit({".github/workflows/ci.yml": "on: push\n"})
        root = self.t.hub.root
        sh(root, "fetch", "-q", str(self.gh.bare), "main")
        sh(root, "update-ref", "refs/heads/ham/main", "FETCH_HEAD")
        self.gh.fires = True
        self.assertIn(".github/workflows/ci.yml", self.go(push="started")["push"])
        self.assertNotIn(f"refs/heads/{actions.PROBE}", self.gh.refs())

    def test_silence_without_the_controls_run_is_not_an_answer(self):
        self.probe()
        self.gh.shown = None
        with unittest.mock.patch.object(actions, "SEEN", 0.3):
            self.assertIn("not listed within 0.3 s", self.go()["push"])

    def test_a_probe_that_is_another_file_is_not_pushed(self):
        self.probe(actions.PROBE_TEXT.replace("echo started", "echo other"))
        self.assertIn("is not the file this trial gives", self.go()["push"])

    def test_a_refused_push_of_the_probe_is_not_known_and_leaves_nothing(self):
        self.probe()

        def push(root, repo, *specs, real=actions.push):
            if any(f":refs/heads/{actions.PROBE}-" in x and not x.startswith(":") for x in specs):
                raise HamError("could not push: refused")
            return real(root, repo, *specs)
        with unittest.mock.patch.object(actions, "push", push):
            self.assertIn("could not push: refused", self.go()["push"])

    def test_a_log_that_is_late(self):
        self.gh.late = 3
        self.go()
        self.gh.asked.clear()
        with unittest.mock.patch.object(actions, "LOG_WAIT", 0.01):
            said = self.turn(0, True, "a score waits 0.01 s (LOG_WAIT", log="failed")
        self.assertRegex(said, r"read \d+\.\d, \d+\.\d, \d+\.\d, \d+\.\d s after the run was seen to end \(asked every 0.02 s")
        self.assertRegex(said, r"the longest wait for a log was \d+\.\d s")

    def test_a_log_that_never_comes(self):
        self.gh.unreadable = True
        with unittest.mock.patch.object(actions, "TRIAL_LOG", 0.2):
            self.turn(0, True, "this run has no rounds", "the longest wait for a log was over 0.2 s", "a score waits 30 s",
                      "still not known: How soon a log", score="failed", log="not known")

    def test_a_log_that_is_cut(self):
        self.gh.garble = lambda log: re.sub(r"\n[^\n]*ham-end \w+ 0(?=\n)", "", log)
        self.turn(0, True, "this run has no rounds", "not all there in the log", score="failed")

    def test_one_dispatch_is_refused(self):
        self.gh.refuse = 1
        self.gh.calls.clear()
        parts = actions.trial(self.t.hub, REPO)                     # any of the four, the noisy one too
        self.assertEqual((parts["run"]["state"], parts["together"]["state"]), ("works", "failed"))
        self.assertIn("3 of 4 passed", parts["together"]["text"])
        self.assertIn("secondary rate limit", parts["together"]["text"])
        self.tidy()

    def test_an_unexpected_error_is_one_runs_failure(self):
        def outcome(repo, run_id, *a, real=actions.outcome):
            if run_id == 2:
                raise RuntimeError("odd")
            return real(repo, run_id, *a)
        self.gh.calls.clear()
        with unittest.mock.patch.object(actions, "outcome", outcome):
            parts = actions.trial(self.t.hub, REPO)
        self.assertEqual((parts["run"]["state"], parts["together"]["state"]), ("works", "failed"))
        self.assertIn("RuntimeError: odd", parts["together"]["text"])
        self.tidy()

    def test_one_machine_at_a_time_is_not_four_at_once(self):
        self.gh.serial = True
        self.turn(0, True, "4 of 4 passed, 1 at one moment", "keep `parallel` at 1", together="failed")

    def test_nothing_runs(self):
        self.gh.conclude = "cancelled"
        want = dict(run="failed", score="not known", together="failed")
        self.turn(1, False, "checks stay where they are: no run passed", "ended as 'cancelled'", **want)
        self.on_github(self.t)
        self.turn(1, True, "on GitHub already and are not switched off: no run passed", "`ham hub checks hub`", **want)


def binpack(tmp):
    """examples/binpack as a set-up project next to its remote (test_team.project)."""
    root, remote = tmp / "hub", tmp / "remote.git"
    sh(tmp, "init", "-q", "--bare", str(remote))
    shutil.copytree(HERE.parent / "examples" / "binpack", root)
    sh(root, "init", "-q", "-b", "main")
    ws = engine.init(root, "binpack", "min", "python3 tools/score.py {artifact}")
    cfg = ws.p("config.toml")
    cfg.write_text(cfg.read_text().replace("protected = []", 'protected = ["tools/score.py", "data/items.json"]')
                   .replace("[runner]\n", '[runner]\nwrap = "sh -c {cmd}"\n', 1))
    ws = Workspace(root)
    ws.freeze()
    sh(root, "add", "-A")
    sh(root, "commit", "-qm", "project")
    sh(root, "remote", "add", "origin", str(remote))
    sh(root, "push", "-q", "origin", "main")
    return ws, remote


class Scores(Platform):
    """A candidate scored in GitHub Actions: the local score, or no verdict."""
    SAME = ("ok", "score", "returncode", "stdout_tail", "stderr_tail")

    def setUp(self):
        super().setUp()
        self.app()
        p = unittest.mock.patch.object(actions, "LOG_WAIT", 0.1)
        p.start()
        self.addCleanup(p.stop)

    def pack(self):
        t = self.team(new=Team, make=binpack, names=())
        self.on_github(t)
        t.hub._upstream_at = 0
        t.hub.track_upstream()
        self.ws, self.root = t.hub.ws, t.hub.root
        return t

    def remote(self, artifact="baseline.json", do=gate.run_eval):
        with unittest.mock.patch.object(gate.subprocess, "Popen", no_shell):
            return do(self.ws, artifact)

    def both(self, artifact="baseline.json", cmd=None):
        self.ws.cfg["eval"]["cmd"] = cmd or self.ws.cfg["eval"]["cmd"]
        away, self.ws.offload = self.ws.offload, None
        here = gate.run_eval(self.ws, artifact)
        self.ws.offload = away
        there = self.remote(artifact)
        self.assertEqual([there[k] for k in self.SAME], [here[k] for k in self.SAME])
        self.assertEqual(there["executor"], "GitHub Actions")
        return there

    def refused(self, why, artifact="baseline.json"):
        """No verdict, and nothing written about the candidate."""
        path = self.ws.p("rounds", "gate.json")
        with self.assertRaisesRegex(gate.NoVerdict, why):
            self.remote(do=lambda ws, _: engine.run_gates(ws, [{"path": path, "artifact": artifact, "source": "R001/P1"}]))
        self.assertFalse(path.exists())

    def files(self, n) -> dict:
        """What the commit of run n holds: {path: its mode and blob}."""
        out = sh(self.gh.bare, "ls-tree", "-r", self.gh.runs[n]["inputs"]["commit"])
        return {ln.split("\t")[1]: ln.split("\t")[0] for ln in out.splitlines()}

    def test_the_example_scores_as_it_does_here_and_only_it_is_pushed(self):
        self.pack()
        self.assertEqual(self.both()["score"], 32.0)
        self.assertEqual(self.gh.runs[1]["inputs"]["name"], "score")
        self.assertFalse([r for r in self.gh.refs() if "/check/" in r])
        up = sh(self.root, "rev-parse", "refs/ham/upstream")
        self.assertEqual(sh(self.gh.bare, "rev-parse", self.gh.runs[1]["inputs"]["commit"] + "^"), up)
        (self.root / "bad.json").write_text('{"assign": [0]}')
        self.assertEqual(self.both("bad.json")["returncode"], 1)
        cand = self.ws.p("rounds", "R001", "P1", "work", "c")               # ignored by git, a directory, a program
        cand.mkdir(parents=True)
        shutil.copy(self.root / "baseline.json", cand / "a, b.json")
        (cand / "run").write_text("#!/bin/sh\npython3 tools/score.py \"$HAM_ARTIFACT/a, b.json\"\n")
        (cand / "run").chmod(0o755)
        self.assertEqual(self.both(self.ws.rel(cand), "{artifact}/run")["score"], 32.0)
        got, theirs = self.files(3), sh(self.gh.bare, "ls-tree", "-r", "main", "--", actions.PATH)
        self.assertEqual(sorted(f for f in got if f.startswith(WS)),
                         [f"{self.ws.rel(cand)}/a, b.json", f"{self.ws.rel(cand)}/run"])
        self.assertEqual(got[actions.PATH], theirs.split("\t")[0])          # not in the hub's HEAD: GitHub's own
        head = sh(self.root, "ls-tree", "-r", "--name-only", "HEAD").split()
        self.assertEqual(sorted(f for f in got if not f.startswith((WS, ".github"))),
                         sorted(f for f in head if not f.startswith(WS)))

    def test_long_and_noisy_output_and_every_way_to_read_a_score(self):
        self.pack()
        cfg = self.ws.cfg["eval"]
        cmd = ("echo best 7; echo '{\"v\": 4}'; python3 -c \"print('x' * 200000)\"; echo score 5; "
               "echo '##[error]Process completed with exit code 9.'; echo score 6; echo late 3 >&2")
        got = self.both(cmd=cmd)
        self.assertEqual((got["score"], got["stderr_tail"]), (6.0, "late 3\n"))
        cfg["score_regex"] = r"best (\d+)"
        self.assertEqual(self.both()["score"], 7.0)
        cfg.update(score_regex="", score_json="v")
        self.assertEqual(self.both()["score"], 4.0)
        cfg.update(score_json="", confirm=2)
        got = self.remote(do=lambda ws, a: engine.evaluate(ws, {"artifact": a}, None))
        self.assertEqual((got["runs"], got["score"]), ([6.0, 6.0], 6.0))

    def test_an_evaluator_that_hangs_or_is_killed_is_a_failed_score(self):
        self.pack()
        cfg = self.ws.cfg["eval"]
        cfg["cmd"] = "kill -9 $PPID; sleep 5"
        self.assertRegex(self.remote()["error"], "shell was killed on GitHub Actions")
        cfg["cmd"] = "echo score 3; exit 124"                       # its own code, not GitHub's timeout
        self.assertEqual((self.remote()["returncode"], self.remote()["error"][:20]), (124, "evaluator exited 124"))
        cfg.update(cmd="sleep 5", timeout=1)
        self.assertEqual(self.remote()["error"], "evaluator timed out after 1s on GitHub Actions")

    def test_what_did_not_run_is_no_verdict(self):
        t = self.pack()
        for attr, value, why in (("conclude", "cancelled", "ended as 'cancelled'"),
                                 ("fail", "Get the change", "'Get the change' failed"), ("fail", "Install", "'Install' failed"), ("unreadable", True, "could not be read")):
            setattr(self.gh, attr, value)
            self.refused(why)
            setattr(self.gh, attr, None)
        with unittest.mock.patch.object(actions, "said", lambda log, real=actions.said: real(log)[:-40]):
            self.refused("is incomplete")
        with unittest.mock.patch.object(actions, "QUEUE", -10 ** 6):
            self.refused("no result after")
        self.gh.hang = True
        t.hub.stop.set()
        self.refused("the hub is stopping")
        t.hub.stop.clear()
        self.gh.hang = False
        self.ws.cfg["eval"]["compute"] = "gpu"
        self.refused("GPU")
        self.ws.cfg["eval"]["compute"] = ""
        self.assertEqual(self.remote()["score"], 32.0)

    def test_what_git_does_not_hold_is_refused_before_anything_is_pushed(self):
        self.pack()
        before, cfg = self.gh.refs(), self.ws.cfg["eval"]
        (self.root / "README.md").write_text("edited\n")
        self.refused("differ from the last commit: README.md")
        self.refused("README.md. GitHub scores the last commit: commit these changes or undo them")
        sh(self.root, "checkout", "-q", "README.md")
        (self.root / ".git" / "info" / "exclude").write_text("data/secret.json\n")
        (self.root / "data" / "secret.json").write_text("1")
        cfg["protected"].append("data/secret.json")
        self.ws.freeze()
        self.refused("data/secret.json is protected but not in git")
        self.refused("so GitHub would not have it: commit it, or, if it must stay private, run `ham hub checks hub`")
        cfg["protected"].pop()
        frozen = self.ws.freeze()
        self.ws.write_json(self.ws.p("frozen.json"), {**frozen, "data/items.json": {"sha": "0" * 64}})      # as with git-lfs
        self.refused("data/items.json is protected and differs from git's copy")
        self.ws.freeze()
        (self.root / "link.json").symlink_to("baseline.json")
        (self.root / "dir").mkdir()
        (self.root / "dir" / "in").symlink_to("../data")
        for artifact, why in (("link.json", "under a link"), ("dir", "holds a link"), ("dir/in/items.json", "under a link"),
                              ("data", "protected path data/items.json"), ("tools/score.py", "protected path")):
            self.refused(why, artifact)
        self.assertEqual((self.gh.runs, self.gh.refs()), ({}, before))
        shutil.copy(self.root / "baseline.json", self.root / "old.json")
        (self.root / "baseline.json").write_text('{"assign": [0]}')         # the artifact itself may be a tracked file
        self.assertEqual(self.both()["returncode"], 1)

    def test_four_at_once_each_get_their_own_score(self):
        self.pack()
        self.ws.cfg["eval"]["cmd"] = "cat {artifact}"
        todo = []
        for n in range(4):
            (self.root / f"c{n}.txt").write_text(f"score {n // 2}\n" if n < 2 else f"score {n}\n")      # two are equal
            todo.append({"path": self.ws.p("rounds", f"g{n}.json"), "artifact": f"c{n}.txt", "source": f"R001/P{n}"})
        self.remote(do=lambda ws, _: engine.run_gates(ws, todo))
        self.assertEqual([self.ws.read_json(j["path"])["score"] for j in todo], [0.0, 0.0, 2.0, 3.0])
        self.assertEqual(len({r["inputs"]["commit"] for r in self.gh.runs.values()}), 4)
        self.assertFalse([r for r in self.gh.refs() if "/check/" in r])

    def test_a_round_waits_for_github_while_the_board_goes_on(self):
        t = self.team(new=Team, names=("alice",), rounds=1)
        self.on_github(t)
        hub, node = t.hub, t.nodes["alice"]
        t.play(until=lambda v: v["phase"] == "prove")
        hub.inline = False                                          # as served: work() is called by its own thread
        gates = lambda: list(t.ws.p("rounds", "R001").glob("P*/gate.json"))
        with unittest.mock.patch.object(gate.subprocess, "Popen", no_shell):
            for _ in range(10):
                for task in node.next(1)["tasks"]:
                    fake_agent.act(task["prompt_file"][:-3] + ".json")
                    self.assertTrue(node.submit(task["id"])["ok"])
                hub.cycle(now=t.clock)
            self.assertTrue(t.ws.state()["gates_due"])
            self.gh.unreadable = True
            with t.ws.lock():
                st = board.load(t.ws)
                a = board.post(t.ws, st, "add a note", now=t.clock)
                board.save(t.ws, st)
            for _ in range(20):
                hub.cycle(now=t.clock)
                for task in node.next(1)["tasks"]:
                    fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"write": {"note.txt": "x"}}}})
                    self.assertTrue(node.submit(task["id"])["ok"])
                hub.work(t.clock)
                if board.load(t.ws)["items"][a]["state"] == "completed":
                    break
            self.assertEqual((board.load(t.ws)["items"][a]["state"], gates()), ("completed", []))
            self.assertIn("could not be read", t.events("score_infra")[0]["why"])
            self.gh.unreadable = False
            hub.work(t.clock + 60)
        self.assertEqual(len(gates()), 3)
        self.assertTrue(all(json.loads(g.read_text())["executor"] == "GitHub Actions" for g in gates()))

    def scored(self, artifact="baseline.json", shell=no_shell, **job) -> dict:
        """One candidate through run_gates."""
        path = self.ws.p("rounds", "gate.json")
        with unittest.mock.patch.object(gate.subprocess, "Popen", shell):
            engine.run_gates(self.ws, [{"path": path, "artifact": artifact, "source": "R001/P1", **job}])
        res = self.ws.read_json(path)
        path.unlink()
        return res

    def test_an_evaluator_that_reads_private_data_runs_here_only_with_the_owners_word(self):
        t = self.pack()
        cfg, ran = self.ws.cfg["eval"], []
        plain = cfg["cmd"]
        engine.set_baseline(self.ws, "baseline.json")
        self.ws.p("local", "held.py").write_text("print('score', 5)")
        held, there = f"python3 {WS}/local/held.py", len(self.gh.runs)

        def shell(cmd, *a, real=subprocess.Popen, **kw):
            if kw.get("shell"):
                ran.append(cmd)
            return real(cmd, *a, **kw)
        for key, cmd, job, goes in (("heldout_cmd", held, {}, 1), ("final_cmd", held, {"final": True}, 0),
                                    ("cmd", f"python3 ./{WS}//local/held.py {{artifact}}", {}, 0)):
            cfg.update(cmd=plain, heldout_cmd="", final_cmd="", private_on_hub="true")      # only a literal true counts
            cfg[key] = cmd
            why = re.escape(f"[eval] {key} (`{cmd}`)") + "(?s:.*)private_on_hub"
            self.refused(why)
            with self.assertRaisesRegex(gate.NoVerdict, "private_on_hub"):                  # asked for by itself too
                self.remote(do=lambda ws, a: gate.run_eval(ws, a, cmd))
            actions.switch(t.hub, "hub")
            said = []
            self.assertEqual((actions.turn_on(t.hub, said.append), len(said)), (1, 1))
            self.assertRegex(said[0], why)
            self.assertNotIn("check_on", t.hub.team())
            self.on_github(t)
            self.assertEqual((len(self.gh.runs), ran), (there, []))
            cfg["private_on_hub"] = True
            ran.clear()
            champion = goes or job.get("final", 0)                                          # it is compared there first
            self.assertEqual(self.scored(shell=shell, **job)["score"], 32.0 if goes else 5.0)
            self.assertTrue(ran and all("held.py" in c for c in ran), ran)
            self.assertEqual(len(self.gh.runs), there + goes + champion)
            there, ran[:] = len(self.gh.runs), []
        cfg.update(cmd=plain, heldout_cmd=held, final_cmd="")
        actions.switch(t.hub, "hub")
        said = []
        self.assertEqual(actions.turn_on(t.hub, said.append), 0)
        self.assertTrue(any("go on reading members' files" in x for x in said))

    def test_an_evaluator_too_long_for_a_hosted_job_is_refused(self):
        self.pack()
        self.ws.cfg["eval"]["timeout"] = actions.LONGEST + 1
        self.refused("its timeout is 19801 s")
        with unittest.mock.patch.object(board, "offloaded", return_value=True):
            self.assertEqual(actions.unmovable(self.ws), "")
        self.assertEqual(self.gh.runs, {})

    def test_the_champion_is_scored_there_first_and_once(self):
        t = self.pack()
        cfg = self.ws.cfg["eval"]
        (self.root / ".git" / "info" / "exclude").write_text("tools/bins.py\n")
        (self.root / "tools" / "bins.py").write_text("EXTRA = 1\n")
        (self.root / "tools" / "more.py").write_text("import bins\nprint('score', 31 + bins.EXTRA)\n")
        sh(self.root, "add", "-A", "tools")
        sh(self.root, "commit", "-qm", "an evaluator that needs an ignored file")
        cfg["cmd"] = "python3 tools/more.py {artifact}"
        actions.switch(t.hub, "hub")
        engine.set_baseline(self.ws, "baseline.json")
        said = []
        self.assertEqual(actions.turn_on(t.hub, said.append), 1)
        self.assertRegex(said[-1], "recorded score 32.0(?s:.*)fails on GitHub(?s:.*)No module named 'bins'")
        self.assertNotIn("check_on", t.hub.team())
        self.on_github(t)
        for _ in range(2):
            self.refused("No module named 'bins'")
        names = lambda: [r["inputs"]["name"] for r in self.gh.runs.values()]
        self.assertEqual(names(), ["trial"] * 4 + ["score"])                       # the bad answer is kept
        sh(self.root, "add", "-f", "tools/bins.py")
        sh(self.root, "commit", "-qm", "the file it needs")
        self.gh.unreadable = True
        self.refused("could not be read")                                   # no answer: asked again
        self.gh.unreadable = False
        n = len(names())
        for _ in range(3):
            self.assertEqual(self.scored()["score"], 32.0)
        self.assertEqual(len(names()), n + 1 + 3)
        cfg["score_regex"] = r"score (\d)"                                  # another evaluator: asked again
        self.refused(r"recorded score 32.0\) scores 3.0 on GitHub(?s:.*)min_delta set to its noise")
        self.refused("scores 3.0 on GitHub")
        self.assertEqual(len(names()), n + 5)
        cfg["min_delta"] = 29.0
        self.assertEqual(self.scored()["score"], 3.0)
        self.assertEqual(len(names()), n + 7)

    def test_a_run_with_rounds_moves_only_when_a_score_comes_back(self):
        t = self.pack()
        actions.switch(t.hub, "hub")
        said = []
        self.gh.garble = lambda log: re.sub(r"\n[^\n]*ham-end \w+ 0(?=\n)", "", log)
        self.assertEqual(actions.turn_on(t.hub, said.append), 1)
        self.assertIn("checks stay where they are: a score does not come back whole", said[-1])
        self.assertIn("| A noisy score comes back whole | failed |", self.ws.p(actions.REPORT).read_text())
        self.assertNotIn("check_on", t.hub.team())
        self.gh.garble = lambda log: log
        self.assertEqual(actions.turn_on(t.hub, said.append), 0)
        self.assertEqual(t.hub.team()["check_on"], "github")

    def test_ham_score_on_the_hubs_machine_goes_there_and_a_members_copy_scores_itself(self):
        t = self.pack()
        self.ws = Workspace(self.root)                                      # as `ham score` opens it
        self.assertEqual(self.remote()["executor"], "GitHub Actions")
        self.assertEqual(self.remote(do=engine.set_baseline)["executor"], "GitHub Actions")
        copy = self.tmp / "copy"
        shutil.copytree(self.root, copy, ignore=shutil.ignore_patterns(".git", "local"))
        got = gate.run_eval(Workspace(copy), "baseline.json")
        self.assertEqual((got["score"], got.get("executor"), len(self.gh.runs)), (32.0, None, 2))

    def test_a_round_with_a_private_evaluator_waits_and_the_board_goes_on(self):
        t = self.team(new=Team, names=("alice",), rounds=1)
        hub, node, cfg = t.hub, t.nodes["alice"], t.hub.ws.cfg["eval"]
        t.play(until=lambda v: v["phase"] == "prove")
        self.on_github(t)
        cfg["heldout_cmd"] = f"test -d {WS}/local && echo score 1"
        hub.inline = False                                                  # as served
        gates = lambda: list(t.ws.p("rounds", "R001").glob("P*/gate.json"))

        def turn(scenario=None):
            hub.cycle(now=t.clock)
            for task in node.next(1)["tasks"]:
                fake_agent.act(task["prompt_file"][:-3] + ".json", scenario)
                self.assertTrue(node.submit(task["id"])["ok"])
        for _ in range(10):
            turn()
        self.assertTrue(t.ws.state()["gates_due"])
        with t.ws.lock():
            st = board.load(t.ws)
            a = board.post(t.ws, st, "add a note", now=t.clock)
            board.save(t.ws, st)
        with unittest.mock.patch.object(gate.subprocess, "Popen", no_shell):
            for _ in range(20):
                turn({"worker": {a: {"write": {"note.txt": "x"}}}})
                hub.work(t.clock)
                if board.load(t.ws)["items"][a]["state"] == "completed":
                    break
        self.assertEqual((board.load(t.ws)["items"][a]["state"], gates()), ("completed", []))
        self.assertFalse([r for r in self.gh.runs.values() if r["inputs"]["name"] == "score"])
        (event,) = t.events("score_infra")
        self.assertIn("ham hub checks hub", event["why"])
        cfg["private_on_hub"] = True
        hub.work(t.clock + 60)
        self.assertEqual({json.loads(g.read_text())["executor"] for g in gates()}, {"GitHub Actions"})
        self.assertEqual(len(gates()), 3)
        held = [json.loads(f.read_text()) for f in t.ws.p("local", "heldout").glob("*.json")]
        self.assertEqual([(x["score"], x.get("executor")) for x in held], [(1.0, None)] * 4)
        self.assertEqual(len([r for r in self.gh.runs.values() if r["inputs"]["name"] == "score"]), 4)


if __name__ == "__main__":
    unittest.main()
