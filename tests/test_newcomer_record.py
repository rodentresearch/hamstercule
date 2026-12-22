"""What the owner is told of newcomers: who waits, each person's record, and what the rule costs."""
import json
import unittest
import unittest.mock

import test_standing                        # first: it puts the repository on the path
from test_board import MUL
from hamstercule import discord, metrics, standing
from hamstercule import hub as hubmod
from test_team import sh

HOUR = 3600
ZERO = dict.fromkeys(metrics.RECORD, 0)


class Record(unittest.TestCase):
    for _name in ("run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests

    def setUp(self):
        test_standing.Newcomers.setUp(self)
        self.t = None
        clock = lambda: self.t.clock if self.t else 1_000_000           # for the hubs that `ham` makes, too
        p = unittest.mock.patch.object(hubmod.Hub, "clock", property(lambda hub: clock, lambda hub, value: None), create=True)
        p.start()
        self.addCleanup(p.stop)

    def write(self, name):
        return {"write": {f"{name}.txt": "x\n"}}

    def record(self):
        return metrics.people_record(self.t.ws, self.h.people())

    def release(self, i):
        self.ham("task", "release", i, "--commit", self.item(i)["sub"])

    def revert(self, sha):
        """A person reverts a commit on ham/main, in git's own words."""
        tree = self.t.tmp / "reverting"
        sh(self.h.root, "worktree", "add", "-q", "--detach", str(tree), "ham/main")
        sh(tree, "-c", "user.name=p", "-c", "user.email=p@x", "revert", "--no-edit", sha)
        sh(self.h.root, "update-ref", "refs/heads/ham/main", sh(tree, "rev-parse", "HEAD").strip())

    def test_the_record_counts_what_each_person_made_and_two_agents_are_one_person(self):
        self.run_()
        m, m2, alice = self.join("sam@x"), self.join("sam@x"), self.t.nodes["alice"]
        a = self.post("lands")
        self.hand_in(m, {a: {"append": {"calc.py": MUL}}})
        self.t.clock += 2 * HOUR
        self.release(a)
        b = self.post("breaks, then alice does it")
        self.hand_in(m2, {b: {"write": {"BROKEN": "x\n"}}})
        self.t.clock += 4 * HOUR
        self.release(b)
        self.assertEqual(self.item(b)["state"], "open")
        self.assertEqual(self.hand_in(alice, {b: self.write("b")}), [b])
        c = self.post("is reverted")
        self.hand_in(m2, {c: self.write("c")})
        self.t.clock += 9 * HOUR
        self.release(c)
        self.revert(self.item(c)["landed"])
        self.settle()
        d = self.post("waits")
        self.hand_in(m, {d: self.write("d")})
        q = self.t.post("a question", kind="research")
        self.hand_in(alice, {})
        self.assertEqual(self.item(q)["state"], "completed")            # an answer: in nobody's record
        self.t.ws.event("submitted", task=f"{b}.do", node="nobody-1", sha="0" * 40)
        self.t.ws.event("task_sent_back", task=b, why=["x"])
        want = {"sam": {"handed_in": 4, "landed": 2, "sent_back": 1, "reverted": 1, "waiting": 1},
                "alice": {**ZERO, "handed_in": 1, "landed": 1}}
        self.assertEqual(self.record(), want)

        rows = {r["id"]: r for r in json.loads(self.ham("hub", "people", "--json"))}
        self.assertEqual({k: (r["standing"], r["record"]) for k, r in rows.items()},
                         {"sam": ("newcomer", want["sam"]), "alice": ("-", want["alice"])})
        self.assertEqual((rows["sam"]["agents_ever"], rows["sam"]["state"]), (2, "joined"))
        said = self.ham("hub", "people")
        self.assertRegex(said, r"(?m)^sam .* newcomer .* 4 in, 2 landed, 1 back, 1 reverted, 1 waiting$")
        self.assertRegex(said, r"(?m)^alice .* - .* 1 in, 1 landed, 0 back, 0 reverted, 0 waiting$")
        self.assertEqual(said.splitlines()[-1], "  ham hub vouch sam")
        self.assertEqual(self.ham("task", "show", d).splitlines()[-3:-1],
                         ["so far: sam (made it): 4 in, 2 landed, 1 back, 1 reverted, 1 waiting",
                          f"ham task release {d} --commit {self.item(d)['sub'][:12]}"])

        got = metrics.compute(self.t.ws)
        self.assertEqual(got["newcomers"], {"held": 4, "released_one_by_one": 3, "let_through": 3, "dropped": {},
                                            "people_vouched_for": 0, "waiting_now": 1,
                                            "wait_hours": {"median": 4.0, "longest": 9.0}})
        self.assertIn("Newcomers: 4 change(s) held for the owner, 3 released one by one, 3 let through after a median of "
                      "4 h (longest 9 h), 0 dropped, 1 waiting now; 0 people vouched for.", metrics.text(got))

        self.ham("hub", "vouch", "sam")
        self.assertRegex(said := self.ham("hub", "people"), r"(?m)^sam .* vouched ")
        self.assertNotIn("ham hub vouch", said)
        self.assertEqual(self.record()["sam"], {**want["sam"], "landed": 3, "waiting": 0})
        self.ham("hub", "remove", "sam")
        self.assertEqual({r["id"]: r["standing"] for r in json.loads(self.ham("hub", "people", "--json"))}["sam"], "-")

    def test_a_change_done_as_no_change_is_not_counted(self):
        self.run_()
        a = self.post()
        self.hand_in(self.t.nodes["alice"], {a: self.write("a")})
        self.t.ws.event("submitted", task=f"{a}.do", node="alice", sha="0" * 40)
        self.t.ws.event("task_completed", task=a, by="alice", commit=None, outcome="no change")
        self.assertEqual(self.record()["alice"], {**ZERO, "handed_in": 1, "landed": 1})

    def test_status_names_what_waits_the_longest_wait_first(self):
        self.run_()
        self.assertNotIn("for you", self.ham("status"))
        m, evil = self.join("sam@x"), self.join("eve\x1b[2J\u202e@x")
        a, b = self.post("job one"), self.post("job two")
        self.assertEqual(self.hand_in(evil, {a: self.write("a"), b: self.write("b")}), [a])
        self.t.clock += 3 * HOUR
        c = test_standing.approved(self, m.post("tidy calc", body="x", check="tests")["id"])      # sam's task, made by alice
        self.t.human(lambda ws, st: st["items"][b].update(state="canceled"))
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {c: self.write("c")}), [c])
        self.t.clock += 2 * HOUR + 60
        said = self.ham("status")
        self.assertIn(f"2 changes wait for you: {a} (eve\\x1b[2J\\u202e@x, 5 h), {c} (sam@x, 2 h). ham task show {a}\n", said)
        self.assertNotIn("wait for you", self.ham("status", "--json"))
        records = next(x for x in self.ham("task", "show", c).splitlines() if x.startswith("so far: "))
        self.assertEqual(records, "so far: alice (made it): 1 in, 0 landed, 0 back, 0 reverted, 1 waiting; "
                                  "sam (posted it): 0 in, 0 landed, 0 back, 0 reverted, 0 waiting")
        self.ham("hub", "vouch", "sam")
        self.assertIn(f"1 change waits for you: {a} (", self.ham("status"))

        e = self.t.events("change_held")[0]
        embed = discord.message(e, self.h.team())["embeds"][0]
        self.assertEqual(embed["color"], discord.WATCHED["task_asked"])
        self.assertEqual(embed["description"], hubmod.log_line(e).split(" ", 1)[1])
        self.assertIn(f"{a} waits for you", embed["description"])
        self.assertEqual([k for k in discord.WATCHED if k.startswith("change_")], ["change_held", "change_dropped"])
        self.assertNotIn("change_held", discord.ROUTINE)

    def test_a_run_with_no_links_says_nothing_of_newcomers(self):
        self.t = test_standing.BoardTeam(self.tmp.name, names=("alice",), board={"approval": False})
        self.addCleanup(self.t.close)
        self.h = self.t.hub
        a = self.post()
        self.hand_in(self.t.nodes["alice"], {a: self.write("a")})
        self.assertNotIn("for you", self.ham("status"))
        self.assertNotIn("Newcomers", self.ham("metrics"))
        self.assertNotIn("ham hub vouch", self.ham("hub", "people"))

    def test_the_invitation_says_a_wait_is_normal_only_while_the_rule_is_on(self):
        self.run_()
        link = lambda: self.ham("hub", "link", "--people", "1", "--url", "http://10.0.0.5:8790")
        self.assertIn("so a wait is normal", link())
        cfg = self.t.ws.p("config.toml")
        cfg.write_text(cfg.read_text().replace("hold_newcomers = true", "hold_newcomers = false", 1))
        self.assertNotIn("so a wait is normal", link())
        self.assertFalse(standing.on(hubmod.Hub(self.h.root)))


if __name__ == "__main__":
    unittest.main()
