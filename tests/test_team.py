"""Shared runs: one hub, several nodes, a bare git remote, scripted agents. No network."""
import contextlib
import errno
import io
import json
import os
import socket
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")     # nothing here waits for an answer at a terminal

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, cli, engine, httpd, hub as hubmod, library, node as nodemod  # noqa: E402
from hamstercule.ws import HamError, Workspace  # noqa: E402
from test_rounds import make_repo  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main"]


def test_git():
    return list(GIT)


class GitFailed(subprocess.CalledProcessError):
    """What git said is in the message, so a check's log holds the cause."""
    def __str__(self):
        return f"{super().__str__()}\n{(self.stderr or '').strip()}"


def sh(cwd, *args):
    """git, in a repository of the test's own. A clone of a path copies the source's objects folder file by file, and dies
    when a push or git's own maintenance changes it meanwhile (git-clone(1), --local): --no-local asks upload-pack."""
    if args[0] == "clone":
        args = ("clone", "--no-local", *args[1:])
    p = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise GitFailed(p.returncode, p.args, p.stdout, p.stderr)
    return p.stdout.strip()


def stop(proc):
    """End a child for certain. SIGINT is not enough: a test run as a shell background job inherits it ignored."""
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def project(tmp, **cfg):
    """A set-up project in tmp/hub, committed and pushed to a bare remote next to it."""
    remote = tmp / "remote.git"
    sh(tmp, "init", "-q", "--bare", str(remote))
    root = tmp / "hub"
    root.mkdir()
    sh(root, "init", "-q")
    ws = make_repo(root, **{"wrap": "sh -c {cmd}", **cfg})       # a hub scores members' code only in a wrap
    sh(root, "add", "-A")
    sh(root, "commit", "-qm", "project")
    sh(root, "remote", "add", "origin", str(remote))
    sh(root, "push", "-q", "origin", "main")
    return ws, remote


