"""A change waits for the owner when a newcomer's words are behind it, whoever wrote it: an idea a triage made a task
of, a question about the task, a flag on its check; and a newcomer has a few unfinished posted tasks at most
(hamstercule/standing.py)."""
import unittest
import unittest.mock

import test_standing                        # first: it puts the repository on the path
import fake_agent
from hamstercule import board, messages, standing

SECRET = "ZQXMARK"


class Influence(unittest.TestCase):
    for _name in ("setUp", "run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "waits", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests

    def start(self, *logins, rule=True):
        self.run_(rule)
        self.alice = self.t.nodes["alice"]
        return [self.join(x) for x in logins]

    def idea(self, n, title="a line for calc.py"):
        return n.share("idea", title, summary=f"{SECRET} append it to calc.py")["id"]

    def triage(self, source=None, close=(), beside=()):
        """alice's agent plans; the ids of the tasks made."""
        x = {"title": "add the line to calc.py", "body": "append the line", "kind": "do", "check": "tests"}
        plan = {"tasks": [{**x, **({"source": source} if source else {})}, *beside],
                "close": [{"id": k, "why": "taken up"} for k in close], "notes": "n"}
        for task in self.lease(self.alice):
            self.assertEqual(task["role"], "steward")
            fake_agent.act(task["prompt_file"][:-3] + ".json", {"steward": plan})
            self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        self.settle()
        return [t for x in self.t.board()["items"].values() for t in x.get("made") or []]

    def does(self, i, change=None):
        """alice's agent does task `i`; triages the board asks for meanwhile make nothing."""
        for _ in range(6):
            for task in self.lease(self.alice):
                fake_agent.act(task["prompt_file"][:-3] + ".json", {"steward": {"tasks": [], "notes": "none"},
                                                                    "worker": {i: change or self.evil}})
                self.assertTrue(self.alice.submit(task["id"]).get("ok"))
                self.settle()
                if task["id"] == f"{i}.do":
                    return
        self.fail(f"alice was not given {i}: {board.text(self.t.ws, self.t.board())}")

    def landed(self, i):
        self.assertEqual(self.item(i)["state"], "completed")

    def notes(self, i):
        return [x["text"] for x in messages.read(self.t.ws, i)
                if x["from"] == "hub" and "waits for the run's" in x["text"]]

    def answered(self, i):
        self.t.human(lambda ws, st: board.answer(ws, st, i, "go on", "human", self.t.clock))

    def vouch(self, who, undo=False):
        """Not by `ham`, which goes by the real clock: to it, a change that waits on has waited for years."""
        standing.vouch(self.h, who, undo)
        self.settle()

    # ---- ideas -------------------------------------------------------------
    def idea_waits(self, named, closed):
        (m,) = self.start("mallory@x")
        k = self.idea(m)
        (a,) = self.triage(k if named else None, [k] if closed else ())
        self.assertEqual(self.item(a)["asked_by_node"], m.cfg["name"])
        (note,) = self.notes(a)
        self.assertIn(k, note)
        self.assertNotIn(SECRET, note)
        self.does(a)
        self.waits(a)
        self.assertEqual(self.ham("task", "show", a).splitlines()[-1], "ham hub vouch mallory")
        self.ham("hub", "vouch", "mallory")
        self.landed(a)

    def test_an_idea_named_as_the_source(self):
        self.idea_waits(True, False)

    def test_an_idea_open_while_the_plan_names_no_source(self):
        self.idea_waits(False, False)

    def test_an_idea_closed_by_a_plan_that_names_no_source(self):
        self.idea_waits(False, True)

    def test_an_idea_the_same_plan_adopted_for_another_task(self):
        (m,) = self.start("mallory@x")
        k = self.idea(m)
        a, b = self.triage(beside=[{"title": "write down the units", "body": "x", "kind": "do", "source": k}])
        self.assertEqual([self.item(i)["asked_by_node"] for i in (a, b)], [m.cfg["name"]] * 2)

    def test_a_release_lets_one_change_through(self):
        (m,) = self.start("mallory@x")
        (a,) = self.triage(self.idea(m))
        self.does(a)
        self.waits(a)
        self.ham("task", "release", a, "--commit", self.item(a)["sub"])
        self.landed(a)

    def test_with_the_rule_off_the_ideas_harm_lands_and_turned_on_later_it_is_traced(self):
        (m,) = self.start("mallory@x", rule=False)
        k = self.idea(m)
        (a,) = self.triage()
        t = next(x for x in self.t.board()["items"].values() if x.get("made"))
        self.assertNotIn("traced", t)
        self.assertNotIn("asked_by_node", self.item(a))
        self.does(a)
        self.landed(a)
        self.assertIn("RAN_ON_HUB", self.t.main())
        self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = True
        self.settle()
        self.assertEqual(self.item(a)["asked_by_node"], m.cfg["name"])

    def test_a_task_from_a_trusted_entry_lands_beside_a_newcomers_idea(self):
        (m,) = self.start("mallory@x")
        self.idea(m)
        (a,) = self.triage(self.idea(self.alice, "a tidy docstring"))
        self.does(a, {"write": {"n.txt": "n\n"}})
        self.landed(a)
        self.assertEqual((self.notes(a), self.t.events("change_held")), ([], []))

    def test_an_error_in_the_trace_costs_the_board_nothing_and_it_is_done_again(self):
        (m,) = self.start("mallory@x")
        k = self.idea(m)
        with unittest.mock.patch.object(standing, "trace", side_effect=ValueError("odd entry")):
            (a,) = self.triage(k)
        self.assertEqual([e["error"] for e in self.t.events("step_failed")], ["ValueError: odd entry"])
        self.assertNotIn("asked_by_node", self.item(a))
        self.settle()
        self.assertEqual(self.item(a)["asked_by_node"], m.cfg["name"])

    # ---- two of them -------------------------------------------------------
    def both(self, a):
        """Whoever is vouched for first, the change waits for the other."""
        self.does(a)
        self.waits(a)
        self.assertEqual(self.ham("task", "show", a).splitlines()[-2:], ["ham hub vouch eve", "ham hub vouch mallory"])
        for one, other in (("mallory", "eve"), ("eve", "mallory")):
            self.vouch(one)
            self.waits(a)
            self.assertEqual(self.ham("task", "show", a).splitlines()[-1], f"ham hub vouch {other}")
            self.vouch(one, undo=True)
        self.vouch("mallory")
        self.vouch("eve")
        self.landed(a)

    def test_two_newcomers_ideas_and_no_source(self):
        eve, m = self.start("eve@x", "mallory@x")
        self.idea(eve)
        self.idea(m, "the units of add")
        (a,) = self.triage()
        self.both(a)

    def test_a_newcomers_question_on_another_newcomers_task(self):
        eve, m = self.start("eve@x", "mallory@x")
        a = eve.post("tidy calc", body="append the line", check="tests")["id"]
        (task,) = self.lease(m)
        self.assertTrue(m.question(task["id"], SECRET)["ok"])
        self.answered(a)
        self.assertEqual((self.item(a).get("asked_by_node"), self.item(a)["also_asked"]), (None, [m.cfg["name"]]))
        self.both(a)

    # ---- questions and flags -----------------------------------------------
    def test_a_question_and_a_flag_make_later_changes_wait_and_an_undo_brings_the_wait_back(self):
        (m,) = self.start("mallory@x")
        for say in ("question", "flag"):
            a = self.post(f"job with a {say}")
            (task,) = self.lease(m)
            getattr(m, say)(task["id"], SECRET)
            self.assertIn(SECRET, messages.read(self.t.ws, a)[-1]["text"])          # it is shown: it must be answered
            self.answered(a)
            self.does(a)
            self.waits(a)
            self.t.human(lambda ws, st, a=a: board.cancel(ws, st, a))
        b = self.post("asked by someone vouched for")
        standing.vouch(self.h, "mallory")
        (task,) = self.lease(m)
        m.question(task["id"], SECRET)
        self.answered(b)
        with unittest.mock.patch.object(self.h, "work", return_value=False):        # handed in, and nothing landed yet
            self.does(b)
        self.vouch("mallory", undo=True)
        self.waits(b)
        self.vouch("mallory")
        self.landed(b)

    def test_the_parts_of_a_split_wait_for_everyone_who_asked(self):
        eve, m = self.start("eve@x", "mallory@x")
        a = eve.post("tidy calc", body="x", check="tests")["id"]
        (task,) = self.lease(m)
        m.question(task["id"], SECRET)
        parts = [{"title": "write the first half", "check": "tests"}, {"title": "then the other piece"}]
        self.t.human(lambda ws, st: board.split(ws, st, a, parts, "alice", "too big", self.t.clock))
        self.settle()
        first, last = self.item(a)["split"]
        for i in (first, last):
            self.assertEqual((self.item(i)["asked_by_node"], self.item(i)["also_asked"]),
                             (eve.cfg["name"], [m.cfg["name"]]))
        self.both(first)

    # ---- posted tasks ------------------------------------------------------
    def test_a_newcomer_has_three_unfinished_posted_tasks_with_any_number_of_agents(self):
        m, m2 = self.start("mallory@x", "mallory@x")
        titles = iter(("tidy calc", "name the units", "explain add", "write a changelog", "sort imports", "say hello"))
        new = lambda n, **kw: n.post(next(titles), body="x", check="tests", **kw)
        ours = self.post("the owner's own")
        for k in ("duplicates", "supersedes"):
            said = self.raw(m, {"title": SECRET, k: ours})
            self.assertIn(f"{k}: until", said["error"])
        self.assertNotIn(SECRET, str(messages.read(self.t.ws, ours)))
        mine = [new(n)["id"] for n in (m, m2, m)]
        self.assertEqual(self.raw(m2, {"title": "again", "duplicates": "../../local/people"})["ok"], False)
        for n in (m, m2):
            said = self.raw(n, {"title": "a fourth"})
            self.assertFalse(said["ok"])
            self.assertIn(f"3 tasks you posted are not finished ({', '.join(mine)})", said["error"])
        self.t.human(lambda ws, st: board.cancel(ws, st, mine[0]))
        self.assertTrue(new(m2)["ok"])
        self.assertFalse(self.raw(m, {"title": "a fourth"})["ok"])
        self.does(mine[1], {"write": {"u.txt": "u\n"}})
        self.assertFalse(self.raw(m, {"title": "a fourth"})["ok"])                  # it waits: not finished
        self.ham("task", "release", mine[1], "--commit", self.item(mine[1])["sub"])
        self.landed(mine[1])
        self.assertTrue(new(m)["ok"])
        self.assertFalse(self.raw(m, {"title": "a fourth"})["ok"])
        standing.vouch(self.h, "mallory")
        self.assertTrue(self.raw(m, {"title": "a fourth"})["ok"])

    def raw(self, n, body):
        return n.send("post", {"body": "x", **body})

    def test_a_person_invited_by_name_posts_six_and_lands_with_no_act_of_the_owner(self):
        self.start("mallory@x")
        _, code, _ = self.h.add_person("bob@x.com")
        bob = self.join("bob@x.com", code)
        self.assertTrue(all(self.raw(bob, {"title": f"chore {'abcdef'[k] * 6}"})["ok"] for k in range(6)))
        (task,) = self.lease(bob)
        bob.question(task["id"], "which file?")
        i = task["id"].split(".")[0]
        self.answered(i)
        self.does(i, {"write": {"b.txt": "b\n"}})
        self.landed(i)
        self.assertEqual((standing.strangers(self.t.ws) & {bob.cfg["name"], "alice"}, self.t.events("change_held")),
                         (set(), []))


if __name__ == "__main__":
    unittest.main()
