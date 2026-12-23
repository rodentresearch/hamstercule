"""The board's opt-in orchestration, end to end, with nodes of three model families: which of them is given a task
(`[board.dispatch]`), what is learnt of each (its bandit), the hint on splitting a task (`[board.topology]`), and the
review by another family before a hot or hard change lands (`[board.review_gate]`). All of it is off by default."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, dispatch, messages, topology  # noqa: E402
from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.ws import HamError, Workspace, load_config  # noqa: E402
from test_board import CALC, MUL, BoardTeam, board_project  # noqa: E402
from test_team import Team, sh  # noqa: E402

FAMILY = {"claude": "claude", "codex": "gpt", "agy": "gemini"}     # each node, and the family its program registers
DISPATCH = "\n[board.dispatch]\nenabled = true\n"
GATE = "\n[board.review_gate]\nenabled = true\n"
TOPOLOGY = "\n[board.topology]\nenabled = true\n"
HINT = "A hint, not a rule."
GOOD = {"verdict": "accept", "summary": "It multiplies.", "checks": [{"what": "ran check.py", "result": "pass"}],
        "tried": [{"input": "mul(0, 3)", "expected": "0", "got": "0"}], "objections": []}


class Orchestra(BoardTeam):
    """A board with `tables` at the end of its config.toml, and one node for each program named."""

    def __init__(self, tmp, tables="", names=tuple(FAMILY), **cfg):
        def make(at, **kw):
            ws, remote = board_project(at, **kw)
            if tables:
                with ws.p("config.toml").open("a") as f:
                    f.write(tables)
                ws = Workspace(ws.root)
                ws.freeze()
                sh(ws.root, "commit", "-qam", "orchestration")
                sh(ws.root, "push", "-q", "origin", "main")
            return ws, remote
        Team.__init__(self, tmp, names=(), make=make, board=cfg)
        for name in names:
            self.joins(name, FAMILY[name])

    def joins(self, name, family):
        with mock.patch.dict(os.environ, {"HAM_FAMILY": family}):
            self.add(name)

    def hub_starts(self):
        """What a hub does first when it starts to serve."""
        self.hub.serve_alone()
        self.hub.serving.close()
        self.hub.serving = None

    def says(self, node, **what):
        """A node's entry on the hub is another from now on: its `family`, its `hardware`."""
        team = self.hub.team()
        team["members"][node].update(what)
        self.hub.save_team(team)

    def change(self, table, key, **what):
        """An entry of the board's state is changed under it: one of its `items` or `tasks`."""
        with self.ws.lock():
            st = self.board()
            st[table][key].update(what)
            board.save(self.ws, st)

    def want(self, node, n=1) -> list:
        """The tasks the hub leases to a node that asks for work, which is not set up to do them."""
        ask = {"proto": hubmod.PROTO, "node": node, "seq": 0, "type": "want", "body": {"n": n}}
        return [x["task"] for x in self.hub.handle([ask], now=self.clock)[0]["leases"]]

    def take(self, node) -> dict:
        """The tasks a node is given when it asks for work, set up in worktrees: {id: task}."""
        return {t["id"]: t for t in self.nodes[node].next(1)["tasks"]}

    def hand_in(self, node, task, scenario=None):
        fake_agent.act(task["prompt_file"][:-3] + ".json", scenario)
        return self.nodes[node].submit(task["id"])

    def do(self, node, scenario=None) -> str:
        """A node takes one task and does it."""
        [(tid, task)] = self.take(node).items()
        res = self.hand_in(node, task, scenario)
        assert res.get("ok"), res
        return tid

    def state(self, item_id):
        return self.board()["items"][item_id]["state"]

    def prompt(self, item_id, part="do"):
        return self.ws.p("prompts", f"{item_id}.{part}.md").read_text()

    def counts(self, difficulty, family) -> tuple:
        """(passed, sent back), as the hub keeps them for `do` tasks."""
        return board.bandit(self.ws).counts("do", difficulty, family)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, tables="", names=tuple(FAMILY), **cfg):
        t = Orchestra(tempfile.mkdtemp(dir=self.tmp.name), tables, names, **cfg)
        self.addCleanup(t.close)
        return t