class Team:
    """A hub and some nodes sharing a bare remote in a temp dir, with a clock the test controls."""

    def __init__(self, tmp, names=("alice", "bob", "carol"), http=(), make=None, **cfg):
        self.tmp, self.clock = Path(tmp), 1_000_000
        ws, remote = (make or project)(self.tmp, **cfg)
        root = ws.root
        self.hub = hubmod.init(root, remote="origin")       # an outside remote every node reaches; see ServedCode
        self.hub.clock = lambda: self.clock
        self.ws, self.remote, self.nodes, self.tokens = ws, remote, {}, {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), httpd.make_handler(self.hub))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        for name in names:
            self.add(name)

    def add(self, name, roles=tuple(hubmod.WORK_ROLES.split(",")), spoil=None, owner=None):
        token = self.hub.invite(name, list(roles), owner=owner)
        self.tokens[name] = token
        self.hub.handle([], now=self.clock)
        proj = self.tmp / name
        sh(self.tmp, "clone", "-q", str(self.remote), str(proj))
        if spoil:
            spoil(proj)
        node, reply = nodemod.join(proj, name, hub=self.url, token=token)
        self.nodes[name] = node
        return reply

    def events(self, kind):
        return [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == kind]

    def play(self, scenario=None, until=None, nodes=None, tick=0):
        """Cycle the hub and let every node take and finish one task at a time, until done."""
        for _ in range(300):
            v = self.hub.cycle(now=self.clock)
            if v["done"] or (until and until(v)):
                return v
            for n in (nodes or self.nodes.values()):
                for t in n.next(1)["tasks"]:
                    fake_agent.act(t["prompt_file"][:-3] + ".json", scenario)
                    res = n.submit(t["id"])
                    assert res.get("ok"), res
            self.clock += tick
        raise AssertionError("the shared run did not finish")

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class Shared(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, *a, **k):
        t = Team(self.tmp.name, *a, **k)
        self.addCleanup(t.close)
        return t

    def test_three_nodes_work_a_shared_run_to_the_end(self):
        t = self.team(rounds=2)
        self.assertTrue(all(m["qualified"] for m in t.hub.team()["members"].values()))
        idea = t.nodes["carol"].share("idea", "warm start", summary="starting from the champion beats starting from zero")
        self.assertEqual((idea["ok"], idea["id"]), (True, "K001"))
        with unittest.mock.patch.dict(os.environ, HAM_RESEARCH_MODEL="test-model"):
            v = t.play()
        st = t.ws.state()
        self.assertEqual(v["status"], "done")
        self.assertAlmostEqual(st["champion"]["score"], -38 * 0.25 ** 2)
        rec = t.ws.record()
        self.assertTrue(all(e["node"] in t.nodes for e in rec))
        self.assertTrue(all(e.get("model") == "test-model" for e in rec))
        self.assertTrue(all(e.get("family") == t.hub.team()["members"][e["node"]]["family"] for e in rec))
        self.assertIn(st["champion"]["node"], t.nodes)
        # independence: nobody solo-verified their own draft
        prover = {e["task"]: e["node"] for e in t.events("leased") if ".prove." in e["task"]}
        checks = [(e["task"], e["node"]) for e in t.events("leased") if ".verify." in e["task"]]
        self.assertGreaterEqual(len(checks), 4)
        for task, who in checks:
            r, _, slot = task.split(".")[:3]
            self.assertNotEqual(who, prover[f"{r}.prove.{slot}"], task)
        # every ledger entry says who produced it and who verified it, by owner
        led = t.ws.ledger()
        self.assertGreaterEqual(len(led), 1)
        for e in led:
            v, made = e["verifier"], {w["owner"] for w in e["produced_by"]}
            self.assertIn(v["node"], t.nodes)
            self.assertTrue(made <= set(t.nodes))
            self.assertTrue(v.get("self_check") or v["owner"] not in made, e)   # independent, or marked as not
        self.assertIn("Produced by", t.ws.p("ledger.md").read_text())
        again = t.nodes["bob"].share("idea", "warm start", summary="starting from the champion beats starting from zero")
        self.assertEqual(again["similar"][0], "K001")                           # said before: the sender is told
        # the idea reached the planner with its author's name, fenced, as a claim nobody has confirmed
        self.assertIn('[idea] <shared-entry id="K001" from="carol\'s agent', t.ws.p("rounds", "R001", "digest.md").read_text())
        # what the remote holds: published state, champion code without workspace files, the drafts
        refs = sh(t.remote, "for-each-ref", "--format=%(refname)")
        self.assertNotIn("refs/heads/ham/sub/", refs)          # a submission's ref goes once the hub has the commit
        for ref in ("refs/heads/ham/state", "refs/heads/ham/champion", "refs/heads/ham/draft/R001-P1",
                    "refs/heads/ham/draft/R002-P1"):
            self.assertIn(ref, refs)
        self.assertNotIn(".hamstercule", sh(t.remote, "ls-tree", "-r", "--name-only", "ham/champion"))
        state_files = sh(t.remote, "ls-tree", "-r", "--name-only", "ham/state")
        self.assertIn(".hamstercule/ledger.jsonl", state_files)
        self.assertNotIn(".hamstercule/local/", state_files)
        self.assertEqual(json.loads(sh(t.remote, "show", "ham/state:.hamstercule/state.json"))["status"], "done")

    def test_the_http_api_and_the_status_page(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        self.assertEqual(t.nodes["alice"].http("GET", "/v1/tasks?wait=0")["status"], "running")
        self.assertEqual(t.nodes["alice"].http("GET", "/cog/toy/v1/status")["name"], "toy")    # behind a path prefix
        self.assertEqual(t.play()["status"], "done")
        self.assertEqual({e["node"] for e in t.ws.record()}, {"alice", "bob"})
        page = httpd.status_html(t.hub)
        self.assertIn("alice", page)
        self.assertIn("accepted", page)
        t.nodes["alice"].cfg["token"] = "wrong"
        with self.assertRaises(HamError):                       # no token, no API
            t.nodes["alice"].http("GET", "/v1/status")
        with self.assertRaises(HamError) as e:                  # and nothing is joined without the hub's address
            nodemod.join(t.nodes["bob"].proj, "bob")
        self.assertIn("--hub", str(e.exception))

    def test_submission_outside_the_allow_list_is_refused(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.play(until=lambda v: v["phase"] == "prove")
        n = t.nodes["alice"]
        task = n.next(1)["tasks"][0]
        wt, slot = Path(task["worktree"]), task["id"].rsplit(".", 1)[1]
        fake_agent.act(task["prompt_file"][:-3] + ".json")
        (wt / f".hamstercule/rounds/R001/{slot}/work/huge.bin").write_text("scratch")
        (wt / f".hamstercule/rounds/R001/{slot}/evidence/half.txt").write_text("in progress")
        self.assertEqual(n.next(1)["tasks"][0]["id"], task["id"])               # asking again changes nothing here
        self.assertEqual((wt / f".hamstercule/rounds/R001/{slot}/evidence/half.txt").read_text(), "in progress")
        (wt / "score.py").write_text("print('score', 0)\n")                     # the frozen evaluator
        (wt / f".hamstercule/rounds/R001/{slot}/link").symlink_to("/etc/passwd")
        (wt / ".hamstercule/ledger.md").write_text("E999: trust me\n")
        # a node whose copy of the hub's state was altered to allow more: the hub checks against its own record
        local = wt / ".hamstercule/board/state.json"            # where the one lease table is kept
        honest = local.read_text()
        st = json.loads(honest)
        st["tasks"][task["id"]]["files"].append(".hamstercule/ledger.md")
        local.write_text(json.dumps(st))
        res = n.submit(task["id"])
        local.write_text(honest)
        self.assertFalse(res["ok"])
        text = " ".join(res["problems"])
        for needle in ("score.py: protected file", "ledger.md: outside what"):
            self.assertIn(needle, text)
        self.assertNotIn("symlinks", text)          # a link in its own folder is left out of the hand-in, not sent
        self.assertNotIn("trust me", t.ws.p("ledger.md").read_text())           # nothing was copied in
        self.assertEqual(t.ws.state()["tasks"][task["id"]]["state"], "leased")  # the lease stands: fix and resubmit
        sh(wt, "checkout", "-q", "--", "score.py")
        (wt / f".hamstercule/rounds/R001/{slot}/link").unlink()
        sent = n.submit(task["id"])
        self.assertTrue(sent["ok"])
        files = sh(t.remote, "ls-tree", "-r", "--name-only", sent["sha"])
        self.assertIn(f"rounds/R001/{slot}/evidence/half.txt", files)
        self.assertNotIn("huge.bin", files)                                     # scratch is not sent
        self.assertTrue(t.ws.p("rounds", "R001", slot, "evidence", "half.txt").exists())
        self.assertEqual(t.play()["status"], "done")

    def test_a_vanished_node_loses_its_lease_and_a_late_submission_is_refused(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.play(until=lambda v: v["phase"] == "prove")
        t.hub.ws.cfg["team"]["unclaimed_halt_hours"] = 0.01     # nobody takes the round's tasks for a while: with
        t.clock += 60                                           # nobody in the loop that is said, not a halt
        t.hub.cycle(now=t.clock)
        self.assertEqual(t.ws.state()["status"], "running")
        self.assertEqual(len(t.events("unclaimed")), 3)         # once for each prover's task
        t.hub.cycle(now=t.clock)
        self.assertEqual(len(t.events("unclaimed")), 3)
        t.hub.ws.cfg["team"]["unclaimed_halt_hours"] = 48
        a, b = t.nodes["alice"], t.nodes["bob"]
        task = a.next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json")       # alice does the work but never submits
        issued = t.ws.state()["issued"][task["id"]]
        t.clock += 95 * 60                                      # past the 90-minute lease, inside the round's time
        t.hub.cycle(now=t.clock)
        rec = t.ws.state()["tasks"][task["id"]]
        self.assertEqual((rec["state"], rec["expiries"], rec["node"]), ("open", 1, None))
        self.assertEqual(t.ws.state()["issued"][task["id"]], issued)            # expiry is not a failed attempt
        t.clock += 10                                           # the wait before a task whose lease ran out is
        got = b.next(1)["tasks"][0]                             # handed out again
        self.assertEqual(got["id"], task["id"])
        late = a.submit(task["id"])
        self.assertFalse(late["ok"])
        self.assertIn("not leased to alice", late["error"])
        fake_agent.act(got["prompt_file"][:-3] + ".json")
        self.assertTrue(b.submit(got["id"])["ok"])
        self.assertEqual(t.play()["status"], "done")

    def test_a_finished_draft_is_verified_while_slower_provers_are_still_writing(self):
        t = self.team(rounds=1)
        t.play(until=lambda v: v["phase"] == "prove")
        alice, bob, carol = (t.nodes[n] for n in ("alice", "bob", "carol"))
        held = {n.cfg["name"]: n.next(1)["tasks"][0] for n in (alice, bob, carol)}     # one prover each
        fake_agent.act(held["alice"]["prompt_file"][:-3] + ".json")
        self.assertTrue(alice.submit(held["alice"]["id"])["ok"])
        v = t.hub.cycle(now=t.clock)
        slot = held["alice"]["id"].rsplit(".", 1)[1]
        self.assertEqual(v["phase"], "prove")                   # the round is still waiting for two drafts,
        self.assertTrue(t.ws.p("rounds", "R001", slot, "gate.json").exists())           # but this one is scored
        check = [x for x in bob.next(2)["tasks"] if x["role"] == "verifier"]            # and bob can check it now
        self.assertEqual([x["id"] for x in check], [f"R001.verify.{slot}"])
        fake_agent.act(check[0]["prompt_file"][:-3] + ".json")
        self.assertTrue(bob.submit(check[0]["id"])["ok"])
        self.assertEqual(t.hub.cycle(now=t.clock)["phase"], "prove")
        for name in ("bob", "carol"):
            fake_agent.act(held[name]["prompt_file"][:-3] + ".json")
            self.assertTrue(t.nodes[name].submit(held[name]["id"])["ok"])
        self.assertEqual(t.play()["status"], "done")
        order = [(e["event"], e.get("task")) for e in t.ws.read_jsonl(t.ws.p("events.jsonl"))]
        self.assertLess(order.index(("submitted", f"R001.verify.{slot}")),
                        order.index(("submitted", held["carol"]["id"])))
        self.assertEqual(len([e for e in t.ws.record() if e["status"] == "accepted"]), 3)

    def test_a_round_stops_waiting_for_a_prover_who_never_delivers(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.play(until=lambda v: v["phase"] == "prove")
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        gone = bob.next(1)["tasks"][0]                          # bob takes a slot and is never heard from again
        for _ in range(2):
            task = alice.next(1)["tasks"][0]
            fake_agent.act(task["prompt_file"][:-3] + ".json")
            self.assertTrue(alice.submit(task["id"])["ok"])
        t.clock += 100 * 60                                     # the lease has run out once; the round still waits
        self.assertEqual(t.hub.cycle(now=t.clock)["phase"], "prove")
        t.clock += 40 * 60                                      # three times the 45 minutes a draft should take
        v = t.hub.cycle(now=t.clock)
        self.assertNotEqual(v["phase"], "prove")                # it goes on with the two drafts it has
        self.assertIn(gone["id"], t.ws.state()["failed"])
        self.assertFalse(bob.submit(gone["id"]).get("ok", False) if gone["id"] in bob.cfg["leases"] else False)
        self.assertEqual(t.play(tick=31 * 60)["status"], "done")
        status = {e["slot"]: e["status"] for e in t.ws.record()}
        self.assertEqual(status[gone["id"].rsplit(".", 1)[1]], "no_draft")
        self.assertEqual(sorted(status.values()), ["accepted", "accepted", "no_draft"])

    def test_a_round_and_the_board_share_one_table_and_one_way_of_working(self):
        from hamstercule import board
        t = self.team(names=("alice", "bob"), rounds=1)
        with t.ws.lock():
            bst = board.load(t.ws)
            item = board.post(t.ws, bst, "what does score.py measure?", kind="research", now=t.clock)
            board.save(t.ws, bst)
        t.hub.cycle(now=t.clock)
        table = t.ws.tasks()
        self.assertEqual(sorted(table), ["R001.survey.L001", "R001.survey.L002", f"{item}.do"])   # one table
        self.assertEqual(t.ws.state()["tasks"], board.load(t.ws)["tasks"])                          # seen from both
        self.assertNotIn("tasks", json.loads(t.ws.p("state.json").read_text()))                     # stored once
        self.assertEqual({"item" in r for r in table.values()}, {True, False})         # the board's and the round's
        listing = board.text(t.ws, board.load(t.ws))
        self.assertIn(f"{item} [open] what does score.py measure?", listing)
        self.assertIn("R001 [round, phase survey] 0 of the 2 tasks issued so far are done", listing)   # a round is on the board
        self.assertIn("R001.survey.L001 [open] reviewer", listing)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        other, = bob.next(3)["tasks"]                                  # the first to ask takes one review and leaves
        self.assertEqual(other["id"], "R001.survey.L001")              # the rest to alice, who is idle;
        got = [x["id"] for x in alice.next(3)["tasks"]]                # her one request takes work of both kinds
        self.assertEqual(sorted(got), ["R001.survey.L002", f"{item}.do"])
        fake_agent.act(other["prompt_file"][:-3] + ".json")
        self.assertTrue(bob.submit(other["id"])["ok"])
        self.assertIn(f"{item} [working] what does score.py measure? (held by alice)", board.text(t.ws, board.load(t.ws)))
        heard = {e["task"] for e in bob.events(key="fresh", start=0) if e["event"] == "task_open"}
        self.assertTrue(set(table) <= heard)                           # and one stream announces both
        for tid in got:
            fake_agent.act(str(alice.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
            self.assertTrue(alice.submit(tid)["ok"], tid)
        self.assertEqual(t.play()["status"], "done")                   # the round runs to its end,
        for _ in range(6):                                             # and a finished round does not stop the board
            for n in (alice, bob):
                for task in n.next(1)["tasks"]:
                    fake_agent.act(task["prompt_file"][:-3] + ".json")
                    self.assertTrue(n.submit(task["id"])["ok"])
            t.hub.cycle(now=t.clock)
        st = board.load(t.ws)
        self.assertEqual(st["items"][item]["state"], "completed")      # the board task was kept as handed in,
        self.assertEqual(st["tasks"], {})                              # and the table is empty again
        entry = library.get(t.ws, st["items"][item]["finding"])       # the accepted answer is now something the run knows
        self.assertEqual((entry["kind"], entry["by"], entry["links"]), ("finding", "alice", [item]))
        self.assertIn(f"Answer to {item}.", entry["summary"])
        self.assertEqual(library.recall(t.ws, "filler text standing")[0]["id"], entry["id"])
        self.assertIn(f"- {entry['id']} ", t.ws.p("library", "INDEX.md").read_text())
        shown = subprocess.run([str(HERE.parent / "bin" / "ham"), "-C", str(t.ws.root), "task", "show", item],
                               capture_output=True, text=True).stdout
        self.assertIn(f"answer by alice, kept in the library as {entry['id']}: .hamstercule/board/{item}/report.md", shown)
        self.assertIn("  This is filler text standing in", shown)
        from hamstercule import metrics
        handed = {o: c.get("tasks_handed_in", 0) for o, c in metrics.compute(t.ws)["owners"].items()}
        self.assertEqual(sum(handed.values()), len(t.events("submitted")))      # every task counts, of either kind
        self.assertTrue(all(handed.values()))
        self.assertTrue(t.events("scored"))                            # each candidate's score is in the log

    def test_a_draft_that_changed_the_code_comes_with_a_checkout_for_whoever_reads_it(self):
        t = self.team(rounds=2)
        sc = {"code": {"R001.P1": {"tools/helper.py": "print('made by P1')\n"},
                       "R001.P2": {"tools/helper.py": "print('made by P2')\n"}}}
        seen = {}
        while "R002.plan" not in seen:                                  # on, until somebody plans the second round
            t.hub.cycle(now=t.clock)
            for n in t.nodes.values():
                for x in n.next(1)["tasks"]:
                    seen[x["id"]] = (Path(x["worktree"]), Path(x["prompt_file"]).read_text())
                    if x["id"] == "R002.plan":          # the planner reads every draft, and starts from one commit:
                        wt = seen[x["id"]][0]           # the code line, which by now has the champion's code
                        self.assertEqual(t.ws.state()["champion"]["source"], "R001/P1")
                        self.assertIn("made by P1", (wt / "tools/helper.py").read_text())
                        index = json.loads((wt / ".hamstercule/trees/index.json").read_text())
                        self.assertEqual(sorted(index), ["R001-P2"])    # so the other draft that changed code has a tree
                        self.assertIn("made by P2", (wt / ".hamstercule/trees/R001-P2/tools/helper.py").read_text())
                        self.assertTrue((wt / ".hamstercule/trees/R001-P2/.hamstercule/config.toml").exists())   # where `ham` works
                    fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(n.submit(x["id"])["ok"], x["id"])
        prompt = seen["R002.plan"][1]
        self.assertIn("## Code that is not in your worktree", prompt)
        self.assertIn("- R001/P2: `tools/helper.py` (added). Its tree: `.hamstercule/trees/R001-P2`", prompt)
        self.assertIn("It is not missing", prompt)
        self.assertNotIn("Code that is not in your worktree", seen["R001.verify.P2"][1])     # a verifier starts from its draft
        self.assertEqual(t.play(sc)["status"], "done")
        for m in t.nodes.values():                                      # and nothing of it is left behind
            self.assertEqual(len(sh(m.proj, "worktree", "list").splitlines()), 1, m.cfg["name"])
        t.hub.cycle(now=t.clock)
        drafts = lambda repo: {r.rsplit("/", 1)[1] for r in sh(repo, "for-each-ref", "--format=%(refname)",
                                                               "refs/heads/ham/draft/").split()}
        kept = {f"R{e['round']:03d}-{e['slot']}" for e in t.ws.record() if e["status"] in ("accepted", "scored")}
        self.assertEqual(drafts(t.ws.root), kept)                       # what was accepted or can be built on stays
        self.assertEqual(drafts(t.remote), drafts(t.ws.root))
        for m in t.nodes.values():                                      # a node's next hand-in clears its old refs
            t.hub.fetch_from(t.hub.team(), m.cfg["name"])
        self.assertEqual(sh(t.ws.root, "for-each-ref", "--format=%(refname)", "refs/ham/in/"), "")

    def test_the_reports_audit_goes_to_someone_who_did_not_write_it(self):
        t = self.team(rounds=1)
        self.assertEqual(t.play()["status"], "done")
        took = {e["task"]: e["node"] for e in t.events("leased")}
        self.assertNotIn("F.compare", took)                             # the last evaluation chose: nobody compares
        self.assertNotEqual(took["F.write"], took["F.audit"])
        final = [e["source"] for e in t.events("scored") if e.get("final")]
        self.assertEqual(sorted(final), ["R001/P1", "R001/P2", "R001/P3"])

    def test_the_hub_log_says_what_happened_and_how_it_ended(self):
        from hamstercule import board, render
        from hamstercule.hub import log_line
        t = self.team(names=("alice",), rounds=1)
        with t.ws.lock():
            bst = board.load(t.ws)
            board.post(t.ws, bst, "a question", kind="research", now=t.clock)
            board.save(t.ws, bst)
        self.assertEqual(t.play()["status"], "done")
        st = t.ws.state()
        self.assertIsNone(render.outcome(t.ws, {**st, "status": "running"}))
        self.assertTrue(render.outcome(t.ws, st).startswith("Finished (round budget (1) used). Result selected"))
        self.assertIn(render.outcome(t.ws, st), render.status_text(t.ws, st))
        lines = [x for x in map(log_line, t.ws.read_jsonl(t.ws.p("events.jsonl"))) if x]
        said = "\n".join(x.split(" ", 1)[1] for x in lines)            # each line starts with the time of day
        for want in ("R001.plan taken by alice", "R001.plan handed in by alice", "round 1: prove",
                     "new champion: R001/P1 at ", "ledger E001 (", "round 1 closed, improved",
                     "rounds finished: round budget (1) used"):
            self.assertIn(want, said)
        self.assertNotIn("task_open", said)                             # what is only noise in a service log is left out

    def test_the_champions_code_and_the_boards_work_are_one_line_of_code(self):
        from hamstercule import board
        t = self.team(rounds=4)
        with t.ws.lock():
            bst = board.load(t.ws)
            item = board.post(t.ws, bst, "add a notes file", now=t.clock)
            board.save(t.ws, bst)
        sc = {"code": {"R001.P1": {"tools/helper.py": "print('made by P1')\n"}}}
        t.play(sc, until=lambda v: v["round"] >= 2 and board.load(t.ws)["items"][item]["state"] == "completed",
               tick=1)                                                  # the clock moves: tasks are taken oldest first
        files = sh(t.ws.root, "ls-tree", "-r", "--name-only", "ham/main").split()
        self.assertIn(f"notes/{item}.txt", files)                       # what the board landed
        self.assertIn("tools/helper.py", files)                         # and the code of the round's champion
        landed, = t.events("champion_landed")
        self.assertEqual(landed["source"], "R001/P1")
        self.assertEqual(sh(t.remote, "rev-parse", "ham/main"), sh(t.ws.root, "rev-parse", "ham/main"))
        x = None
        while x is None:
            t.hub.cycle(now=t.clock)
            for n in t.nodes.values():
                for y in n.next(1)["tasks"]:
                    if y["role"] == "prover":
                        x = y
                        break
                    fake_agent.act(y["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(n.submit(y["id"])["ok"], y["id"])
                if x:
                    break
        wt = Path(x["worktree"])                                        # the next round's prover starts from both
        self.assertTrue((wt / "tools/helper.py").exists() and (wt / f"notes/{item}.txt").exists())

    def test_a_champion_that_conflicts_with_the_branch_becomes_a_task_to_merge_it(self):
        from hamstercule import board
        t = self.team(rounds=1)
        t.play(until=lambda v: v["phase"] == "prove")
        provers = [(n, x) for n in t.nodes.values() for x in n.next(1)["tasks"]]    # each starts from the branch as it is
        self.assertEqual({x["role"] for _, x in provers}, {"prover"})
        with t.ws.lock():                                               # and meanwhile the board lands a file
            bst = board.load(t.ws)                                      # the champion is about to add as well
            board.post(t.ws, bst, "add a helper", now=t.clock)
            board.save(t.ws, bst)
        t.add("dave")
        sc = {"worker": {"T001": {"write": {"tools/helper.py": "the board's version\n"}},
                         "T002": {"write": {"tools/helper.py": "both, merged by hand\n"}}},
              "code": {"R001.P1": {"tools/helper.py": "the champion's version\n"}}}
        t.hub.cycle(now=t.clock)
        x, = t.nodes["dave"].next(1)["tasks"]
        fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
        self.assertTrue(t.nodes["dave"].submit(x["id"])["ok"])
        t.hub.cycle(now=t.clock)
        self.assertEqual(sh(t.ws.root, "show", "ham/main:tools/helper.py"), "the board's version")
        for n, x in provers:
            fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
            self.assertTrue(n.submit(x["id"])["ok"])
        for _ in range(40):                                             # on, until the champion is known
            t.hub.cycle(now=t.clock)
            if t.ws.state().get("champion_unmerged"):
                break
            for n in t.nodes.values():
                for x in n.next(1)["tasks"]:
                    fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(n.submit(x["id"])["ok"])
        st = t.ws.state()
        waiting = st["champion_unmerged"]
        self.assertEqual((st["champion"]["source"], waiting["item"], waiting["files"]), ("R001/P1", "T002", ["tools/helper.py"]))
        d = board.descriptor(t.ws, "T002")
        self.assertEqual((d["posted_by"], d["kind"]), ("hub", "do"))
        self.assertIn("conflicts with what has landed on the integration branch since: tools/helper.py", d["body"])
        self.assertEqual(sh(t.ws.root, "show", "ham/main:tools/helper.py"), "the board's version")      # nothing forced
        start = lambda: t.hub.base(hubmod.Turn(t.hub), {"role": "auditor"})     # where a round's task would start
        self.assertEqual(start(), sh(t.ws.root, "rev-parse", "ham/champion"))   # on its champion, in the meantime
        self.assertEqual(t.play(sc)["status"], "done")
        for _ in range(8):                                              # the board outlives the round
            t.hub.cycle(now=t.clock)
            for n in t.nodes.values():
                for x in n.next(1)["tasks"]:
                    fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(n.submit(x["id"])["ok"])
        st = t.ws.state()
        self.assertEqual(board.load(t.ws)["items"]["T002"]["state"], "completed")
        self.assertNotIn("champion_unmerged", st)                       # merged by a member
        self.assertEqual(st["main_has"], st["champion"]["commit"])
        self.assertEqual(sh(t.ws.root, "show", "ham/main:tools/helper.py"), "both, merged by hand")
        self.assertEqual(start(), sh(t.ws.root, "rev-parse", "ham/main"))

    def test_a_submission_cannot_reach_outside_what_its_task_may_write(self):
        t = self.team(names=("alice",), rounds=1)
        run = lambda *a, **k: subprocess.run([*test_git(), *a], cwd=t.ws.root, check=True,
                                             capture_output=True, text=True, **k).stdout.strip()
        base = run("rev-parse", "ham/main")
        blob = run("hash-object", "-w", "--stdin", input="x")
        tree = run("mktree", input=f"100644 blob {blob}\tconfig\n")
        for name in ("..", "panel", ".hamstercule"):            # .hamstercule/panel/../config, as only plumbing can make
            tree = run("mktree", input=f"040000 tree {tree}\t{name}\n")
        sha = run("commit-tree", tree, "-p", base, "-m", "crafted")
        errors, take = t.hub.scan(base, sha, set(), [".hamstercule/panel/"], False, "X")
        self.assertEqual(take, [])
        self.assertTrue(any("not a path a submission may carry" in e for e in errors), errors)
        t.play(until=lambda v: v["phase"] == "prove")
        rec = t.ws.state()["tasks"]["R001.prove.P1"]
        self.assertIn(".hamstercule/rounds/R001/P1/gate.json", rec["deny"])
        forged = {".hamstercule/rounds/R001/P1/gate.json": json.dumps({"ok": True, "score": 999.0})}
        self.assertEqual(t.play({"code": {"R001.P1": forged}})["status"], "done")
        self.assertLess(t.ws.state()["champion"]["score"], 0)   # the score is the one the hub measured
        self.assertEqual({e["score"] for e in t.events("scored")} & {999.0}, set())
        blob = run("hash-object", "-w", "--stdin", input="{}")
        tree = run("mktree", input=f"100644 blob {blob}\tgate.json\n")
        for name in ("P1", "R001", "rounds", ".hamstercule"):
            tree = run("mktree", input=f"040000 tree {tree}\t{name}\n")
        sha = run("commit-tree", tree, "-p", base, "-m", "crafted")
        errors, _ = t.hub.scan(base, sha, set(), rec["prefixes"], True, "X", rec["deny"])
        self.assertIn(".hamstercule/rounds/R001/P1/gate.json: outside what X may write", errors)
        reply, = t.hub.handle([{"proto": hubmod.PROTO, "node": "alice", "seq": 900, "type": "submit",
                                "body": {"task": "x", "sha": "refs/heads/main", "lease": "y"}}], now=t.clock)
        self.assertFalse(reply["ok"])                           # and never by a name that can be moved later

    def test_what_members_send_is_never_used_as_a_path(self):
        t = self.team(names=("alice",), rounds=1)
        alice = t.nodes["alice"]
        for bad in ("../local/tokens", "/etc/hostname", "K1/../x", ""):
            with self.assertRaises(HamError):
                library.get(t.ws, bad)
        self.assertEqual(library.plain_name("../../.git/config"), "config")
        with self.assertRaises(HamError):
            library.plain_name("..")
        sha = library.put_blob(t.ws, b"data")
        reply = alice.send("share", {"kind": "note", "title": "n", "summary": "s", "attachments": [
            {"name": "../../../.git/config", "sha256": sha, "bytes": 4}]})
        entry = alice.read(reply["id"], fetch=True)
        self.assertEqual(entry["attachments"][0]["name"], "config")
        self.assertEqual(Path(entry["attachments"][0]["saved"]), alice.dir / "library" / reply["id"] / "config")
        self.assertNotEqual((alice.proj / ".git" / "config").read_bytes(), b"data")

    def test_an_attachment_that_cannot_be_saved_does_not_keep_an_entry_from_being_read(self):
        t = self.team(names=("alice",), rounds=1)
        alice = t.nodes["alice"]
        files = [{"name": n, "sha256": library.put_blob(t.ws, n.encode()), "bytes": 5} for n in ("a.txt", "b.txt")]
        eid = alice.send("share", {"kind": "note", "title": "n", "summary": "s", "text": "the full text",
                                   "attachments": files})["id"]

        def read():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["-C", str(alice.proj), "read", eid]), 0)
            self.assertIn("the full text", out.getvalue())
            return out.getvalue()

        folder = alice.dir / "library" / eid
        mkdir = Path.mkdir

        def readonly(path, *args, **kw):
            if alice.dir / "library" in (path, *path.parents):
                raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))
            return mkdir(path, *args, **kw)

        with unittest.mock.patch.object(Path, "mkdir", readonly):                   # as in an agent's sandbox
            said = read()
        for n in ("a.txt", "b.txt"):
            self.assertRegex(said, rf"attachment: {n} \(5 bytes\), not saved: .*Read-only file system")
        (folder / "a.txt").mkdir(parents=True)                                      # only one cannot be written
        said = read()
        self.assertRegex(said, r"attachment: a.txt \(5 bytes\), not saved: ")
        self.assertIn(f"attachment: b.txt (5 bytes), saved to {folder / 'b.txt'}\n", said)
        (t.ws.p("library") / "blobs" / files[1]["sha256"]).unlink()                 # nor one the hub has lost
        self.assertIn("attachment: b.txt (5 bytes), not saved: hub answered 404", read())

    def test_a_refused_envelope_does_not_block_the_ones_after_it(self):
        t = self.team(names=("alice",), rounds=1)
        alice = t.nodes["alice"]
        with self.assertRaises(nodemod.Refused):
            alice.message("team", "x" * (httpd.MAX_BODY + 10))  # the hub hears it and says no
        self.assertEqual(alice.cfg["outbox"], [])
        self.assertTrue(alice.message("team", "short")["ok"])
        req = urllib.request.Request(t.url + "/v1/envelope", data=b"{}", method="POST",
                                     headers={"Content-Length": "-1", "Authorization": f"Bearer {t.tokens['alice']}"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(e.exception.code, 400)

    def test_who_a_node_is_is_kept_apart_from_what_an_agent_may_write(self):
        t = self.team(names=("alice",), rounds=1)
        alice = t.nodes["alice"]
        who = json.loads((alice.dir / "node.json").read_text())
        self.assertEqual(sorted(who), ["harness", "hub", "name", "push", "remote", "token"])       # written once, at joining
        x, = alice.next(1)["tasks"]
        state = alice.var / "state.json"
        now = json.loads(state.read_text())
        self.assertEqual(list(now["leases"]), [x["id"]])
        now["leases"]["../../evil"] = dict(now["leases"][x["id"]])                      # as an agent could
        now["leases"]["T9.do"] = {**now["leases"][x["id"]], "base": "--upload-pack=touch /tmp/x"}
        state.write_text(json.dumps(now))
        self.assertEqual(list(nodemod.Node(alice.proj).cfg["leases"]), [x["id"]])       # neither is believed
        wt = Path(x["worktree"])
        self.assertTrue(alice.genuine(wt))
        (wt / ".git").unlink()
        (wt / ".git").write_text(f"gitdir: {t.tmp}/elsewhere\n")                        # git pointed somewhere else
        self.assertFalse(alice.genuine(wt))
        with self.assertRaises(HamError):
            alice.submit(x["id"])
        (alice.dir / "node.json").write_text(json.dumps({**who, "remote": "--upload-pack=touch /tmp/x"}))
        with self.assertRaises(HamError):
            nodemod.Node(alice.proj)

    def test_a_command_beside_a_serving_hub_leaves_the_work_to_it(self):
        t = self.team(names=("alice",), rounds=1)
        t.hub.serve_alone()
        other = hubmod.Hub(t.ws.root)                           # what a `ham` command on the hub machine opens
        self.assertTrue(other.served_elsewhere())
        gen = t.hub.gen
        t.ws.event("something")
        self.assertEqual(other.handle([]), [])
        self.assertEqual((other.gen, t.hub.gen), (gen, gen))    # it did not step or publish; the serving hub will
        with self.assertRaises(HamError):
            other.serve_alone()
        t.hub.handle([], now=t.clock)
        self.assertEqual(t.hub.gen, gen + 1)

    def test_a_checker_that_trips_over_an_answer_reports_it_instead_of_stopping_the_hub(self):
        def trips(ws, st, task):
            return [x["id"] for x in {"close": {"id": "K001"}}["close"]]       # a dict where a list was expected
        task = engine.Task("X", "worker", {}, trips)
        problems = task.problems(t_ws := self.team(names=("alice",), rounds=1).ws, {})
        self.assertEqual(len(problems), 1)
        self.assertIn("the output has the wrong shape (TypeError", problems[0])
        st = engine.halt(t_ws, t_ws.state(), "no node has claimed x") or t_ws.state()
        t_ws.save_state({**t_ws.state(), "status": "halted"})
        st = t_ws.state()
        st["tasks"]["R001.survey.L001"]["opened"] = 5
        t_ws.save_state(st)
        engine.resume(t_ws)
        self.assertGreater(t_ws.state()["tasks"]["R001.survey.L001"]["opened"], 5)     # the wait starts again

    def test_envelopes_are_applied_once(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        env = {"proto": hubmod.PROTO, "node": "alice", "seq": 900, "type": "share",
               "body": {"kind": "note", "title": "a", "summary": "b"}}
        first = t.hub.handle([env], now=t.clock)[0]
        again = t.hub.handle([dict(env)], now=t.clock)[0]
        self.assertEqual(first, again)
        self.assertEqual(len(library.entries(t.ws)), 1)
        # two nodes asking in the same breath never get the same task
        wants = [{"proto": hubmod.PROTO, "node": n, "seq": 0, "type": "want", "body": {"n": 2}} for n in ("alice", "bob")]
        ra, rb = t.hub.handle(wants, now=t.clock)
        got = [l["task"] for r in (ra, rb) for l in r["leases"]]
        self.assertEqual(len(got), len(set(got)))
        self.assertEqual(len(got), 2)                                           # round 1 opens with two surveys
        self.assertEqual(t.hub.handle([{"proto": hubmod.PROTO, "node": "mallory", "seq": 1, "type": "want"}])[0]["ok"], False)
        self.assertIn("update", t.hub.handle([{"proto": 99, "node": "alice", "seq": 0, "type": "want"}])[0]["error"])

    def test_a_node_waits_for_an_independent_checker_before_checking_its_own_work(self):
        t = self.team(names=("alice", "bob"), rounds=1)         # bob is on the roster but never turns up
        work = [t.nodes["alice"]]
        t.play(until=lambda v: v["phase"] == "verify", nodes=work)
        n = t.nodes["alice"]
        self.assertEqual(n.next(4)["tasks"], [])                # every check here is of alice's own drafts,
        waiting = {x: r["state"] for x, r in t.ws.state()["tasks"].items()      # bob could still turn up,
                   if r["cap"] == "verify"}                                     # so they wait
        self.assertEqual(set(waiting.values()), {"open"})
        self.assertEqual(len(waiting), 3)
        t.clock += 31 * 60
        t.hub.cycle(now=t.clock)
        ids = {x["id"] for x in n.next(4)["tasks"]}
        self.assertTrue({"R001.verify.P1", "R001.verify.P2"} <= ids)
        self.assertTrue(all(t.ws.state()["tasks"][x]["self_check"] for x in ids))     # and it is on the record
        for tid in sorted(ids):
            fake_agent.act(str(n.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
            self.assertTrue(n.submit(tid)["ok"])
        self.assertEqual(t.play(nodes=work, tick=31 * 60)["status"], "done")

    def test_two_nodes_of_one_owner_are_not_independent_of_each_other(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.add("alice-2", owner="alice")
        self.assertEqual(t.hub.team()["members"]["alice-2"]["owner"], "alice")
        t.play(until=lambda v: v["phase"] == "verify", nodes=[t.nodes["alice"]])        # alice wrote every draft
        self.assertEqual(t.nodes["alice-2"].next(4)["tasks"], [])       # her second machine is still her
        got = {x["id"] for x in t.nodes["bob"].next(8)["tasks"]}
        self.assertTrue({"R001.verify.P1", "R001.verify.P2"} <= got)
        self.assertFalse(any(t.ws.state()["tasks"][x]["self_check"] for x in got))

    def test_tokens_expire_and_can_be_revoked(self):
        t = self.team(names=("alice", "bob"), http=("alice",), rounds=1)
        with unittest.mock.patch("secrets.token_urlsafe", side_effect=["-starts-with-a-dash", "fine-token"]):
            self.assertEqual(t.hub.invite("dana", ["review"]), "fine-token")    # a token is pasted after `--token`
        a = t.nodes["alice"]
        self.assertEqual(a.http("GET", "/v1/status")["members"]["alice"]["owner"], "alice")
        self.assertNotIn(t.tokens["alice"], t.ws.p("local", "tokens.json").read_text())     # only a hash is kept
        t.clock += 31 * 86400
        with self.assertRaises(HamError) as e:
            a.http("GET", "/v1/status")
        self.assertIn("expired", str(e.exception))
        fresh = t.hub.invite("alice", ["plan", "prove", "verify", "review"])                # a new invitation
        a.cfg["token"] = fresh
        self.assertEqual(a.http("GET", "/v1/status")["status"], "running")
        self.assertEqual(t.hub.revoke("alice"), 1)
        with self.assertRaises(HamError):
            a.http("GET", "/v1/status")

    def test_an_idle_http_node_publishes_nothing(self):
        t = self.team(names=("alice", "bob"), http=("alice",), rounds=1)
        a = t.nodes["alice"]
        a.next(1)                                               # takes the plan
        before = sh(t.remote, "rev-parse", "ham/state")
        for _ in range(3):
            a.next(1)                                           # asking again while holding it changes nothing
            self.assertEqual(a.send("ping", {})["status"], "running")
        self.assertEqual(sh(t.remote, "rev-parse", "ham/state"), before)
        self.assertNotIn("outbox", sh(t.remote, "ls-tree", "-r", "--name-only", "ham/state"))
        self.assertNotIn("last_seen", sh(t.remote, "show", "ham/state:.hamstercule/team.json"))

    def test_two_processes_of_one_node_never_share_a_sequence_number(self):
        t = self.team(names=("alice", "bob"), http=("alice",), rounds=1)
        proj, replies = t.nodes["alice"].proj, []

        def chatter():
            n = nodemod.Node(proj)                              # its own copy of node.json, as a process has
            for i in range(8):
                replies.append(n.share("note", f"note {i}", summary="said once")["id"])
        threads = [threading.Thread(target=chatter) for _ in range(3)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(len(set(replies)), 24)                 # a reused number would get an earlier idea's reply
        self.assertEqual(len(library.entries(t.ws)), 24)
        self.assertEqual(json.loads((proj / ".ham-node" / "var" / "state.json").read_text())["seq"],
                         nodemod.Node(proj).cfg["seq"])

    def test_idle_nodes_do_not_wake_each_other(self):
        names = ("a", "b", "c", "d")
        t = self.team(names=names, http=names, rounds=1)
        for n in t.nodes.values():
            for task in n.next(1)["tasks"]:
                n.release(task["id"])                           # nobody holds anything
        t.ws.p("state.json").write_text(t.ws.p("state.json").read_text())
        st = t.ws.state()
        for r in st["tasks"].values():
            r["cap"] = "nobody"                                 # and nothing is open to anyone
        t.ws.save_state(st)
        calls, real = [], t.hub.handle

        def counting(*a, **k):
            calls.append(1)
            return real(*a, **k)
        t.hub.handle = counting
        threads = [threading.Thread(target=n.next, args=(1, 4)) for n in t.nodes.values()]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertLessEqual(len(calls), len(names) + 2)        # one ask each, then they wait in silence

    def test_a_node_that_joins_again_from_a_fresh_clone_is_heard(self):
        t = self.team(names=("alice", "bob"), http=("alice",), rounds=1)
        a = t.nodes["alice"]
        for i in range(5):
            a.share("note", f"note {i}", summary="said once")
        sh(t.tmp, "clone", "-q", str(t.remote), str(t.tmp / "alice2"))
        again, reply = nodemod.join(t.tmp / "alice2", "alice", hub=a.cfg["hub"], token=t.tokens["alice"])
        self.assertTrue(reply["qualified"])
        self.assertGreaterEqual(again.cfg["seq"], 6)            # it carries on after the old clone's numbers
        self.assertEqual(again.share("note", "after re-joining", summary="still heard")["id"], "K006")

    def test_a_rounds_parallel_tasks_are_spread_over_the_owners_who_are_around(self):
        t = self.team(rounds=1)
        alice, bob, carol = (t.nodes[n] for n in ("alice", "bob", "carol"))
        t.play(until=lambda v: v["phase"] == "prove", nodes=[carol])    # three drafts to write
        for n in (alice, bob):
            n.next(1)                                                   # the others are around, with nothing to do yet
        t.hub.cycle(now=t.clock)
        self.assertEqual(len(alice.next(3)["tasks"]), 1)                # the first to ask does not take all three:
        self.assertEqual(len(bob.next(3)["tasks"]), 1)                  # one draft each, three owners, three views
        self.assertEqual(len(carol.next(3)["tasks"]), 1)

    def test_a_twin_nobody_else_comes_for_is_not_held_back_for_long(self):
        t = self.team(names=("dora", "erin"), rounds=1)
        dora = t.nodes["dora"]
        t.play(until=lambda v: v["phase"] == "prove", nodes=[dora])     # erin is around and takes nothing
        self.assertEqual(len(dora.next(3)["tasks"]), 1)                 # the other drafts are left for erin,
        t.clock += 16
        self.assertEqual(len(dora.next(3)["tasks"]), 3)                 # for a quarter of a minute, no longer

    def test_spare_slots_fill_without_taking_the_idle_nodes_share(self):
        from test_board import board_project
        t = self.team(make=board_project)
        with t.ws.lock():
            st = board.load(t.ws)
            for i in range(5):
                board.post(t.ws, st, f"change {i}", now=t.clock)
            board.save(t.ws, st)
        def want(node):
            return t.hub.handle([{"proto": hubmod.PROTO, "node": node, "seq": 0, "type": "want",
                                  "body": {"n": 8}}], now=t.clock)[0]["leases"]
        self.assertEqual(len(want("alice")), 3)
        self.assertEqual(len(want("bob")), 1)
        self.assertEqual(len(want("carol")), 1)

    def test_one_owner_cannot_corner_the_tasks(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.add("alice-2", owner="alice")
        st = t.ws.state()
        st["tasks"] = {f"X{i}": {**st["tasks"]["R001.survey.L001"], "state": "open", "node": None} for i in range(12)}
        t.ws.save_state(st)
        held = lambda: sum(1 for r in t.ws.state()["tasks"].values() if r["state"] == "leased")
        t.clock += t.hub.cfg("spread_seconds") + 1              # past the moment the tasks wait for bob, who is idle
        t.hub.handle([{"proto": hubmod.PROTO, "node": "alice", "seq": 0, "type": "want", "body": {"n": 8}}], now=t.clock)
        self.assertEqual(held(), 4)                             # team.max_leases, whatever she asks for
        t.hub.handle([{"proto": hubmod.PROTO, "node": "alice-2", "seq": 0, "type": "want", "body": {"n": 8}}], now=t.clock)
        self.assertEqual(held(), 4)                             # her second machine is the same owner
        t.hub.handle([{"proto": hubmod.PROTO, "node": "bob", "seq": 0, "type": "want", "body": {"n": 2}}], now=t.clock)
        self.assertEqual(held(), 6)

    def test_a_lone_node_is_not_made_to_wait_for_nobody(self):
        t = self.team(names=("alice",), rounds=1)
        self.assertEqual(t.play()["status"], "done")            # the clock never moves: no fallback was needed
        self.assertEqual({e["node"] for e in t.ws.record()}, {"alice"})
        self.assertEqual({e["independent"] for e in t.ws.ledger()}, {0})       # and the ledger says nobody else looked
        self.assertIn("treat it as a lead until someone else has checked it", t.ws.p("ledger.md").read_text())

    def test_a_node_whose_data_differs_is_not_given_work(self):
        t = self.team(names=("alice",), rounds=1)
        reply = t.add("eve", spoil=lambda proj: (proj / "target.json").write_text("[0.0, 0.0, 0.0]"))
        self.assertEqual((reply["qualified"], reply["mismatched"]), (False, ["target.json"]))
        got = t.nodes["eve"].next(1)
        self.assertEqual(got["tasks"], [])
        self.assertIn("not qualified", got["reason"])
        viewer = t.add("dan", roles=("review",))
        self.assertTrue(viewer["qualified"])
        t.play(until=lambda v: v["phase"] == "prove")
        self.assertEqual(t.nodes["dan"].next(3)["tasks"], [])   # a reviewer is never handed a prover's task

    def test_a_restarted_hub_carries_on(self):
        t = self.team(names=("alice", "bob"), rounds=1)
        t.play(until=lambda v: v["phase"] == "verify")
        t.hub = hubmod.Hub(t.ws.root)                           # a new process would see exactly this
        t.hub.clock = lambda: t.clock
        self.assertEqual(t.play()["status"], "done")
        ham = [str(HERE.parent / "bin" / "ham"), "-C", str(t.ws.root)]
        self.assertIn("done", subprocess.run([*ham, "status"], capture_output=True, text=True).stdout)


    def test_a_draft_a_later_prover_builds_on_keeps_its_ref_and_comes_with_its_tree(self):
        t = self.team(spread=1)                                 # one family is enough here: round 2 deepens
        sc = {"prover": {"R001.P1": "better", "R001.P3": "liar"}, "slots": 3,
              "code": {"R001.P2": {"tools/p2.py": "print('made by P2')\n"}}}
        prompts = {}
        while not {"R002.prove.P1", "R002.prove.P2"} <= set(prompts):   # on, until both of them have been written
            t.hub.cycle(now=t.clock)
            for n in t.nodes.values():
                for x in n.next(1)["tasks"]:
                    prompts[x["id"]] = Path(x["prompt_file"]).read_text()
                    if x["id"] == "R002.prove.P2":
                        wt = Path(x["worktree"])
                        self.assertTrue((wt / ".hamstercule/trees/R001-P2/tools/p2.py").exists())   # what it builds on, as a tree
                        self.assertFalse((wt / "tools/p2.py").exists())     # its worktree is the one line of code
                    fake_agent.act(x["prompt_file"][:-3] + ".json", sc)
                    self.assertTrue(n.submit(x["id"])["ok"], x["id"])
        slots = t.ws.read_json(t.ws.p("rounds", "R002", "slots.json"))
        self.assertEqual([(s["mode"], s["base"]) for s in slots], [("refine", "R001/P1"), ("refine", "R001/P2"), ("explore", None)])
        self.assertIn("This slot **builds on** the result below", prompts["R002.prove.P2"])
        self.assertIn("- R001/P2: `tools/p2.py` (added). Its tree: `.hamstercule/trees/R001-P2`", prompts["R002.prove.P2"])
        self.assertNotIn(".hamstercule/trees/", prompts["R002.prove.P1"])   # the champion's code is its worktree's own
        self.assertEqual({e["slot"]: e["status"] for e in t.ws.record() if e["round"] == 1},
                         {"P1": "accepted", "P2": "accepted", "P3": "rejected"})
        drafts = lambda repo: {r.rsplit("/", 1)[1] for r in sh(repo, "for-each-ref", "--format=%(refname)",
                                                               "refs/heads/ham/draft/").split() if "R001" in r}
        self.assertEqual(drafts(t.ws.root), {"R001-P1", "R001-P2"})     # P3 lied about its score, which is fatal:
        self.assertEqual(drafts(t.remote), {"R001-P1", "R001-P2"})      # its draft went when the round closed
        t.play(sc, until=lambda v: v["round"] >= 3)
        e = next(e for e in t.ws.record() if (e["round"], e["slot"]) == (2, "P2"))
        self.assertEqual((e["mode"], e["parent"], e["status"]), ("refine", "R001/P2", "scored"))
        self.assertAlmostEqual(e["gate_score"], -9.5 * 0.25)            # built on P2's candidate, not the champion's
        self.assertNotIn("R002.verify.P2", t.ws.state()["issued"])      # it did not beat the champion: nobody verified it

    def test_a_plan_asks_the_board_for_work_and_the_rounds_read_what_it_found(self):
        from hamstercule import board
        t = self.team(rounds=4)
        want = [{"title": "Plot the score along the line to the target", "body": "A note with the numbers.",
                 "kind": "research", "direction": "D1"}]
        done = lambda: [(i, x) for i, x in board.load(t.ws)["items"].items() if x.get("direction") == "D1" and x["state"] == "completed"]
        v = t.play({"plan": {"R002": {"build": want}}}, tick=1)         # the clock moves: both kinds of work get their turn
        self.assertEqual(v["status"], "done")
        (item_id, item), = done()                                       # asked once, posted once, done beside the rounds
        d = board.descriptor(t.ws, item_id)
        self.assertEqual((d["title"], d["kind"], item["round"]), (want[0]["title"], "research", "R002"))
        self.assertIn("Asked for by the plan of round R002, for direction D1.", d["body"])
        self.assertIn(d["posted_by"], t.nodes)                          # the planner's proposal, within its owner's quota
        later = [t.ws.p("rounds", f"R{r:03d}", "digest.md").read_text() for r in (3, 4)]
        self.assertTrue(any(f"- Board {item_id} [completed] Plot the score along the line to the target" in x for x in later))
        prompts = [p.read_text() for p in t.ws.p("prompts").glob("R00[34].prove.P*.md")]
        self.assertTrue(any("The task board has worked for this direction" in x and item_id in x for x in prompts))

    def test_a_check_goes_to_another_family_of_model_when_one_is_around(self):
        t = self.team(rounds=1)
        alice, bob, carol = (t.nodes[n] for n in ("alice", "bob", "carol"))
        team = t.hub.team()
        self.assertEqual({m["family"] for m in team["members"].values()}, {"claude"})  # what a node says of itself
        team["members"]["carol"]["family"] = "other"
        t.hub.save_team(team)
        t.play(until=lambda v: v["phase"] == "verify", nodes=[alice])   # alice wrote every draft, on a claude model
        carol.next(1)                                                   # carol is around
        t.hub.cycle(now=t.clock)
        self.assertEqual(bob.next(4)["tasks"], [])                      # bob runs the same family as the drafts:
        self.assertEqual(len(carol.next(1)["tasks"]), 1)                # the checks are left to carol, for a moment
        t.clock += 16
        self.assertGreaterEqual(len(bob.next(4)["tasks"]), 2)           # no longer: nobody waits for a family
        for n in (bob, carol):
            for tid in list(n.cfg["leases"]):
                fake_agent.act(str(n.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
                self.assertTrue(n.submit(tid)["ok"], tid)
        self.assertEqual(t.play()["status"], "done")
        led = t.ws.ledger()
        self.assertTrue(all(e["independent"] >= 1 for e in led))        # nobody checked their own work here
        self.assertTrue(any("other" in e["families"] for e in led))
        self.assertIn("Independent checkers it passed: ", t.ws.p("ledger.md").read_text())


class Worktrees(unittest.TestCase):
    def test_a_worktree_at_an_older_base_or_gone_from_disk_is_made_again(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        proj = tmp / "proj"
        proj.mkdir()
        sh(proj, "init", "-q")
        (proj / "a.txt").write_text("v1\n")
        sh(proj, "add", ".")
        sh(proj, "commit", "-qm", "b1")
        b1 = sh(proj, "rev-parse", "HEAD")
        (proj / "a.txt").write_text("v2, landed by someone else\n")
        sh(proj, "commit", "-qam", "b2")
        b2 = sh(proj, "rev-parse", "HEAD")
        n = nodemod.Node.__new__(nodemod.Node)
        n.proj = proj.resolve()
        wt = n.proj / ".ham-node" / "wt" / "T1"
        n.worktree(wt, b1, [])                      # a lease that lapsed
        (wt / "left.txt").write_text("from the first lease\n")
        n.worktree(wt, b2, [])                      # the same task, leased again from a newer base
        self.assertEqual((sh(wt, "rev-parse", "HEAD"), (wt / "a.txt").read_text()), (b2, "v2, landed by someone else\n"))
        self.assertFalse((wt / "left.txt").exists())
        shutil.rmtree(wt)                           # gone from disk, still registered with git
        n.worktree(wt, b2, [])
        self.assertTrue(n.genuine(wt))
        outside = tmp / "outside"                   # a link an agent left where a draft's checkout goes
        outside.mkdir()
        (outside / "keep").write_text("x")
        (wt / ".hamstercule" / "trees").mkdir(parents=True)
        (wt / ".hamstercule" / "trees" / "R001-P1").symlink_to(outside)
        n.discard(wt)
        self.assertFalse(wt.exists())
        self.assertTrue((outside / "keep").exists())


class OneMachine(unittest.TestCase):
    def test_one_command_serves_a_run_and_works_it_with_local_agents(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "proj"
        root.mkdir()
        sh(root, "init", "-q")
        ws = make_repo(root, rounds=1, wrap="sh -c {cmd}", claude=f"{sys.executable} {HERE / 'fake_agent.py'}", args=[])
        sh(root, "add", "-A")
        sh(root, "commit", "-qm", "project")
        exe = str(HERE.parent / "bin" / "ham")
        p = subprocess.run([exe, "-C", str(root), "up", "--agents", "2", "--until-done", "--no-sandbox"], capture_output=True, text=True, timeout=400)
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-3000:])
        self.assertIn("node in ", p.stdout)
        self.assertIn("toy: done", p.stdout)
        st = ws.state()
        self.assertEqual(st["status"], "done")
        self.assertGreater(st["champion"]["score"], st["baseline"])
        self.assertEqual(list(ws.team()["members"]), ["local"])         # the same hub and leases as a shared run,
        self.assertEqual({e["node"] for e in ws.record()}, {"local"})   # with one member
        self.assertTrue(all(e["verifier"]["self_check"] for e in ws.ledger() if e.get("verifier")))    # and it says so
        self.assertEqual(sh(root, "status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude).hamstercule"), "")
        again = subprocess.run([exe, "-C", str(root), "status"], capture_output=True, text=True)
        self.assertIn("member local", again.stdout)


    def test_an_existing_project_is_adopted_and_its_first_work_found_and_done(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "calc"
        (root / "tests").mkdir(parents=True)
        sh(root, "init", "-q")
        (root / "README.md").write_text("# calc\n\nA tiny calculator that adds numbers and will one day multiply.\n")
        (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (root / "tests" / "test_calc.py").write_text("import unittest\nimport calc\n\nclass T(unittest.TestCase):\n"
                                                     "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n")
        sh(root, "add", "-A")
        sh(root, "commit", "-qm", "project")
        mine = f"{sys.executable} {HERE / 'fake_agent.py'} -p {{prompt}}"
        p = subprocess.run([str(HERE.parent / "bin" / "ham"), "-C", str(root), "adopt", "--until-done", "--no-sandbox", "--agent-cmd", mine],
                           capture_output=True, text=True, timeout=400)
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-3000:])
        self.assertIn("check `tests`: python3 -m unittest discover -q -s tests", p.stdout)
        ws = Workspace(root)
        st = board.load(ws)
        done = {board.descriptor(ws, i)["title"]: x["state"] for i, x in st["items"].items()}
        # The intake reads the project and hands in its overview; its tasks are left out, and R&D loop 1 decides
        # the first work, from a brainstorm whose text carries that overview.
        for title in ("Read the project and write its overview", "Loop 1 brainstorm", "Loop 1 mul: research",
                      "Loop 1 mul: blueprint", "Add mul(a, b)", "Loop 1 mul: test", "Loop 1 feedback"):
            self.assertEqual(done.get(title), "completed", (title, done))
        self.assertNotIn("Test add() on negative numbers", done)
        self.assertEqual((st["loop"]["n"], st["loop"]["phase"]), (1, "done"))
        self.assertIn("Project overview, from intake", board.descriptor(ws, st["loop"]["brainstorm"])["body"])
        self.assertEqual(library.get(ws, "K001")["title"], "Project overview")
        self.assertEqual(sh(root, "status", "--porcelain"), "")             # nothing of the run in the project's own tree

    def test_any_agent_program_that_takes_a_prompt_can_work_the_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "proj"
        root.mkdir()
        sh(root, "init", "-q")
        ws = make_repo(root, rounds=1, claude="no-such-program", args=[])     # Claude Code is not what runs here
        sh(root, "add", "-A")
        sh(root, "commit", "-qm", "project")
        exe = str(HERE.parent / "bin" / "ham")
        mine = f"{sys.executable} {HERE / 'fake_agent.py'} -p {{prompt}}"
        p = subprocess.run([exe, "-C", str(root), "up", "--agents", "2", "--until-done", "--no-sandbox", "--agent-cmd", mine],
                           capture_output=True, text=True, timeout=400)
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-3000:])
        self.assertIn("agents: custom", p.stdout)
        self.assertEqual(ws.state()["status"], "done")
        member = ws.team()["members"]["local"]
        self.assertEqual((member["agent"], member["family"]), ("custom", Path(sys.executable).name))


class CommandLine(unittest.TestCase):
    """The same thing through `ham` itself: a served hub and two nodes."""

    def test_from_the_password_to_a_finished_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp = Path(tmp.name)
        ws, remote = project(tmp, rounds=1)
        exe = str(HERE.parent / "bin" / "ham")

        log = tmp / "serve.log"

        def ham(cwd, *args, ok=True):
            try:
                p = subprocess.run([exe, *args], cwd=cwd, capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                self.fail(f"ham {' '.join(args)} hung in {cwd}\nhub log:\n{log.read_text() if log.exists() else ''}")
            if ok:
                self.assertEqual(p.returncode, 0, f"ham {' '.join(args)}\n{p.stdout}\n{p.stderr}\nhub log:\n"
                                                  f"{log.read_text() if log.exists() else ''}")
            return p.stdout

        cfg = ws.p("config.toml").read_text()                          # no `tailscale serve` here: owners as given
        ws.p("config.toml").write_text(cfg.replace("[team]\n", "[team]\nallow_unverified = true\n", 1))
        ham(ws.root, "freeze")
        sh(ws.root, "commit", "-qam", "allow unverified owners")
        sh(ws.root, "push", "-q", "origin", "main")
        self.assertIn("ham hub password", ham(ws.root, "hub", "init"))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        out = ham(ws.root, "hub", "password", "--url", url)
        password = next(ln.split()[-1] for ln in out.splitlines() if ln.startswith("the run's password:"))
        join = ["ham", "join", "--hub", url, "--password", password]                        # from a clone they have
        self.assertIn(f"HAM_PASSWORD={password} sh", ws.p("local", "JOIN.md").read_text())  # not in a command's
        self.assertEqual(ws.p("local", "JOIN.md").stat().st_mode & 0o777, 0o600)          # arguments; private
        self.assertIn(f"password: {password}", ham(ws.root, "hub", "password"))             # the same one, remembered
        published = sh(remote, "ls-tree", "-r", "--name-only", "ham/state")
        self.assertNotIn("JOIN", published)                                                 # the password stays on
        self.assertNotIn("password", published)                                             # the hub machine

        out = open(log, "w")
        self.addCleanup(out.close)
        serve = subprocess.Popen([exe, "hub", "serve", "--port", str(port), "--every", "1"], cwd=ws.root,
                                 stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(stop, serve)
        for _ in range(100):
            if url in log.read_text():
                break
            time.sleep(0.1)
        self.assertIn(url, log.read_text())

        clones, agents = {}, {}
        wrong = subprocess.run([exe, "join", "--hub", url, "--password", "guess", "--name", "eve"], cwd=ws.root,
                               capture_output=True, text=True, timeout=60)
        self.assertIn("wrong project password", wrong.stderr)
        for name in ("alice", "bob"):
            clones[name] = tmp / name
            sh(tmp, "clone", "-q", str(remote), str(clones[name]))
            said = ham(clones[name], *join[1:], "--name", f"{name}-laptop", "--owner", name)
            self.assertRegex(said, rf"joined \S+ as {name}-laptop-[0-9a-f]{{8}} \(agent [0-9a-f-]{{36}}, for {name}\)")
            agents[name] = json.loads((clones[name] / ".ham-node" / "node.json").read_text())
        self.assertNotEqual(agents["alice"]["token"], agents["bob"]["token"])               # each its own key
        again = ham(clones["alice"], *join[1:])                                             # joining twice is the
        self.assertIn(f" as {agents['alice']['name']} ", again)                       # same agent
        carol = tmp / "carol"                                                               # a revoked agent, given
        sh(tmp, "clone", "-q", str(remote), str(carol))                                     # a fresh key, rejoins
        ham(carol, *join[1:], "--name", "carol-laptop", "--owner", "carol")                 # with it, not with the
        old = json.loads((carol / ".ham-node" / "node.json").read_text())                   # token node.json keeps
        ham(ws.root, "hub", "revoke", old["name"])
        line = next(ln for ln in ham(ws.root, "hub", "key", "carol").splitlines() if "HAM_KEY=" in ln)
        words = shlex.split(line)
        key, name = words[0].split("=", 1)[1], words[words.index("--name") + 1]
        p = subprocess.run([exe, "join", "--hub", url, "--name", name, "--no-setup", "--no-background"], cwd=carol,
                           capture_output=True, text=True, timeout=120, env={**os.environ, "HAM_KEY": key})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("not the one saved in .ham-node/node.json", p.stdout)
        now = json.loads((carol / ".ham-node" / "node.json").read_text())
        self.assertEqual((now["token"], now["name"]), (key, name))
        ham(ws.root, "hub", "revoke", name)                                                 # out of the run again
        self.assertIn("shared as K001", ham(clones["alice"], "share", "--kind", "note", "--title", "t", "--summary", "c"))
        seen = ""
        for _ in range(50):                                                                 # once it is published
            seen = ham(clones["bob"], "status")
            if agents["bob"]["name"] in seen:
                break
            time.sleep(0.2)
        self.assertIn(f"member {agents['bob']['name']}: build, plan, prove, research, review, verify", seen)
        with self.assertRaises(urllib.error.HTTPError) as denied:                           # the status page is for
            urllib.request.urlopen(url, timeout=10)                                         # members
        self.assertEqual(denied.exception.code, 401)
        denied.exception.close()
        token = agents["alice"]["token"]
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())          # a browser: sign in once,
        with opener.open(f"{url}/?token={token}", timeout=10) as r:                         # then a cookie
            self.assertIn("<h2>Members</h2>", r.read().decode())
            self.assertNotIn("token", r.geturl())
        with opener.open(url, timeout=10) as r:
            self.assertIn("<h2>Board</h2>", r.read().decode())

        deadline, did = time.time() + 400, {"alice": 0, "bob": 0}
        while json.loads(ham(ws.root, "status", "--json"))["status"] == "running":
            self.assertLess(time.time(), deadline, f"the run did not finish\nhub log:\n{log.read_text()}")
            self.assertIsNone(serve.poll(), f"the hub stopped\nhub log:\n{log.read_text()}")
            for name, proj in clones.items():
                for task in json.loads(ham(proj, "work", "next", "--json", "--wait", "0.02"))["tasks"]:
                    self.assertTrue(Path(task["worktree"]).is_dir())
                    fake_agent.act(task["prompt_file"][:-3] + ".json")
                    self.assertIn("OK", ham(task["worktree"], "check", task["id"]))        # as an agent would
                    self.assertIn("submitted", ham(proj, "work", "submit", task["id"]))
                    did[name] += 1
        status = json.loads(ham(ws.root, "status", "--json"))
        self.assertEqual(status["status"], "done")
        self.assertGreater(status["champion"]["score"], status["baseline"])
        self.assertTrue(did["alice"] and did["bob"], did)
        self.assertIn("no task", ham(clones["bob"], "work", "next"))
        self.assertEqual(list((clones["alice"] / ".ham-node" / "wt").iterdir()), [])        # worktrees are cleaned up
        self.assertEqual(sh(clones["alice"], "status", "--porcelain"), "")                  # and the clone is untouched
        log = sh(remote, "log", "-1", "--format=%B", "ham/main")
        mine = sh(remote, "log", "--format=%B", "ham/state")
        self.assertIn(f"Ham-Agent: {agents['alice']['uuid']}", mine + log + sh(ws.root, "log", "--all", "--format=%B"))


class ServedCode(unittest.TestCase):
    """The hub serves the project itself: members need its address and the password, and nothing on GitHub. The
    project's own remote (here a bare repository standing in for GitHub) is a mirror the hub keeps up to date."""

    def test_completed_answers_and_landed_retries_retire_but_keep_local_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, remote = project(Path(tmp), rounds=1)
            h = hubmod.init(ws.root, mirror="origin")
            team = h.team()
            team["pull_request"] = False
            h.save_team(team)
            base = sh(ws.root, "rev-parse", board.MAIN)
            st = board.load(ws)
            st["items"] = {"T001": {"state": "completed", "landed": base},
                           "T002": {"state": "completed"}, "T003": {"state": "open"},
                           "T004": {"state": "completed"}}
            ws.write_json(ws.p("board", "T002.json"), {"kind": "research"})
            ws.write_json(ws.p("board", "T004.json"), {"kind": "do"})
            board.save(ws, st)
            names = ["T001.1", "T002-answer", "T003-open", "T004-unlanded", "T999-unknown", "R001-P1"]
            for name in names:
                for prefix in ("refs/ham/kept/", "refs/heads/ham/try/"):
                    sh(ws.root, "update-ref", prefix + name, base)
            h.push()
            self.assertFalse(h.mirror_error)
            self.assertIn("T001.1", sh(remote, "for-each-ref", "--format=%(refname)"))
            self.assertNotIn("T002-answer", sh(remote, "for-each-ref", "--format=%(refname)"))
            sh(remote, "update-ref", "refs/heads/main", base)  # the project's branch accepts the landed work
            h.track_upstream(now=1000)
            h.push()
            self.assertFalse(h.mirror_error)
            for prefix in ("refs/heads/ham/tasks/", "refs/heads/ham/try/"):
                public = sh(remote, "for-each-ref", "--format=%(refname)", prefix).split()
                self.assertEqual(public, sorted(prefix + name for name in names[2:]))
            for name in names:
                for prefix in ("refs/ham/kept/", "refs/heads/ham/try/"):
                    self.assertEqual(sh(ws.root, "rev-parse", prefix + name), base)
            h.pushed = None
            h.push()
            self.assertFalse(h.mirror_error)
            self.assertNotIn("T001.1", sh(remote, "for-each-ref", "--format=%(refname)"))

    def test_completed_task_branches_retire_only_after_their_landing_reaches_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, remote = project(Path(tmp), rounds=1)
            h = hubmod.init(ws.root, mirror="origin")
            team = h.team()
            team["pull_request"] = False
            h.save_team(team)
            base = sh(ws.root, "rev-parse", board.MAIN)
            landed = sh(ws.root, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "T001: landed")
            submission = sh(ws.root, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "agent report")
            sh(ws.root, "update-ref", board.MAIN, landed)
            st = board.load(ws)
            st["items"] = {"T001": {"state": "completed", "landed": landed},
                           "T002": {"state": "open", "landed": landed},
                           "T003": {"state": "completed"}}
            board.save(ws, st)
            names = ["T001-fix", "T001-fix.2", "T002-open", "T003-answer", "R001-P1"]
            for name in names:
                sh(ws.root, "update-ref", f"refs/ham/kept/{name}", submission)
            h.track_upstream(now=1000)
            h.push()
            self.assertFalse(h.mirror_error)
            self.assertEqual(len(sh(remote, "for-each-ref", "--format=%(refname)", "refs/heads/ham/tasks/").split()), 5)
            workflow = (HERE.parent / ".github/workflows/land-tasks.yml").read_text()
            script = "\n".join(line[10:] for line in workflow.split("        run: |\n", 1)[1].splitlines())
            run = subprocess.run(["bash", "-c", script], cwd=ws.root, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("Advanced main", run.stdout)
            self.assertEqual(sh(remote, "rev-parse", "main"), landed)
            h.track_upstream(now=1061)
            self.assertIsNone(h.pushed)              # upstream alone must trigger a fresh mirror push
            h.push()
            self.assertFalse(h.mirror_error)
            public = sh(remote, "for-each-ref", "--format=%(refname)", "refs/heads/ham/tasks/")
            self.assertNotIn("T001-", public)
            for name in names[2:]:
                self.assertIn(name, public)
            self.assertEqual(sh(ws.root, "rev-parse", "refs/ham/kept/T001-fix.2"), submission)
            h.pushed = None
            h.push()                               # another publication must not recreate retired branches
            self.assertEqual(sh(remote, "for-each-ref", "--format=%(refname)", "refs/heads/ham/tasks/"), public)
            other = sh(remote, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "divergent main")
            sh(remote, "update-ref", "refs/heads/main", other)
            run = subprocess.run(["bash", "-c", script], cwd=ws.root, capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("main has diverged", run.stdout)
            self.assertEqual(sh(remote, "rev-parse", "main"), other)

    def test_joining_with_an_address_and_a_password_and_working_through_the_hub_alone(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp = Path(tmp.name)
        ws, github = project(tmp, rounds=1)
        exe = str(HERE.parent / "bin" / "ham")
        log = tmp / "serve.log"

        def ham(cwd, *args, ok=True, env=None):
            p = subprocess.run([exe, *args], cwd=cwd, capture_output=True, text=True, timeout=300, env=env)
            if ok:
                self.assertEqual(p.returncode, 0, f"ham {' '.join(args)}\n{p.stdout}\n{p.stderr}\nhub log:\n"
                                                  f"{log.read_text() if log.exists() else ''}")
            return p.stdout + p.stderr

        cfg = ws.p("config.toml").read_text()                          # no `tailscale serve` here: owners as given
        ws.p("config.toml").write_text(cfg.replace("[team]\n", "[team]\nallow_unverified = true\n", 1))
        ham(ws.root, "freeze")
        sh(ws.root, "commit", "-qam", "allow unverified owners")
        sh(ws.root, "push", "-q", "origin", "main")
        said = ham(ws.root, "hub", "init")
        self.assertIn("serves its code to members itself", said)
        self.assertIn("pull request into main", said)                   # the project's branch, followed on GitHub
        rival = tmp / "rival"                                           # someone else starts a hub of the project
        sh(tmp, "clone", "-q", str(github), str(rival))
        before = sh(github, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/ham/")
        said = ham(rival, "hub", "init", ok=False)
        self.assertIn("already has a Hamstercule run", said)            # GitHub has a run: no second one there
        self.assertIn("ham hub init --no-mirror", said)
        self.assertFalse((rival / ".hamstercule" / "team.json").exists())
        self.assertEqual(sh(github, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/ham/"), before)
        self.assertIn("serves its code to members itself", ham(rival, "hub", "init", "--no-mirror"))   # alone, it may
        self.assertEqual(sh(github, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/ham/"), before)
        team = json.loads((rival / ".hamstercule" / "team.json").read_text())     # a hub made before that check,
        team["mirror"] = "origin"                                       # mirroring there anyway: each push checks
        (rival / ".hamstercule" / "team.json").write_text(json.dumps(team))
        theirs = hubmod.Hub(rival)
        theirs.push()
        self.assertIn("another run is mirrored there", theirs.mirror_error)
        self.assertEqual(sh(github, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/ham/"), before)
        self.assertIn("not publishing to origin", "\n".join(filter(None, map(hubmod.log_line, theirs.events.read()))))
        with unittest.mock.patch.object(hubmod, "mirror_state", return_value=(0, "", "")):  # it saw no run there: the
            theirs.pushed = None                                        # push carries that, and GitHub refuses it
            theirs.push()
        self.assertIn("moved while this hub was pushing", theirs.mirror_error)
        self.assertEqual(sh(github, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/ham/"), before)
        ours = hubmod.Hub(ws.root)                                      # the run that is there goes on publishing
        ours.push()
        self.assertEqual(ours.mirror_error, "")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        out = ham(ws.root, "hub", "password", "--url", url)
        password = next(ln.split()[-1] for ln in out.splitlines() if ln.startswith("the run's password:"))
        self.assertIn(f"{url}/join.sh | HAM_PASSWORD={password} sh", out)
        f = open(log, "w")
        self.addCleanup(f.close)
        serve = subprocess.Popen([exe, "hub", "serve", "--port", str(port), "--every", "1"], cwd=ws.root,
                                 stdout=f, stderr=subprocess.STDOUT)
        self.addCleanup(stop, serve)
        for _ in range(100):
            if url in log.read_text():
                break
            time.sleep(0.1)
        with urllib.request.urlopen(f"{url}/join.sh", timeout=10) as r:     # the one line's script: no key needed
            script = r.read().decode()
        self.assertIn(f"ham\" join {url} \"$@\"", script)
        self.assertIn("install.sh", script)                             # one way to install, the same for everyone
        self.assertIn("sh -s -- --quiet", script)
        self.assertNotIn(password, script)

        agents = {}
        for name in ("alice", "bob"):
            home = tmp / f"{name}-home"
            home.mkdir()
            if name == "bob":                   # bob's home folder is a repository of its own (his dotfiles)
                sh(home, "init", "-q")
                (home / ".bashrc").write_text("alias ll='ls -l'\n")
                sh(home, "add", ".bashrc")
                sh(home, "-c", "user.email=b@x", "-c", "user.name=b", "commit", "-qm", "dotfiles")
            if name == "alice":                 # alice with the run's password, kept out of the process list
                said = ham(home, "join", url, "--name", name, "--owner", name, "--no-setup",
                           env={**os.environ, "HOME": str(home), "HAM_PASSWORD": password})
            else:                               # bob with an invite of his own, and the line it comes with
                sent = ham(ws.root, "hub", "invite", "bob")
                line = next(ln.strip() for ln in sent.splitlines() if "--invite" in ln)
                self.assertIn(f"install.sh | sh -s -- join {url} --invite ", line)
                code = line.split()[-1]
                stubs = tmp / "stubs"           # install.sh needs a curl to exist, and for this hub never runs it
                stubs.mkdir()
                (stubs / "curl").write_text("#!/bin/sh\nexit 1\n")
                (stubs / "curl").chmod(0o755)
                p = subprocess.run(["sh", str(HERE.parent / "install.sh"), "join", url, "--invite", code, "--name",
                                    name, "--no-setup", "--no-background"], cwd=home, capture_output=True, text=True,
                                   timeout=300, env={**os.environ, "HOME": str(home), "HAM_BIN_DIR": str(tmp / "bin"),
                                                     "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})
                said = p.stdout + p.stderr
                self.assertEqual(p.returncode, 0, said)
                self.assertIn("Step 3 of 3: joining the run", said)
                self.assertIn("ham agent --background", said)          # how to start, since it was told not to
                self.assertEqual(json.loads(ham(ws.root, "hub", "people", "--json"))[-1]["state"], "joined")
            self.assertIn("getting the project from the hub", said)
            proj = next((home / "hamstercule-runs").iterdir())     # a temporary folder: not in it
            if name == "bob":                   # it is left alone, and the project gets a folder of its own
                self.assertIn("shares no history with this run's project", said)
                self.assertFalse((home / ".ham-node").exists())
                self.assertEqual(sh(home, "remote"), "")
            agents[name] = {"proj": proj, **json.loads((proj / ".ham-node" / "node.json").read_text())}
            self.assertEqual((agents[name]["remote"], agents[name]["code"]), ("ham", True))
            self.assertEqual(sh(proj, "remote", "get-url", "ham"), f"{url}/git/code.git")
            self.assertNotIn(agents[name]["token"], (proj / ".git" / "config").read_text())   # the key is never there

        a, b = agents["alice"], agents["bob"]
        env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
               "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {a['token']}", "GIT_TERMINAL_PROMPT": "0"}
        fake = sh(a["proj"], "-c", "user.email=a@x", "-c", "user.name=a", "commit-tree", "HEAD^{tree}", "-p", "HEAD",
                  "-m", "not hers to push")
        for ref in (f"refs/heads/ham/sub/{b['name']}/x", "refs/heads/main", "refs/heads/ham/main"):
            p = subprocess.run(["git", "push", "ham", f"{fake}:{ref}"], cwd=a["proj"], env=env, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0, ref)                   # nobody else's branch, and not the run's
            self.assertIn("refused", p.stderr)
        no_key = subprocess.run(["git", "ls-remote", f"{url}/git/code.git"], cwd=tmp, capture_output=True, text=True,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        self.assertNotEqual(no_key.returncode, 0)                       # and nothing without a key

        deadline = time.time() + 400
        while json.loads(ham(ws.root, "status", "--json"))["status"] == "running":
            self.assertLess(time.time(), deadline, f"the run did not finish\nhub log:\n{log.read_text()}")
            for x in agents.values():
                for task in json.loads(ham(x["proj"], "work", "next", "--json", "--wait", "0.02"))["tasks"]:
                    fake_agent.act(task["prompt_file"][:-3] + ".json")
                    self.assertIn("submitted", ham(x["proj"], "work", "submit", task["id"]))
        for _ in range(50):                                             # published to GitHub a moment later
            mirrored = sh(github, "for-each-ref", "--format=%(refname)", "refs/heads/ham/")
            if "ham/tasks/" in mirrored and sh(github, "rev-parse", "ham/main") == sh(ws.root, "rev-parse", "ham/main"):
                break
            time.sleep(0.2)
        tasks = [r for r in mirrored.split() if "/ham/tasks/" in r]         # every task's work, its own branch
        by = {r: sh(github, "log", "-1", "--format=%an", r).strip() for r in tasks}
        self.assertEqual(set(by.values()), {x["name"] for x in agents.values()})
        mine = [r for r in tasks if by[r] == a["name"]][0]
        commit = sh(github, "log", "-1", "--format=%an%n%B", mine)
        self.assertTrue(commit.startswith(a["name"]))                   # the agent wrote it,
        self.assertIn(f"Ham-Agent: {a['uuid']}", commit)                # and says so
        self.assertEqual(sh(github, "merge-base", "main", "ham/main"), sh(github, "rev-parse", "main"))  # mergeable

        side = tmp / "someone"                                          # someone pushes to the project on GitHub
        sh(tmp, "clone", "-q", str(github), str(side))
        (side / "NOTES.md").write_text("pushed on GitHub\n")
        sh(side, "add", "NOTES.md")
        sh(side, "-c", "user.email=s@x", "-c", "user.name=s", "commit", "-qm", "a note from GitHub")
        sh(side, "push", "-q", "origin", "main")
        h = hubmod.Hub(ws.root)
        h.track_upstream()
        self.assertEqual(sh(ws.root, "show", "ham/main:NOTES.md"), "pushed on GitHub")    # and new tasks start from it


if __name__ == "__main__":
    unittest.main()
