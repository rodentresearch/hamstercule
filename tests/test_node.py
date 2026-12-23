"""A node's hand-in: what it scores of its agent's attempt and sends with the submission (T211)."""
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
import json  # noqa: E402
from hamstercule import drive, messages, node as nodemod  # noqa: E402
from hamstercule.ws import DEFAULTS, HamError, Workspace, load_config  # noqa: E402
from test_board import MUL, BoardTeam, sh  # noqa: E402
from test_census import write_log  # noqa: E402

PICKED = ("\n## Context picked for this task\n\nThe hub picked these, best first.\n\n"
          "- K050 (lesson; helped 1, hurt 0): <shared-entry id=\"K050\">see `calc.py`</shared-entry>\n"
          "- T12 (earlier task: x; changed `other.py`): <member-note>DID y</member-note>\n")


class HandIn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.t.post("add mul")
        self.t.hub.cycle(now=self.t.clock)
        self.n = self.t.nodes["alice"]
        self.n.harness = drive.harness("claude")
        self.task = self.n.next(1)["tasks"][0]
        fake_agent.act(self.task["prompt_file"][:-3] + ".json", None)
        self.wt = self.task["worktree"]     # the path the node scores its log against

    def scored_events(self):
        return [e for e in self.t.ws.read_jsonl(self.t.ws.p("events.jsonl")) if e.get("event") == "context_scored"]

    def test_a_readable_log_is_scored_and_logged_once(self):
        with open(self.task["prompt_file"], "a") as f:
            f.write(PICKED)
        log = write_log(Path(self.tmp.name) / "T001.do.1.json", self.wt, [
            ("Bash", {"command": "ham read K050"}), ("Read", {"file_path": f"{self.wt}/calc.py"}),
            ("Read", {"file_path": "/etc/hosts"})])
        said = []
        scored = self.n.context_scored(self.task["id"], types.SimpleNamespace(log=str(log)), said.append)
        self.assertEqual(said, [])
        self.assertEqual((scored["handed"], scored["used"]), (4, 2))       # K050, T12, calc.py, other.py
        self.assertEqual(scored["chars"], len(PICKED) - 1)
        self.assertEqual(scored["used_chars"], len(PICKED.split("\n")[5]) + 1)   # K050's line names both used
        self.assertEqual((scored["off_task"], scored["longest_off"]), (0.5, 1))   # /etc/hosts of 2 placed calls
        self.assertTrue(self.n.submit(self.task["id"], scored=scored)["ok"])
        (ev,) = self.scored_events()
        self.assertEqual({k: ev[k] for k in ("task", "attempt", "handed", "used", "chars", "used_chars", "off_task",
                                              "longest_off")},
                         {"task": self.task["id"], "attempt": 1, **scored})
        self.assertIsInstance(ev["arms"], dict)

    def test_an_unreadable_log_still_hands_in_and_logs_nothing(self):
        said = []
        gone = types.SimpleNamespace(log=str(Path(self.tmp.name) / "no-such-log.json"))
        scored = self.n.context_scored(self.task["id"], gone, said.append)
        self.assertEqual(scored, {})
        self.assertEqual(len(said), 1)
        self.assertIn("not scored", said[0])
        self.assertTrue(self.n.submit(self.task["id"], **({"scored": scored} if scored else {}))["ok"])
        self.assertEqual(self.scored_events(), [])