class Config(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.toml")
            path.write_text(text)
            return load_config(path)["board"]

    def test_all_of_it_is_off_unless_config_toml_turns_it_on(self):
        cfg = self.load("")
        self.assertEqual(cfg["dispatch"], {"enabled": False, "soft_reserve_seconds": 60, "bandit": False,
                                           "affinity": {}})
        self.assertEqual(cfg["review_gate"], {"enabled": False, "on_hot": True, "on_hard": False,
                                              "wait_alternate_seconds": 120})
        self.assertIs(cfg["topology"]["enabled"], False)

    def test_a_table_is_laid_over_its_defaults(self):
        given = '[board.dispatch]\nenabled = true\naffinity = { do = ["codex", "claude"], "do/hot" = "agy" }\n'
        self.assertEqual(self.load(given)["dispatch"],
                         {"enabled": True, "soft_reserve_seconds": 60, "bandit": False,
                          "affinity": {"do": ["codex", "claude"], "do/hot": "agy"}})
        self.assertEqual(self.load("")["dispatch"]["affinity"], {})         # and the defaults are as they were
        self.assertEqual(self.load(GATE + "wait_alternate_seconds = 0\n")["review_gate"],
                         {"enabled": True, "on_hot": True, "on_hard": False, "wait_alternate_seconds": 0})

    def test_a_setting_that_would_quietly_do_nothing_is_refused(self):
        for text, said in ((DISPATCH + "bandits = true\n", "board.dispatch has no setting 'bandits'"),
                           (GATE + "on_guarded = true\n", "board.review_gate has no setting 'on_guarded'"),
                           ("[board.dispatch]\nenabled = 1\n", "board.dispatch.enabled must be true or false"),
                           ("[board]\nreview_gate = true\n", "board.review_gate must be a table"),
                           (DISPATCH + "soft_reserve_seconds = -1\n", "board.dispatch.soft_reserve_seconds must be"),
                           (DISPATCH + "soft_reserve_seconds = inf\n", "board.dispatch.soft_reserve_seconds must be"),
                           (GATE + "wait_alternate_seconds = 1e9\n", "review_gate.wait_alternate_seconds must be"),
                           (DISPATCH + "affinity = { do = 3 }\n", "board.dispatch.affinity.do must be"),
                           (TOPOLOGY + "max_subagents = 1\n", "board.topology.max_subagents must be at least")):
            with self.subTest(text), self.assertRaisesRegex(HamError, said):
                self.load(text)


class Off(Case):
    def test_a_run_that_does_not_ask_for_it_goes_as_before(self):
        off = "".join(f"\n[board.{x}]\nenabled = false\n" for x in ("dispatch", "review_gate", "topology"))
        for tables in ("", off):
            with self.subTest(tables=tables):
                t = self.team(tables, hot=["calc.py"])
                a = t.post("add mul", check="tests", difficulty="hard", scope=["calc.py", "notes/", "docs/"])
                t.post("explain add", kind="research")
                never = mock.Mock(side_effect=AssertionError("it is off"))
                with mock.patch.multiple(dispatch, pick_task_for_node=never, DispatchPolicy=never,
                                         FamilyBandit=never), \
                        mock.patch.multiple(topology, review_gate_plan=never, classify_topology=never):
                    t.hub.cycle(now=t.clock)
                    self.assertEqual(t.want("agy"), [f"{a}.do"])    # who asks first gets the oldest, whatever suits it
                    st = t.go({"worker": {a: {"append": {"calc.py": MUL}}}})
                never.assert_not_called()
                item = st["items"][a]
                self.assertEqual({x["state"] for x in st["items"].values()}, {"completed"})
                self.assertEqual((item["hot"], item["reviews"]), (["calc.py"], []))     # nobody was asked to review it
                self.assertEqual(item["brought"], {"by": "agy", "sub": item["sub"]})
                self.assertEqual([set(e) for e in t.events("leased")], [{"t", "event", "task", "node"}] * 2)
                self.assertEqual([t.events(k) for k in ("review_asked", "task_reviewed", "review_skipped")], [[]] * 3)
                self.assertFalse(t.ws.p("local", "bandit.json").exists())
                self.assertNotIn(HINT, t.prompt(a))


class Affinity(Case):
    def test_a_task_is_kept_for_the_family_it_suits_while_a_node_of_it_is_free(self):
        t = self.team(DISPATCH)
        t.says("claude", family="claude-code")          # the same family by its program's name
        for node in t.nodes:
            self.assertEqual(t.take(node), {})          # each is free, and the hub has heard it
        do, question = t.post("add mul", check="tests"), t.post("explain add", kind="research")
        t.hub.cycle(now=t.clock)
        got = t.nodes["codex"].next(1)
        self.assertEqual(got["tasks"], [])
        self.assertIn("kept, for a moment, for a node of another model family", got["reason"])
        self.assertEqual(list(t.take("agy")), [f"{question}.do"])       # a question suits gemini
        self.assertEqual(list(t.take("claude")), [f"{do}.do"])          # and a change claude
        self.assertEqual([(e["node"], e["dispatch"].split(",")[0]) for e in t.events("leased")],
                         [("agy", "affinity match"), ("claude", "affinity match")])

    def test_it_is_kept_for_soft_reserve_seconds_and_no_longer(self):
        t = self.team(DISPATCH + "soft_reserve_seconds = 30\n", ("claude", "codex"))
        t.want("claude")
        a, start = t.post("add mul", check="tests"), t.clock
        t.hub.cycle(now=start)
        for waited, given in ((0, []), (29, []), (30, [f"{a}.do"])):
            t.clock = start + waited
            self.assertEqual(t.want("codex"), given, waited)

    def test_it_is_not_kept_for_a_node_that_cannot_take_it_now(self):
        t = self.team(DISPATCH, ("claude", "codex"))

        def codex_waits(case):
            a = t.post(f"a change, {case}")
            t.hub.cycle(now=t.clock)
            given = t.want("codex")
            t.human(board.cancel, a)
            self.assertIn(given, ([], [f"{a}.do"]))
            return not given
        self.assertFalse(codex_waits("claude has not asked for work"))
        t.want("claude")
        self.assertTrue(codex_waits("claude has, and got none"))
        t.clock += hubmod.ASKED
        self.assertFalse(codex_waits("claude has been silent since"))
        its = t.post("claude's own")
        t.hub.cycle(now=t.clock)
        self.assertEqual([t.want("claude"), t.want("claude")], [[f"{its}.do"]] * 2)
        self.assertFalse(codex_waits("claude holds all it asks for"))
        t.human(board.cancel, its)
        self.assertTrue(codex_waits("claude is free again"))
        t.says("claude", release_until=t.clock + 600)
        t.want("claude")
        self.assertFalse(codex_waits("claude is paused"))

    def test_a_session_that_asked_once_and_waits_is_free_too(self):
        t = self.team(DISPATCH, ("claude", "codex"))
        self.assertEqual(t.take("claude"), {})          # `ham work next --wait`: it asks, and then only listens
        t.clock += 900
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        self.assertTrue(t.nodes["claude"].idle(5))      # it hears that something is open,
        self.assertEqual(t.want("codex"), [])           # and another one asks before it does
        self.assertEqual(list(t.take("claude")), [f"{a}.do"])

    def test_a_node_on_old_code_leaves_what_is_kept_for_another_of_its_family(self):
        t = self.team(DISPATCH)
        t.says("agy", family="claude")
        t.hub.node_stale = lambda n, *a, **k: (n == "agy", "old code")
        t.want("claude", 2)
        its = t.post("claude's own")
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.want("claude", 2), [f"{its}.do"])        # at work, with a place left
        t.want("codex")
        a = t.post("add mul")
        t.hub.cycle(now=t.clock)
        self.assertEqual([t.want("agy"), t.want("codex"), t.want("claude", 2)], [[], [], [f"{its}.do", f"{a}.do"]])

    def test_a_node_is_kept_no_more_tasks_than_it_has_places_for(self):
        t = self.team(DISPATCH, ("claude", "codex"))
        for places in (1, 2):
            with self.subTest(places=places):
                t.want("claude", places)
                three = [t.post(f"change {i}, {places}") for i in range(3)]
                t.hub.cycle(now=t.clock)
                self.assertEqual(t.want("codex", 3), [f"{x}.do" for x in three[places:]])
                self.assertEqual(t.want("claude", places), [f"{x}.do" for x in three[:places]])
                for x in three:
                    t.human(board.cancel, x)

    def test_a_task_that_was_given_back_is_kept_for_nobody(self):
        t = self.team(DISPATCH, ("claude", "codex"))
        a = t.post("add mul")
        t.hub.cycle(now=t.clock)
        self.assertEqual(list(t.take("claude")), [f"{a}.do"])
        t.nodes["claude"].release(f"{a}.do", why="no command runs here")
        t.want("codex")
        self.assertEqual([(e["node"], e["dispatch"].split(",")[0]) for e in t.events("leased")],
                         [("claude", "affinity match"), ("codex", "no claude node to wait for")])

    def test_two_free_nodes_never_leave_a_task_to_each_other(self):
        """The hub's older rules, too, have a node leave a task to a better one for a moment. Both agree on who is to
        have it: whichever of the two asks first, that one is given it at once."""
        def spare(t):       # by that rule, a node at work leaves the last task to an idle one
            t.want("claude", 2)
            its = t.post("claude's own")
            t.hub.cycle(now=t.clock)
            self.assertEqual(t.want("claude", 2), [f"{its}.do"])
            return "claude", None

        def gpu(t):         # one without a GPU leaves what needs one to a node that has it
            t.says("codex", hardware={"cpus": 8, "gpus": [{"name": "a GPU"}]})
            return "codex", "gpu"

        def cores(t):
            t.says("codex", hardware={"cpus": 64, "gpus": []})
            return "codex", "cpu-heavy"

        def stale(t):       # and one behind the hub's code leaves everything to a node that is not
            t.hub.node_stale = lambda n, *a, **k: (n == "claude", "old code")
            return "codex", None
        for rule in (spare, gpu, cores, stale):
            t = self.team(DISPATCH, ("claude", "codex"))
            t.says("claude", hardware={"cpus": 8, "gpus": []})
            gets, needs = rule(t)
            for first, then in (("claude", "codex"), ("codex", "claude")):
                with self.subTest(rule=rule.__name__, first=first):
                    for node in t.nodes:
                        t.want(node, 2)                 # each has a place free
                    a = t.post(f"a change that {first} sees first", compute=needs)
                    t.hub.cycle(now=t.clock)
                    self.assertEqual([n for n in (first, then) if f"{a}.do" in t.want(n, 2)], [gets])
                    t.human(board.cancel, a)

    def test_config_says_what_suits_whom(self):
        t = self.team(DISPATCH + 'affinity = { do = "codex", "do/hard" = ["claude", "agy"], research = [] }\n')
        for node in t.nodes:
            t.want(node)
        easy, hard = t.post("easy", difficulty="easy"), t.post("hard", difficulty="hard")
        question = t.post("explain add", kind="research")
        t.hub.cycle(now=t.clock)
        self.assertEqual([t.want(n) for n in ("claude", "codex", "agy")],
                         [[f"{hard}.do"], [f"{easy}.do"], [f"{question}.do"]])

    def test_a_family_that_should_not_do_a_task_leaves_it_while_another_is_free(self):
        t = self.team(DISPATCH, ("claude", "codex"))
        t.want("codex")
        a = t.post("a second opinion", avoid_family="claude")
        t.hub.cycle(now=t.clock)
        t.clock += hubmod.ASKED - 1
        self.assertEqual(t.want("claude"), [])
        t.clock += 1                                    # codex has not asked for work in two minutes
        self.assertEqual(t.want("claude"), [f"{a}.do"])


