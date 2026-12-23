"""`[board] airlock`: a landed task is reverted on ham/main, and the board holds the unfinished tasks built on it."""
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, messages  # noqa: E402
from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import CALC, MUL, BoardTeam, board_project  # noqa: E402
from test_fix_e import Checks  # noqa: E402
from test_team import sh  # noqa: E402

DIV = "\n\ndef div(a, b):\n    return a / b\n"


def revert(root, *commits, how=()):
    """`git revert` on ham/main, as a person does it: in a worktree of their own on the hub machine."""
    with tempfile.TemporaryDirectory() as d:
        sh(root, "worktree", "add", "-q", f"{d}/w", "ham/main")
        for c in commits:
            sh(f"{d}/w", "revert", "--no-edit", *how, c)
        sh(root, "worktree", "remove", "--force", f"{d}/w")
    return sh(root, "rev-parse", board.MAIN)


class Shared(unittest.TestCase):
    """A real hub and two nodes."""

    def team(self, **cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = BoardTeam(tmp.name, board={"triage": False, "airlock": True, **cfg})
        self.addCleanup(t.close)
        self.mul = t.post("add mul", check="tests", scope=["calc.py"])
        self.sc = {"worker": {self.mul: {"append": {"calc.py": MUL}}}}
        return t

    def land(self, t, item_id, node="alice"):
        t.go(self.sc, nodes=[t.nodes[node]], until=lambda st: st["items"][item_id]["state"] == "completed")
        return t.board()["items"][item_id]["landed"]

    def given(self, t):
        return [k["id"] for n in t.nodes.values() for k in n.next(1)["tasks"]]

    def notes(self, t, item_id):
        return [m["text"] for m in messages.read(t.ws, item_id) if m["from"] == "hub"]

    def test_a_task_that_waits_for_a_reverted_one_is_held_and_goes_on_when_that_lands_again(self):
        t = self.team()
        use, other = t.post("use mul", deps=[self.mul], scope=["use.py"]), t.post("write notes", scope=["NOTES.md"])
        first = self.land(t, self.mul)
        undo = revert(t.ws.root, first)
        with unittest.mock.patch.object(board.airlock, "plan_quarantine", wraps=board.airlock.plan_quarantine) as plan:
            self.assertEqual(self.given(t), [f"{other}.do"])
            for _ in range(3):
                t.hub.cycle(now=t.clock)
            self.assertEqual(t.nodes["bob"].next(1)["tasks"], [])
            note, = self.notes(t, use)
            self.assertIn(f"On hold: {self.mul} (add mul) was reverted on ham/main ({first[:12]}, by {undo[:12]}), and "
                          f"this task waits for {self.mul}.", note)
            self.assertEqual(self.notes(t, other), [])
            row = next(r for r in board.rows(t.ws, t.board()) if r["id"] == use)
            self.assertEqual((row["state"], row["flags"]), (f"waiting on {self.mul}", f"on hold: {self.mul} was reverted"))
            self.assertIn(f"{use} is on hold: {self.mul} was reverted", hubmod.log_line(t.events("task_quarantined")[0]))
            t.human(board.reopen, self.mul)                             # the reverted task is done again
            t.go(self.sc)
        st = t.board()
        self.assertEqual({x["state"] for x in st["items"].values()}, {"completed"})
        self.assertNotEqual(st["items"][self.mul]["landed"], first)
        self.assertIn("def mul", t.main())
        self.assertIn(f"No longer on hold: {self.mul} is on ham/main again.", self.notes(t, use))
        self.assertEqual(plan.call_count, 1)                            # one plan for one revert, resolved, never remade
        self.assertNotIn("airlock", st)

    def test_a_change_made_on_top_of_a_reverted_one_is_not_landed_and_blocks_nobody_meanwhile(self):
        t = self.team()
        first = self.land(t, self.mul)
        div = t.post("add div", check="tests", scope=["calc.py"])       # it waits for nothing, but starts from that commit
        self.sc["worker"][div] = {"append": {"calc.py": DIV}}
        t.hub.cycle(now=t.clock)
        task, = t.nodes["alice"].next(1)["tasks"]
        undo = revert(t.ws.root, first)
        t.hub.cycle(now=t.clock)
        said = messages.read(t.ws, div)[-1]
        self.assertIn(f"this task touches files {self.mul} changed (calc.py)", said["text"])
        self.assertTrue(said["urgent"])                                 # its agent is at work: it goes on, and hears of it
        fake_agent.act(task["prompt_file"][:-3] + ".json", self.sc)
        self.assertTrue(t.nodes["alice"].submit(task["id"])["ok"])
        other = t.post("write notes")
        self.land(t, other, "bob")
        self.assertEqual(t.board()["items"][div]["state"], "checking")
        self.assertNotIn("def div", t.main())
        self.assertEqual(board.busy_scopes(t.ws, t.board()), [])        # the reverted task could be done again
        revert(t.ws.root, undo)
        self.land(t, div)
        self.assertIn("def div", t.main())
        self.assertIn("def mul", t.main())

    def test_a_person_lets_a_held_task_go_on_without_the_reverted_one(self):
        t = self.team()
        use = t.post("use mul", deps=[self.mul])
        revert(t.ws.root, self.land(t, self.mul))
        t.hub.deferred = True                           # a hub that serves answers a node before the board's next step
        self.assertEqual(self.given(t), [])
        t.hub.deferred = False
        t.human(board.answer, use, "an agent's own view", "alice", t.clock)
        t.hub.cycle(now=t.clock)
        self.assertEqual(self.given(t), [])
        t.human(board.answer, use, "write it without mul", "human", t.clock)
        t.hub.cycle(now=t.clock)
        self.assertEqual(self.given(t), [f"{use}.do"])
        self.assertEqual(t.board()["items"][use]["attempt"], 1)         # as it was issued before the revert
        self.assertIn(f"a person lets it go on without {self.mul}", self.notes(t, use)[-1])

    def test_what_was_made_meanwhile_is_kept_when_the_reverted_task_is_given_up(self):
        t = self.team()
        use = t.post("use mul", deps=[self.mul], scope=["use.py"])
        self.sc["worker"][use] = {"write": {"use.py": "import calc\n"}}
        first = self.land(t, self.mul)
        task, = t.nodes["alice"].next(1)["tasks"]
        revert(t.ws.root, first)
        t.hub.cycle(now=t.clock)
        t.human(board.reopen, self.mul)
        t.human(board.cancel, self.mul)
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["items"][use]["state"], "open")      # its agent is at work: nobody is asked yet
        fake_agent.act(task["prompt_file"][:-3] + ".json", self.sc)
        self.assertTrue(t.nodes["alice"].submit(task["id"])["ok"])
        t.hub.cycle(now=t.clock)
        item = t.board()["items"][use]
        self.assertEqual((item["state"], item["blocked_on"]), ("input-required", [self.mul]))
        self.assertTrue(board.taken(t.board(), use))                    # so no proposal replaces it
        self.assertRegex(self.notes(t, use)[-1], r"which will not land \(canceled\).*an answer lets it go on as it is")
        t.human(board.answer, use, "it does without", "bob", t.clock)          # as an orchestrator does
        self.land(t, use)
        self.assertEqual((t.board()["items"][use]["attempt"], t.main("use.py")), (1, "import calc"))

    def test_off_nothing_is_held_or_said(self):
        t = self.team(airlock=False)
        use = t.post("use mul", deps=[self.mul])
        revert(t.ws.root, self.land(t, self.mul))
        t.hub.cycle(now=t.clock)
        self.assertEqual(self.given(t), [f"{use}.do"])
        self.assertEqual((self.notes(t, use), self.notes(t, self.mul)), ([], []))
        self.assertNotIn("airlock", t.board())
        with self.assertRaisesRegex(HamError, "is not failed or canceled"):
            t.human(board.reopen, self.mul)


