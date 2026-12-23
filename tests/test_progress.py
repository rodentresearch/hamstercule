"""Leases kept by progress, not by liveness: the digest a heartbeat carries, the stall that lets a lease lapse,
the wait before a task is handed out again, and a refused permission sent to a person instead of run again."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import drive, messages  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402

MIN = 60


class Progress(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, *a, **k):
        t = BoardTeam(self.tmp.name, *a, **k)
        self.addCleanup(t.close)
        return t

    def hard_task(self, t):
        """A hard task: a lease of 180 minutes, so a stall of 90 shows before the lease's ceiling."""
        a = t.post("add mul", check="tests", difficulty="hard")
        t.hub.cycle(now=t.clock)
        task = t.nodes["alice"].next(1)["tasks"][0]
        self.assertEqual(t.board()["tasks"][task["id"]]["until"] - t.clock, 180 * MIN)
        return a, task

    def beat_until(self, t, node, tid, minute, start, body=None):
        """Beat every ten minutes from `start` to `minute` (counted from `t0`), cycling the hub after each."""
        for m in range(start, minute + 1, 10):
            t.clock = self.t0 + m * MIN
            if body is None:
                reply = node.beat()[tid]
            else:
                reply = node.send("beat", {"task": tid, "lease": node.cfg["leases"][tid]["lease"], **body})
            self.assertTrue(reply["ok"], (m, reply))
            t.hub.cycle(now=t.clock)

    def test_a_lease_whose_work_stops_changing_lapses_and_counts(self):
        t = self.team()
        a, task = self.hard_task(t)
        self.t0, tid, alice = t.clock, task["id"], t.nodes["alice"]
        (Path(task["worktree"]) / ".hamstercule" / "progress.md").write_text("reading the parser\n")
        self.beat_until(t, alice, tid, 100, 10)                 # beating, alive, and changing nothing
        self.assertEqual(t.hub.live()[tid]["changed_at"], self.t0 + 10 * MIN)   # the first beat it was seen at
        self.assertEqual(t.board()["tasks"][tid]["state"], "leased")            # 90 minutes unchanged: not yet
        t.clock = self.t0 + 101 * MIN                           # the beat's 15 minutes still run, its work does not
        t.hub.cycle(now=t.clock)
        rec = t.board()["tasks"][tid]
        self.assertEqual((rec["state"], rec["expiries"], rec["last_node"]), ("open", 1, "alice"))  # counts, unlike
        gone = t.events("lease_expired")[-1]                                                     # a silent node
        self.assertEqual((gone["stalled"], gone["lapsed"], gone["minutes"]), (True, False, 91))
        notes = [m["text"] for m in messages.read(t.ws, a) if m["kind"] == "takeover"]
        self.assertEqual(len(notes), 1)                         # the last note stays for the next holder, quoted
        self.assertIn('"reading the parser"', notes[0])         # in the hub's takeover note
        self.assertIn("its work had not changed for 91 minutes", notes[0])
        self.assertEqual(rec["not_before"], t.clock + 10)
        self.assertNotIn(tid, t.hub.live())
        self.assertFalse(alice.beat()[tid]["ok"])

    def test_a_change_to_the_work_or_a_progress_update_starts_the_clock_again(self):
        t = self.team()
        a, task = self.hard_task(t)
        self.t0, tid, alice = t.clock, task["id"], t.nodes["alice"]
        self.beat_until(t, alice, tid, 50, 10)
        with open(Path(task["worktree"]) / "calc.py", "a") as f:    # the diff changes
            f.write(MUL)
        self.beat_until(t, alice, tid, 60, 60)
        self.assertEqual(t.hub.live()[tid]["changed_at"], self.t0 + 60 * MIN)
        self.beat_until(t, alice, tid, 140, 70)                     # 130 minutes in: alive on that change
        self.assertTrue(alice.progress(tid, "mul written; the check is next")["ok"])
        self.assertEqual(t.hub.live()[tid]["changed_at"], self.t0 + 140 * MIN)
        self.beat_until(t, alice, tid, 170, 150)                    # past 60 + 90: alive on the update
        (Path(task["worktree"]) / "notes.txt").write_text("x")      # a new file nobody tracks yet is work too
        self.beat_until(t, alice, tid, 175, 175)
        self.assertEqual(t.hub.live()[tid]["changed_at"], self.t0 + 175 * MIN)
        self.assertEqual(t.board()["tasks"][tid]["state"], "leased")
        self.assertEqual(t.events("lease_expired"), [])

    def test_an_older_node_that_sends_no_digest_keeps_its_lease_by_the_clock(self):
        t = self.team()
        a, task = self.hard_task(t)
        self.t0, tid, alice = t.clock, task["id"], t.nodes["alice"]
        self.beat_until(t, alice, tid, 170, 10, body={"note": "an old node at work"})
        self.assertTrue(alice.progress(tid, "still going")["ok"])
        self.assertNotIn("progress", t.hub.live()[tid])
        self.assertNotIn("changed_at", t.hub.live()[tid])
        self.assertEqual(t.board()["tasks"][tid]["state"], "leased")    # never judged on a digest it never sent
        t.clock = self.t0 + 181 * MIN                                   # the ceiling, as before
        t.hub.cycle(now=t.clock)
        rec = t.board()["tasks"][tid]
        self.assertEqual((rec["state"], rec["expiries"]), ("open", 1))
        self.assertNotIn("stalled", t.events("lease_expired")[-1])

    def test_a_lease_waiting_on_its_own_cluster_job_neither_stalls_nor_hits_its_ceiling(self):
        t = self.team()
        a, task = self.hard_task(t)
        self.t0, tid, alice = t.clock, task["id"], t.nodes["alice"]
        lease = alice.cfg["leases"][tid]["lease"]
        broker = t.hub.compute
        st = broker.load()
        st["jobs"]["J000000000001"] = {"id": "J000000000001", "state": "queued", "task": tid, "lease": lease,
                                       "t": t.clock, "heavy": True, "gpu": False, "vram_gb": 0.0, "ram_gb": 4.0,
                                       "arch": "", "priority": "train", "executor": None}
        broker.save(st)
        self.beat_until(t, alice, tid, 300, 10)          # no change for hours, past the 180 minute ceiling: it waits
        rec = t.board()["tasks"][tid]
        self.assertEqual(rec["state"], "leased")
        self.assertEqual(t.events("lease_expired"), [])
        self.assertLessEqual(rec["until"], self.t0 + 360 * MIN)      # at most one more lease
        st = broker.load()
        st["jobs"]["J000000000001"]["state"] = "done"    # its job ended: the clocks run again from there
        broker.save(st)
        self.beat_until(t, alice, tid, 330, 310)         # the ceiling it was moved to (it moves in steps) holds
        self.assertEqual(t.board()["tasks"][tid]["state"], "leased")
        t.clock = self.t0 + 361 * MIN
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["tasks"][tid]["state"], "open")   # the moved ceiling holds, and no further

    def test_a_running_job_holds_its_lease_past_the_ceiling_until_its_own_timeout(self):
        t = self.team()
        a, task = self.hard_task(t)
        self.t0, tid, alice = t.clock, task["id"], t.nodes["alice"]
        lease, broker, jid = alice.cfg["leases"][tid]["lease"], t.hub.compute, "J000000000002"
        st = broker.load()
        st["jobs"][jid] = {"id": jid, "state": "queued", "task": tid, "lease": lease, "t": t.clock, "heavy": True,
                           "gpu": False, "vram_gb": 0.0, "ram_gb": 4.0, "arch": "", "priority": "train",
                           "executor": None, "timeout": 5400}
        broker.save(st)
        self.beat_until(t, alice, tid, 300, 10)          # queued: the ceiling moves by one lease, to 360
        st = broker.load()
        st["jobs"][jid].update(state="running", executor="pve1-gpu", placed=self.t0 + 310 * MIN,
                               started=self.t0 + 310 * MIN)      # 50 minutes in at the old ceiling
        broker.save(st)
        self.beat_until(t, alice, tid, 420, 310)         # past 360: its job's 90 minutes and two beats, to 430
        rec = t.board()["tasks"][tid]
        self.assertEqual((rec["state"], rec["until"]), ("leased", self.t0 + 430 * MIN))
        self.assertEqual(t.events("lease_expired"), [])
        self.assertEqual(broker.load()["jobs"][jid]["state"], "running")     # not canceled
        t.clock = self.t0 + 431 * MIN                    # a job past its own timeout holds the lease no longer
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["tasks"][tid]["state"], "open")

    def test_an_answer_is_not_handed_in_while_its_own_cluster_job_waits_and_the_job_is_not_dropped(self):
        t = self.team()
        q = t.post("measure add (numbers required)", kind="research")
        t.hub.cycle(now=t.clock)
        alice = t.nodes["alice"]
        task = alice.next(1)["tasks"][0]
        tid, jid, broker = task["id"], "J0000000000a1", t.hub.compute
        with t.hub.ws.lock():
            st = broker.load()
            st["jobs"][jid] = {"id": jid, "state": "queued", "task": tid, "lease": alice.cfg["leases"][tid]["lease"],
                               "t": t.clock, "by": "alice", "heavy": True, "gpu": False, "vram_gb": 0.0,
                               "ram_gb": 4.0, "arch": "", "priority": "train", "executor": None, "exit": None,
                               "outputs": {}, "error": ""}
            broker.save(st)
        report = Path(task["worktree"]) / ".hamstercule" / "board" / q / "report.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# Measure add\n\nINTERIM: no measured numbers yet, the job is queued.\n\n" + "words " * 40)
        res = alice.submit(tid)                          # the agent wrote its interim answer and ended
        self.assertFalse(res["ok"])
        self.assertEqual(res["jobs"], [jid])
        self.assertIn(f"your compute job {jid} has not run yet (queued)", res["problems"][0])
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["tasks"][tid]["state"], "leased")     # the lease stands,
        self.assertIn(tid, alice.cfg["leases"])
        self.assertEqual(broker.get(jid)["state"], "queued")             # and its job is not canceled

        def run_it():                                    # the cluster gets to it while the node waits
            t.hub.ws.p("local", "compute").mkdir(parents=True, exist_ok=True)
            t.hub.ws.p("local", "compute", f"{jid}.log").write_text("add: 12 ns\n")
            with t.hub.ws.lock():
                st = broker.load()
                st["jobs"][jid].update(state="done", exit=0, ended=t.clock)
                broker.save(st)
        alice.JOB_POLL = 0.05
        timer = threading.Timer(0.3, run_it)
        timer.start()
        self.addCleanup(timer.cancel)
        said, give_up = [], time.time() + 60             # a wait that never ends fails here, not the whole suite
        self.assertTrue(alice.wait_jobs(tid, [jid], said.append, lambda: time.time() > give_up), said)
        self.assertIn("add: 12 ns", (Path(task["worktree"]) / "compute-out" / f"{jid}.log").read_text())
        report.write_text("# Measure add\n\nMeasured on the cluster: add takes 12 ns.\n\n" + "words " * 40)
        self.assertTrue(alice.submit(tid)["ok"])          # its job has run: the answer goes in
        self.assertEqual([e["jobs"] for e in t.events("submit_waits")], [[jid]])

    def test_an_agent_that_ends_without_its_report_while_its_job_waits_is_run_again_once_the_job_ran(self):
        # T176: the agent ended to wait for its job, the node found no report.md and released the lease, and the
        # hub canceled the job unrun.
        t = self.team()
        q = t.post("measure add (numbers required)", kind="research")
        t.hub.cycle(now=t.clock)
        alice = t.nodes["alice"]
        task = alice.next(1)["tasks"][0]
        tid, jid, broker = task["id"], "J0000000000b1", t.hub.compute
        report = Path(task["worktree"]) / ".hamstercule" / "board" / q / "report.md"
        alice.JOB_POLL = 0.05
        runs, seen = [], {}

        def run_it():                                    # the cluster gets to it while the node waits
            t.hub.ws.p("local", "compute").mkdir(parents=True, exist_ok=True)
            t.hub.ws.p("local", "compute", f"{jid}.log").write_text("add: 12 ns\n")
            with t.hub.ws.lock():
                st = broker.load()
                st["jobs"][jid].update(state="done", exit=0, ended=t.clock)
                broker.save(st)

        def agent(x):
            runs.append(x["id"])
            if len(runs) == 1:                           # sends its job, and ends to wait for it: no report
                with t.hub.ws.lock():
                    st = broker.load()
                    st["jobs"][jid] = {"id": jid, "state": "queued", "task": tid, "lease": alice.cfg["leases"][tid]["lease"],
                                       "t": t.clock, "by": "alice", "heavy": True, "gpu": False, "vram_gb": 0.0,
                                       "ram_gb": 4.0, "arch": "", "priority": "train", "executor": None,
                                       "exit": None, "outputs": {}, "error": ""}
                    broker.save(st)
                timer = threading.Timer(2, run_it)      # after the node has found it queued
                timer.start()
                self.addCleanup(timer.cancel)
                return drive.Done(f"{tid} ok")
            seen["prompt"] = Path(x["prompt_file"]).read_text()
            seen["log"] = (Path(x["worktree"]) / "compute-out" / f"{jid}.log").read_text()
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(f"# Measure add\n\nMeasured on the cluster: {seen['log']}\n\n" + "words " * 40)
            return drive.Done(f"{tid} ok")

        lines = []
        alice.serve(parallel=1, agent=agent, out=lines.append, idle=0)
        self.assertEqual(runs, [tid, tid], lines)        # run again once its job had run, not released before
        self.assertIn("add: 12 ns", seen["log"])
        self.assertIn(f"compute-out/{jid}.log", seen["prompt"])
        self.assertEqual(broker.get(jid)["state"], "done")               # never canceled
        self.assertEqual(t.events("lease_released"), [])
        self.assertEqual([e["task"] for e in t.events("submitted")], [tid])
        self.assertTrue(any(f"{tid} handed in" == line for line in lines), lines)

    def test_a_task_whose_lease_ran_out_is_handed_out_again_after_a_wait_that_doubles(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        tid = alice.next(1)["tasks"][0]["id"]
        for n, wait in ((1, 10), (2, 20), (3, 40)):
            t.clock += 90 * MIN + 1                                     # nobody beat: the ceiling
            t.hub.cycle(now=t.clock)
            rec = t.board()["tasks"][tid]
            self.assertEqual((rec["state"], rec["expired_in_a_row"], rec["not_before"]), ("open", n, t.clock + wait))
            self.assertEqual(bob.next(1)["tasks"], [])                  # asked at once: not yet
            t.clock += wait - 1
            self.assertEqual(bob.next(1)["tasks"], [])
            t.clock += 1
            self.assertEqual(bob.next(1)["tasks"][0]["id"], tid)
            bob, alice = alice, bob
        t.human(lambda ws, st: st["tasks"][tid].update(expired_in_a_row=7, expiries=0))
        t.clock += 90 * MIN + 1
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.board()["tasks"][tid]["not_before"], t.clock + 300)     # never more than five minutes
        t.clock += 300
        task = bob.next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
        self.assertTrue(bob.submit(tid)["ok"])
        self.assertEqual((t.board()["tasks"].get(tid) or {}).get("expired_in_a_row", 0), 0)    # a hand-in ends them

    def test_one_task_is_never_held_twice_and_a_node_that_keeps_giving_it_back_loses_it(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice, bob, tid = t.nodes["alice"], t.nodes["bob"], f"{a}.do"
        for n in (1, 2, 3):                                     # taken, an agent that quits, given back unexplained
            self.assertEqual(alice.next(1)["tasks"][0]["id"], tid)
            self.assertEqual(bob.next(1)["tasks"], [])          # alice holds it: never bob's as well
            self.assertEqual(t.board()["tasks"][tid]["node"], "alice")
            t.clock += 30                                      # slow failures retain the task's expiry budget
            alice.release(tid)
            gone = t.events("lease_released")[-1]
            self.assertEqual((gone["node"], "why" in gone, gone.get("given_back")), ("alice", False, 3 if n == 3 else None))
        rec = t.board()["tasks"][tid]                           # the third counts as a stalled lease
        self.assertEqual((rec["state"], rec["expiries"], rec["expired_in_a_row"], rec["not_before"]),
                         ("open", 1, 1, t.clock + 10))
        self.assertEqual(alice.next(1)["tasks"], [])            # held back from alice only
        self.assertEqual(bob.next(1)["tasks"][0]["id"], tid)    # bob takes it at once
        bob.release(tid, why="this node is stopping")           # said why: not counted
        self.assertEqual(t.board()["tasks"][tid]["expiries"], 1)
        self.assertEqual(bob.next(1)["tasks"][0]["id"], tid)
        freed = []
        self.assertEqual(t.hub.revoke("bob", freed), 1)         # a revoke frees what bob held, at once
        self.assertEqual((freed, t.board()["tasks"][tid]["state"]), ([tid], "open"))
        self.assertTrue(t.events("lease_released")[-1].get("revoked"))
        for wait in (10, 20, 40):                               # alice goes on looping: each one counts, until it fails
            t.clock += wait
            self.assertEqual(alice.next(1)["tasks"][0]["id"], tid)
            t.clock += 30
            alice.release(tid)
        self.assertEqual(t.board()["items"][a]["state"], "failed")      # expiries 4 > max_expiries 3
        self.assertIn("gave it back without handing anything in", t.events("task_failed")[-1]["problems"][0])

    def test_quick_bare_releases_across_five_tasks_pause_only_the_unhealthy_node(self):
        t = self.team()
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        items = []
        for i in range(5):
            item = t.post(f"explain add {i}", kind="research")
            items.append(item)
            t.hub.cycle(now=t.clock)
            task = alice.next(1)["tasks"][0]
            self.assertEqual(task["id"], f"{item}.do")
            t.clock += 3
            alice.release(task["id"])
            rec = t.board()["tasks"][task["id"]]
            self.assertEqual(rec["state"], "open")
            self.assertEqual(rec.get("expiries", 0), 0)
            self.assertEqual(rec.get("expired_in_a_row", 0), 0)
            if i == 4:
                self.assertEqual(alice.next(1)["tasks"], [])
            healthy = bob.next(1)["tasks"][0]
            self.assertEqual(healthy["id"], task["id"])
            fake_agent.act(healthy["prompt_file"][:-3] + ".json")
            self.assertTrue(bob.submit(healthy["id"])["ok"])
            t.hub.cycle(now=t.clock)
        self.assertEqual(alice.next(1)["tasks"], [])
        self.assertEqual(len(t.events("node_backoff")), 1)
        self.assertTrue(messages.read(t.ws, "to-maintainers"))
        st = t.board()
        self.assertTrue(all(st["items"][i]["state"] == "completed" for i in items))
        self.assertEqual(t.events("task_failed"), [])

    def serve_once(self, t, node, agent):
        """Run the node's standing loop with `agent` in place of an agent program, until it is done with the task."""
        lines, stop = [], threading.Event()

        def out(line):
            lines.append(line)
            if any(w in line for w in ("waits for an answer", "handed back:", "could not be handed in")):
                stop.set()
        th = threading.Thread(target=node.serve, kwargs={"parallel": 1, "agent": agent, "out": out, "stop": stop},
                              daemon=True)
        th.start()
        stop.wait(60)
        stop.set()
        th.join(30)
        return lines

    def test_a_refused_permission_sends_a_board_task_to_a_person_with_the_calls_named(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice = t.nodes["alice"]
        ran = []

        def agent(task):                    # writes nothing; its program says what it was not allowed to do
            ran.append(task["id"])
            return drive.Done(f"{task['id']} ok", None, ["Bash: pip install sympy", "WebFetch: https://example.org"])
        lines = self.serve_once(t, alice, agent)
        self.assertEqual(ran, [f"{a}.do"])                              # not run a second time into the same wall
        self.assertEqual(t.board()["items"][a]["state"], "input-required")
        asked = [m["text"] for m in messages.read(t.ws, a) if m["kind"] == "question"]
        self.assertEqual(len(asked), 1)
        self.assertIn("pip install sympy", asked[0])
        self.assertIn("https://example.org", asked[0])
        self.assertTrue(any("refused 2 call(s)" in line for line in lines), lines)
        self.assertEqual(alice.cfg["leases"], {})

    def test_a_run_with_no_word_on_permissions_is_handed_back_as_before(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        ran = []

        def agent(task):
            ran.append(task["id"])
            return drive.Done(f"{task['id']} ok")
        self.serve_once(t, t.nodes["alice"], agent)
        self.assertEqual(ran, [f"{a}.do"] * 2)                          # tried again, as it always was
        self.assertEqual(t.board()["items"][a]["state"], "open")
        self.assertEqual([m for m in messages.read(t.ws, a) if m["kind"] == "question"], [])

    def test_any_other_refused_task_is_handed_back_and_not_handed_out_again_at_once(self):
        t = self.team()
        a = t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        task = alice.next(1)["tasks"][0]
        lines = []
        # a role with nobody to ask (a reviewer, a verifier, a planner): before, handed back with no wait, and
        # handed out again at once into the same refusals, an agent started each time
        self.assertTrue(alice.refused({**task, "role": "board_reviewer"}, ["Bash: make"], lines.append))
        rec = t.board()["tasks"][task["id"]]
        self.assertEqual((rec["state"], rec["expired_in_a_row"], rec["not_before"]), ("open", 1, t.clock + 10))
        self.assertEqual(alice.cfg["leases"], {})
        self.assertEqual(bob.next(1)["tasks"], [])
        t.clock += 10
        self.assertEqual(bob.next(1)["tasks"][0]["id"], task["id"])
        said = [m["text"] for m in messages.read(t.ws, a) if m["kind"] == "released"]
        self.assertTrue(said and "Bash: make" in said[0], said)
        t.human(lambda ws, st: st["tasks"][task["id"]].update(expiries=99))  # past team.max_expiries: given up on
        bob.refused({**bob.cfg["leases"][task["id"]], **task, "role": "verifier"}, ["Bash: make"], lines.append)
        self.assertEqual(t.board()["tasks"][task["id"]]["state"], "failed")

    def test_a_task_that_is_not_a_board_change_is_only_logged(self):
        t = self.team()
        lines = []
        self.assertFalse(t.nodes["alice"].refused({"id": "R001.prove.P1", "role": "prover"}, ["Bash: make"],
                                                  lines.append))
        self.assertEqual(lines, ["R001.prove.P1: its agent was refused 1 call(s) for lack of permission: Bash: make"])


class Denials(unittest.TestCase):
    """What each agent program reports about calls it refused, read from its own output."""

    def test_each_programs_report_names_the_refused_calls(self):
        claude = json.dumps({"type": "result", "num_turns": 3, "permission_denials": [
            {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "git push origin main"}},
            {"tool_name": "Write", "tool_use_id": "t2", "tool_input": {"file_path": "/etc/hosts"}},
            {"tool_name": "Bash", "tool_use_id": "t3", "tool_input": {"command": "git push origin main"}}]})
        self.assertEqual(drive.denials(claude), ["Bash: git push origin main", "Write: /etc/hosts"])
        self.assertIn("3 call(s) refused for lack of permission", drive.usage(claude))
        codex = "\n".join(json.dumps(e) for e in [
            {"type": "thread.started", "thread_id": "x"},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "bash -lc 'rm -rf /srv'",
                                                "aggregated_output": "exec command rejected by user",
                                                "exit_code": 1, "status": "failed"}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "make test",
                                                "aggregated_output": "1 failed", "exit_code": 1, "status": "failed"}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": ["curl", "x.org"],
                                                "status": "declined"}}])
        self.assertEqual(drive.denials(codex), ["bash -lc 'rm -rf /srv'", "curl x.org"])    # a failing test is not one
        gemini = json.dumps({"response": "done", "stats": {"tools": {"byName": {
            "run_shell_command": {"count": 4, "decisions": {"accept": 2, "reject": 2}},
            "read_file": {"count": 1, "decisions": {"accept": 1, "reject": 0}}}}}})
        self.assertEqual(drive.denials(gemini), ["run_shell_command (2 time(s))"])
        agy = json.dumps({"result": "done", "num_turns": 2, "denied_actions": [
            {"tool_name": "run_command", "tool_info": {"command": "sudo apt install jq"}}]})
        self.assertEqual(drive.denials(agy), ["run_command: sudo apt install jq"])
        for silent in ("", "all done, no JSON here", json.dumps({"result": "ok", "num_turns": 4})):
            self.assertEqual(drive.denials(silent), [])

    def test_a_run_carries_what_its_program_refused(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, True))
        t = BoardTeam(tmp)
        self.addCleanup(t.close)
        script = tmp / "agent.py"
        script.write_text("import json\nprint(json.dumps({'num_turns': 1, 'permission_denials': [{'tool_name': 'Bash', "
                          "'tool_input': {'command': 'npm publish'}}]}))\n")
        h = drive.harness(cmd=f"{sys.executable} {script} {{prompt}}")
        ran = drive.run_task(t.ws, {"id": "T001.do", "attempt": 1, "prompt": "go"}, logs=tmp / "logs", h=h)
        self.assertEqual(ran.denied, ["Bash: npm publish"])
        self.assertIn("refused: Bash: npm publish", ran)
        quiet = tmp / "quiet.py"
        quiet.write_text("print('done')\n")
        ran = drive.run_task(t.ws, {"id": "T001.do", "attempt": 2, "prompt": "go"}, logs=tmp / "logs",
                             h=drive.harness(cmd=f"{sys.executable} {quiet} {{prompt}}"))
        self.assertEqual(ran.denied, [])


if __name__ == "__main__":
    unittest.main()