class Bandit(Case):
    def test_what_becomes_of_a_change_is_counted_for_the_family_that_made_it(self):
        t = self.team(DISPATCH, ("codex",))
        a = t.post("add mul", check="tests", difficulty="easy")
        t.post("note the units", difficulty="easy")     # no check: that it lands says nothing of who made it
        t.post("explain add", kind="research")
        st = t.go({"worker": {a: [{"write": {"BROKEN": "\n"}}, {"append": {"calc.py": MUL}}]}})
        self.assertEqual(st["items"][a]["attempt"], 2)
        kept = json.loads(t.ws.p("local", "bandit.json").read_text())
        self.assertEqual(kept["buckets"], {"do": {"easy": {"gpt": [1, 1]}}})
        self.assertNotIn("bandit.json", sh(t.remote, "ls-tree", "-r", "--name-only", "ham/state"))     # the hub's own
        again = hubmod.Hub(t.ws.root)                   # a hub that is started again goes on from there
        self.assertEqual(board.bandit(again.ws).counts("do", "easy", "codex"), (1, 1))

    def test_it_is_counted_for_what_the_node_ran_when_it_handed_the_change_in(self):
        t = self.team(DISPATCH, ("codex",))
        t.post("note it", check="tests", difficulty="easy")
        t.hub.cycle(now=t.clock)
        t.hub.inline = False                            # the check runs later, as on a hub that serves
        t.do("codex")
        t.says("codex", family="claude")
        t.hub.inline = True
        t.hub.cycle(now=t.clock)
        self.assertEqual((t.counts("easy", "gpt"), t.counts("easy", "claude")), ((1, 0), (0, 0)))
        t.says("codex", family="gpt" * 10_000)          # no model's name, and not copied to where everyone reads it
        a = t.post("note it too", check="tests", difficulty="easy")
        self.assertEqual(t.go()["items"][a]["brought"]["family"], "")
        self.assertEqual(board.bandit(t.ws).to_dict()["buckets"], {"do": {"easy": {"gpt": [1, 0]}}})

    def test_a_conflict_is_counted_against_no_family(self):
        t = self.team(DISPATCH, ("claude", "codex"))
        a, b = t.post("rename a", check="tests"), t.post("rename b", check="tests")
        t.hub.cycle(now=t.clock)
        at_work = [(n, *t.take(n).values()) for n in t.nodes]       # both at once, on the same line
        t.change("items", b, conflicts=1)               # not its first: this one is counted as sent back
        edits = {a: "def add(x, b):\n    return x + b\n", b: "def add(a, y):\n    return a + y\n"}
        for node, task in at_work:
            sc = {"worker": {i: {"write": {"calc.py": text}} for i, text in edits.items()}}
            self.assertTrue(t.hand_in(node, task, sc)["ok"])
        self.assertEqual((t.state(a), t.state(b), t.board()["items"][b]["bounces"]), ("completed", "open", 1))
        self.assertEqual(board.bandit(t.ws).to_dict()["buckets"], {"do": {"unset": {"claude": [1, 0]}}})

    def test_it_ranks_the_open_tasks_only_with_bandit_on(self):
        t = self.team(DISPATCH + "bandit = true\n", ("codex",))
        seen = dispatch.FamilyBandit()
        for _ in range(9):
            seen.update("do", "hard", "gpt", False)
            seen.update("do", "easy", "gpt", True)
        t.ws.write_json(t.ws.p("local", "bandit.json"), seen.to_dict())
        hard, easy = t.post("hard", difficulty="hard"), t.post("easy", difficulty="easy")
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.want("codex"), [f"{easy}.do"])       # what its family gets through the check
        self.assertIn("bandit", t.events("leased")[-1]["dispatch"])
        t.human(board.cancel, easy)
        t.post("also easy", difficulty="easy")
        t.hub.cycle(now=t.clock)
        t.hub.ws.cfg["board"]["dispatch"]["bandit"] = False
        self.assertEqual(t.want("codex"), [f"{hard}.do"])       # the oldest


