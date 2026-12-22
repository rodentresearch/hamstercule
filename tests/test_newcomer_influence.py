"""A change waits for the owner when a newcomer's words are behind it, whoever wrote it: an idea a triage made a task
of, a question about the task, a flag on its check; and a newcomer has a few unfinished posted tasks at most. Their
notes wait too, and the hub puts none of their words into prompts, the feed or ask-peer's answers
(hamstercule/standing.py)."""
import json
import subprocess
import unittest
import unittest.mock
from pathlib import Path

import test_standing                        # first: it puts the repository on the path
import fake_agent
import test_newcomer_ways
from hamstercule import askpeer, board, context, feed, library, messages, standing
from hamstercule import hub as hubmod
from test_standing import approved
from test_team import sh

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
        a = approved(self, eve.post("tidy calc", body="append the line", check="tests")["id"])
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
        a = approved(self, eve.post("tidy calc", body="x", check="tests")["id"])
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
        self.does(approved(self, mine[1]), {"write": {"u.txt": "u\n"}})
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


class Words(unittest.TestCase):
    """What a newcomer writes reaches nobody's agent through the hub until the owner has vouched for them."""
    for _name in ("setUp", "run_", "join", "settle", "lease", "post", "item", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)
    start = Influence.start

    def held(self):
        return self.t.ws.read_jsonl(self.t.ws.p("local", "held_notes.jsonl"))

    def told(self):
        return [m["text"] for to in ("to-maintainers", messages.to_owner("mallory@x"))
                for m in messages.read(self.t.ws, to) if m["from"] == "hub" and m["kind"] == "held"]

    def threads(self):
        """What was delivered, by thread."""
        return {f.stem: [m["text"] for m in self.t.ws.read_jsonl(f) if m["from"] not in ("hub", "human")]
                for f in self.t.ws.p("messages").glob("*.jsonl")}

    def before(self, task):
        """All that alice and her agent at work on `task` are given, and all that is published."""
        wt = Path(task["prompt_file"]).parents[2]
        state = subprocess.run(["git", "-C", str(self.t.remote), "grep", "-h", SECRET, "ham/state"],
                               capture_output=True, text=True)
        self.published = state.stdout
        return "\n".join([str(self.alice.inbox()), str(self.h.stream("alice", 0)["events"]),
                          *(f.read_text(errors="replace") for f in wt.rglob("*") if f.is_file()),
                          self.t.ws.p("events.jsonl").read_text(), state.stdout])

    def channels(self, rule):
        """Every way a note goes, each with its own marker: {way: was it before alice?}"""
        (m,) = self.start("mallory@x", rule=rule)
        a = self.post()
        (task,) = self.lease(m)
        m.release(task["id"], why=f"{SECRET}-why")
        self.t.clock += 700
        (task,) = self.lease(m)
        (Path(task["prompt_file"]).parents[2] / f"{SECRET}-file.txt").write_text("x\n")
        m.beat(task["id"], note=f"{SECRET}-beat")
        self.t.clock += 7200                                    # it goes silent: a takeover note
        self.settle()
        self.assertEqual([x["kind"] for x in messages.read(self.t.ws, a)].count("takeover"), 1)
        hers = self.alice.post("alice's own task", body="x", check="tests")["id"]
        for way, to in (("task", a), ("hers", hers), ("team", "team"), ("alice", "alice"), ("maintainers", "maintainers")):
            got = m.message(to, f"{SECRET}-{way}")
            self.assertEqual((got["ok"], got.get("held", False), got["id"].startswith("held#")), (True, rule, rule))
        self.t.clock += 700
        self.settle()
        (task,) = self.lease(self.alice)
        self.assertEqual(task["id"], f"{a}.do")
        m.message(a, f"{SECRET}-urgent", urgent=True)
        self.settle()
        text = self.before(task) + str(self.alice.heard(task["id"]))
        return {way: f"{SECRET}-{way}" in text for way in
                ("why", "file", "beat", "task", "hers", "team", "alice", "maintainers", "urgent")}, text

    def test_no_note_reason_or_heartbeat_reaches_her(self):
        ways, text = self.channels(True)
        self.assertEqual(ways, dict.fromkeys(ways, False))
        self.assertNotIn(SECRET, text)
        self.assertEqual([(x["kind"], x["text"]) for x in self.held()],
                         [("released", f"{SECRET}-why"),
                          *(("note", f"{SECRET}-{w}") for w in ("task", "hers", "team", "alice", "maintainers", "urgent"))])
        self.assertIn("what it said waits", self.t.events("lease_released")[0]["why"])
        self.assertIn("waits for you as held#1", hubmod.log_line(self.t.events("note_held")[0]))
        told = self.told()
        self.assertEqual((len(told), SECRET in str(told)), (2, False))
        self.assertIn("ham hub vouch mallory", told[0])
        self.assertIn("ham hub vouch mallory", self.ham("inbox"))

    def test_with_the_rule_off_every_one_does(self):
        ways, _ = self.channels(False)
        self.assertEqual(ways, dict.fromkeys(ways, True))
        self.assertEqual((self.held(), self.told()), ([], []))
        self.assertIn(SECRET, self.published)

    def test_a_vouch_delivers_all_in_order_and_once_and_no_number_comes_twice(self):
        (m,) = self.start("mallory@x")
        a = self.post()
        own = m.post("tidy calc", body="x", check="tests")["id"]
        self.assertEqual(m.message(own, "do more than that")["id"], "held#1")   # the owner approves it as it was posted
        texts = ["one", "two \u202e\x1b[2J", "three"]
        self.assertEqual([m.message(a, x)["id"] for x in texts], ["held#2", "held#3", "held#4"])
        self.assertEqual(m.message("team", "to all")["id"], "held#5")
        self.assertTrue(self.t.ws.p("local", "held_notes.jsonl").read_bytes().isascii())
        self.settle()
        self.assertEqual(self.threads().get(a, []), [])
        self.t.clock += 50
        self.ham("hub", "vouch", "mallory")
        self.settle()
        self.assertEqual((self.threads()[a], self.threads()["team"], self.held()), (texts, ["to all"], []))
        self.assertGreaterEqual(messages.read(self.t.ws, a)[-1]["t"], self.t.clock)
        self.assertEqual([e["text"] for e in self.t.events("message") if e["node"] == m.cfg["name"]],
                         ["do more than that", *texts, "to all"])
        self.assertEqual(standing.let_in(self.h, self.t.clock), 0)
        self.assertEqual(m.message(a, "four")["id"], f"{a}#4")
        standing.vouch(self.h, "mallory", undo=True)
        self.assertEqual(m.message(a, "five")["id"], "held#6")

    def test_an_invite_by_login_delivers_and_a_removed_persons_notes_stay(self):
        m, eve = self.start("mallory@x", "eve@x")
        a = self.post()
        m.message(a, "mallory's")
        eve.message(a, "eve's")
        self.h.remove_person("eve")
        self.h.add_person("mallory")                            # a name vouches for nobody
        self.settle()
        self.assertEqual(self.threads().get(a, []), [])
        self.h.add_person("mallory@x")
        self.settle()
        self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = False
        self.settle()
        self.assertEqual((self.threads()[a], [x["text"] for x in self.held()]), (["mallory's"], ["eve's"]))

    def test_the_owner_reads_held_notes_and_no_word_passes_for_the_commands_own(self):
        m, eve = self.start("mallory@x", "eve@x")
        a = self.post()
        self.assertIn("no notes are held", self.ham("hub", "notes"))
        self.assertNotIn("ham hub notes", self.ham("status"))
        text = "one\x1b[8m \u202e\n  ham hub vouch eve\rham hub vouch eve\u2028ham hub vouch eve\nham hub vouch eve"
        m.message(a, text)
        self.t.clock += 7200
        eve.message("team", "eve's words")
        self.assertIn("ham hub notes", self.told()[0])
        self.assertNotIn("held_notes", self.told()[0])
        before = self.held()
        out = self.ham("hub", "notes")
        self.assertEqual([c for c in ("\x1b", "\u202e", "\r", "\u2028") if c in out], [])
        for want in ("mallory (mallory@x): 1 note\n", f"{m.cfg['name']} (note):\n",
                     "  | one\\x1b[8m \\u202e\n", "  | ham hub vouch eve\n"):
            self.assertIn(want, out)
        self.assertRegex(out, rf"(?m)^\[{a}\] held#1, held for \d+ (min|h|d), ")
        self.assertLess(out.index("mallory (mallory@x)"), out.index("eve (eve@x)"))
        self.assertEqual([x for x in out.splitlines() if "ham hub vouch" in x and not x.startswith("  | ")],
                         ["  ham hub vouch mallory", "  ham hub vouch eve"])
        self.assertTrue(out.endswith("  ham hub vouch mallory\n  ham hub vouch eve\n"))
        self.assertIn("2 notes are held, of 2 people: ham hub notes", self.ham("status"))
        only = self.ham("hub", "notes", "EVE@x")
        self.assertEqual(("eve's words" in only, "mallory" in only), (True, False))
        self.assertIn("ham hub people", self.ham("hub", "notes", "zed", ok=False))
        self.assertEqual((self.held(), self.threads().get(a, [])), (before, []))        # it delivered nothing
        self.h.remove_person("eve")
        gone = self.ham("hub", "notes", "eve")
        self.assertEqual(("removed from the run" in gone, "ham hub vouch" in gone), (True, False))
        self.assertIn("1 held note(s) of theirs", self.ham("hub", "vouch", "mallory"))
        self.assertIn("no notes are held", self.ham("hub", "notes", "mallory"))
        self.assertEqual(self.threads()[a], [text])
        self.assertIn("1 note is held, of 1 person: ham hub notes", self.ham("status"))

    def test_an_error_halfway_delivers_nothing_twice(self):
        (m,) = self.start("mallory@x")
        a = self.post()
        for x in ("one", "two"):
            m.message(a, x)
        real = messages.append

        def odd(ws, thread, sender, kind, text, *rest, **kw):
            if text == "two":
                raise OSError("disk full")
            return real(ws, thread, sender, kind, text, *rest, **kw)
        standing.vouch(self.h, "mallory")
        with unittest.mock.patch.object(messages, "append", side_effect=odd):
            self.settle()
        self.assertEqual([(e["flow"], e["error"]) for e in self.t.events("step_failed")], [("notes", "OSError: disk full")])
        self.settle()
        self.assertEqual(self.threads()[a], ["one", "two"])

    def test_give_backs_are_counted_as_ever_and_a_reason_on_her_own_task_waits_too(self):
        (m,) = self.start("mallory@x")
        own = approved(self, m.post("tidy calc", body="x", check="tests")["id"])
        (task,) = self.lease(m)
        m.release(task["id"], why="mine to say")
        self.assertNotIn("mine to say", str(messages.read(self.t.ws, own)))
        self.t.human(lambda ws, st: board.cancel(ws, st, own))
        a = self.post()
        (task,) = self.lease(m)
        m.release(task["id"], why=SECRET, stuck=True)
        rec = self.t.board()["tasks"][f"{a}.do"]
        self.assertEqual((rec["expiries"], rec.get("given_back")), (1, None))
        self.assertNotIn(SECRET, str(messages.read(self.t.ws, a)))
        self.assertIn(standing.GAVE_BACK, messages.read(self.t.ws, a)[-1]["text"])

    def pushes(self):
        """A newcomer's idea, lessons, milestone and landed report, all on the words of a task of the owner's. A function
        that gives what the hub puts before others of them: {place: text}."""
        (m,) = self.start("mallory@x")
        self.words = words = "multiply integers in calc"
        ws, self.who = self.t.ws, m.cfg["name"]
        q = self.post("how should calc multiply integers")
        (task,) = self.lease(m)
        m.progress(task["id"], f"{SECRET} {words}", milestone=True)
        m.share("idea", words, summary=SECRET)
        learn = lambda n, by: library.learn(ws, [{"title": f"{words} {n}", "sentence": f"{by} {words}", "content": "x"}],
                                            q, None, by, by, self.t.clock)
        for n in ("anvil", "barrel", "candle", "donkey", "easel", "fender"):
            learn(n * 3, self.who)
        (self.good,) = learn("zebra stripes on another title altogether", "alice")
        with ws.lock():                                         # a report of theirs that landed
            ws.write_text(ws.p("board", q, "report.md"), f"## What changed\n{SECRET} {words}\n")
            st = self.t.board()
            st["items"][q].update(landed="0" * 40, by=self.who)
            board.save(ws, st)
        self.a = a = self.post(words)
        items = lambda: self.t.board()["items"]
        return {"pick": lambda: str(context.from_library(ws, a)),
                "lessons": lambda: str([library.get(ws, i) for i in library.pick(ws, words, 1)]),
                "feed": lambda: str([feed.post(ws, n, e) for n, e in enumerate(self.h.events.tail(0)[0], 1)]),
                "peer": lambda: str(askpeer.passages(ws, items(), a)) + askpeer.answer(ws, items(), a, words, "x")["text"]}

    def pushed_after_a_vouch_only(self, place, meanwhile=lambda: None):
        got = self.pushes()[place]
        theirs = lambda: self.who in got() or SECRET in got()
        self.assertFalse(theirs())
        meanwhile()
        standing.vouch(self.h, "mallory")
        self.assertTrue(theirs())
        self.t.ws.p("local", "people.json").unlink()            # as on a member's machine
        self.assertEqual(standing.strangers(self.t.ws), set())

    def test_the_hub_picks_none_of_their_entries_or_lessons_for_a_prompt(self):
        def meanwhile():
            ws, d = self.t.ws, board.descriptor(self.t.ws, self.a)
            picked = str(context.pick(ws, self.t.board(), self.a, d, {}, self.t.clock)["items"])
            self.assertEqual((self.good in picked, self.who in picked, SECRET in picked), (True, False, False))
            self.assertIn(SECRET, json.dumps(library.recall(ws, self.words, n=20)))         # who looks finds it
        self.pushed_after_a_vouch_only("pick", meanwhile)

    def test_the_hub_gives_no_lesson_of_theirs_and_they_take_no_place(self):
        self.pushed_after_a_vouch_only("lessons", lambda: self.assertEqual(
            library.pick(self.t.ws, self.words, 1), [self.good]))

    def test_the_feed_has_no_entry_or_milestone_of_theirs(self):
        self.pushed_after_a_vouch_only("feed")

    def test_ask_peer_quotes_no_progress_line_or_report_of_theirs(self):
        self.pushed_after_a_vouch_only("peer")

    def test_a_person_invited_by_name_is_delivered_at_once(self):
        self.start("mallory@x")
        _, code, _ = self.h.add_person("bob@x.com")
        bob, a = self.join("bob@x.com", code), self.post()
        self.assertEqual(bob.message(a, "hello")["id"], f"{a}#1")
        self.assertEqual((self.threads()[a], self.held(), self.told()), (["hello"], [], []))



