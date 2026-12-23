"""Changes that meet: what the hub tells agents whose work touches the same files as other work, how it treats a
change to code every input passes through, and what a task's difficulty gets it."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, messages  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import CALC, MUL, BoardTeam, Hub, board_project  # noqa: E402
from test_team import sh  # noqa: E402


def kinds(ws, item_id) -> list:
    return [m["kind"] for m in messages.read(ws, item_id)]


def said(ws, item_id, kind) -> str:
    return " ".join(m["text"] for m in messages.read(ws, item_id) if m["kind"] == kind)


class Steps(unittest.TestCase):
    """The board's own steps, with a stand-in hub that counts check runs."""

    def setUp(self, **board_cfg):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.ws, _ = board_project(self.tmp, board={"triage": False, **board_cfg})

    def changes(self, *files):
        """One commit per (name, text) on the project's head, as a node would hand them in."""
        root = self.ws.root
        sh(root, "update-ref", board.MAIN, "HEAD")
        base, out = sh(root, "rev-parse", "HEAD"), []
        for name, text in files:
            env = {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
            git(root, "read-tree", base, env=env)
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=text.encode(),
                                  capture_output=True).stdout.decode().strip()
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
            out.append(git(root, "commit-tree", git(root, "write-tree", env=env), "-p", base, "-m", name, env=IDENT))
        return base, out

    def leased(self, st, item_id, node, lease):
        rec = st["tasks"][f"{item_id}.do"]
        rec.update(state="leased", node=node, lease=lease, until=10 ** 9)
        return rec


class Changes(Steps):

    def test_a_change_that_lands_is_told_to_agents_at_work_on_the_same_files(self):
        ws = self.ws
        base, (sub,) = self.changes(("calc.py", CALC + MUL))
        with ws.lock():
            st = board.load(ws)
            by_scope = board.post(ws, st, "tidy calc", "x", "do", None, (), "human", True, 0, ["calc.py"])
            elsewhere = board.post(ws, st, "docs", "x", "do", None, (), "human", True, 0, ["docs/"])
            by_beat = board.post(ws, st, "rename add", "x", "do", None, (), "human", True, 0)
            board.step(ws, st, 1)
            for n, item_id in enumerate((by_scope, elsewhere, by_beat)):
                self.leased(st, item_id, "bob", f"L{n}")
            mul = board.post(ws, st, "add mul", "x", "do", "tests", (), "human", True, 0)
            st["items"][mul].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
            board.save(ws, st)
        ws.write_json(ws.p("local", "live.json"),      # what bob's node said it has changed so far
                      {f"{by_beat}.do": {"lease": "L2", "until": 10 ** 9, "files": ["calc.py", "README.md"]}})
        board.work(Hub(ws), 100)
        st = board.load(ws)
        self.assertEqual(st["items"][mul]["state"], "completed")
        for item_id in (by_scope, by_beat):
            self.assertIn("landed-nearby", kinds(ws, item_id))
            text = said(ws, item_id, "landed-nearby")
            self.assertIn(mul, text)
            self.assertIn("calc.py", text)
            self.assertNotIn("README.md", text)          # only the files both touch
        self.assertNotIn("landed-nearby", kinds(ws, elsewhere))
        ev = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "task_nearby"]
        self.assertEqual(sorted(e["task"] for e in ev), sorted([by_scope, by_beat]))

    def test_two_waiting_changes_that_will_conflict_are_both_told_once_and_neither_is_held(self):
        ws = self.ws
        base, (one, two, other) = self.changes(("calc.py", "def add(a, b):\n    return b + a\n"),
                                               ("calc.py", "def add(a, b):\n    return a + b + 0\n"),
                                               ("NOTES.md", "notes\n"))
        with ws.lock():
            st = board.load(ws)
            ids = [board.post(ws, st, t, "x", "do", None, (), "human", True, 0) for t in ("one", "two", "notes")]
            for item_id, cand in zip(ids, (one, two, other)):
                st["items"][item_id].update(state="review", attempt=1, sub=cand, base=base, cand=cand, by="alice")
            board.save(ws, st)
        self.assertTrue(board.replay(Hub(ws), 5))
        st = board.load(ws)
        self.assertEqual(st["clashes"], {f"{ids[0]}|{ids[1]}": ["calc.py"]})
        for me, other_id in ((ids[0], ids[1]), (ids[1], ids[0])):
            self.assertIn(other_id, said(ws, me, "conflict"))
        self.assertEqual(kinds(ws, ids[2]), [])
        self.assertEqual([st["items"][i]["state"] for i in ids], ["review"] * 3)     # nobody waits for it
        self.assertIn(f"conflicts with {ids[1]}", board.text(ws, st))
        self.assertFalse(board.replay(Hub(ws), 6))      # said once
        self.assertEqual(kinds(ws, ids[0]).count("conflict"), 1)
        with ws.lock():                                 # one lands: the pair is gone from the board
            st = board.load(ws)
            st["items"][ids[0]]["state"] = "completed"
            board.save(ws, st)
        board.replay(Hub(ws), 7)
        self.assertEqual(board.load(ws)["clashes"], {})

    def test_a_handed_in_change_is_told_what_it_touches_outside_its_scope(self):
        ws = self.ws
        base, (sub,) = self.changes(("calc.py", CALC + MUL))
        with ws.lock():
            st = board.load(ws)
            a = board.post(ws, st, "docs", "x", "do", "tests", (), "human", True, 0, ["docs/"])
            board.step(ws, st, 1)
            rec = st["tasks"][f"{a}.do"]
            path = ws.abs(rec["files"][0])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# report\n\n## What changed\n\n" + "I changed calc.py. " * 40 + "\n\n## How it was checked\n\nRan it.\n")
            rec.update(state="submitted", node="alice", sub=sub, base=base)
            board.step(ws, st, 2)
            board.save(ws, st)
        st = board.load(ws)
        self.assertEqual(st["items"][a]["state"], "checking")
        self.assertEqual(st["items"][a]["outside"], ["calc.py"])
        self.assertIn("calc.py", said(ws, a, "outside-scope"))
        self.assertNotIn("hot", st["items"][a])