class Gate(Case):
    def waiting(self, tables=GATE, names=("claude", "codex")):
        """A change to hot code, made by claude, that has merged and passed its check: (team, task id)."""
        t = self.team(tables, names, hot=["calc.py"])
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        t.hub.cycle(now=t.clock)
        t.do("claude", {"worker": {a: {"append": {"calc.py": MUL}}}})
        return t, a

    def landed(self, t, a):
        """It is on ham/main, and nothing of its review is left on the board."""
        st = t.board()
        self.assertEqual((st["items"][a]["state"], st["tasks"], "gate" in st["items"][a]), ("completed", {}, False))
        self.assertEqual(t.main(), (CALC + MUL).strip())

    def lands_without(self, t, a, after, heard=()) -> str:
        """Why it lands with no review, as it does `after` seconds from now and no sooner, if the hub hears `heard`."""
        for waited, state in ((after - 1, "review"), (after, "completed")):
            for node in heard:
                t.hub.seen(node, t.clock + waited)
            t.hub.cycle(now=t.clock + waited)
            self.assertEqual(t.state(a), state, waited)
        self.landed(t, a)
        [skipped] = t.events("review_skipped")
        self.assertIn(skipped["why"], messages.read(t.ws, a)[-1]["text"])
        self.assertIn(f"goes on without a review: {skipped['why']}", hubmod.log_line(skipped))
        return skipped["why"]

    def test_a_hot_change_lands_once_another_family_has_accepted_it(self):
        t, a = self.waiting()
        self.assertEqual((t.state(a), t.main()), ("review", CALC.strip()))
        self.assertEqual(t.take("claude"), {})          # its own family does not look at it
        task = t.take("codex")[f"{a}.review"]
        self.assertEqual(task["role"], "board_reviewer")
        wt, told = Path(task["worktree"]), Path(task["prompt_file"]).read_text()
        self.assertEqual(sh(wt, "diff", "--name-only", "HEAD~1", "HEAD"), "calc.py")    # as it would land
        self.assertEqual((wt / "calc.py").read_text(), CALC + MUL)
        for said in ("another model family (claude) made it", "Add mul(a, b) to calc.py.", "change nothing",
                     "The hub ran the check `tests`", "only the verdict is handed in"):
            self.assertIn(said, told)
        self.assertNotIn("{{", told)
        (wt / "calc.py").write_text("raise SystemExit\n")       # a reviewer's edit goes nowhere
        self.assertTrue(t.hand_in("codex", task)["ok"])
        self.landed(t, a)
        self.assertEqual(t.board()["items"][a]["reviews"], [
            {"attempt": 1, "by": "codex", "family": "gpt", "verdict": "accept",
             "file": f".hamstercule/board/{a}/review.1.json"}])
        steps = [e for e in t.ws.read_jsonl(t.ws.p("events.jsonl")) if str(e.get("task")).split(".")[0] == a
                 and e["event"] in ("checked", "review_asked", "leased", "submitted", "task_reviewed",
                                    "task_completed")]
        self.assertEqual([e["event"] for e in steps], ["leased", "submitted", "checked", "review_asked", "leased",
                                                      "submitted", "task_reviewed", "task_completed"])
        self.assertIn("waits for a review by another model family than claude", hubmod.log_line(steps[3]))
        self.assertIn("reviewed by codex: accept", hubmod.log_line(steps[-2]))

    def test_a_rejected_change_goes_back_with_the_objections_and_its_next_attempt_is_reviewed_too(self):
        t = self.team(GATE + DISPATCH, ("claude", "codex"), hot=["calc.py"])
        a = t.post("add mul", check="tests", difficulty="hard")
        st = t.go({"worker": {a: {"append": {"calc.py": MUL}}},
                   "reviewer": {a: ["mul has no test of its own", "accept"]}})
        self.assertEqual([(r["attempt"], r["verdict"], r["family"]) for r in st["items"][a]["reviews"]],
                         [(1, "reject", "gpt"), (2, "accept", "gpt")])
        self.landed(t, a)
        self.assertIn("the reviewer (codex, gpt) rejected it: mul has no test of its own", t.prompt(a))
        self.assertEqual([(m["from"], m["text"]) for m in messages.read(t.ws, a) if m["kind"] == "objection"],
                         [("codex", "mul has no test of its own")])
        self.assertEqual(t.counts("hard", "claude"), (1, 1))    # both features: a rejection is a rework like any other
        self.assertEqual(t.counts("hard", "gpt"), (0, 0))

    def test_with_no_other_family_online_it_lands_after_the_wait(self):
        t, a = self.waiting(names=("claude",))
        self.assertEqual(t.board()["tasks"], {f"{a}.do": mock.ANY})     # there is nobody to ask
        self.assertEqual(self.lands_without(t, a, 120), "no agent of another model family than claude is online")
        t, a = self.waiting(GATE + "wait_alternate_seconds = 0\n", ("claude",))
        self.landed(t, a)                               # at once, with no wait asked for

    def test_the_wait_begins_when_the_check_has_passed(self):
        t = self.team(GATE, ("claude",), hot=["calc.py"])
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        t.hub.inline = False                            # as on a hub that serves: the check runs beside its answers
        t.do("claude", {"worker": {a: {"append": {"calc.py": MUL}}}})
        t.hub.work(now=t.clock)                         # it began now,
        t.hub.inline = True
        t.clock += 1000                                 # and was a long one
        t.hub.cycle(now=t.clock)
        t.hub.advance(t.clock - 1)                      # a pass that read the clock before the last one did
        self.lands_without(t, a, 120)

    def test_a_node_of_another_family_that_turns_up_during_the_wait_is_asked(self):
        t, a = self.waiting(names=("claude",))
        t.clock += 100
        t.joins("agy", "gemini")
        t.clock += 30                                   # past the wait for somebody to turn up
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.do("agy"), f"{a}.review")
        self.landed(t, a)

    def test_a_review_that_nobody_takes_or_finishes_holds_nothing_up(self):
        t, a = self.waiting()                           # codex is not heard of again, and so soon not online
        self.assertIn("is online", self.lands_without(t, a, 181))
        t, a = self.waiting()                           # it is, but at work on something else: it has half an hour
        self.assertIn("had time for it within 30 min", self.lands_without(t, a, 1800, ["codex"]))
        t, a = self.waiting()                           # it takes it, and its lease runs out
        self.assertEqual(t.want("codex"), [f"{a}.review"])
        t.clock += 1801
        t.hub.cycle(now=t.clock)
        self.assertEqual("codex had it and handed in no verdict", self.lands_without(t, a, 120, ["codex"]))
        t, a = self.waiting()                           # it takes it, and jobs of its own keep its lease up for ever
        [(tid, task)] = t.take("codex").items()
        t.change("tasks", tid, until=t.clock + 10 ** 6)
        self.assertEqual("no verdict on it came within 2 h 0 min", self.lands_without(t, a, 7200, ["codex"]))
        self.assertFalse(t.hand_in("codex", task)["ok"])

    def test_a_review_that_is_handed_back_goes_to_another_node_if_there_is_one(self):
        def handed_back(t, a, node, after):
            self.assertEqual(list(t.take(node)), [f"{a}.review"])
            t.clock += after
            t.nodes[node].release(f"{a}.review", why="no command runs here", blocked=True)
            self.assertEqual(t.want(node), [])          # it would hand it back again
        t, a = self.waiting()
        handed_back(t, a, "codex", 20)
        self.assertEqual("codex had it and handed in no verdict", self.lands_without(t, a, 120, ["codex"]))
        t, a = self.waiting(names=tuple(FAMILY))
        t.joins("codex2", "gpt")
        t.hub.ws.cfg["team"]["max_expiries"] = 0        # each of these is then one too many for any other task
        handed_back(t, a, "codex", 20)
        handed_back(t, a, "codex2", 1790)               # near the end of its lease
        self.assertEqual(t.do("agy"), f"{a}.review")
        self.landed(t, a)
        self.assertEqual(t.events("review_skipped"), [])

    def test_the_time_in_which_the_hub_gives_out_no_work_does_not_count(self):
        def blocked(t):
            path = t.ws.root / "check.py"               # a protected file
            text = path.read_text()
            path.write_text(text + "# edited\n")
            t.hub.cycle(now=t.clock)
            self.assertTrue(t.board()["blocked"])
            t.clock += 5000
            path.write_text(text)

        def off(t):
            t.clock += 5000
            t.hub_starts()
        for why in (blocked, off):
            with self.subTest(why.__name__):
                t, a = self.waiting()
                why(t)
                for _ in range(2):
                    t.hub.cycle(now=t.clock)            # codex has not been heard yet
                self.assertEqual(t.do("codex"), f"{a}.review")
                self.landed(t, a)
                self.assertEqual(t.events("review_skipped"), [])

    def test_a_hub_that_restarts_again_and_again_still_ends_the_wait(self):
        t, a = self.waiting(names=("claude",))
        for state in ("review", "completed"):
            t.clock += 60
            t.hub.seen("claude", t.clock)               # the hub was off for a moment only
            t.hub_starts()
            t.hub.cycle(now=t.clock)
            self.assertEqual(t.state(a), state)

    def test_a_family_that_made_an_earlier_attempt_is_asked_only_when_no_other_comes(self):
        three, slow = tuple(FAMILY), GATE + "wait_alternate_seconds = 3600\n"
        for tables, names, after, gets in ((GATE, three, 0, "codex"), (GATE, three, 120, "claude"),
                                           (slow, three, 1800, "claude"), (GATE, ("claude", "agy"), 0, "claude")):
            with self.subTest(names=names, after=after):
                t = self.team(tables, names, hot=["calc.py"])
                a = t.post("add mul", check="tests")
                t.hub.cycle(now=t.clock)
                sc = {"worker": {a: [{"write": {"BROKEN": "\n"}}, {"append": {"calc.py": MUL}}]}}
                self.assertEqual([t.do("claude", sc), t.do("agy", sc)], [f"{a}.do"] * 2)    # sent back, and mended
                t.clock += after
                for node in names:
                    t.hub.seen(node, t.clock)
                t.hub.cycle(now=t.clock)
                self.assertEqual([n for n in names if t.want(n)], [gets])

    def test_a_node_that_goes_over_to_the_authors_family_cannot_accept_the_change(self):
        for said, state in (("accept", "completed"), ("mul has no test of its own", "open")):
            t, a = self.waiting()
            [task] = t.take("codex").values()
            t.says("codex", family="claude")
            self.assertTrue(t.hand_in("codex", task, {"reviewer": {a: said}})["ok"])
            self.assertEqual(t.state(a), state)
            self.assertEqual([e["why"] for e in t.events("review_skipped")],
                             ["codex accepted it, but runs a model of its author's family now"] * (said == "accept"))
            self.assertEqual([r["verdict"] for r in t.board()["items"][a]["reviews"]], ["reject"] * (said != "accept"))

    def test_a_verdict_is_taken_as_long_as_the_lease_lasts_and_a_moment_after(self):
        for until, comes in ((7200, 5400), (1800, 1860)):       # one extended, for a job of its own on the cluster; and
            with self.subTest(until=until):                     # one that ran out, say because the hub was down
                t, a = self.waiting()
                [(tid, task)] = t.take("codex").items()
                t.change("tasks", tid, until=t.clock + until)
                for t.clock in (t.clock + comes - 55, t.clock + comes):
                    t.hub.cycle(now=t.clock)
                    self.assertEqual(t.state(a), "review")
                self.assertTrue(t.hand_in("codex", task)["ok"])
                self.landed(t, a)
                self.assertEqual(t.events("review_skipped"), [])

    def test_config_says_which_changes_are_reviewed(self):
        for more, want in (("", ["hot"]), ("on_hard = true\n", ["hard", "hot"]), ("on_hot = false\n", []),
                           ("on_hot = false\non_hard = true\n", ["hard"])):
            with self.subTest(more):
                t = self.team(GATE + more, ("claude", "codex"), hot=["calc.py"])
                hot, hard = t.post("hot", difficulty="easy"), t.post("hard", difficulty="hard")
                name = {hot: "hot", hard: "hard", t.post("plain", check="tests"): "plain"}
                st = t.go({"worker": {hot: {"append": {"calc.py": MUL}}}})
                self.assertEqual({x["state"] for x in st["items"].values()}, {"completed"})
                self.assertEqual(sorted(name[e["task"]] for e in t.events("task_reviewed")), want)
                if "hot" in want:
                    self.assertIn("No check ran on it", t.prompt(hot, "review"))

    def test_other_work_goes_on_and_the_change_is_checked_again_on_top_of_it(self):
        t = self.team(GATE, ("claude", "codex"), hot=["calc.py"])
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        [made] = t.take("claude").values()
        b, c = t.post("note b", check="tests"), t.post("note c", check="tests")
        t.hub.cycle(now=t.clock)
        t.clock += 1
        self.assertTrue(t.hand_in("claude", made, {"worker": {a: {"append": {"calc.py": MUL}}}})["ok"])
        [(tid, task)] = t.take("codex").items()
        self.assertEqual(tid, f"{a}.review")            # before the older tasks: a finished change waits for it
        self.assertEqual([t.do("claude"), t.do("claude")], [f"{b}.do", f"{c}.do"])
        self.assertEqual([t.state(x) for x in (a, b, c)], ["review", "completed", "completed"])
        self.assertTrue(t.hand_in("codex", task)["ok"])
        self.landed(t, a)
        self.assertEqual(t.main(f"notes/{b}.txt"), f"done by {b}.do")
        self.assertEqual([e["ok"] for e in t.events("checked") if e["task"] == a], [True, True])
        self.assertEqual(len(t.events("task_reviewed")), 1)

    def test_of_changes_that_are_checked_together_only_the_hard_one_waits_for_a_review(self):
        t = self.team(GATE + "on_hard = true\n")
        hard, b, c = [t.post(x, check="tests", difficulty=x) for x in ("hard", "easy", "medium")]
        t.hub.cycle(now=t.clock)
        t.hub.inline = False                            # all three wait for the hub at once
        for node, task in [(n, *t.take(n).values()) for n in t.nodes]:
            self.assertTrue(t.hand_in(node, task)["ok"])
        t.hub.inline = True
        t.hub.cycle(now=t.clock)
        self.assertEqual([t.state(x) for x in (hard, b, c)], ["review", "completed", "completed"])
        self.assertEqual({e["task"] for e in t.events("checked") if e.get("batch")}, {b, c})

    def test_a_change_made_again_for_a_conflict_after_its_review_is_reviewed_again(self):
        t = self.team(GATE, hot=["calc.py"])
        one, two = t.post("rename a to x", check="tests"), t.post("add a docstring", check="tests")
        renamed, said = "def add(x, b):\n    return x + b\n", 'def add(a, b):\n    """Sum."""\n    return a + b\n'
        both = 'def add(x, b):\n    """Sum."""\n    return x + b\n'
        sc = {"worker": {one: [{"write": {"calc.py": renamed}}, {"write": {"calc.py": both}}],
                         two: [{"write": {"calc.py": said}}, {"write": {"calc.py": both}}]}}
        t.hub.cycle(now=t.clock)
        for node, task in [(n, *t.take(n).values()) for n in ("claude", "agy")]:     # both are at work at once
            self.assertTrue(t.hand_in(node, task, sc)["ok"])
        self.assertEqual([t.state(one), t.state(two)], ["review", "review"])
        items = t.go(sc)["items"]
        self.assertEqual(sorted([(r["attempt"], r["verdict"]) for r in x["reviews"]] for x in items.values()),
                         [[(1, "accept")], [(1, "accept"), (2, "accept")]])
        self.assertEqual({x["state"] for x in items.values()}, {"completed"})
        self.assertEqual(t.main(), both.strip())

    def test_only_a_node_known_to_be_of_another_family_is_given_a_review(self):
        t, a = self.waiting()
        t.says("claude", family="codex")                # the author's own node, set to run another program since
        self.assertEqual(t.want("claude"), [])
        for family, given in ((None, []), (" ", []), (7, []), ("Anthropic", []), ("claude-code", []),
                              ("codex", [f"{a}.review"])):
            t.says("codex", family=family)
            self.assertEqual(t.want("codex"), given, family)

    def test_a_reviewer_hands_in_a_verdict_and_nothing_else(self):
        t, a = self.waiting()
        task, node = t.take("codex")[f"{a}.review"], t.nodes["codex"]
        wt, name = Path(task["worktree"]), f".hamstercule/board/{a}/review.1.json"
        for wrong, said in (({"tried": []}, "under `tried`"), ({"verdict": "reject"}, "at least one fatal or major"),
                            ({"checks": [{"what": "read it", "result": "not_checked"}]}, "at least one check"),
                            ({"objections": [{"severity": "major", "text": "it is slow"}]}, "contradicts"),
                            ({"objections": [{"severity": "minor", "text": "a typo"}] * 11}, "10 at most"),
                            ({"verdict": "maybe"}, "verdict")):
            (wt / name).write_text(json.dumps({**GOOD, **wrong}))
            res = node.submit(task["id"])               # its own node says so, while its agent can still mend it
            self.assertFalse(res["ok"], wrong)
            self.assertIn(said, " ".join(res["problems"]))
        (wt / name).write_text(json.dumps(GOOD))
        (wt / "calc.py").write_text("raise SystemExit\n")
        sh(wt, "add", "-f", "calc.py", name)
        sh(wt, "commit", "-qm", "and a little more")    # by hand, past what a node hands in
        sha = sh(wt, "rev-parse", "HEAD")
        sh(wt, "push", "-q", "origin", f"{sha}:refs/heads/ham/sub/codex/more")
        res = node.send("submit", {"task": task["id"], "lease": task["lease"], "sha": sha, "attempt": 1})
        self.assertFalse(res["ok"])
        self.assertIn("calc.py", " ".join(res["problems"]))
        self.assertEqual((t.state(a), t.main()), ("review", CALC.strip()))

    def test_a_review_the_hub_cannot_use_or_arrange_holds_nothing_up(self):
        t, a = self.waiting()
        [tid] = t.want("codex")
        t.ws.write_text(t.ws.abs(t.board()["tasks"][tid]["files"][0]), "{not json")
        t.change("tasks", tid, state="submitted")
        t.hub.cycle(now=t.clock)
        self.landed(t, a)
        self.assertIn("cannot be used", t.events("review_skipped")[-1]["why"])
        with mock.patch.object(board, "alternates", side_effect=RuntimeError("a fault")):
            t, a = self.waiting()
        self.landed(t, a)
        self.assertIn("a fault", t.events("step_failed")[-1]["error"])

    def test_an_objection_that_no_file_can_hold_stops_nothing(self):
        t, a = self.waiting()
        t.do("codex", {"reviewer": {a: "it cuts \ud83d in two"}})       # half a character: JSON lets it through
        self.assertIn(r"rejected it: it cuts \ud83d in two", t.prompt(a))
        self.assertEqual(t.events("step_failed"), [])
        self.assertEqual(t.do("claude", {"worker": {a: {"append": {"calc.py": MUL}}}}), f"{a}.do")
        self.assertEqual(t.do("codex"), f"{a}.review")
        self.landed(t, a)

    def test_a_change_that_waits_when_the_gate_is_turned_off_lands(self):
        for setting in ("enabled", "on_hot"):
            with self.subTest(setting):
                t, a = self.waiting()
                t.hub.ws.cfg["board"]["review_gate"][setting] = False
                t.hub.cycle(now=t.clock)
                self.landed(t, a)

    def test_a_task_canceled_during_its_review_does_not_land(self):
        t, a = self.waiting()
        task = t.take("codex")[f"{a}.review"]
        t.human(board.cancel, a)
        self.assertFalse(t.hand_in("codex", task)["ok"])
        t.hub.cycle(now=t.clock)
        self.assertEqual((t.state(a), t.board()["tasks"], t.main()), ("canceled", {}, CALC.strip()))