class GiveBack(unittest.TestCase):
    """T213: a task the node hands back with nothing handed in says why, and the hub still counts it as before."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.q = self.t.post("measure add (numbers required)", kind="research")
        self.t.hub.cycle(now=self.t.clock)
        self.n = self.t.nodes["alice"]
        self.tid = self.n.next(1)["tasks"][0]["id"]

    def served(self, agent):
        """Serve the task with `agent` (the node takes it again after each give-back); the first lease_released
        event, after checking every give-back said the same and the hub counted each as one with no why."""
        lines, stop, release = [], threading.Event(), self.n.release
        self.n.release = lambda *a, **k: (release(*a, **k), stop.set())[0]     # one give-back is enough
        self.n.serve(parallel=1, agent=agent, out=lines.append, idle=0, stop=stop)
        rel = self.t.events("lease_released")
        self.assertGreaterEqual(len(rel), 1, lines)
        self.assertEqual({e.get("why") for e in rel}, {rel[0].get("why")})
        self.assertEqual(self.t.board()["tasks"][self.tid].get("given_back"), {"alice": len(rel)})
        return rel[0], None

    def test_output_invalid_twice_is_released_naming_the_missing_file(self):
        runs = []
        ev, rec = self.served(lambda x: (runs.append(1), drive.Done(f"{x['id']} ok"))[1])
        self.assertEqual(len(runs) % 2, 0)                          # each lease: run, refused, run again
        self.assertIn("its output was not valid", ev["why"])
        self.assertIn(f".hamstercule/board/{self.q}/report.md", ev["why"])
        self.assertTrue(ev.get("unexplained"))
        self.assertLessEqual(len(ev["why"]), 400)

    def test_a_task_that_raises_is_released_with_the_exception(self):
        def agent(x):
            raise RuntimeError("the worktree vanished")
        ev, rec = self.served(agent)
        self.assertEqual(ev["why"], "it failed on this node: RuntimeError: the worktree vanished")

    def test_a_run_under_ten_seconds_with_no_calls_is_released_as_quit_at_once(self):
        log = Path(self.tmp.name) / "run.json"
        log.write_text(json.dumps({"type": "system"}) + "\n" + json.dumps(
            {"type": "result", "is_error": True, "result": "API Error: 429 rate limit reached"}) + "\n")

        def agent(x):
            self.n.activity[x["id"]] = types.SimpleNamespace(
                total=0, failed_total=0, take=lambda: None,
                measure=lambda: {"ended": True, "elapsed_ms": 1500, "calls": 0})
            done = drive.Done(f"{x['id']} ok")
            done.log = str(log)
            return done
        ev, rec = self.served(agent)
        self.assertTrue(ev["why"].startswith("its agent quit at once (1.5 s, no tool calls)"), ev["why"])
        self.assertIn("its last output: API Error: 429 rate limit reached", ev["why"])
        self.assertIn("report.md", ev["why"])

    def quitter(self, log=None):
        def agent(x):
            self.n.activity[x["id"]] = types.SimpleNamespace(
                total=0, failed_total=0, take=lambda: None,
                measure=lambda: {"ended": True, "elapsed_ms": 1500, "calls": 0})
            return drive.Done(f"{x['id']} ok")
        return agent

    def test_a_quit_at_once_give_back_carries_the_flag_and_the_nodes_own_pause_doubles(self):
        self.n.empty_runs, self.n.empty_pauses = 2, 2           # two pauses already: the third is 240 s
        ev, rec = self.served(self.quitter())
        self.assertEqual((ev.get("quit"), ev.get("elapsed_ms"), ev.get("calls")), (True, 1500, 0))
        self.assertAlmostEqual(self.n.paused - time.time(), 240, delta=30)
        self.assertEqual(self.n.empty_pauses, 3)
        task = self.t.board()["tasks"][self.tid]
        self.assertEqual((task["state"], task.get("expiries", 0)), ("open", 0))

    def quit_back(self, tid):
        self.t.clock += 70                                      # past the lease-time `quick` rule
        self.n.release(tid, why="its agent quit at once (1.5 s, no tool calls); its output was not valid",
                       unexplained=True, quit={"ended": True, "elapsed_ms": 1500, "calls": 0})

    def test_54_quit_give_backs_of_one_task_leave_it_open_and_pause_the_node_with_doubling_waits(self):
        waits = []
        for i in range(54):
            got = self.n.next(1)["tasks"]
            if not got:                                         # paused: wait it out, as the node would
                until = self.t.hub.team()["members"]["alice"]["release_until"]
                waits.append(until - self.t.clock)
                self.t.clock = until + 1
                got = self.n.next(1)["tasks"]
            self.assertEqual(got[0]["id"], self.tid)
            self.quit_back(self.tid)
            if i == 2:                                          # three in a row: paused at once
                self.assertEqual(self.n.next(1)["tasks"], [])
            rec = self.t.board()["tasks"][self.tid]
            self.assertEqual((rec["state"], rec.get("expiries", 0), rec.get("expired_in_a_row", 0)), ("open", 0, 0))
        self.assertEqual(waits, [60, 120, 240, 480, 960] + [1800] * 12)
        self.assertEqual(len(self.t.events("node_backoff")), 18)
        self.assertEqual(self.t.events("task_failed"), [])
        self.assertTrue(all(e.get("quit") for e in self.t.events("lease_released")))
        self.assertTrue(messages.read(self.t.ws, "to-maintainers"))

    def test_a_give_back_with_a_real_why_still_counts_toward_the_task(self):
        for i in range(3):
            if i:
                self.t.clock += 20                              # past the node's wait on this task
                self.assertEqual(self.n.next(1)["tasks"][0]["id"], self.tid)
            self.t.clock += 30
            self.n.release(self.tid, why="its output was not valid: no report", unexplained=True)
        rec = self.t.board()["tasks"][self.tid]
        self.assertEqual((rec.get("expiries"), rec["given_back"]), (1, {"alice": 3}))   # the third counts, as today
        self.assertEqual(self.t.events("node_backoff"), [])
        self.t.clock += 400
        self.assertEqual(self.n.next(1)["tasks"][0]["id"], self.tid)
        self.n.release(self.tid, why="it made the same call 3 times", stuck=True,
                       quit={"ended": True, "elapsed_ms": 1500, "calls": 0})            # stuck wins over quit
        self.assertEqual(self.t.board()["tasks"][self.tid]["expiries"], 2)

    def test_a_why_without_the_flag_is_not_counted_as_a_bare_give_back(self):
        self.n.release(self.tid, why="this node is stopping")
        self.assertNotIn("alice", self.t.board()["tasks"][self.tid].get("given_back") or {})


class Ignored(unittest.TestCase):
    """What a hand-in leaves out of a change may be ignored by git as well: `git add` calls that an error when it is
    told to leave an ignored path out by its plain name, and the finished work was then given back and deleted."""
    def test_a_change_is_handed_in_when_the_project_ignores_what_a_hand_in_leaves_out(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = BoardTeam(tmp.name, names=())
        self.addCleanup(t.close)
        path = t.ws.p("config.toml")
        text = path.read_text()
        self.assertIn("\nlink = []", text)
        path.write_text(text.replace("\nlink = []", '\nlink = ["node_modules", "data[1]"]', 1))
        Workspace(t.ws.root).freeze()

        def ignoring(proj):         # as a project's .gitignore would, and as `ham adopt` does for .hamstercule/
            for name in ("node_modules", "data[1]"):
                (proj / name).mkdir()
                (proj / name / "x.txt").write_text("untracked\n")
            with open(proj / ".git" / "info" / "exclude", "a") as f:
                f.write("compute-out/\nnode_modules\n.hamstercule/\n")
        t.add("alice", spoil=ignoring)
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        task = t.nodes["alice"].next(1)["tasks"][0]
        wt = Path(task["worktree"])
        self.assertTrue((wt / "node_modules").is_symlink() and (wt / "data[1]").is_symlink())
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {
            "append": {"calc.py": MUL}, "write": {"compute-out/J1/out.txt": "a job's output\n",
                                                 "pkg/compute-out/kept.txt": "the project's own\n"}}}})
        self.assertTrue(t.nodes["alice"].submit(task["id"])["ok"])
        self.assertEqual(t.go()["items"][a]["state"], "completed")
        self.assertIn("def mul", t.main())
        files = sh(t.remote, "ls-tree", "-r", "--name-only", "ham/main").split()
        self.assertEqual([f for f in files if f.startswith(("compute-out", "node_modules", "data", ".hamstercule"))], [])


class Unsent(unittest.TestCase):
    """Work an agent finished and the node could not hand in is given back, but kept in the member's clone."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = BoardTeam(tmp.name)
        self.addCleanup(self.t.close)
        self.a = self.t.post("add mul", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        self.n = self.t.nodes["alice"]
        self.ref = f"refs/ham/unsent/{self.a}.do.1"

    def works(self, task):
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {self.a: {"append": {"calc.py": MUL}}}})
        return drive.Done(f"{task['id']} ok")

    def served(self, agent=None):
        lines, stop, release = [], threading.Event(), self.n.release
        self.n.release = lambda *a, **k: (release(*a, **k), stop.set())[0]
        self.n.serve(parallel=1, agent=agent or self.works, out=lines.append, idle=0, stop=stop)
        self.assertFalse((self.n.dir / "wt" / f"{self.a}.do").exists())        # given back, as before
        return "\n".join(lines), self.t.events("lease_released")[0].get("why")

    def test_a_change_that_could_not_be_pushed_is_kept_as_a_commit(self):
        with patch.object(self.n, "push_remote", return_value=str(self.n.dir / "nowhere.git")):
            said, why = self.served()
        self.assertIn("failed on this node", said)
        self.assertIn(f"is kept in {self.n.proj} as {self.ref}", said)
        self.assertIn(f"kept on the node as {self.ref}", why)
        self.assertIn("def mul", sh(self.n.proj, "show", f"{self.ref}:calc.py"))
        self.assertEqual(sh(self.n.proj, "diff", "--name-only", f"{self.ref}^", self.ref).split(),
                         [f".hamstercule/board/{self.a}/report.md", "calc.py"])         # what a hand-in holds

    def test_a_worktree_git_cannot_commit_is_kept_as_it_is(self):
        with patch.object(self.n, "stage", side_effect=HamError("git add failed")):
            said, why = self.served()
        kept = self.n.dir / "unsent" / f"{self.a}.do.1"
        self.assertIn(f"is kept in {self.n.proj} as {kept.relative_to(self.n.proj)}", said)
        self.assertNotIn(str(self.n.proj), why)         # the board is everyone's: no path of this machine's
        self.assertIn("def mul", (kept / "calc.py").read_text())
        self.assertIn("git add failed", why)

    def test_a_change_handed_in_after_its_lease_ended_is_kept(self):
        task = self.n.next(1)["tasks"][0]
        self.works(task)
        with patch.object(self.n, "send", return_value={"ok": False, "error": "not leased to you"}):
            res = self.n.submit(task["id"])
        self.assertIn(self.ref, res["kept"])
        self.assertIn("def mul", sh(self.n.proj, "show", f"{self.ref}:calc.py"))

    def test_nothing_is_kept_of_a_task_nothing_was_done_on(self):
        with patch.object(self.n, "push_remote", return_value=str(self.n.dir / "nowhere.git")):
            said, why = self.served(lambda task: drive.Done("ok"))
        self.assertNotIn("kept", said + why)
        self.assertEqual(sh(self.n.proj, "for-each-ref", "refs/ham/unsent").strip(), "")

    def test_only_the_newest_are_kept(self):
        for i in range(nodemod.UNSENT_REFS + 2):
            sh(self.n.proj, "update-ref", f"refs/ham/unsent/T{900 + i}.do.1", "HEAD")
        for i in range(nodemod.UNSENT_TREES + 2):
            (self.n.dir / "unsent" / f"T{900 + i}.do.1").mkdir(parents=True)
        with patch.object(self.n, "push_remote", return_value=str(self.n.dir / "nowhere.git")):
            self.served()
        refs = sh(self.n.proj, "for-each-ref", "--format=%(refname)", "refs/ham/unsent").split()
        self.assertEqual(len(refs), nodemod.UNSENT_REFS)
        self.assertIn(self.ref, refs)
        self.assertEqual(len(list((self.n.dir / "unsent").iterdir())), nodemod.UNSENT_TREES)


