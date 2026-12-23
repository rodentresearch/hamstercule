"""What went round a newcomer's wait, or lasted for ever: compute jobs, the mirror, a split task, a pile of waiting
changes, and an owner who never looks (hamstercule/standing.py)."""
import unittest
import unittest.mock

import test_standing                        # first: it puts the repository on the path
from test_board import MUL
import fake_agent
from hamstercule import board, invites, library, mcp, messages, standing
from hamstercule import hub as hubmod
from hamstercule.ws import HamError
from test_team import sh

DAY = 86400
FLOW = ".github/workflows/evil.yml"
EVIL = {"write": {FLOW: "on: push\n"}}


class Ways(unittest.TestCase):
    for _name in ("setUp", "run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests

    def write(self, name):
        return {"write": {f"{name}.txt": "x\n"}}

    # ---- compute -----------------------------------------------------------
    def test_a_newcomer_sends_no_job_to_the_cluster(self):
        self.run_()
        (self.t.ws.p("local") / "cluster.toml").write_text('[executors.box]\nagent = "x"\nhost = "h"\ncpus = 4\n')
        m, alice = self.join("mallory@x"), self.t.nodes["alice"]
        tar = library.put_blob(self.t.ws, b"files")

        def http(n):
            return n.http("POST", "/v1/compute/jobs", {"cmd": "true", "tar": tar})

        def over_mcp(n, task):
            return mcp.tool_compute_run(self.h, n.cfg["name"], task, "true")
        self.post()
        (task,) = self.lease(m)
        with self.assertRaisesRegex(mcp.ToolError, "has not vouched for you yet"):
            over_mcp(m, task["id"])
        with self.assertRaisesRegex(HamError, "hub answered 400.*has not vouched for you yet"):
            http(m)
        self.assertEqual((self.h.compute.load()["jobs"], self.t.events("compute_job")), ({}, []))
        self.post("a second job")
        (hers,) = self.lease(alice)
        self.assertTrue(http(alice)["ok"] and over_mcp(alice, hers["id"])["job"])
        self.assertEqual(self.h.compute.submit("hub", {"cmd": "true", "tar": tar})["by"], "hub")
        standing.vouch(self.h, "mallory")
        self.assertTrue(http(m)["ok"] and over_mcp(m, task["id"])["job"])
        self.assertEqual(len(self.h.compute.load()["jobs"]), 5)

    # ---- the mirror --------------------------------------------------------
    def mirror(self):
        self.pub = self.t.tmp / "mirror.git"
        sh(self.t.tmp, "init", "-q", "--bare", str(self.pub))
        sh(self.h.root, "remote", "add", "github", str(self.pub))
        with self.t.ws.lock():
            self.h.save_team({**self.h.team(), "mirror": "github"})

    def public(self, path=FLOW):
        """The branches on the mirror, and those of them that have the file."""
        self.settle()
        self.assertEqual((self.h.push_error, self.h.mirror_error), ("", ""))
        refs = sh(self.pub, "for-each-ref", "--format=%(refname:short)").split()
        return refs, [r for r in refs if path in sh(self.pub, "ls-tree", "-r", "--name-only", r).split()]

    def test_a_held_change_is_on_no_branch_of_the_mirror_before_its_release(self):
        self.run_()
        self.mirror()
        m = self.join("mallory@x")
        a = self.post()
        with unittest.mock.patch.object(self.h, "work", return_value=False):    # pushed before the queue is looked at
            self.assertEqual(self.hand_in(m, {a: EVIL}), [a])
            self.assertNotIn("held", self.item(a))
            self.assertEqual(self.public()[1], [])
        refs, bad = self.public()
        self.assertTrue(self.held(a))
        self.assertEqual((bad, [r for r in refs if a in r]), ([], []))          # and no ham/try/* of it either
        self.assertIn(FLOW, sh(self.h.root, "ls-tree", "-r", "--name-only", f"refs/ham/kept/{a}-add-mul"))
        self.ham("task", "release", a, "--commit", self.item(a)["sub"])
        self.assertEqual(self.item(a)["state"], "completed")
        self.assertIn(f"ham/tasks/{a}-add-mul", self.public()[1])

        # what alice makes for a task the newcomer posted is kept back too
        b = test_standing.approved(self, m.post("tidy calc", body="add the workflow", check="tests")["id"])
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {b: {"write": {"b.yml": "x\n"}}}), [b])
        self.assertEqual(self.public("b.yml")[1], [])

        # a released change that breaks its check gets its ham/try/* branch, and only then
        c = self.post("break it")
        self.hand_in(m, {c: {"write": {"BROKEN": "x\n"}}})
        self.assertEqual([r for r in self.public()[0] if c in r], [])
        self.ham("task", "release", c, "--commit", self.item(c)["sub"])
        self.assertIn(f"ham/try/{c}.1", self.public()[0])

    def test_a_newcomers_commit_stays_back_after_someone_else_landed_the_task(self):
        self.run_()
        self.mirror()
        a = self.post()
        self.hand_in(self.join("mallory@x"), {a: EVIL})
        self.t.clock += 7 * DAY
        self.settle()
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {a: {"append": {"calc.py": MUL}}}), [a])
        self.assertEqual(self.item(a)["state"], "completed")
        refs, bad = self.public()
        self.assertEqual((bad, [r for r in refs if a in r]), ([], [f"ham/tasks/{a}-add-mul.2"]))

    def test_with_the_rule_off_the_change_is_published_at_once(self):
        self.run_(rule=False)
        self.mirror()
        a = self.post()
        with unittest.mock.patch.object(self.h, "work", return_value=False):
            self.hand_in(self.join("mallory@x"), {a: EVIL})
            self.assertEqual(self.public()[1], [f"ham/tasks/{a}-add-mul"])

    def test_with_no_newcomer_the_mirror_is_the_same_with_the_rule_on_and_off(self):
        self.run_()
        self.mirror()
        _, code, _ = self.h.add_person("bob@x.com")
        bob = self.join("bob@x.com", code)
        for k, n in enumerate((bob, self.t.nodes["alice"])):
            a = self.post(f"job number {k}")
            self.assertEqual(self.hand_in(n, {a: self.write(k)}), [a])

        def refs():
            self.h.mirror_tasks()
            return sh(self.h.root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/ham/mirror-tasks/",
                      "refs/ham/mirror-tries/").splitlines()
        with unittest.mock.patch.object(self.h.events, "read", side_effect=AssertionError("this run pays nothing")):
            on = refs()
            self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = False
            self.assertEqual((on, len(on)), (refs(), 2))

    # ---- a split -----------------------------------------------------------
    def test_the_parts_of_a_newcomers_task_wait_as_the_task_would(self):
        self.run_()
        m = self.join("mallory@x")
        parts = [{"title": "write the first half"}, {"title": "then the other piece"}]
        mine = m.post("tidy calc", body="x", check="tests")["id"]
        ours = self.post("something else")
        for i in (mine, ours):
            self.t.human(lambda ws, st, i=i: board.split(ws, st, i, parts, "alice", "too big", self.t.clock))
        first, last = self.item(mine)["split"]
        self.assertEqual([self.item(i).get("asked_by_node") for i in (first, last, *self.item(ours)["split"])],
                         [m.cfg["name"]] * 2 + [None] * 2)
        self.t.human(lambda ws, st: board.split(ws, st, last, [{"title": "a part of a part"}], "alice", "x", self.t.clock))
        self.assertEqual(self.item(self.item(last)["split"][0])["asked_by_node"], m.cfg["name"])
        self.assertEqual(self.hand_in(self.t.nodes["alice"], {first: self.write("p")}), [first])
        self.assertEqual((self.item(first)["state"], self.held(first)), ("checking", True))

    # ---- two at most -------------------------------------------------------
    def test_one_newcomer_has_two_changes_or_tasks_under_way_with_any_number_of_agents(self):
        self.run_()
        m, m2 = self.join("mallory@x"), self.join("mallory@x")
        self.assertEqual(len({self.h.team()["members"][n.cfg["name"]]["person"] for n in (m, m2)}), 1)
        jobs = [self.post(f"job number {k}") for k in range(8)]
        self.settle()
        polled = lambda n: n.http("GET", "/v1/tasks?wait=0")["open"]
        self.assertEqual(len(polled(m2)), 8)
        got = m.next(8)["tasks"]
        self.assertEqual(len(got), 2)
        no = m2.next(8)
        self.assertEqual((no["tasks"], polled(m2)), ([], []))           # a poll that said otherwise: it asks in a loop
        self.assertIn("your agents hold 2 task(s)", no["reason"])
        mine = []
        for task in got:
            fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {i: self.write(i) for i in jobs}})
            self.assertTrue(m.submit(task["id"]).get("ok"))
            mine.append(task["id"].split(".")[0])
            self.assertEqual(m2.next(8)["tasks"], [])                   # one waits and one is held, then two wait
        for n in (m, m2):
            self.assertEqual(n.next(8)["reason"], "2 of your changes wait for the run's owner; you are given more once "
                                                  "they are looked at")
        while self.hand_in(self.t.nodes["alice"], {i: self.write(i) for i in jobs}):
            pass
        self.assertEqual({i for i in jobs if self.item(i)["state"] == "completed"}, set(jobs) - set(mine))
        standing.vouch(self.h, "mallory")
        for k in range(8):
            self.post(f"more work {k}")
        self.settle()
        self.assertEqual(len(m.next(8)["tasks"]), self.h.cfg("max_leases"))     # as for everyone

    # ---- an owner who never looks ------------------------------------------
    def test_a_change_nobody_looked_at_is_dropped_and_somebody_else_does_the_task(self):
        self.run_()
        m, alice = self.join("mallory@x"), self.t.nodes["alice"]
        a = self.post()
        self.hand_in(m, {a: self.write("bad")})
        sub = self.item(a)["sub"]
        b = test_standing.approved(self, m.post("tidy calc", body="x", check="tests")["id"])
        self.hand_in(alice, {b: self.write("b")})
        self.t.clock += 7 * DAY - 60
        self.settle()
        self.assertEqual([(self.item(i)["state"], self.held(i)) for i in (a, b)], [("checking", True)] * 2)
        self.t.clock += 60
        self.settle()
        self.assertEqual([self.item(i)["state"] for i in (a, b)], ["open", "canceled"])
        self.assertEqual([(e["task"], e["why"]) for e in self.t.events("change_dropped")], [(a, "expired"), (b, "expired")])
        self.assertIn("waited too long", hubmod.log_line(self.t.events("change_dropped")[0]))
        note, other = ([x["text"] for x in messages.read(self.t.ws, i) if x["kind"] == "expired"] for i in (a, b))
        self.assertIn(f"refs/ham/kept/{a}-add-mul.", note[0])
        self.assertIn("not looked at in time", note[0])
        self.assertIn(f"ham task reopen {b}", other[0])
        self.assertEqual(sh(self.h.root, "rev-parse", f"refs/ham/kept/{a}-add-mul"), sub)
        self.assertEqual((self.lease(m), m.http("GET", "/v1/tasks?wait=0")["open"]), ([], []))
        self.assertEqual(self.hand_in(alice, {a: {"append": {"calc.py": MUL}}}), [a])
        self.assertEqual(self.item(a)["state"], "completed")
        self.ham("task", "reopen", b)
        self.assertEqual(self.item(b)["state"], "open")

    def test_a_persons_reopen_lets_newcomers_at_the_task_again_and_a_new_hand_in_waits_from_its_own_day(self):
        self.run_()
        m = self.join("mallory@x")
        a = self.post()
        self.hand_in(m, {a: self.write("bad")})
        self.t.clock += 7 * DAY
        self.settle()
        self.assertTrue(self.item(a)["not_newcomers"])
        self.ham("task", "cancel", a)
        self.ham("task", "reopen", a)
        self.assertNotIn("not_newcomers", self.item(a))
        self.assertEqual(self.hand_in(m, {a: self.write("good")}), [a])
        self.assertEqual(self.item(a)["held"]["since"], self.t.clock)
        self.t.clock += 7 * DAY - 60
        self.settle()
        self.assertTrue(self.held(a))

    def test_with_hold_days_0_it_waits_for_ever(self):
        self.run_()
        self.h.ws.cfg["board"]["hold_days"] = 0
        a = self.post()
        self.hand_in(self.join("mallory@x"), {a: self.write("bad")})
        self.t.clock += 1000 * DAY
        self.settle()
        self.assertEqual((self.item(a)["state"], self.held(a)), ("checking", True))


if __name__ == "__main__":
    unittest.main()
