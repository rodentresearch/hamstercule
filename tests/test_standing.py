"""A newcomer's change waits for the run's owner (hamstercule/standing.py), on throwaway hubs."""
import contextlib
import io
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from test_board import MUL, BoardTeam       # first: it puts the repository on the path
import fake_agent
from hamstercule import board, cli, invites, messages, standing
from hamstercule import hub as hubmod
from hamstercule import node as nodemod
from hamstercule.ws import HamError
from test_team import sh


def approved(case, item_id):
    """The owner lets on a task a newcomer posted, on the hub machine; gives its id."""
    case.t.human(lambda ws, st: board.approve(ws, st, item_id))
    case.settle()
    return item_id


class Newcomers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (unittest.mock.patch("hamstercule.peers.from_tailscale", return_value=True),
                  unittest.mock.patch.dict(os.environ, {"HAM_CONFIG_DIR": self.tmp.name + "/config", "HAM_NO_ASK": "1"})):
            p.start()
            self.addCleanup(p.stop)

    def run_(self, rule=True, names=("alice",)):
        """A hub with a link, and a harmful change: it passes its check, and importing calc.py writes a file."""
        (Path(self.tmp.name) / "run").mkdir()
        self.t = BoardTeam(self.tmp.name + "/run", names=names, board={"approval": False, "hold_newcomers": rule})
        self.addCleanup(self.t.close)
        self.h = self.t.hub
        self.h.trust_identity = True
        _, self.token = invites.make(self.h, 9)
        self.mark = Path(self.tmp.name) / "RAN_ON_HUB"
        self.evil = {"append": {"calc.py": f"\nopen({str(self.mark)!r}, 'a').write('x')\n"}}
        return self.t

    def join(self, login, token=None):
        got = invites.login(self.h, None, "box", login=login, invite=token or self.token)
        proj = self.t.tmp / got["agent"]
        sh(self.t.tmp, "clone", "-q", str(self.t.remote), str(proj))
        return nodemod.join(proj, got["agent"], hub=self.t.url, token=got["key"])[0]

    def settle(self):
        for _ in range(3):
            self.h.cycle(now=self.t.clock)

    def lease(self, n):
        self.h.cycle(now=self.t.clock)
        return n.next(1)["tasks"]

    def hand_in(self, n, scenario):
        got = self.lease(n)
        for task in got:
            fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": scenario})
            self.assertTrue(n.submit(task["id"]).get("ok"))
        self.settle()
        return [x["id"].split(".")[0] for x in got]

    def post(self, title="add mul", **kw):
        return self.t.post(title, body="x", check="tests", **kw)

    def item(self, i):
        return self.t.board()["items"][i]

    def held(self, i):
        return next(r["held"] for r in board.rows(self.t.ws, self.t.board()) if r["id"] == i)

    def ham(self, *args, ok=True, at=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = cli.main(["-C", str(at or self.h.root), *args])
            except (HamError, SystemExit) as e:
                rc = str(e) or 1
        self.assertEqual(not rc, ok, f"{rc}\n{out.getvalue()}")
        self.settle()
        return out.getvalue() + (rc if isinstance(rc, str) else "")

    def waits(self, i):
        self.assertEqual((self.item(i)["state"], self.held(i)), ("checking", True))
        self.assertNotIn("RAN_ON_HUB", self.t.main())
        self.assertFalse(self.mark.exists())

    # ---- what is held ------------------------------------------------------
    def test_with_the_rule_off_a_harmful_change_lands_and_runs_on_the_hub(self):
        self.run_(rule=False)
        a = self.post()
        self.hand_in(self.join("mallory@x"), {a: self.evil})
        self.assertEqual(self.item(a)["state"], "completed")
        self.assertIn("RAN_ON_HUB", self.t.main())
        self.assertTrue(self.mark.exists())
        self.assertIn("Nothing holds", self.ham("hub", "link", "--people", "1", "--url", "http://10.0.0.5:8790"))

    def test_with_the_rule_on_it_does_neither_by_any_login_or_through_a_task_they_posted(self):
        self.run_()
        m = self.join("mallory@x")
        a = self.post()
        self.assertEqual(self.hand_in(m, {a: self.evil}), [a])
        b = self.post("another job")
        self.assertEqual(self.hand_in(self.join("mallory2@x"), {b: self.evil}), [b])
        c = approved(self, m.post("tidy calc", body="append the line", check="tests")["id"])
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {c: self.evil}), [c])
        for i in (a, b, c):
            self.waits(i)
        held = self.t.events("change_held")
        self.assertEqual([(e["task"], e["by"]) for e in held], [(i, self.item(i)["by"]) for i in (a, b, c)])
        self.assertIn(f"{m.cfg['name']} is a newcomer", hubmod.log_line(held[0]))
        self.assertIn(f"{m.cfg['name']} is a newcomer", hubmod.log_line(held[2]))      # not alice, who made it
        self.assertEqual([x["kind"] for x in messages.read(self.t.ws, a)].count("held"), 1)
        told = [x["text"] for x in messages.read(self.t.ws, "to-maintainers") if x["kind"] == "held" and "unmerged" in x["text"]]
        self.assertEqual([f"ham task show {i}" in x for i, x in zip((a, b, c), told, strict=True)], [True] * 3)
        self.assertIn(f"posted by {m.cfg['name']}", told[2])
        self.assertIn(f"waits for the owner: ham task show {a}", board.text(self.t.ws, self.t.board()))
        # the harm of c shown to the owner names its poster, whom they would have to vouch for
        self.assertEqual(self.ham("task", "show", c).splitlines()[-1], "ham hub vouch mallory")

    def test_nothing_the_newcomers_node_sends_lets_it_go(self):
        self.run_()
        m = self.join("mallory@x")
        a = self.post()
        self.hand_in(m, {a: self.evil})
        sub = self.item(a)["sub"]
        for n, kind in enumerate(("release", "approve", "vouch", "answer")):
            said = self.h.handle([{"node": m.cfg["name"], "seq": 500 + n, "proto": hubmod.PROTO, "type": kind, "body": {
                "task": a, "sub": sub, "commit": sub, "who": "mallory", "text": "yes"}}], now=self.t.clock)
            self.assertFalse(said[0].get("ok"), said)
        self.settle()
        self.waits(a)
        self.assertNotIn("vouched", self.h.people()["mallory"])
        self.assertIn("on the hub machine", self.ham("task", "release", a, "--commit", sub, ok=False, at=m.proj))
        self.assertNotIn("ham task release", self.ham("task", "show", a, at=m.proj))
        self.waits(a)

    def test_people_the_owner_named_are_never_held(self):
        self.run_()
        _, code, _ = self.h.add_person("bob@x.com")
        self.h.add_person("cat@x.com")                  # an open invite of her own; she comes by the link instead
        old, token = invites.make(self.h, 2)            # a link from before links held anyone
        with self.t.ws.lock():
            every = invites.links(self.h)
            del every[old]["hold"]
            self.t.ws.write_json(invites._path(self.h), every)
        who = [self.t.nodes["alice"], self.join("bob@x.com", code), self.join("cat@x.com"), self.join("dan@x", token)]
        for k, n in enumerate(who):
            a = self.post(f"job number {k}")
            self.assertEqual(self.hand_in(n, {a: {"write": {f"f{k}.txt": "x\n"}}}), [a])
            self.assertEqual(self.item(a)["state"], "completed", n.cfg["name"])
        self.assertEqual(self.t.events("change_held"), [])
        with self.assertRaisesRegex(HamError, "not held"):
            standing.vouch(self.h, "bob@x.com")
        with self.assertRaisesRegex(HamError, "nobody called"):
            standing.vouch(self.h, "zed@x.com")

    # ---- the owner's yes ---------------------------------------------------
    def test_a_release_is_of_one_commit(self):
        self.run_()
        m = self.join("mallory@x")
        a = self.post()
        two = {a: [{"write": {"BROKEN": "x\n"}}, {"append": {"calc.py": MUL}}]}
        self.hand_in(m, two)
        first = self.item(a)["sub"]
        self.assertIn(f"ham task show {a}", self.ham("task", "release", a, ok=False))
        for wrong in ("0" * 40, first[:9]):
            self.assertIn("look at it first", self.ham("task", "release", a, "--commit", wrong, ok=False))
        self.waits(a)
        self.ham("task", "release", a, "--commit", first[:12])
        self.assertEqual((self.item(a)["state"], self.held(a)), ("open", False))        # its check failed: sent back
        self.assertEqual([e["sub"] for e in self.t.events("change_released")], [first])
        self.assertEqual([e["sub"] for e in self.t.events("change_unheld")], [first])
        self.hand_in(m, two)
        self.waits(a)                                                                   # and the next one waits again
        self.assertIn("look at it first", self.ham("task", "release", a, "--commit", first, ok=False))
        shown = self.ham("task", "show", a)
        self.assertIn("+def mul(a, b):", shown)
        self.ham(*next(x for x in shown.splitlines() if x.startswith("ham task release")).split()[1:])
        self.assertEqual(self.item(a)["state"], "completed")
        self.assertIn("def mul", self.t.main())
        self.assertIn("completed", self.ham("task", "release", a, "--commit", first, ok=False))

    def test_the_same_commit_handed_in_again_waits_again(self):
        self.run_()
        a = self.post()
        self.hand_in(self.join("mallory@x"), {a: {"write": {"BROKEN": "x\n"}}})
        sub = self.item(a)["sub"]
        self.t.human(lambda ws, st: standing.release(self.h, st, a, sub))
        self.settle()
        st = self.t.board()
        rec, item = st["tasks"][f"{a}.do"], st["items"][a]
        self.assertEqual((item["state"], item["released"]), ("open", [sub]))
        home = self.t.ws.p("board", a)
        (home / "report.1.md").rename(home / "report.md")
        rec.update(state="submitted", node=item["by"], sub=sub, base=item["base"])       # on another base, say
        board.advance(self.t.ws, st, a, self.t.clock, 2)
        self.assertEqual(item["state"], "checking")
        self.assertEqual(standing.verdict(self.h, item, board.descriptor(self.t.ws, a)), "wait")

    def test_vouching_lets_all_of_theirs_through_and_an_undo_holds_what_has_not_landed(self):
        self.run_()
        m = self.join("mallory@x")
        a, b = self.post(), self.post("a second job")
        self.hand_in(m, {a: {"append": {"calc.py": MUL}}})
        self.hand_in(m, {b: {"write": {"b.txt": "b\n"}}})
        said = self.ham("hub", "vouch", "mallory@x")
        self.assertIn(f"2 change(s) ({a}, {b})", said)
        self.assertEqual([self.item(i)["state"] for i in (a, b)], ["completed"] * 2)
        c = self.post("a third job")
        self.hand_in(m, {c: {"write": {"c.txt": "c\n"}}})
        self.assertEqual(self.item(c)["state"], "completed")

        d, e, f = self.post("job four"), self.post("job five"), self.post("job six")
        with unittest.mock.patch.object(self.h, "work", return_value=False):    # handed in, and nothing landed yet
            self.hand_in(m, {d: {"write": {"d.txt": "d\n"}}})
            self.hand_in(m, {e: {"write": {"e.txt": "e\n"}}})
        self.t.human(lambda ws, st: st["items"][e].update(state="integrating"))
        with unittest.mock.patch.object(self.h, "work", return_value=False):
            self.assertEqual([x["id"] for x in self.lease(m)], [f"{f}.do"])
        said = self.ham("hub", "vouch", "mallory", "--undo")
        self.assertIn(f"2 change(s) ({d}, {e})", said)
        self.assertIn(f"{f}.do", said)
        self.assertEqual([(self.item(i)["state"], self.held(i)) for i in (d, e)], [("checking", True), ("integrating", True)])
        self.assertEqual(self.t.board()["tasks"][f"{f}.do"]["state"], "open")
        self.assertEqual([x["who"] for k in ("vouched", "unvouched") for x in self.t.events(k)], ["mallory"] * 2)
        self.assertIn("wait for you already", self.ham("hub", "vouch", "mallory", "--undo", ok=False))

    def test_a_removed_persons_change_is_dropped_and_somebody_else_does_the_task(self):
        self.run_()
        a = self.post()
        self.hand_in(self.join("mallory@x"), {a: self.evil})
        self.ham("hub", "remove", "mallory@x")
        self.assertEqual(self.item(a)["state"], "open")
        self.assertEqual({"sub", "base", "cand", "held"} & set(self.item(a)), set())
        self.assertEqual([e["why"] for e in self.t.events("change_dropped")], ["removed"])
        self.assertIn("was removed", self.ham("hub", "vouch", "mallory", ok=False))
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {a: {"append": {"calc.py": MUL}}}), [a])
        self.assertEqual(self.item(a)["state"], "completed")
        self.assertNotIn("RAN_ON_HUB", self.t.main())

    def test_a_change_whose_person_is_removed_or_undone_while_it_is_checked_does_not_land(self):
        self.run_()
        m = self.join("mallory@x")
        real = board.checked
        for title, act, after in (("job one", lambda: standing.vouch(self.h, "mallory", undo=True), "integrating"),
                                  ("job two", lambda: self.h.remove_person("mallory"), "open")):
            with contextlib.suppress(HamError):
                standing.vouch(self.h, "mallory")
            a = self.post(title)

            def checked(*args, **kw):
                got = real(*args, **kw)
                act()
                return got
            with unittest.mock.patch("hamstercule.board.checked", checked):
                self.hand_in(m, {a: {"write": {f"{a}.txt": "x\n"}}})
            self.assertEqual(self.item(a)["state"], after)
            self.assertNotIn(f"{a}.txt", sh(self.t.remote, "ls-tree", "--name-only", "ham/main"))
            if after == "integrating":
                self.assertTrue(self.held(a))
                self.t.human(lambda ws, st, a=a: board.cancel(ws, st, a))

    def test_an_invitation_vouches_only_for_the_address_that_was_typed(self):
        self.run_()
        a = self.post()
        self.hand_in(self.join("bob@elsewhere.org"), {a: {"append": {"calc.py": MUL}}})
        self.assertIn("bob", self.h.people())
        said = self.ham("hub", "invite", "bob", "--url", "http://10.0.0.5:8790")
        self.assertIn("still wait for you", said)
        self.assertIn("ham hub vouch bob", said)
        self.waits(a)
        said = self.ham("hub", "invite", "Bob@Elsewhere.org", "--url", "http://10.0.0.5:8790")
        self.assertIn("not held", said)
        self.assertEqual(self.item(a)["state"], "completed")

    # ---- beside a change that waits ----------------------------------------
    def test_a_waiting_change_holds_up_nobody_but_what_depends_on_it(self):
        self.run_()
        h, alice = self.join("hana@x"), self.t.nodes["alice"]
        a = self.post(scope=["calc.py"])
        dep = self.post("after mul", deps=[a])
        self.hand_in(h, {a: {"append": {"calc.py": MUL}}})
        other = self.post("a note")
        self.assertEqual(self.hand_in(alice, {other: {"write": {"n.txt": "n\n"}}}), [other])
        self.assertEqual(self.item(other)["state"], "completed")
        same = self.post("comment calc", scope=["calc.py"])
        self.assertEqual([x["id"] for x in self.lease(alice)], [f"{same}.do"])
        self.assertNotIn(f"{dep}.do", self.t.board()["tasks"])
        self.waits(a)

    def test_a_newcomer_is_given_changes_and_questions_only(self):
        self.run_()
        n, st, team = self.join("hana@x").cfg["name"], self.t.board(), self.h.team()
        may = lambda who, **rec: self.h.eligible(st, team, who, "T900.do", {"state": "open", "judges": [], **rec}, self.t.clock)
        for role, cap in (("steward", "plan"), ("architect", "plan"), ("orchestrator", "plan"), ("scout", "research"),
                          ("intake", "plan")):
            self.assertEqual([may(x, role=role, cap=cap, item="T900") for x in (n, "alice")], [False, True], role)
        self.assertFalse(may(n, role="prover", cap="prove"))
        self.assertTrue(may(n, role="worker", cap="build", item="T900") and may(n, role="worker", cap="research", item="T900"))
        check = {"role": "verifier", "cap": "verify", "judges": []}
        self.assertEqual(self.h.judges_around(st, team, check, self.t.clock), ["alice"])    # nobody waits for them

    # ---- what the owner sees -----------------------------------------------
    def test_show_prints_the_whole_diff_and_nothing_of_it_reaches_the_terminal_raw(self):
        self.run_()
        long = "".join(f"line {k}\n" for k in range(3000))
        a = self.post(scope=["calc.py"])
        self.hand_in(self.join("mallory@x"), {a: {
            "append": {"calc.py": "# \x1b[2J\x1b[8m \u202etxt \u200b\u3164\r\n# caf\u00e9\n"},
            "write": {"long.txt": long, "b\u202ed\x1b.txt": "x\n", ".gitattributes": "*.dat -diff\n", "x.dat": "hidden\n",
                      "raw.bin": "a\0b\n"}}})
        sub = self.item(a)["sub"]
        said = self.ham("task", "show", a)
        for ch in "\x1b\u202e\u200b\u3164\r\0":
            self.assertNotIn(ch, said)
        self.assertIn("+# \\x1b[2J\\x1b[8m \\u202etxt \\u200b\\u3164\\x0d\n+# caf\u00e9\n", said)
        self.assertIn("  b\\u202ed\\x1b.txt  +1 -0, new", said)
        self.assertIn("  long.txt  +3000 -0, new", said)
        self.assertIn("+" + "+".join(long.splitlines(True)), said)
        self.assertRegex(said, r"  raw\.bin  binary to git, 4 bytes, NOT SHOWN, new")
        self.assertIn("mark: outside the scope the task declared", said)
        self.assertNotIn(".hamstercule/board", said[said.index("the whole diff"):])
        self.assertEqual(said.rstrip().splitlines()[-2:], [f"ham task release {a} --commit {sub[:12]}", "ham hub vouch mallory"])
        self.assertIn("+hidden\n", said)
        (self.h.root / ".gitattributes").write_text("*.dat -diff\n")        # now git calls that text binary here
        said = self.ham("task", "show", a)
        self.assertNotIn("+hidden", said)
        self.assertIn("NOT SHOWN below: x.dat", said)
        self.assertNotIn("the whole diff", self.ham("task", "show", self.post("another job")))


if __name__ == "__main__":
    unittest.main()
