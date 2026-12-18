"""The board after a failure, and what agents propose: the next attempt goes to somebody else, an agent can say
its check is wrong, proposals name what they repeat or replace, tasks wait for a date, each owner's quota follows
how much of what they proposed was worth doing, scouts go out when work completes, and a task can list the
behaviours its reviewer judges it against."""
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, mcp, messages, metrics  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import MUL, BoardTeam, board_project  # noqa: E402
from test_team import sh  # noqa: E402

EXE = str(HERE.parent / "bin" / "ham")
BROKEN = {"write": {"BROKEN": "x"}}


def ham(cwd, *args):
    p = subprocess.run([EXE, *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


class CheckFlagged(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_an_agent_says_its_check_is_wrong_and_a_person_can_tell_that_from_a_question(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        q = t.post("add div", body="Add div(a, b).", check="tests")
        t.hub.cycle(now=t.clock)
        (ta,) = alice.next(1)["tasks"]
        (tq,) = bob.next(1)["tasks"]
        self.assertIn("work flag", Path(ta["prompt_file"]).read_text())     # rule 8 says how
        code, out = ham(alice.proj, "work", "flag", ta["id"], "check.py asserts mul(2, 3) == 6 only if mul exists")
        self.assertEqual(code, 0, out)
        self.assertIn("flagged", out)
        self.assertTrue(bob.question(tq["id"], "should div round down?")["ok"])
        st = t.board()
        self.assertEqual((st["items"][a]["state"], st["items"][q]["state"]), ("input-required", "input-required"))
        self.assertIn("asserts mul", st["items"][a]["flagged"])
        self.assertNotIn("flagged", st["items"][q])
        self.assertEqual([m["kind"] for m in messages.read(t.ws, a)], ["check-flagged"])
        self.assertEqual([m["kind"] for m in messages.read(t.ws, q)], ["question"])
        listing = board.text(t.ws, st)
        self.assertIn("the agent says its check is wrong: check.py asserts", listing)
        self.assertEqual([e["check"] for e in t.events("task_flagged")], ["tests"])
        self.assertEqual(metrics.compute(t.ws)["board"]["checks_flagged_as_wrong"], 1)
        t.human(board.answer, a, "The check is right: mul is the task.", "human", t.clock)
        st = t.board()
        self.assertEqual(st["items"][a]["state"], "open")
        self.assertNotIn("flagged", st["items"][a])

    def test_an_intake_agent_may_flag_its_check_too(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        alice = t.nodes["alice"]
        it = t.post("Read the project", body="", kind="intake", by="hub", approved=True)
        t.hub.cycle(now=t.clock)
        (ti,) = alice.next(1)["tasks"]
        self.assertEqual(ti["id"], f"{it}.do")
        self.assertIn("work flag", Path(ti["prompt_file"]).read_text())     # every board task is told it may
        code, out = ham(alice.proj, "work", "flag", ti["id"], "it refuses an empty task list though T002 covers it")
        self.assertEqual(code, 0, out)
        self.assertEqual(t.board()["items"][it]["state"], "input-required")

    def test_an_agent_with_no_clone_flags_through_mcp(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        t.hub.invite("robo", ["review", "research"])
        q = t.post("explain add", kind="research")
        t.hub.cycle(now=t.clock)
        self.assertIn("task_flag", [name for name, _, _ in mcp.TOOLS])
        (got,) = mcp.tool_task_next(t.hub, "robo")["tasks"]
        said = mcp.tool_task_flag(t.hub, "robo", got["task"], "there is nothing to check an answer against")
        self.assertEqual(said["flagged"], f"{q}.do")
        self.assertEqual(t.board()["items"][q]["state"], "input-required")
        with self.assertRaises(mcp.ToolError):
            mcp.tool_task_flag(t.hub, "robo", got["task"], "again")         # it is not robo's any more


class CheckTimes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_an_offloaded_check_records_its_run_time_apart_from_its_queue_time(self):
        from unittest import mock

        ws, _ = board_project(Path(self.tmp.name))
        commit = git(ws.root, "rev-parse", "HEAD").strip()

        class Waited:       # a cluster job that waited 400 s in the queue, then ran for 45 s
            def submit(self, by, body, priority="train"):
                return {"id": "J1"}

            def wait(self, jid, timeout, stop=None):
                return {"id": jid, "state": "done", "exit": 0, "executor": "pve2-cpu",
                        "t": 1000, "started": 1400, "ended": 1445}

            def log(self, jid):
                return b"5 tests in 44.9s\nOK\n"

        hub = types.SimpleNamespace(root=ws.root, ws=ws, compute=Waited())
        cfg = ws.cfg["board"]["checks"]
        cfg["tests"] = {"cmd": cfg["tests"], "compute": "cpu-heavy"}
        with mock.patch.object(board, "offloaded", return_value=True):
            got = board.run_check(hub, "tests", commit)
        self.assertEqual((got["ok"], got["seconds"], got["queued"]), (True, 45, 400))
        self.assertNotIn("ran", got)
        self.assertEqual(board.check_gist(got), {"name": "tests", "ok": True, "exit": 0, "seconds": 45, "queued": 400})
        # a local check: its seconds as before (the time it took here), and no queue
        cfg["tests"] = cfg["tests"]["cmd"]
        local = board.run_check(hub, "tests", commit)
        self.assertTrue(local["ok"], local)
        self.assertLess(local["seconds"], 60)
        self.assertNotIn("queued", local)
        self.assertNotIn("queued", board.check_gist(local))


class Proposals(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))

    def project(self, scout=None, **board_cfg):
        ws, _ = board_project(self.tmp, board={"triage": False, **board_cfg}, scout=scout)
        return ws, board.load(ws)

    def hand_in(self, ws, st, item_id, write, node="alice"):
        rec = st["tasks"][f"{item_id}.do"]
        path = ws.abs(rec["files"][0])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(write))
        rec.update(state="submitted", node=node, sub=None, base=None)

    def test_a_duplicate_is_noted_on_the_live_task_and_a_replacement_takes_over_what_waited(self):
        ws, st = self.project()
        a = board.post(ws, st, "Parse ISO week dates", "parse('2026-W01')", by="human")
        with self.assertRaises(board.Duplicate) as e:
            board.post(ws, st, "ISO weeks", "the same", by="bot", approved=True, duplicates=a)
        self.assertEqual((e.exception.of, list(st["items"])), (a, [a]))     # not added
        self.assertEqual([(m["kind"], m["from"]) for m in messages.read(ws, a)], [("duplicate", "bot")])
        old = board.post(ws, st, "Add mul", "calc.mul", by="bot")
        st["items"][old]["auto"] = True
        after = board.post(ws, st, "Document mul", "README", by="bot", deps=[old])
        new = board.post(ws, st, "Add mul and its tests", "calc.mul, tested", by="bot", supersedes=old)
        self.assertEqual((st["items"][old]["state"], st["items"][old]["superseded_by"]), ("canceled", new))
        self.assertEqual(board.descriptor(ws, new)["supersedes"], old)
        board.step(ws, st, 1)
        self.assertNotIn(f"{after}.do", st["tasks"])             # it waits for the replacement, not for a person
        self.assertEqual(st["items"][after]["state"], "open")
        row = next(r for r in board.rows(ws, st) if r["id"] == after)
        self.assertEqual(row["state"], f"waiting on {new}")
        self.assertIn(f"replaced by {new}", board.text(ws, st))
        st["items"][new]["state"] = "completed"
        board.step(ws, st, 2)
        self.assertIn(f"{after}.do", st["tasks"])
        # Work under way, work done, and a person's own task are never replaced by a proposal.
        board.step(ws, st, 3)
        st["tasks"][f"{after}.do"]["state"] = "leased"
        with self.assertRaisesRegex(HamError, "being worked on"):
            board.post(ws, st, "Better docs", "", by="bot", supersedes=after)
        self.assertEqual(messages.read(ws, after)[-1]["kind"], "duplicate")    # its holder hears of it
        with self.assertRaisesRegex(HamError, "completed"):
            board.post(ws, st, "Mul again", "", by="bot", supersedes=new)
        with self.assertRaisesRegex(HamError, "only a person"):
            board.post(ws, st, "ISO weeks, better", "", by="bot", supersedes=a)
        mine = board.post(ws, st, "ISO weeks, better", "", by="human", supersedes=a)   # a person may
        self.assertEqual(st["items"][a]["superseded_by"], mine)

    def test_a_replacement_waiting_for_approval_replaces_nothing_until_a_person_approves_it(self):
        ws, st = self.project()
        old = board.post(ws, st, "Add mul", "calc.mul", by="bot")
        new = board.post(ws, st, "Add mul, tested", "", by="bot", approved=False, supersedes=old)
        self.assertEqual(st["items"][old]["state"], "open")
        board.approve(ws, st, new)
        self.assertEqual((st["items"][old]["state"], st["items"][old]["superseded_by"]), ("canceled", new))

    def test_triage_and_intake_proposals_carry_links_and_behaviours(self):
        ws, st = self.project()
        a = board.post(ws, st, "Parse ISO week dates", "", by="human")
        b = board.post(ws, st, "Add mul", "", by="alice")      # a steward replaces only its own owner's tasks
        tri = board.post(ws, st, "Turn what was shared into tasks", "", "triage", None, (), "hub", True, 0)
        board.step(ws, st, 1)
        self.hand_in(ws, st, tri, {"tasks": [{"title": "x", "supersedes": "T999", "behaviours": "one"}], "notes": "n"})
        board.step(ws, st, 2)
        errs = " ".join(st["tasks"][f"{tri}.do"]["errors"])
        self.assertIn("supersedes: no task 'T999'", errs)
        self.assertIn("behaviours: a list of strings", errs)
        plan = {"tasks": [{"title": "ISO weeks", "body": "again", "duplicates": a},
                          {"title": "Add mul, tested", "body": "calc.mul and a test", "supersedes": b,
                           "behaviours": ["mul(2, 3) returns 6", "mul(-1, 0) returns 0"]}], "notes": "n"}
        self.hand_in(ws, st, tri, plan)
        board.step(ws, st, 3)
        made = st["items"][tri]["made"]
        self.assertEqual(len(made), 1)
        self.assertEqual(st["items"][b]["superseded_by"], made[0])
        self.assertEqual(board.descriptor(ws, made[0])["behaviours"], ["mul(2, 3) returns 6", "mul(-1, 0) returns 0"])
        self.assertTrue(any(m["kind"] == "duplicate" for m in messages.read(ws, a)))
        self.assertTrue(any(m["kind"] == "duplicate" and a in m["text"] for m in messages.read(ws, tri)))

    def test_a_deferred_task_is_given_to_nobody_until_its_date_and_then_wakes(self):
        ws, st = self.project()
        a = board.post(ws, st, "Add mul", "calc.mul", by="human")
        board.step(ws, st, 100)
        self.assertIn(f"{a}.do", st["tasks"])
        board.defer(ws, st, a, 100 + 86400, 100)
        self.assertNotIn(f"{a}.do", st["tasks"])                 # nobody can take it from here on
        board.step(ws, st, 200)
        self.assertNotIn(f"{a}.do", st["tasks"])
        self.assertIn(f"{a} [deferred until ", board.text(ws, st))
        board.step(ws, st, 100 + 86401)
        self.assertIn(f"{a}.do", st["tasks"])
        self.assertNotIn("defer_until", st["items"][a])
        self.assertEqual([e["task"] for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "task_woke"], [a])
        st["tasks"][f"{a}.do"]["state"] = "leased"
        with self.assertRaisesRegex(HamError, "being worked on"):
            board.defer(ws, st, a, 10 ** 10, 300)

    def test_each_owners_quota_follows_the_share_of_their_proposals_that_landed_and_stayed(self):
        ws, st = self.project(proposals_per_day=2, max_open=2, acceptance_after=4)
        root = ws.root
        sh(root, "update-ref", board.MAIN, "HEAD")
        head = sh(root, "rev-parse", "HEAD")
        owner_of = lambda n: n          # with no roster, each poster is its own owner
        made = [board.post(ws, st, f"proposal {i}", "", by="bot", now=i) for i in range(4)]
        for i in made:
            st["items"][i]["auto"] = True
        self.assertEqual(board.quota(ws, st, owner_of, "bot"), (2, 2))    # nothing settled: as configured
        for i in made[:3]:
            st["items"][i].update(state="completed", by="carol", landed=head)
        st["items"][made[3]]["state"] = "canceled"
        got = board.acceptance(ws, st, owner_of)["bot"]
        self.assertEqual({k: got[k] for k in ("made", "settled", "claimed", "landed", "accepted", "rate", "factor")},
                         {"made": 4, "settled": 4, "claimed": 3, "landed": 3, "accepted": 3, "rate": 0.75,
                          "factor": 1.5})
        self.assertEqual(board.quota(ws, st, owner_of, "bot"), (3, 3))
        # A person reverts one of them on ham/main, in the words `git revert` writes: it no longer counts.
        tree = git(root, "rev-parse", "HEAD^{tree}")
        undo = git(root, "commit-tree", tree, "-p", head, "-m", f"Revert proposal 0\n\nThis reverts commit {head}.",
                   env=IDENT)
        sh(root, "update-ref", board.MAIN, undo)
        got = board.acceptance(ws, st, owner_of)["bot"]
        self.assertEqual((got["reverted"], got["accepted"], got["factor"]), (3, 0, 0.5))
        self.assertEqual(board.quota(ws, st, owner_of, "bot"), (1, 1))
        self.assertFalse(board.within_quota(ws, st, owner_of, "bot", 10))    # 4 posted today, past 1 a day
        board.save(ws, st)
        m = metrics.compute(ws)
        self.assertEqual((m["proposers"]["bot"]["accepted"], m["proposers"]["bot"]["quota"]["per_day"]), (0, 1))
        self.assertIn("Proposals by owner", metrics.text(m))

    def test_a_scout_goes_out_after_work_completes_and_an_empty_answer_with_a_reason_is_accepted(self):
        ws, st = self.project(scout={"topics": ["overflow"], "every_hours": 0, "after_tasks": 2})
        st["scouted"] = 50
        done = [board.post(ws, st, f"task {i}", "", by="human") for i in range(3)]
        self.assertEqual(board.scout_due(ws, st, 100), "")
        for i in done[:2]:
            st["items"][i].update(state="completed", done=60)
        self.assertEqual(board.scout_due(ws, st, 100), "work")
        board.step(ws, st, 100)
        (sc,) = [i for i in st["items"] if board.descriptor(ws, i)["kind"] == "scout"]
        self.assertEqual((st["items"][sc]["trigger"], st["scouted"]), ("work", 100))
        self.assertEqual(board.scout_due(ws, st, 101), "")       # one at a time, and the count starts again
        path = ws.abs(st["tasks"][f"{sc}.do"]["files"][0])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"finds": [], "notes": "rsrc is not installed and this program has no web search"}))
        self.assertEqual(board.check_scout(ws, st, types.SimpleNamespace(outputs={"finds": path})), [])
        path.write_text(json.dumps({"finds": []}))
        self.assertTrue(board.check_scout(ws, st, types.SimpleNamespace(outputs={"finds": path})))   # no reason
        board.save(ws, st)
        self.assertEqual(metrics.compute(ws)["board"]["scouts"], {"after_completed_work": 1, "on_the_timer": 0})


class Behaviours(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_two_tracks_repeat_with_feedback_then_stop(self):
        from hamstercule import library, loop

        t = BoardTeam(self.tmp.name, board={"triage": False})
        self.addCleanup(t.close)
        plain = t.post("An ordinary answer", kind="research")
        t.go({"worker": {plain: {"write": {}}}})
        self.assertNotIn("loop", t.board())
        self.assertEqual(t.board()["items"][plain]["state"], "completed")
        t.hub.ws.cfg["loop"].update(tracks=2, max_loops=3, max_build=2)
        t.human(lambda ws, st: st.update(loop={"n": 1, "phase": "brainstorm"}))
        t.hub.ws.cfg["board"]["triage"] = True
        held, independent, seen, first_feedback = None, False, [], ""

        def finish(node, task):
            nonlocal independent, first_feedback
            sidecar = Path(task["prompt_file"]).with_suffix(".json")
            desc = json.loads(sidecar.read_text())
            ctx, outputs = desc["ctx"], desc["outputs"]
            n, key, stage = (ctx["loop"][k] for k in ("n", "track", "stage"))
            seen.append((n, key, stage))
            text = Path(task["prompt_file"]).read_text()
            self.assertNotIn("{{", text)
            # Each stage is told its own job, and handed the earlier stages' outputs inline.
            said = {"brainstorm": "tracks, each a distinct direction", "research": "arXiv papers on a topic",
                    "blueprint": "Use arithmetic and measure it.", "build": "Ship the change in this worktree",
                    "test": "Read the landed notes", "feedback": "works: the requested pieces exist."}
            self.assertIn(said[stage], text)
            if stage == "test":
                self.assertIn("landed commit: ", text)
            out = sidecar.parent.parent.parent / next(iter(outputs.values()))
            out.parent.mkdir(parents=True, exist_ok=True)
            if stage == "brainstorm":
                if n == 2:
                    self.assertIn(first_feedback, Path(task["prompt_file"]).read_text())
                data = {"overview": "Compare two independent calculator extensions.", "notes": "Two tracks.",
                        "tracks": [{"key": k, "title": k, "question": f"How should {k} work?",
                                    "why": "Test a separate approach", "builds_on": [], "search_hints": [],
                                    "scope": [f"parts/{k}"]} for k in ("a", "b")]}
            elif stage == "research":
                out.write_text("## Short answer\nUse simple functions.\n## Approaches compared\n"
                               "Compare direct arithmetic with a lookup table: arithmetic is simpler and "
                               "covers all integers.\n## Recommendation\nUse arithmetic and measure it.\n"
                               "## Sources\nRead calc.py in this repository.\n")
                data = None
            elif stage == "blueprint":
                if n == 1 and key == "a":
                    b = t.board()["loop"]["tracks"]["b"]["research"]
                    self.assertNotEqual(t.board()["items"][b]["state"], "completed")
                    independent = True
                data = {"approach": f"Implement {key} independently.",
                        "tasks": [{"title": f"Loop {n} {key} piece {i}", "body": "Write the arithmetic notes.",
                                   "kind": "do", "check": "tests", "scope": [f"parts/{key}"],
                                   "after": [0] if i else []} for i in range(2)],
                        "test": {"what": "The two pieces", "how": "Read the landed notes", "success": "Both exist",
                                 "compute": "cpu-heavy"}, "checks": []}
            elif stage == "build":
                fake_agent.act(str(sidecar), {"worker": {ctx["item"]: {
                    "write": {f"parts/{key}/{ctx['item']}.txt": f"Loop {n} works.\n"}}}})
                data = None
            elif stage == "test":
                tr = t.board()["loop"]["tracks"][key]
                self.assertTrue(all(t.board()["items"][i].get("landed") for i in tr["builds"]))
                self.assertEqual(ctx["compute"], "cpu-heavy")
                self.assertEqual(board.descriptor(t.ws, tr["builds"][1])["deps"], [tr["builds"][0]])
                out.write_text("## Results\nBoth independent pieces landed on ham/main and the calculator check "
                               "passed. The notes in each track describe the working arithmetic and were read "
                               "from the integration branch.\n## Verdict\nworks: the requested pieces exist.\n")
                data = None
            else:
                self.assertEqual(stage, "feedback")
                self.assertTrue(all(tr["stage"] == "done" for tr in t.board()["loop"]["tracks"].values()))
                data = {"summary": f"Loop {n} found two working approaches; preserve this full feedback.",
                        "tracks": {k: {"verdict": "works", "evidence": "Both pieces landed and tests passed.",
                                       "keep": ["arithmetic"], "drop": []} for k in ("a", "b")},
                        "lessons": ["Keep the tracks separate."], "next": ["Refine the notes."],
                        "continue": n == 1, "why": "Refine once, then finish."}
            if data is not None:
                out.write_text(json.dumps(data))
                check = types.SimpleNamespace(outputs={ctx["kind"]: out}, ctx=ctx)
                self.assertEqual(loop.CHECKERS[ctx["kind"]](t.hub.ws, t.board(), check), [])
                if stage == "feedback" and n == 1:
                    first_feedback = loop.feedback_text(1, data)
                # Malformed structured outputs are refused before the real hand-in.
                bad = dict(data)
                if stage == "brainstorm":
                    bad["tracks"] = [data["tracks"][0], data["tracks"][0]]
                elif stage == "blueprint":
                    bad["tasks"] = data["tasks"] * 2
                else:
                    bad.pop("continue")
                out.write_text(json.dumps(bad))
                self.assertTrue(loop.CHECKERS[ctx["kind"]](t.hub.ws, t.board(), check))
                out.write_text(json.dumps(data))
            reply = node.submit(task["id"])
            self.assertTrue(reply.get("ok"), reply)

        for _ in range(100):
            t.hub.cycle(now=t.clock)
            if t.board()["loop"]["phase"] == "done":
                break
            for node in t.nodes.values():
                for task in node.next(1)["tasks"]:
                    tag = board.descriptor(t.ws, task["id"].split(".")[0]).get("loop")
                    self.assertIsNotNone(tag)       # triage stays off even with new library findings
                    if (tag["n"], tag["track"], tag["stage"]) == (1, "b", "research") and not independent:
                        held = (node, task)
                    else:
                        finish(node, task)
            if held and independent:
                finish(*held)
                held = None
        st = t.board()
        self.assertEqual((st["loop"]["n"], st["loop"]["phase"]), (2, "done"))
        self.assertTrue(independent)
        self.assertEqual(len(seen), len(set(seen)) + 4)  # two builds per track; all other stages occur once
        self.assertEqual(len(seen), 24)
        self.assertEqual([h["continue"] for h in st["loop"]["history"]], [True, False])
        for history in st["loop"]["history"]:
            self.assertIn(history["feedback_entry"], {e["id"] for e in library.entries(t.ws)})
            self.assertTrue(t.ws.p("loops", f"L{history['n']:03}", "feedback.md").exists())
        loop_items = [x for i, x in st["items"].items() if board.descriptor(t.ws, i).get("loop")]
        self.assertTrue(all(x["state"] == "completed" and x.get("absorbed") and x["auto"] for x in loop_items))
        before = json.dumps(st, sort_keys=True)
        loop.loops(t.ws, st, t.clock)
        self.assertEqual(json.dumps(st, sort_keys=True), before)
        self.assertEqual(len(t.events("loop_done")), 1)

    def test_the_behaviours_a_task_lists_reach_its_author(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        t.add("robot", owner="alice")                            # an agent of alice's, under another name
        alice, bob, robot = (t.nodes[n] for n in ("alice", "bob", "robot"))
        said = ["mul(2, 3) returns 6", "mul(-1, 4) returns -4"]
        r = robot.post("add mul", "Add mul(a, b) to calc.py.", check="tests", behaviours=said)
        self.assertTrue(r["ok"], r)
        a = r["id"]
        d = board.descriptor(t.ws, a)
        self.assertEqual((d["behaviours"], d["posted_by"], d["owner"]), (said, "robot", "alice"))
        t.hub.cycle(now=t.clock)
        (task,) = bob.next(1)["tasks"]
        text = Path(task["prompt_file"]).read_text()
        self.assertIn("- mul(-1, 4) returns -4", text)
        self.assertLess(text.index("mul(2, 3) returns 6"), text.index("</task-text>"))
        listing = board.text(t.ws, t.board())
        self.assertIn("(held by bob)", listing)                  # the agent at work and the owner it is for
        self.assertIn("(for alice)", listing)
        self.assertIn(a, messages.mine(t.ws, t.board(), t.hub.team(), "alice"))
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
        self.assertTrue(bob.submit(task["id"])["ok"])

    def test_an_approval_covers_behaviours_and_tasks_without_them_keep_theirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = board_project(Path(tmp))
            st = board.load(ws)
            plain = board.post(ws, st, "Add mul", "calc.mul", by="human")
            d = board.descriptor(ws, plain)
            import hashlib
            core = {k: d.get(k) for k in ("title", "body", "kind", "check", "deps")}
            self.assertEqual(board.digest(d), hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16])
            a = board.post(ws, st, "Add div", "calc.div", by="human", behaviours=["div(1, 0) raises"])
            d = ws.read_json(ws.p("board", f"{a}.json"))
            d["behaviours"] = ["div(1, 0) returns 0"]                # edited after it was approved
            ws.write_json(ws.p("board", f"{a}.json"), d)
            board.step(ws, st, 1)
            self.assertEqual((st["items"][a]["state"], st["items"][plain]["state"]), ("proposed", "open"))
            with self.assertRaisesRegex(HamError, "at most 12"):
                board.post(ws, st, "x", by="human", behaviours=[f"b{i}" for i in range(13)])

    def test_the_command_line_adds_behaviours_links_and_deferrals_on_the_hub(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        root = t.ws.root
        code, out = ham(root, "task", "add", "--title", "add mul", "--check", "tests",
                        "--behaviour", "mul(2, 3) returns 6", "--behaviour", "mul(0, 9) returns 0")
        self.assertEqual(code, 0, out)
        self.assertEqual(board.descriptor(t.ws, "T001")["behaviours"], ["mul(2, 3) returns 6", "mul(0, 9) returns 0"])
        code, out = ham(root, "task", "add", "--title", "add mul again", "--duplicates", "T001")
        self.assertIn("not added: T001 is the same work", out)
        code, out = ham(root, "task", "show", "T001")
        self.assertIn("- mul(0, 9) returns 0", out)
        code, out = ham(root, "task", "defer", "T001", "--until", "2099-12-05")
        self.assertEqual(code, 0, out)
        self.assertIn("T001: deferred until 2099-12-05", out)
        self.assertIn("deferred until 2099-12-05", ham(t.nodes["alice"].proj, "task", "list")[1])
        code, out = ham(root, "task", "defer", "T001", "--days", "0")
        self.assertIn("T001: open", out)
        code, out = ham(root, "task", "defer", "T001")
        self.assertNotEqual(code, 0)
        self.assertIn("--until", out)


if __name__ == "__main__":
    unittest.main()