class Joined(unittest.TestCase):
    """What `join` writes to node.json of the agent program."""

    def harness_of(self, **given):
        with tempfile.TemporaryDirectory() as d:
            sh(d, "init", "-q")
            with patch.object(nodemod.Node, "http", return_value={"ok": True}), \
                    patch.object(nodemod.Node, "register", return_value={"ok": True}), \
                    patch.object(drive, "installed_default", return_value=""):
                node, _ = nodemod.join(d, "alice", hub="http://127.0.0.1:9", token="k", **given)
            return json.loads((Path(d) / nodemod.DIR / "node.json").read_text())["harness"], node.harness.name

    def test_a_command_of_ones_own_is_called_custom_unless_a_program_is_named(self):
        self.assertEqual(self.harness_of(agent_cmd="mine {prompt}"), ("", "custom"))
        self.assertEqual(self.harness_of(agent_cmd="mine {prompt}", harness="codex"), ("codex", "codex"))
        self.assertEqual(self.harness_of(harness="codex"), ("codex", "codex"))
        self.assertEqual(self.harness_of(), ("claude", "claude"))


class Settings(unittest.TestCase):
    def test_private_on_hub_and_parallel_are_known_and_of_one_kind(self):
        self.assertIs(DEFAULTS["eval"]["private_on_hub"], False)
        self.assertEqual(DEFAULTS["board"]["parallel"], 1)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            for text, why in (('[eval]\nprivate_on_hub = "true"\n', "eval.private_on_hub must be true or false, not text"),
                              ('[board]\nparallel = "4"\n', "board.parallel must be a number, not text")):
                path.write_text(text)
                with self.assertRaisesRegex(HamError, why):
                    load_config(path)
            path.write_text("[eval]\nprivate_on_hub = true\n[board]\nparallel = 4\n")
            cfg = load_config(path)
            self.assertEqual((cfg["eval"]["private_on_hub"], cfg["board"]["parallel"]), (True, 4))


if __name__ == "__main__":
    unittest.main()
