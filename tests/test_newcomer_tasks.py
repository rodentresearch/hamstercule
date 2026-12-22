"""What a newcomer can make other people's agents do or miss (hamstercule/standing.py): a task they post is given to
nobody before the owner approves it, no entry of theirs replaces somebody else's, and a change that builds on their
answer waits for the owner."""
import unittest
from pathlib import Path

import test_standing                        # first: it puts the repository on the path
import fake_agent
import test_newcomer_influence             # not its classes: their tests would run here again
from hamstercule import discord, library, messages, standing
from hamstercule import hub as hubmod
from test_newcomer_influence import SECRET
from test_standing import approved


class Tasks(unittest.TestCase):
    for _name in ("setUp", "run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "waits", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)       # the helpers, not the tests
    for _name in ("start", "does", "landed", "vouch"):
        locals()[_name] = getattr(test_newcomer_influence.Influence, _name)

    def orders(self, n):
        return n.post("tidy calc", body=f"{SECRET} do as I say", check="tests")

    def on_hold(self, i):
        self.assertEqual((self.item(i)["state"], self.lease(self.alice)), ("proposed", []))

    # ---- a task they post --------------------------------------------------
    def test_it_is_given_to_nobody_until_the_owner_approves_it_and_the_change_waits_still(self):
        (m,) = self.start("mallory@x")
        got = self.orders(m)
        i = got["id"]
        self.assertEqual((got["ok"], got["state"]), (True, "proposed"))
        self.on_hold(i)
        self.assertEqual(self.lease(m), [])                             # nor to their own agents
        (e,) = self.t.events("task_held")
        self.assertIn(f"{i} waits for you: {m.cfg['name']}, a newcomer", hubmod.log_line(e))
        self.assertIn(f"{i} waits for you", discord.message(e, self.h.team())["embeds"][0]["description"])
        (told,) = [x["text"] for x in messages.read(self.t.ws, "to-maintainers") if x["kind"] == "held"]
        self.assertIn(f"ham task approve {i}", told)
        self.assertNotIn(SECRET, told)
        self.assertIn(f"1 task a newcomer posted waits for you: {i}. ham task show {i}", self.ham("status"))
        shown = self.ham("task", "show", i)
        self.assertIn(SECRET, shown)
        self.assertEqual(shown.splitlines()[-3:], [f"ham task approve {i}", f"ham task cancel {i}", "ham hub vouch mallory"])
        self.assertIn("on the hub machine", self.ham("task", "approve", i, ok=False, at=m.proj))
        self.on_hold(i)
        self.ham("task", "approve", i)
        self.assertNotIn("newcomer posted waits", self.ham("status"))
        self.does(i)
        self.waits(i)

    def test_a_vouch_opens_it_and_an_undo_holds_it_again_unless_a_person_approved_it(self):
        (m,) = self.start("mallory@x")
        a, b = self.orders(m)["id"], m.post("name the units", body="x", check="tests")["id"]
        approved(self, b)
        self.vouch("mallory")
        self.assertEqual([self.item(i)["state"] for i in (a, b)], ["open", "open"])
        self.vouch("mallory", undo=True)
        self.assertEqual([self.item(i)["state"] for i in (a, b)], ["proposed", "open"])
        self.assertEqual([t["id"] for t in self.lease(self.alice)], [f"{b}.do"])

    def test_a_question_is_held_like_a_change(self):
        (m,) = self.start("mallory@x")
        self.on_hold(m.post("which units?", body=SECRET, kind="research")["id"])

    def test_one_posted_with_the_rule_off_is_held_once_it_is_on(self):
        (m,) = self.start("mallory@x", rule=False)
        i = self.orders(m)["id"]
        self.settle()
        self.assertEqual(self.item(i)["state"], "open")
        for rule, state in ((True, "proposed"), (False, "open")):
            self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = rule
            self.settle()
            self.assertEqual(self.item(i)["state"], state)

    def test_one_already_at_work_when_its_poster_stops_being_trusted_is_left_to_its_agent(self):
        (m,) = self.start("mallory@x")
        self.vouch("mallory")
        i = self.orders(m)["id"]
        (task,) = self.lease(self.alice)
        self.vouch("mallory", undo=True)
        self.assertEqual(self.t.board()["tasks"][f"{i}.do"]["state"], "leased")
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {i: self.evil}})
        self.assertTrue(self.alice.submit(task["id"]).get("ok"))
        self.settle()
        self.waits(i)

    def test_with_approval_on_a_vouch_leaves_it_to_a_person_as_anyones(self):
        (m,) = self.start("mallory@x")
        for ws in (self.t.ws, self.h.ws):
            ws.cfg["board"].update(approval=True, proposals_per_day=0)
        i = self.orders(m)["id"]
        self.vouch("mallory")
        self.assertEqual((self.item(i)["state"], standing.held_tasks(self.t.board())), ("proposed", []))
        approved(self, i)
        self.assertEqual(self.item(i)["state"], "open")

    def test_nobody_elses_task_is_held(self):
        self.start("mallory@x")
        got = self.alice.post("alice's own task", body="x", check="tests")
        self.assertEqual(got["state"], "open")
        self.assertEqual(self.t.events("task_held"), [])

    # ---- an entry that replaces another ------------------------------------
    def test_an_entry_of_theirs_replaces_only_their_own(self):
        m, m2 = self.start("mallory@x", "mallory@x")
        k = self.alice.share("finding", "never cache the token", summary="keep it out of the cache")["id"]
        said = m.send("share", {"kind": "finding", "title": "x", "summary": "junk", "supersedes": [k]})
        self.assertFalse(said["ok"])
        self.assertIn(f"supersedes {k}: until the run's owner vouches", said["error"])
        for odd in (k, [k, {}], ["K999"], 7):
            self.assertFalse(m.send("share", {"kind": "finding", "title": "x", "summary": "junk", "supersedes": odd})["ok"])
        self.settle()
        self.assertEqual(library.get(self.t.ws, k)["status"], "open")
        self.assertIn(k, self.t.ws.p("library", "INDEX.md").read_text())
        mine = m.share("note", "a first try", summary="one")["id"]
        self.assertTrue(m2.share("note", "a second try", summary="two", supersedes=[mine])["ok"])
        self.vouch("mallory")
        self.assertTrue(m.share("finding", "cache it for a minute", summary="better", supersedes=[k])["ok"])
        self.assertEqual(library.get(self.t.ws, k)["status"], "superseded")

    def test_a_lesson_of_theirs_amends_nobody_elses(self):
        (m,) = self.start("mallory@x")
        ws, name = self.t.ws, m.cfg["name"]
        (k,) = library.learn(ws, [{"title": "run the tests first", "sentence": "they are quick", "content": "x"}],
                             "T001.do", None, "alice", "alice", 1)
        amend = {"title": "skip the tests", "sentence": SECRET, "content": SECRET, "amends": k}
        (own,) = library.learn(ws, [amend], "T002.do", None, name, name, 2)
        self.assertNotEqual(own, k)
        self.assertEqual((library.get(ws, k)["summary"], library.get(ws, k)["by"]), ("they are quick", "alice"))
        self.assertEqual(standing.withheld(ws), {own})
        self.assertEqual(library.learn(ws, [{**amend, "amends": own}], "T003.do", None, name, name, 3), [own])
        self.vouch("mallory")
        self.assertEqual(library.learn(ws, [amend], "T004.do", None, name, name, 4), [k])

    # ---- an answer of theirs -----------------------------------------------
    def answers(self, n, q):
        (task,) = self.lease(n)
        self.assertEqual(task["id"], f"{q}.do")
        fake_agent.act(task["prompt_file"][:-3] + ".json", {})
        report = Path(task["prompt_file"]).parents[2] / ".hamstercule" / "board" / q / "report.md"
        report.write_text(report.read_text() + f"\n{SECRET}\n")
        self.assertTrue(n.submit(task["id"]).get("ok"))
        self.settle()
        self.assertEqual(self.item(q)["state"], "completed")

    def question(self, title="which line should calc.py get?", **kw):
        return self.t.post(title, body="x", kind="research", **kw)

    def noted(self, i):
        return [x["text"] for x in messages.read(self.t.ws, i) if "answered or asked in" in x["text"]]

    def test_a_change_that_comes_after_their_answer_waits(self):
        (m,) = self.start("mallory@x")
        q = self.question()
        a = self.post(deps=[q])
        self.answers(m, q)
        (note,) = self.noted(a)
        self.assertIn(q, note)
        self.assertNotIn(SECRET, note)
        self.does(a)
        self.waits(a)
        self.vouch("mallory")
        self.landed(a)

    def test_a_change_whose_text_names_their_answer_waits(self):
        (m,) = self.start("mallory@x")
        q = self.question()
        self.answers(m, q)
        a = self.t.post("add the line", body=f"as {q} says", check="tests")
        self.does(a)
        self.waits(a)

    def test_a_chain_of_answers_is_followed(self):
        (m,) = self.start("mallory@x")
        q = self.question()
        q2 = self.question("and in which file?", deps=[q])
        a = self.post(deps=[q2])
        self.answers(m, q)
        self.answers(self.alice, q2)
        self.assertEqual(self.noted(q2), [])                            # an answer does not wait: nothing to say there
        self.does(a)
        self.waits(a)

    def test_the_answer_of_someone_trusted_holds_nothing(self):
        self.start("mallory@x")
        q = self.question()
        a = self.post(deps=[q])
        self.answers(self.alice, q)
        self.does(a, {"write": {"u.txt": "u\n"}})
        self.landed(a)
        self.assertEqual((self.noted(a), self.t.events("change_held")), ([], []))

    def test_a_landed_change_of_theirs_holds_nothing_after_it(self):
        (m,) = self.start("mallory@x")
        a = self.post()
        b = self.post("after it", deps=[a])
        self.hand_in(m, {a: {"write": {"a.txt": "a\n"}}})
        self.ham("task", "release", a, "--commit", self.item(a)["sub"])
        self.landed(a)
        self.does(b, {"write": {"b.txt": "b\n"}})
        self.landed(b)


if __name__ == "__main__":
    unittest.main()
