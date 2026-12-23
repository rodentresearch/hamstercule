"""Links that let in several people (hamstercule/invites.py, `ham hub link`), on throwaway hubs."""
import contextlib
import io
import json
import multiprocessing
import os
import re
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

from test_board import BoardTeam       # first: it puts the repository on the path
from hamstercule import cli, invites
from hamstercule import hub as hubmod
from hamstercule.ws import HamError


def knock(root, token, login, die, go, out):
    """One login in a process of its own, as a second hub process would make it; `die` ends the process midway."""
    h = hubmod.Hub(root)
    h.trust_identity, h.clock = bool(login), lambda: 1_000_000
    if die:                                 # before enroll, or in it once the agent is on the roster without its person
        setattr(h, die, lambda *a, **k: os._exit(9))
    go.wait(60)
    try:
        out.put(invites.login(h, None, "box", owner="sam", login=login, invite=token)["owner"])
    except HamError as e:
        out.put(f"refused: {e}")


class Links(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (unittest.mock.patch("hamstercule.peers.from_tailscale", return_value=True),
                  unittest.mock.patch.object(ThreadingHTTPServer, "request_queue_size", 512),      # as httpd.Server has
                  unittest.mock.patch.dict(os.environ, {"HAM_CONFIG_DIR": self.tmp.name + "/config", "HAM_NO_ASK": "1"})):
            p.start()
            self.addCleanup(p.stop)
        self.t = BoardTeam(self.tmp.name, names=())
        self.addCleanup(self.t.close)
        self.h = self.t.hub
        self.h.trust_identity = True

    def post(self, token, login=None, **body):
        """(HTTP status, answer) of one login at the hub."""
        req = urllib.request.Request(self.t.url + "/v1/login", method="POST", headers={
            "Content-Type": "application/json", **({"Tailscale-User-Login": login} if login else {})},
            data=json.dumps({"invite": token, "name": "laptop", **body}).encode())
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def refused(self, why, *a, **k):
        code, said = self.post(*a, **k)
        self.assertEqual(code, 403, said)
        self.assertIn(why, said["error"])

    def used(self, lid):
        return invites.used(self.h.people(), lid)

    def ham(self, *args, ok=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = cli.main(["-C", str(self.h.root), "hub", *args])
            except (HamError, SystemExit) as e:
                rc = str(e) or 1
        self.assertEqual(not rc, ok, f"{rc}\n{out.getvalue()}")
        return out.getvalue() + (rc if isinstance(rc, str) else "")

    def processes(self, token, logins, die=None):
        ctx = multiprocessing.get_context("spawn")
        go, out = ctx.Event(), ctx.Queue()
        ps = [ctx.Process(target=knock, args=(str(self.h.root), token, who, die, go, out)) for who in logins]
        for p in ps:
            p.start()
        go.set()
        got = [] if die else [out.get(timeout=60) for _ in ps]
        for p in ps:
            p.join(60)
        return got, [p.exitcode for p in ps]

    def test_places_are_never_oversold(self):
        for r in range(4):
            lid, token = invites.make(self.h, 5)
            with ThreadPoolExecutor(24) as ex:
                got = list(ex.map(lambda i: self.post(token, f"r{r}p{i}@x.com"), range(24)))
            self.assertEqual(([c for c, _ in got].count(200), len(self.used(lid))), (5, 5))
            self.assertTrue(all("full" in a["error"] for c, a in got if c != 200), got)
        lid, token = invites.make(self.h, 3)
        with ThreadPoolExecutor(12) as ex:
            got = list(ex.map(lambda i: self.post(token, "One@x.com" if i % 2 else "one@x.com")[0], range(12)))
        self.assertEqual((got, len(self.used(lid))), ([200] * 12, 1))       # one person, twelve machines
        lid, token = invites.make(self.h, 2)
        got, _ = self.processes(token, [f"proc{i}@x.com" for i in range(6)])
        self.assertEqual((sum("refused" not in g for g in got), len(self.used(lid))), (2, 2), got)

    def test_a_login_that_fails_gives_its_place_back(self):
        lid, token = invites.make(self.h, 1)
        before = self.h.people(), self.h.team()["members"], self.h.tokens()
        now = lambda: (self.h.people(), self.h.team()["members"], self.h.tokens())
        self.refused("may take", token, "last@x.com", roles=["emperor"])
        self.assertEqual(now(), before)
        real = self.h.ws.event
        full = lambda kind, **k: (_ for _ in ()).throw(OSError(28, "No space left")) if kind == "joined" else real(kind, **k)
        for login in ("last@x.com", None):
            self.h.trust_identity = bool(login)
            with unittest.mock.patch.object(self.h.ws, "event", full), unittest.mock.patch("traceback.print_exc"):
                self.assertEqual(self.post(token, login)[0], 500)       # the agent was on the roster, with a key
            self.assertEqual(now(), before)
        self.h.trust_identity = True
        self.assertEqual(self.post(token, "last@x.com")[0], 200)
        self.refused("is full: it was for 1 person", token, "late@x.com")
        self.assertEqual(self.post(token, "last@x.com")[0], 200)        # in already: a full link is no matter

    def test_what_a_dead_hub_left_is_dropped(self):
        for die in ("enroll", "save_tokens"):
            lid, token = invites.make(self.h, 1)
            members = self.h.team()["members"]
            self.assertEqual(self.processes(token, [None], die)[1], [9])
            self.assertEqual(len(self.used(lid)), 1)
            self.assertEqual(len(self.h.team()["members"]) - len(members), die == "save_tokens")
            self.h.trust_identity = False
            self.assertEqual(self.post(token, owner="kim")[0], 200)
            self.assertEqual([self.h.people()[p]["name"] for p in self.used(lid)], [f"kim (link {lid}, no. 1)"])
            self.assertNotIn(f"sam (link {lid}, no. 1)", {p["name"] for p in self.h.people().values()})
            self.assertEqual(len(self.h.team()["members"]) - len(members), 1)
            self.h.trust_identity = True
        lid, token = invites.make(self.h, 1)
        self.processes(token, ["back@x.com"], "enroll")
        self.refused("full", token, "other@x.com")
        self.assertEqual(self.post(token, "back@x.com")[0], 200)        # with a login, the place waits for its owner
        self.assertEqual(len(self.used(lid)), 1)

    def test_nobody_removed_regains_their_entry(self):
        lid, token = invites.make(self.h, 9)
        self.assertEqual(self.post(token, "in@x.com")[0], 200)
        self.h.remove_person("in@x.com")
        for who in ("asked@x.com", "sam@github", "Zoe"):                # removed before they ever joined
            self.h.add_person(who)
            self.h.remove_person(who)
        for who in ("IN@x.com", "Asked@x.com", "Sam@github"):
            self.refused("removed you", token, who)
        self.assertEqual(len(self.used(lid)), 1)                        # the place of the one removed is not free again
        self.h.trust_identity = False
        for _ in range(2):                                              # a name is only what they said
            self.assertEqual(self.post(token, owner="Zoe")[0], 200)
        self.assertTrue(self.h.person("zoe")[1]["removed"])
        names = [self.h.people()[p]["name"] for p in self.used(lid)[1:]]
        self.assertEqual(names, [f"Zoe (link {lid}, no. 2)", f"Zoe (link {lid}, no. 3)"])

    def test_off_and_expired_stop_new_people_only(self):
        for why in ("turned off", "expired"):
            lid, token = invites.make(self.h, 5, days=1)
            who = f"{why[:3]}@x.com"
            key = self.post(token, who)[1]["key"]
            if why == "expired":
                self.t.clock += 86400
            else:
                invites.off(self.h, lid)
            self.refused(why, token, "new@x.com")
            self.assertTrue(self.h.token_member(key)[0])
            self.assertEqual((self.post(token, who)[0], self.post(None, who)[0]), (200, 200))
        self.assertEqual(self.h.login_failures(self.t.clock), {})       # none of these was a wrong guess
        for people, days in ((0, 7), (101, 7), (5, 0), (5, 91)):
            with self.assertRaises(HamError):
                invites.make(self.h, people, days)

    def test_guesses_personal_invites_and_where_the_token_is(self):
        lid, token = invites.make(self.h, 5)
        for _ in range(hubmod.LOGIN_TRIES):
            self.refused("not one of this run's", "f" * 32, "guess@x.com")
        self.refused("too many", token, "guess@x.com")
        self.assertEqual(self.post(token, "other@x.com")[0], 200)
        _, code, _ = self.h.add_person("own@x.com")
        self.assertEqual(self.post(code, "own@x.com")[0], 200)          # a personal invite is what it was
        self.assertEqual(self.used(lid), ["other"])
        pid, _, _ = self.h.add_person("both@x.com")                     # one still open is taken over, not doubled
        self.assertEqual(self.post(token, "both@x.com")[0], 200)
        self.assertEqual((self.h.people()[pid]["login"], self.h.people()[pid]["via"]), ("both@x.com", f"link {lid}"))
        invites.off(self.h, lid)
        self.h.cycle(now=self.t.clock)
        held = [p for p in self.h.ws.dir.rglob("*") if p.is_file() and token.encode() in p.read_bytes()]
        self.assertEqual(held, [])
        self.assertEqual(os.stat(self.h.ws.p("local", "links.json")).st_mode & 0o777, 0o600)
        said = [{k: v for k, v in e.items() if k != "t"} for e in self.h.events.read() if e["event"].startswith("link_")]
        self.assertEqual(said, [{"event": "link_made", "link": lid}, {"event": "link_used", "link": lid, "who": "other"},
                                {"event": "link_used", "link": lid, "who": pid}, {"event": "link_off", "link": lid}])

    def test_the_commands(self):
        self.t.clock = int(time.time())
        url = "https://box.example.ts.net:9443/run"
        self.assertIn("usage", self.ham("link", ok=False))
        self.assertIn("1 to 90 days", self.ham("link", "--people", "5", "--days", "0", "--url", url, ok=False))
        self.assertIsNone(self.h.team().get("url"))
        said = self.ham("link", "--people", "5", "--url", url)
        self.assertIn("This lets in up to 5 people until ", said)
        self.assertIn("Accept the share of the hub's machine: the owner sends it", said)
        self.assertIn("Reusable link", said)
        self.assertIn("only this once", said)
        token = re.search(rf"install\.sh \| HAM_INVITE=(\w+) sh -s -- join {re.escape(url)} --background\n", said)[1]
        self.assertIn(f"{url}/join#{token}\n", said)
        self.assertIn("opens only once Tailscale is set up", said)
        self.assertEqual(invites.parse(f"{url}/join#{token}"), (url, token))
        self.assertIn("machine: https://login.tailscale.com/i/1\n",
                      self.ham("link", "--people", "1", "--share-url", "https://login.tailscale.com/i/1"))
        self.assertNotIn("ailscale", self.ham("link", "--people", "2", "--url", "http://10.0.0.5:8790"))
        for i in range(5):
            self.assertEqual(self.post(token, f"p{i}@x.com")[0], 200)
        self.refused("this link is full", token, "p5@x.com")
        rows = json.loads(self.ham("links", "--json"))
        self.assertEqual([(r["id"], r["used"], r["people"], r["state"]) for r in rows],
                         [("L1", 5, 5, "full"), ("L2", 0, 1, "open"), ("L3", 0, 2, "open")])
        self.assertEqual([w["who"] for w in rows[0]["who"]], [f"p{i}@x.com" for i in range(5)])
        self.assertRegex(self.ham("links"), r"L1 +full +5/5 .*p4@x\.com")
        self.assertRegex(self.ham("people"), r"p4@x\.com .*link L1 ")

        lid, token = invites.make(self.h, 3)
        self.h.trust_identity = False
        for who in ("sam", "kim"):
            self.assertEqual(self.post(token, owner=who)[0], 200)
        self.assertIn(f"ham hub link off {lid}", self.ham("remove", "sam"))
        self.assertNotIn("WARNING", self.ham("remove", "p0@x.com"))     # a login is refused by itself
        said = self.ham("link", "off", lid)
        self.assertIn("Those already in stay in", said)
        self.assertIn("admin console", said)
        self.assertNotIn("WARNING", self.ham("remove", "kim"))
        self.refused("turned off", token, owner="ann")
        self.assertRegex(self.ham("links"), rf"{lid} +off +2/3 .*\(removed\)")
        self.assertIn("no link L9", self.ham("link", "off", "L9", ok=False))
        self.assertIn("does not take", self.ham("remove", "kim", "L1", ok=False))


if __name__ == "__main__":
    unittest.main()