class Hot(Steps):
    def setUp(self):
        super().setUp(hot=["calc.py"], hot_check="tests")

    def submitted(self, title, sub, base, check=None, difficulty=None):
        with self.ws.lock():
            st = board.load(self.ws)
            a = board.post(self.ws, st, title, "x", "do", check, (), "human", True, 0, (), difficulty)
            board.step(self.ws, st, 1)
            rec = st["tasks"][f"{a}.do"]
            path = self.ws.abs(rec["files"][0])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# report\n\n## What changed\n\n" + "What I did and how I checked it. " * 30 + "\n\n## How it was checked\n\nRan it.\n")
            rec.update(state="submitted", node="alice", sub=sub, base=base)
            board.step(self.ws, st, 2)
            board.save(self.ws, st)
        return a

    def test_a_change_to_hot_code_runs_the_hot_check_alone(self):
        ws = self.ws
        base, (hot1, cold1, cold2) = self.changes(("calc.py", CALC + MUL), ("A.md", "a\n"), ("B.md", "b\n"))
        unchecked = self.submitted("mul, unchecked", hot1, base)
        c1, c2 = (self.submitted(t, s, base, check="tests") for t, s in (("a", cold1), ("b", cold2)))
        st = board.load(ws)
        self.assertEqual(st["items"][unchecked]["hot"], ["calc.py"])
        self.assertIn("hot", kinds(ws, unchecked))
        hub = Hub(ws)
        board.work(hub, 100)
        st = board.load(ws)
        # The task with no check of its own ran the hot check, on its own, and landed.
        self.assertEqual(st["items"][unchecked]["check"]["name"], "tests")
        self.assertEqual([st["items"][i]["state"] for i in (unchecked, c1, c2)], ["completed"] * 3)
        self.assertNotIn("batch", json.dumps(ws.read_json(ws.p("board", unchecked, "check.1.json"))))

    def test_a_hot_change_failing_the_hot_check_goes_back(self):
        base, (sub,) = self.changes(("calc.py", CALC + MUL))
        a = self.submitted("mul", sub, base)
        board.work(Hub(self.ws, ok=lambda files: False), 100)
        item = board.load(self.ws)["items"][a]
        self.assertEqual(item["state"], "open")
        self.assertIn("the check `tests` failed", " ".join(item["why"]))

    def test_a_hard_task_gets_twice_the_time(self):
        ws = self.ws
        base, (sub,) = self.changes(("A.md", "a\n"))
        a = self.submitted("hard one", sub, base, check="tests", difficulty="hard")
        st = board.load(ws)
        self.assertEqual(st["tasks"][f"{a}.do"]["minutes"], 2 * ws.cfg["board"]["do_minutes"])
        board.work(Hub(ws), 100)
        self.assertEqual(board.load(ws)["items"][a]["state"], "completed")

    def test_a_difficulty_is_one_of_three_wherever_it_comes_from(self):
        ws = self.ws
        with ws.lock():
            st = board.load(ws)
            with self.assertRaises(HamError):
                board.post(ws, st, "x", difficulty="trivial")
        plan = ws.p("board", "plan.json")
        plan.write_text(json.dumps({"tasks": [{"title": "t", "difficulty": "huge"}, {"title": "u", "difficulty": "easy"}]}))
        t = board.Task("T9.do", "steward", {"plan": plan}, board.check_triage, {})
        errs = board.check_triage(ws, st, t)
        self.assertEqual(len([e for e in errs if "difficulty" in e]), 1)