class OneBoard(unittest.TestCase):
    """The board alone, with the changes put on it by hand."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.ws, _ = board_project(self.tmp, board={"triage": False, "airlock": True})
        self.root, self.st = self.ws.root, board.load(self.ws)
        self.hub = Checks(self.ws, lambda name, files: True)
        sh(self.root, "update-ref", board.MAIN, "HEAD")

    def post(self, title, **kw):
        return board.post(self.ws, self.st, title, "x", **kw)

    def at_work(self, item_id):
        """An agent holds the task, on ham/main as it is now."""
        self.st["tasks"][f"{item_id}.do"] = {"state": "leased", "item": item_id, "role": "worker", "node": "alice",
                                             "for": self.st["items"][item_id]["attempt"], "lease": "ab",
                                             "base": sh(self.root, "rev-parse", board.MAIN)}

    def hand_in(self, item_id, name, text, base=None):
        """A change to one file, made on `base` (ham/main as it is), is with the hub."""
        base, env = base or sh(self.root, "rev-parse", board.MAIN), {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
        git(self.root, "read-tree", base, env=env)
        (self.tmp / "blob").write_text(text)
        blob = git(self.root, "hash-object", "-w", str(self.tmp / "blob"))
        git(self.root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
        sub = git(self.root, "commit-tree", git(self.root, "write-tree", env=env), "-p", base, "-m", "x", env=IDENT)
        self.st["tasks"].pop(f"{item_id}.do", None)
        self.st["items"][item_id].update(state="checking", attempt=1, sub=sub, base=base, by="alice")

    def work(self):
        board.save(self.ws, self.st)
        board.work(self.hub, 100)
        self.st = board.load(self.ws)

    def landed(self, title, name="calc.py", text=CALC + MUL, **kw):
        i = self.post(title, **kw)
        self.hand_in(i, name, text)
        self.work()
        return i, self.st["items"][i]["landed"]

    def undo(self, commit):
        """Revert a commit that others were made on top of: the files as before it, by hand, in the words of `git revert`."""
        tree = sh(self.root, "rev-parse", f"{commit}^^{{tree}}")
        tip = git(self.root, "commit-tree", tree, "-p", board.MAIN, "-m", f"Undo\n\nThis reverts commit {commit}.", env=IDENT)
        sh(self.root, "update-ref", board.MAIN, tip)

    def said(self, item_id):
        return [m["text"] for m in messages.read(self.ws, item_id)]

    def held(self):
        return sorted(i for i in self.st["items"] if board.airlocked(self.ws, self.st, i))

    def test_each_task_is_told_what_it_needs_to_know_and_only_unfinished_ones_are_held(self):
        mul, first = self.landed("add mul")
        over, _ = self.landed("add div", text=CALC + MUL + DIV)
        far = self.post("use div", deps=[over])
        perhaps = self.post("rename add", scope=["calc.py"])
        apart, _ = self.landed("write notes", "NOTES.md", "a\n")
        self.undo(first)                                        # calc.py as it was, though `add div` was made on top of it
        later = self.post("add sub", scope=["calc.py"])
        self.at_work(later)                                     # begun once the change was gone: not built on it
        self.assertTrue(board.contain(self.ws, self.st, 200))
        self.assertEqual(self.held(), [far])
        self.assertIn(f"waits for {over}, which touches files {mul} changed (calc.py)", self.said(far)[-1])
        self.assertIn("To check again", self.said(over)[-1])
        self.assertIn("not held", self.said(perhaps)[-1])
        self.assertEqual([m for i in (apart, later) for m in self.said(i)], [])
        self.assertIn(f"On hold until it is there again: {far}. Finished on top of it, to check again: {over}. Told of "
                      f"it, and not held for it: {perhaps}. `ham task reopen {mul}`", self.said(mul)[-1])
        n = len(self.said(far))
        self.assertFalse(board.contain(self.ws, self.st, 300))  # said and planned once
        self.assertEqual(len(self.said(far)), n)

    def test_a_task_posted_or_opened_again_after_the_revert_waits_too(self):
        mul, first = self.landed("add mul")
        use, second = self.landed("use mul", "use.py", "import calc\n", deps=[mul])
        revert(self.root, second, first)
        board.step(self.ws, self.st, 200)
        late = self.post("use it more", deps=[use])
        board.step(self.ws, self.st, 201)
        self.assertEqual(self.held(), [late])
        board.reopen(self.ws, self.st, use)                     # and is not made without what it was built on
        board.step(self.ws, self.st, 202)
        self.assertEqual((self.held(), self.st["tasks"]), ([use, late], {}))
        board.answer(self.ws, self.st, use, "do it without mul", "human", 203)
        board.step(self.ws, self.st, 204)
        self.assertEqual((self.held(), list(self.st["tasks"])), ([late], [f"{use}.do"]))

    def test_a_task_done_again_is_not_held_for_one_that_waits_for_it(self):
        mul, first = self.landed("add mul", scope=["calc.py"])
        div, second = self.landed("add div", text=CALC + MUL + DIV, deps=[mul])
        use = self.post("use mul", deps=[mul])
        self.undo(first)
        board.step(self.ws, self.st, 200)
        board.reopen(self.ws, self.st, mul)
        self.at_work(mul)                                       # on ham/main as it is, and `add div` is part of that
        self.undo(second)
        board.step(self.ws, self.st, 201)                       # else each would wait for the other
        self.assertEqual((self.held(), board.airlocked(self.ws, self.st, use)), ([use], [mul]))
        for i, after in ((mul, "it"), (use, mul)):
            self.assertIn(f"touches files {div} changed (calc.py). It is not held for that: {div} can only be done again "
                          f"after {after}.", self.said(i)[-1])

    def test_work_that_is_back_is_not_waited_for_a_second_time(self):
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        self.at_work(use)
        undo = revert(self.root, first)
        board.step(self.ws, self.st, 200)
        board.reopen(self.ws, self.st, mul)                     # to be done again; but then its revert is reverted,
        revert(self.root, undo)
        board.step(self.ws, self.st, 201)
        board.cancel(self.ws, self.st, mul)                     # and nobody needs to
        board.step(self.ws, self.st, 202)
        self.assertEqual((self.held(), self.st["items"][use]["state"]), ([], "open"))
        self.assertEqual(self.st["tasks"][f"{use}.do"]["state"], "leased")      # what its agent has made is not lost

    def test_a_reverted_task_done_again_in_parts_is_back_without_one_that_was_given_up(self):
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        revert(self.root, first)
        board.reopen(self.ws, self.st, mul)
        board.split(self.ws, self.st, mul, [{"title": "one"}, {"title": "two"}], "alice", "smaller", 200)
        one, two = self.st["items"][mul]["split"]
        board.cancel(self.ws, self.st, one)
        self.assertEqual(self.held(), [use])
        self.hand_in(two, "calc.py", CALC + MUL)
        self.work()
        board.step(self.ws, self.st, 201)
        self.assertEqual((self.held(), list(self.st["tasks"])), ([], [f"{use}.do"]))

    def test_what_is_finished_is_said_to_be_and_once_dropped_is_not_held_again(self):
        mul, first = self.landed("add mul")
        div, second = self.landed("add div", "div.py", "x\n")
        use, ask = self.post("use both", deps=[mul, div]), self.post("who needs mul", kind="research", deps=[mul])
        self.hand_in(use, "div.py", "y\n")                      # a change is with the hub, and a written answer
        self.at_work(ask)
        self.st["tasks"][f"{ask}.do"]["state"] = "submitted"
        revert(self.root, first)
        board.reopen(self.ws, self.st, mul)
        board.cancel(self.ws, self.st, mul)
        board.step(self.ws, self.st, 200)
        for i in (use, ask):
            self.assertIn("an answer lets it go on as it is", self.said(i)[-1])
        board.cancel(self.ws, self.st, use)
        revert(self.root, second)                               # the dropped change was built on this one too
        board.step(self.ws, self.st, 201)
        self.assertIn("will not land", self.said(use)[-1])      # so nothing was said to it since
        self.assertNotIn(use, self.said(div)[-1])

    def test_an_answer_about_one_reverted_task_is_about_that_one_alone(self):
        mul, first = self.landed("add mul")
        div, second = self.landed("add div", "div.py", "x\n")
        both = self.post("use both", deps=[mul, div])
        far = self.post("use that", deps=[both])
        undo = revert(self.root, first, second)
        self.st["blocked"] = "a protected file changed"         # the board stands still, and a person is quicker
        board.reopen(self.ws, self.st, mul)
        self.assertEqual(self.held(), [both, far])
        board.cancel(self.ws, self.st, mul)
        board.step(self.ws, self.st, 201)                       # it will not land again: asked where nothing else is waited for
        asked = lambda i: (self.st["items"][i]["state"], self.st["items"][i].get("blocked_on"))      # noqa: E731
        self.assertEqual((asked(both), asked(far)), (("input-required", [mul]), ("open", None)))
        board.answer(self.ws, self.st, both, "go ahead", "alice", 202)
        self.assertEqual(board.airlocked(self.ws, self.st, both), [div])
        self.assertIn(f"Still on hold for {div}: alice lets it go on without {mul}. Others still on hold for {mul}: {far}.",
                      self.said(both)[-1])
        revert(self.root, undo)
        board.step(self.ws, self.st, 203)
        self.assertEqual((self.held(), list(self.st["tasks"])), ([far], [f"{both}.do"]))
        self.hand_in(both, "both.py", "y\n")
        self.work()
        board.step(self.ws, self.st, 204)
        self.assertEqual(asked(far), ("input-required", [mul]))

    def test_the_parts_of_a_held_task_wait_as_it_did(self):
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        revert(self.root, first)
        board.step(self.ws, self.st, 200)
        self.st["items"][use].update(state="input-required", asked_by="alice")
        board.split(self.ws, self.st, use, [{"title": "use it here"}, {"title": "use it there"}], "alice", "two files", 201)
        board.step(self.ws, self.st, 202)
        self.assertEqual((self.held(), self.st["tasks"]), (self.st["items"][use]["split"], {}))

    def test_nothing_lands_on_a_revert_the_board_has_not_looked_at(self):
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        self.hand_in(use, "use.py", "import calc\n")
        board.save(self.ws, self.st)
        tip = revert(self.root, first)          # after the change was picked, and before it is landed
        cand = git(self.root, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", "x", env=IDENT)
        self.assertFalse(board.land(self.hub, {use: dict(self.st["items"][use])}, cand, tip))
        self.work()
        self.assertEqual((self.st["items"][use]["state"], self.held()), ("checking", [use]))
        self.assertEqual(sh(self.root, "rev-parse", board.MAIN), tip)

    def test_when_no_plan_can_be_made_what_waits_for_the_task_is_held_all_the_same(self):
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        revert(self.root, first)
        with unittest.mock.patch.object(board.airlock, "plan_quarantine", side_effect=ValueError("odd")) as plan:
            for now in (200, 201):
                board.step(self.ws, self.st, now)
        self.assertEqual((self.held(), plan.call_count), ([use], 1))
        failed = [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "step_failed"]
        self.assertEqual([e["flow"] for e in failed], ["airlock"])

    def test_what_counts_as_undone(self):
        mul, first = self.landed("add mul")
        gone = lambda: board.undone(self.ws, sh(self.root, "rev-parse", board.MAIN))      # noqa: E731
        undo = revert(self.root, first)
        self.assertEqual(gone(), {first: undo})
        again = revert(self.root, undo)                         # a revert of the revert
        self.assertEqual(gone(), {undo: again})
        third = revert(self.root, again)                        # and of that
        self.assertEqual(gone(), {again: third, first: undo})
        sh(self.root, "worktree", "add", "-q", str(self.tmp / "w"), "ham/main")
        sh(self.tmp / "w", "cherry-pick", first)                # the same change, picked again
        self.assertNotIn(first, gone())
        sh(self.tmp / "w", "commit", "-q", "--allow-empty", "-m", f"Undo it\n\nThis reverts commit {first[:9]}.")
        self.assertIn(first, gone())                            # named in short, by hand
        sh(self.tmp / "w", "commit", "-q", "--allow-empty", "-m", f"T9: This reverts commit {undo}")
        self.assertNotIn(undo, gone())                          # a title says it, no revert does

    def test_the_revert_of_a_merge_undoes_what_it_brought_in(self):
        start = sh(self.root, "rev-parse", board.MAIN)
        mul, first = self.landed("add mul")
        use = self.post("use mul", deps=[mul])
        sh(self.root, "worktree", "add", "-q", "-b", "side", str(self.tmp / "w"), start)
        sh(self.tmp / "w", "merge", "-q", "--no-ff", "-m", "bring it in", "ham/main")
        sh(self.root, "update-ref", board.MAIN, "side")
        undo = revert(self.root, "side", how=("-m", "1"))
        board.step(self.ws, self.st, 200)
        self.assertEqual(self.held(), [use])
        self.assertIn(undo[:12], self.said(use)[-1])


if __name__ == "__main__":
    unittest.main()