class Together(Case):
    def test_a_prompt_says_among_how_many_agents_a_task_would_be_split(self):
        t = self.team(TOPOLOGY + "max_subagents = 4\n", ("claude",))
        wide = t.post("rework it", difficulty="hard", scope=["calc.py", "notes/a.txt", "docs/b.md"])
        small = t.post("fix it", difficulty="easy")
        t.hub.cycle(now=t.clock)
        self.assertRegex(t.prompt(wide), r"this task suits a lead with about 4 copies \(.*\)\. " + HINT)
        self.assertRegex(t.prompt(small), r"this task suits one agent alone, without copies \(.*\)\. " + HINT)

    def test_a_run_with_all_of_it_on_finishes(self):
        t = self.team(DISPATCH + "bandit = true\n" + GATE + "on_hard = true\n" + TOPOLOGY, hot=["calc.py"])
        hot, hard = t.post("add mul", check="tests"), t.post("note it", check="tests", difficulty="hard")
        t.post("plain", check="tests")
        t.post("explain add", kind="research")
        st = t.go({"worker": {hot: {"append": {"calc.py": MUL}},
                              hard: [{"write": {"BROKEN": "\n"}}, {"write": {"notes/hard.txt": "done\n"}}]},
                   "reviewer": {hot: ["mul has no test of its own", "accept"]}})
        self.assertEqual(({x["state"] for x in st["items"].values()}, st["tasks"]), ({"completed"}, {}))
        self.assertEqual({i: [r["verdict"] for r in x["reviews"]] for i, x in st["items"].items() if x["reviews"]},
                         {hot: ["reject", "accept"], hard: ["accept"]})
        for i in (hot, hard):
            made = {e["node"] for e in t.events("submitted") if e["task"] == f"{i}.do"}
            self.assertFalse({FAMILY[n] for n in made} & {r["family"] for r in st["items"][i]["reviews"]})
        ends = [c for by in json.loads(t.ws.p("local", "bandit.json").read_text())["buckets"]["do"].values()
                for c in by.values()]
        self.assertEqual([sum(x) for x in zip(*ends)], [3, 2])      # one failed its check, and one was rejected
        self.assertEqual(t.events("review_skipped") + t.events("step_failed"), [])


if __name__ == "__main__":
    unittest.main()