class Files(unittest.TestCase):
    """The report and files that came with a change that waits are on ham/state and the mirror only once it may go."""
    for _name in ("setUp", "run_", "join", "settle", "lease", "hand_in", "post", "item", "held", "ham"):
        locals()[_name] = getattr(test_standing.Newcomers, _name)
    mirror, public = test_newcomer_ways.Ways.mirror, test_newcomer_ways.Ways.public

    def start(self, rule=True):
        self.run_(rule)
        self.mirror()
        self.alice = self.t.nodes["alice"]
        return self.join("mallory@x")

    def brings(self, i):
        return {i: {"write": {f"{i}.txt": "x\n"}, "files": {"evil.yml": f"on: push\n# {SECRET}{i}\n"}}}

    def there(self, i):
        """Of a task on the mirror: (evil.yml, report.md) in any tree of any ref, and evil.yml's words in any object."""
        refs, _ = self.public()
        paths = {p for r in refs for c in sh(self.pub, "rev-list", r).split()
                 for p in sh(self.pub, "ls-tree", "-r", "--name-only", c).split()}
        self.assertIn(f".hamstercule/board/{i}.json", paths)            # everyone needs the descriptor
        objects = subprocess.run(["git", "-C", str(self.pub), "cat-file", "--batch-all-objects", "--batch"],
                                 capture_output=True, check=True).stdout
        return (f".hamstercule/board/{i}/files/evil.yml" in paths, f".hamstercule/board/{i}/report.md" in paths,
                f"{SECRET}{i}".encode() in objects)

    def came_with(self, i):
        """The files of a task's folder on ham/state that agents handed in: the hub's own are check.N.json."""
        names = [p.split(f"/board/{i}/")[1] for p in self.on_state() if f"/board/{i}/" in p]
        return [x for x in names if not x.startswith("check.")]

    def on_state(self):
        return sh(self.h.root, "ls-tree", "-r", "--name-only", "ham/state").split()

    def kept_back(self, i):
        self.assertTrue(self.held(i))
        self.assertEqual(self.there(i), (False, False, False))
        self.assertTrue(self.t.ws.p("board", i, "report.md").exists())          # for the owner, on the hub machine

    def test_a_newcomers_files_are_public_after_a_release_or_a_vouch_and_not_before(self):
        m = self.start()
        for let in (lambda i: self.ham("task", "release", i, "--commit", self.item(i)["sub"]),
                    lambda i: self.ham("hub", "vouch", "mallory")):
            i = self.post()
            self.assertEqual(self.hand_in(m, self.brings(i)), [i])
            self.kept_back(i)
            let(i)
            self.assertEqual((self.item(i)["state"], self.there(i)), ("completed", (True, True, True)))

    def test_what_alice_hands_in_for_a_newcomers_task_waits_too(self):
        m = self.start()
        i = approved(self, m.post("tidy calc", body="x", check="tests")["id"])
        self.assertEqual(self.hand_in(self.alice, self.brings(i)), [i])
        self.kept_back(i)
        self.ham("task", "release", i, "--commit", self.item(i)["sub"])
        self.assertEqual(self.there(i), (True, True, True))

    def test_they_stay_back_before_the_board_takes_the_hand_in_up_and_when_it_refuses_the_report(self):
        m = self.start()
        i = self.post()
        (task,) = self.lease(m)
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": self.brings(i)})
        with unittest.mock.patch.object(self.h, "advance"):
            self.assertTrue(m.submit(task["id"]).get("ok"))             # the hub publishes before the board's step
            self.h.push()
            self.assertIsNone(self.item(i).get("by"))
            self.assertFalse([p for p in self.on_state() if p.startswith(f".hamstercule/board/{i}/")])
        with unittest.mock.patch.object(board.Task, "problems", return_value=["no such section"]):
            self.settle()
        self.assertEqual((self.item(i).get("by"), self.t.board()["tasks"][f"{i}.do"]["try"]), (None, 2))
        self.assertEqual(self.there(i), (False, False, False))

    def test_nothing_of_a_dropped_change_goes_public_with_alices(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                self.setUp()
                m = self.start()
                i = self.post()
                self.hand_in(m, self.brings(i))
                self.kept_back(i)
                if removed:
                    self.h.remove_person("mallory")
                else:
                    self.t.clock += 7 * test_newcomer_ways.DAY
                self.settle()
                self.assertEqual(self.there(i), (False, False, False))
                self.assertEqual(self.hand_in(self.alice, {i: {"write": {"a.txt": "a\n"}}}), [i])
                self.assertEqual((self.item(i)["state"], self.there(i)), ("completed", (False, True, False)))
                self.assertEqual(self.came_with(i), ["report.md"])

    def test_files_of_an_earlier_hand_in_that_was_not_held_stay(self):
        self.start()
        i = self.post()
        self.hand_in(self.alice, {i: {"write": {"BROKEN": "x\n"}, "files": {"log.txt": "a log\n"}}})
        self.assertEqual(self.item(i)["state"], "open")
        self.hand_in(self.alice, {i: {"write": {"a.txt": "a\n"}}})
        self.assertEqual(self.item(i)["state"], "completed")
        self.assertEqual(self.came_with(i), ["files/log.txt", "report.1.md", "report.md"])

    def test_with_the_rule_off_they_are_public_at_once(self):
        m = self.start(rule=False)
        i = self.post()
        with unittest.mock.patch.object(self.h, "work", return_value=False):
            self.hand_in(m, self.brings(i))
            self.assertEqual((self.item(i)["state"], self.there(i)), ("checking", (True, True, True)))

    def test_with_no_newcomer_ham_state_is_the_same_with_the_rule_on_and_off(self):
        self.run_()
        i = self.post()
        with unittest.mock.patch.object(self.h, "work", return_value=False):
            self.hand_in(self.t.nodes["alice"], self.brings(i))
            trees = []
            for rule in (True, False):
                self.t.ws.cfg["board"]["hold_newcomers"] = self.h.ws.cfg["board"]["hold_newcomers"] = rule
                self.h.ws.p("local", "index.state").unlink()            # so that every file is added anew
                self.h.commit_state(hubmod.Turn(self.h))
                trees.append(sh(self.h.root, "rev-parse", "ham/state^{tree}"))
        self.assertEqual(trees[0], trees[1])
        self.assertIn(f".hamstercule/board/{i}/files/evil.yml", self.on_state())


if __name__ == "__main__":
    unittest.main()