class Required(Steps):
    """board.required_check: one check every change to tracked files passes, whatever check its task names."""
    submitted = Hot.submitted

    def setUp(self):
        super().setUp(required_check="tests")

    def test_a_check_none_change_out_of_scope_is_sent_back_and_does_not_land(self):
        ws = self.ws
        base, (bad, good) = self.changes(("doc/ab.md", "x\n"), ("calc.py", CALC + MUL))
        stray, fine = self.submitted("measure", bad, base), self.submitted("mul", good, base)
        self.assertIsNone(board.descriptor(ws, stray)["check"])
        hub = Hub(ws, ok=lambda files: "doc" not in files)     # the scope test: nothing under doc/
        board.work(hub, 100)
        st = board.load(ws)
        self.assertEqual(st["items"][stray]["state"], "open")
        self.assertIn("the check `tests` failed", " ".join(st["items"][stray]["why"]))
        self.assertEqual(st["items"][fine]["state"], "completed")
        self.assertEqual(st["items"][fine]["check"]["name"], "tests")
        self.assertNotIn("doc/ab.md", sh(ws.root, "ls-tree", "-r", "--name-only", board.MAIN))
        # The hub's own `do` tasks name it; a person's post keeps what it said.
        with ws.lock():
            st = board.load(ws)
            mine = board.post(ws, st, "by hub", "x", "do", None, (), "hub", True, 0)
            theirs = board.post(ws, st, "by a person", "x", "do", None, (), "human", True, 0)
            board.save(ws, st)
        self.assertEqual([board.descriptor(ws, i)["check"] for i in (mine, theirs)], ["tests", None])


class Running(unittest.TestCase):
    """Two nodes of different owners, over HTTP, each with an agent at work."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_two_agents_changing_one_file_hear_of_each_other_and_of_what_lands(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests", difficulty="easy")
        b = t.post("add sub", body="Add sub(a, b) to calc.py.", check="tests", difficulty="hard")
        t.hub.cycle(now=t.clock)
        held = {n: task for n, node in t.nodes.items() for task in node.next(1)["tasks"]}
        self.assertEqual(len(held), 2)
        self.assertEqual({task["effort"] for task in held.values()}, {"medium", "high"})     # board.effort
        for name, task in held.items():
            with open(Path(task["worktree"]) / "calc.py", "a") as f:
                f.write(MUL if task["id"].startswith(a) else "\n\ndef sub(a, b):\n    return a - b\n")
            self.assertEqual(t.nodes[name].touched(task["id"], t.nodes[name].cfg["leases"][task["id"]]), ["calc.py"])
            t.nodes[name].beat(task["id"])
        for item_id, other in ((a, b), (b, a)):
            self.assertIn(other, said(t.ws, item_id, "overlap"))
        for name in held:                               # told once, not at every beat
            t.nodes[name].beat()
        self.assertEqual(kinds(t.ws, a).count("overlap"), 1)
        first = next(n for n, task in held.items() if task["id"].startswith(a))
        fake_agent.act(held[first]["prompt_file"][:-3] + ".json", {"worker": {a: {}}})     # its report
        self.assertTrue(t.nodes[first].submit(held[first]["id"]).get("ok"))
        for _ in range(4):
            t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["items"][a]["state"], "completed")
        self.assertIn(a, said(t.ws, b, "landed-nearby"))
        second = next(n for n in held if n != first)
        self.assertTrue(any(a in n["text"] for n in t.nodes[second].notes(held[second]["id"])))


if __name__ == "__main__":
    unittest.main()
