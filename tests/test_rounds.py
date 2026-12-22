"""End-to-end tests of the harness state machine, with scripted agents in place of LLMs."""
import json
import os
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
from hamstercule import drive, engine, gate, render  # noqa: E402
from hamstercule.ws import HamError, Workspace  # noqa: E402

SCORE_PY = """import json, sys
x = json.load(open(sys.argv[1]))["x"]
t = json.load(open("target.json"))
assert len(x) == len(t)
print("score", -sum((a - b) ** 2 for a, b in zip(x, t)))
"""


def make_repo(tmp, mode="max", wrap="", **round_cfg):
    """A toy run set up in tmp. `wrap`: its [runner] wrap; a hub scores members' code only with one."""
    root = Path(tmp)
    (root / "score.py").write_text(SCORE_PY)
    (root / "target.json").write_text("[3.0, -2.0, 5.0]")
    (root / "base.json").write_text(json.dumps({"x": [0.0, 0.0, 0.0]}))
    ws = engine.init(root, "toy", mode, "python3 score.py {artifact}")
    cfg = ws.p("config.toml").read_text().replace("protected = []", 'protected = ["score.py", "target.json"]')
    for k, v in round_cfg.items():
        old = next(ln for ln in cfg.splitlines() if ln.startswith(f"{k} ="))
        cfg = cfg.replace(old, f"{k} = {json.dumps(v)}")
    if wrap:
        cfg = cfg.replace("[runner]\n", f"[runner]\nwrap = {json.dumps(wrap)}\n", 1)
    ws.p("config.toml").write_text(cfg)
    ws.p("problem.md").write_text("# toy\n\nMaximise the score of x.\n")
    ws = Workspace(root)
    ws.freeze()
    if mode != "satisfy":
        engine.set_baseline(ws, "base.json")
    return ws


def work(ws, scenario=None) -> list:
    """Do every open task with the scripted agent and hand it in, as nodes and a hub would between them."""
    with ws.lock():
        st = ws.state()
        todo = [tid for tid, rec in st["tasks"].items() if rec["state"] == "open"]
        for tid in todo:
            fake_agent.act(str(ws.p("prompts", f"{tid}.json")), scenario)
            st["tasks"][tid]["state"] = "submitted"
        ws.save_state(st)
    return todo


def run(ws, scenario=None, max_batches=200, until=None):
    """Drive the round engine with the scripted agent, with no hub: whatever is open is done and handed in at
    once. Returns the final view."""
    for _ in range(max_batches):
        v = engine.step(ws)
        if v["done"] or (until and until(v)):
            return v
        work(ws, scenario)
    raise AssertionError("run did not finish")


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_no_placeholder_is_left_in_any_prompt(self):
        ws = make_repo(self.tmp.name, rounds=2)
        run(ws, {"malformed_once": ["R001.prove.P1"]})          # one retry, so the retry section is rendered too
        prompts = sorted(ws.p("prompts").glob("*.md"))
        roles = {json.loads(p.with_suffix(".json").read_text())["role"] for p in prompts}
        self.assertEqual(roles, set(render.EXTRA))              # every role's template was exercised
        for p in prompts:
            text = p.read_text()
            self.assertNotIn("{{", text, p.name)
            self.assertNotIn("\x00", text, p.name)
            self.assertIn(f"check {p.stem}", text, p.name)       # the closing instruction names the real command

    def test_full_run(self):
        ws = make_repo(self.tmp.name, rounds=3)
        v = run(ws, {"prover": {"R001.P3": "negative", "R002.P2": "in_progress"}})
        st = ws.state()
        self.assertEqual(v["status"], "done")
        self.assertEqual(st["stop_reason"], "round budget (3) used")
        # the champion improved every round from the baseline of -38 and was never replaced by a worse one
        self.assertEqual(st["baseline"], -38.0)
        self.assertAlmostEqual(st["champion"]["score"], -38 * 0.25 ** 3)
        self.assertTrue((ws.root / st["champion"]["stored"]).exists())
        self.assertFalse(Path(st["champion"]["stored"]).is_absolute())
        rec = ws.record()
        self.assertEqual(len(rec), 3 + 2 + 2)
        self.assertEqual({e["status"] for e in rec}, {"accepted", "in_progress", "scored"})
        self.assertEqual(sum(e["champion"] for e in rec), 3)
        # the verified dead end excluded D2, and later plans could not assign it
        dirs = ws.directions()
        self.assertEqual(dirs["D2"]["status"], "excluded")
        self.assertTrue(all(e["direction"] != "D2" for e in rec if e["round"] > 1))
        led = ws.ledger()
        self.assertTrue(any(e["kind"] == "dead_end" and e["excludes"] == ["D2"] for e in led))
        self.assertTrue(all(e["verified_by"].startswith("R00") for e in led))
        # the orchestrator's standing instructions reach the same round's provers
        self.assertIn("Quote the output of ham score", ws.standing("prover"))
        self.assertIn("Quote the output of ham score", ws.p("prompts", "R002.prove.P1.md").read_text())
        self.assertIn("job 42 running", ws.p("rounds", "R003", "digest.md").read_text())
        # three rounds of work: a plan, the drafts, and a verifier only where a draft could change something
        work = [k for k in st["issued"] if k[0] == "R" and ".survey." not in k]
        self.assertEqual(len(work), 3 * 1 + 7 + 5)
        # final stage
        self.assertTrue(ws.p("final", "report.md").exists())
        self.assertTrue(st["report_audited"])
        self.assertEqual(st["selected"], "R003/P1")
        self.assertEqual(st["calls"], sum(st["issued"].values()))
        for f in ("record.md", "ledger.md"):
            self.assertGreater(len(ws.p(f).read_text()), 200)

    def test_liar_invalid_and_regression_never_become_champion(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, {"prover": {"R001.P1": "liar", "R001.P2": "invalid", "R001.P3": "regress"},
                 "verifier": {"R001.P2": "sloppy", "R001.P3": "sloppy"}})
        st = ws.state()
        self.assertEqual(st["champion"]["source"], "baseline")
        by = {e["slot"]: e for e in ws.record()}
        self.assertEqual(by["P1"]["status"], "rejected")          # honest verifier caught the false score
        self.assertEqual(by["P2"]["status"], "rejected")          # verifiers waved it through; the gate did not
        self.assertEqual(by["P2"]["objections"][0]["by"], "gate")
        self.assertEqual(by["P3"]["status"], "scored")            # valid, but worse than the champion: the gate's
        self.assertNotIn("R001.verify.P3", st["issued"])          # number stands, and nobody was asked to verify it
        self.assertFalse(by["P3"]["champion"])
        self.assertEqual(st["stall"], 1)
        self.assertIsNone(st["selected"])                         # nothing verified beat the baseline

    def test_one_verifier_decides_and_what_it_confirmed_enters_the_ledger_as_written(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, {"prover": {"R001.P1": "liar", "R001.P2": "regress", "R001.P3": "negative"}})
        st, by = ws.state(), {e["slot"]: e for e in ws.record()}
        self.assertEqual({k: v["status"] for k, v in by.items()}, {"P1": "rejected", "P2": "scored", "P3": "accepted"})
        self.assertEqual(st["champion"]["source"], "baseline")
        # a round is a plan, the drafts, and a verifier for each draft that could change something
        self.assertEqual(sorted(k for k in st["issued"] if k.startswith("R001.") and ".survey." not in k),
                         ["R001.plan", "R001.prove.P1", "R001.prove.P2", "R001.prove.P3", "R001.verify.P1", "R001.verify.P3"])
        led = {e["origin"]: e for e in ws.ledger()}
        # a piece the verifier confirmed inside a draft it rejected still counts, but not as checked by the gate
        self.assertEqual((led["R001/P1"]["kind"], led["R001/P1"]["claim_type"]), ("result", "interpretive"))
        self.assertIn("In R001/P1 it was verified that", led["R001/P1"]["statement"])
        # a draft with claims and no candidate is verified too, and its dead end closes its direction
        self.assertEqual((led["R001/P3"]["kind"], led["R001/P3"]["excludes"]), ("dead_end", ["D2"]))
        self.assertEqual(ws.directions()["D2"]["status"], "excluded")
        self.assertIn("## Entered in the ledger", ws.p("rounds", "R001", "summary.md").read_text())

    def test_retry_then_fail_closed(self):
        ws = make_repo(self.tmp.name, rounds=1)
        sc = {"malformed_once": ["R001.prove.P1"], "skip": ["R001.prove.P2", "R001.verify.P3"]}
        seen = []
        v = run(ws, sc, until=lambda v: seen.append(v) or False)
        retry = ws.p("prompts", "R001.prove.P1.md").read_text()
        self.assertIn("This is a retry", retry)
        self.assertIn("not valid JSON", retry)
        st = ws.state()
        self.assertEqual(st["issued"]["R001.prove.P1"], 2)
        self.assertIn("R001.prove.P2", st["failed"])
        by = {e["slot"]: e for e in ws.record()}
        self.assertEqual(by["P1"]["status"], "accepted")
        self.assertEqual(by["P2"]["status"], "no_draft")
        self.assertEqual(by["P3"]["status"], "rejected")          # no verdict means unverified, not accepted
        self.assertIn("no valid verdict", by["P3"]["objections"][0]["text"])
        self.assertEqual(v["status"], "done")

    def test_prompts_and_state_are_portable(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws)
        root = str(ws.root)
        text = ws.p("prompts", "R001.verify.P1.md").read_text()
        self.assertIn("score -9.5", text.replace("score: -9.5", "score -9.5"))   # the gate result reached the verifier
        self.assertIn(".hamstercule/rounds/R001/P1/verify.R001.verify.P1/", text)
        # the absolute root appears only where it must: the cd line and the ham command
        self.assertEqual(text.count(root), text.count(f"`{root}`") + text.count(f"cd {root}") + text.count(f"-C {root}"))
        for f in ("record.jsonl", "state.json", "rounds/R001/slots.json", "prompts/R001.prove.P1.json",
                  "rounds/R001/digest.md", "record.md", "rounds/R001/P1/gate.json"):
            self.assertNotIn(root, ws.p(f).read_text(), f)

    def test_step_is_safe_while_tasks_are_leased(self):
        ws = make_repo(self.tmp.name)
        v = engine.step(ws, now=100)
        self.assertEqual(len(v["tasks"]), 2)
        before = ws.state()
        v = engine.step(ws, now=200)                               # nothing handed in: nothing re-issued
        self.assertEqual((v["tasks"], len(v["waiting"])), ([], 2))
        self.assertEqual(ws.state()["issued"], before["issued"])
        self.assertEqual(len(work(ws)), 2)
        v = engine.step(ws, now=300)
        self.assertEqual((v["phase"], [t["id"] for t in v["tasks"]]), ("plan", ["R001.plan"]))

    def test_ids_come_from_files_not_counters(self):
        ws = make_repo(self.tmp.name, rounds=1)
        a = engine.ledger_add(ws, "fact", "The evaluator is a negative squared distance to a fixed target.", "", ["score.py"])
        b = engine.ledger_add(ws, "fact", "The target has three coordinates, all of them finite numbers.", "", ["target.json"])
        self.assertEqual((a, b), ("E001", "E002"))
        st = ws.state()
        st.pop("seq", None)                                        # a crash that lost counters cannot reuse an id
        ws.save_state(st)
        run(ws)
        ids = [e["id"] for e in ws.ledger()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[:3], ["E001", "E002", "E003"])

    def test_tampering_halts_until_refrozen(self):
        ws = make_repo(self.tmp.name)
        run(ws, until=lambda v: v["phase"] == "prove")
        (ws.root / "score.py").write_text(SCORE_PY + "\nprint('score', 0)\n")
        v = engine.step(ws)
        self.assertEqual(v["status"], "halted")
        self.assertIn("score.py (changed)", v["note"])
        self.assertTrue(engine.step(ws)["done"])
        with self.assertRaises(HamError):
            engine.set_baseline(ws, "nope.json")
        (ws.root / "score.py").write_text(SCORE_PY)
        engine.resume(ws)
        self.assertEqual(engine.step(ws)["status"], "running")

    def test_plan_rules(self):
        ws = make_repo(self.tmp.name, rounds=4)
        run(ws, {"prover": {"R001.P3": "negative"}}, until=lambda v: v["round"] == 2 and v["phase"] == "plan")
        st = ws.state()
        t = engine.tasks_for(ws, st)[0]
        plan = {"rationale": "r", "slots": [{"direction": "D2"}]}
        t.outputs["plan"].write_text(json.dumps(plan))
        self.assertTrue(any("excluded by ledger entry" in e for e in t.check(ws, st, t)))
        plan = {"rationale": "r", "slots": [{"direction": "D1"}] * 4}
        t.outputs["plan"].write_text(json.dumps(plan))
        self.assertTrue(any("at most 3 provers" in e for e in t.check(ws, st, t)))
        plan = {"rationale": "r", "slots": [{"direction": "D9"}],
                "directions": [{"id": "D9", "title": "t", "claim": "c"}]}
        t.outputs["plan"].write_text(json.dumps(plan))
        self.assertTrue(any("source" in e for e in t.check(ws, st, t)))
        st["lit_due"], st["stall"] = True, 2
        plan = {"rationale": "r", "slots": [{"direction": "D1"}]}
        t.outputs["plan"].write_text(json.dumps(plan))
        self.assertTrue(any("stalled" in e for e in t.check(ws, st, t)))

    def test_stall_forces_literature_and_halts_without_a_plan(self):
        ws = make_repo(self.tmp.name, rounds=4)
        sc = {"prover": {f"R00{r}.P{p}": "regress" for r in range(1, 5) for p in range(1, 4)}}
        run(ws, sc, until=lambda v: v["round"] == 3 and v["phase"] == "literature")
        self.assertEqual([e["kind"] for e in ws.literature()], ["internal", "external", "targeted"])
        self.assertFalse(ws.state()["lit_due"])
        # a planner that keeps ignoring the stall cannot proceed. With nobody in the loop it gets three tries and
        # its round closes without a plan; the run goes on to its end
        ws3 = make_repo(self.tmp.name + "/c", rounds=4) if os.makedirs(self.tmp.name + "/c") is None else None
        v = run(ws3, {**sc, "ignore_stall": True})
        self.assertEqual(v["status"], "done")
        self.assertEqual(ws3.state()["issued"]["R003.plan"], 3)
        self.assertTrue([e for e in ws3.read_jsonl(ws3.p("events.jsonl"))
                         if e["event"] == "round_closed" and e.get("unplanned") and e["round"] == 3])
        # in a supervised run the harness halts for a human
        ws2 = make_repo(self.tmp.name + "/b", rounds=4) if os.makedirs(self.tmp.name + "/b") is None else None
        ws2.cfg["autonomy"]["mode"] = "supervised"
        v = run(ws2, {**sc, "ignore_stall": True})
        self.assertEqual(v["status"], "halted")
        self.assertIn("no valid plan for round 3", v["note"])
        plan = json.loads(ws2.p("rounds", "R003", "plan.json").read_text())
        plan["literature"] = [{"question": "what blocks progress?"}]
        ws2.p("rounds", "R003", "plan.json").write_text(json.dumps(plan))
        engine.resume(ws2)
        self.assertEqual(engine.step(ws2)["phase"], "literature")

    def test_verdict_consistency_is_enforced(self):
        ws = make_repo(self.tmp.name)
        run(ws, until=lambda v: v["phase"] == "verify")
        st = ws.state()
        t = next(t for t in engine.tasks_for(ws, st) if t.role == "verifier")
        base = {"summary": "s", "checks": [{"what": "w", "result": "pass"}], "confirmed": [], "refuted": []}
        t.outputs["verdict"].write_text(json.dumps({**base, "verdict": "accept",
                                                    "objections": [{"severity": "fatal", "text": "wrong"}]}))
        self.assertTrue(any("contradicts" in e for e in t.check(ws, st, t)))
        t.outputs["verdict"].write_text(json.dumps({**base, "verdict": "reject", "objections": []}))
        self.assertTrue(any("needs at least one" in e for e in t.check(ws, st, t)))
        t.outputs["verdict"].write_text(json.dumps({**base, "verdict": "accept", "objections": [],
                                                    "checks": [{"what": "w", "result": "not_checked"}]}))
        self.assertTrue(any("actually ran" in e for e in t.check(ws, st, t)))

    def test_partial_draft_cannot_carry_a_candidate(self):
        ws = make_repo(self.tmp.name)
        run(ws, until=lambda v: v["phase"] == "verify")
        st = ws.state()
        st["phase"] = "prove"
        t = engine.tasks_for(ws, st)[0]
        claim = json.loads(t.outputs["claim"].read_text())
        self.assertEqual(t.check(ws, st, t), [])
        t.outputs["claim"].write_text(json.dumps({**claim, "status": "partial"}))
        self.assertTrue(any("candidate would be lost" in e for e in t.check(ws, st, t)))
        t.outputs["claim"].write_text(json.dumps({**claim, "status": "partial", "candidate": None}))
        self.assertEqual(t.check(ws, st, t), [])

    def test_human_entries_come_first_and_a_dead_end_shows_in_the_record(self):
        ws = make_repo(self.tmp.name, rounds=1)
        eid = engine.ledger_add(ws, "fact", "The evaluator is a negative squared distance to a fixed target.", "", ["score.py"])
        run(ws, {"prover": {"R001.P3": "negative"}})
        led = ws.ledger()
        self.assertEqual((led[0]["id"], led[0]["verified_by"]), (eid, "human"))
        self.assertEqual([e["origin"] for e in led[1:]], ["R001/P1", "R001/P3"])    # P2 confirmed what P1 had: not twice
        self.assertEqual({e["verified_by"] for e in led[1:]}, {"R001.verify.P1", "R001.verify.P3"})
        self.assertIn("[excluded]", ws.p("record.md").read_text())

    def test_final_audit_rejection_triggers_one_rewrite(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, {"final_audit": ["reject", "accept"]})
        st = ws.state()
        self.assertTrue(st["report_audited"])
        self.assertTrue(ws.p("final", "report.v2.md").exists())
        self.assertIn("rewrite 2", ws.p("prompts", "F.write.2.md").read_text())
        ws = make_repo(self.tmp.name + "/c", rounds=1) if os.makedirs(self.tmp.name + "/c") is None else None
        run(ws, {"final_audit": ["reject", "reject"]})
        self.assertFalse(ws.state()["report_audited"])

    def test_extend_reopens_a_finished_run(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws)
        self.assertEqual(ws.state()["status"], "done")
        engine.extend(ws, rounds=1)
        v = run(ws)
        st = ws.state()
        self.assertEqual((v["status"], st["round"]), ("done", 2))
        self.assertTrue(ws.p("final", "upto-R001", "report.md").exists())
        self.assertAlmostEqual(st["champion"]["score"], -38 * 0.25 ** 2)

    def test_target_and_stop(self):
        ws = make_repo(self.tmp.name, rounds=9)
        ws.cfg["eval"]["target"] = -1.0
        run(ws)
        self.assertIn("target", ws.state()["stop_reason"])
        self.assertEqual(ws.state()["round"], 3)

    def test_satisfy_mode_stops_when_solved(self):
        ws = make_repo(self.tmp.name, mode="satisfy", rounds=5)
        # (the scripted honest verifier compares claimed and gate scores, which satisfy mode does not have)
        v = run(ws, {"prover": {"R001.P1": "invalid", "R001.P2": "invalid", "R001.P3": "negative",
                                "R002.P1": "invalid"}, "verifier": {"R002.P2": "sloppy"}})
        st = ws.state()
        self.assertEqual((v["status"], st["round"]), ("done", 2))
        self.assertTrue(st["solved"])
        self.assertEqual(st["champion"]["source"], "R002/P2")

    def test_an_agents_log_is_kept_where_it_is_told_and_its_summary_says_what_it_used(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as logs:
            ws = make_repo(tmp, rounds=1)
            ws.cfg["drive"].update(claude=f"{sys.executable} {HERE / 'fake_agent.py'}", args=[])
            task = engine.step(ws)["tasks"][0]
            line = drive.run_task(ws, task, logs=logs)
            self.assertTrue(line.startswith(f"{task['id']} ok ("))
            self.assertTrue((Path(logs) / f"{task['id']}.1.json").exists())     # not in the worktree, which goes
            self.assertFalse(ws.p("logs", f"{task['id']}.1.json").exists())
        report = json.dumps({"num_turns": 7, "total_cost_usd": 0.412, "permission_denials": [{}, {}]})
        self.assertEqual(drive.usage(report), ", 7 turns, $0.41, 2 call(s) refused for lack of permission")
        self.assertEqual(drive.usage("not json"), "")
        self.assertEqual(drive.usage(json.dumps({"result": "ok"})), "")

    def test_an_agent_nobody_waits_for_any_more_is_ended_and_its_place_freed(self):
        import threading
        import time
        from hamstercule import node as nodemod
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as logs:
            ws = make_repo(tmp, rounds=1)
            slow = Path(tmp) / "slow.py"            # an agent stuck on a request that never returns
            slow.write_text("import subprocess, sys, time\nsubprocess.Popen(['sleep', '300'])\ntime.sleep(300)\n")
            ws.cfg["drive"].update(claude=f"{sys.executable} {slow}", args=[])
            task, stop, t0 = engine.step(ws)["tasks"][0], threading.Event(), time.time()
            threading.Timer(1.0, stop.set).start()
            line = drive.run_task(ws, task, logs=logs, stop=stop)
            self.assertIn("stopped before it finished", line)
            self.assertLess(time.time() - t0, 10)
            n = nodemod.Node.__new__(nodemod.Node)      # the node sets that event when the lease is gone
            n.proj, n.dir, n.var = Path(tmp), Path(tmp) / ".ham-node", Path(tmp) / ".ham-node" / "var"
            n.var.mkdir(parents=True)
            n.stops = {"R001.prove.P1": threading.Event()}
            ev = n.stops["R001.prove.P1"]
            n.unlink("R001.prove.P1")
            self.assertTrue(ev.is_set())

    def test_the_last_evaluation_chooses_the_result_and_the_champion_wins_a_tie(self):
        ws = make_repo(self.tmp.name, rounds=1)
        v = run(ws)                                     # all three drafts score the same; P1 became champion
        st = ws.state()
        self.assertEqual((v["status"], st["selected"], st["champion"]["source"]), ("done", "R001/P1", "R001/P1"))
        self.assertNotIn("reason", st["champion"])
        # every finalist was evaluated once more at the end, and that is on the event log
        final = [e["source"] for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "scored" and e.get("final")]
        self.assertEqual(sorted(final), ["R001/P1", "R001/P2", "R001/P3"])
        self.assertEqual(sorted(k for k in st["issued"] if k.startswith("F.")), ["F.audit", "F.write"])   # nobody compares
        self.assertIn("- R001/P2: -9.5; approach", ws.p("prompts", "F.write.md").read_text())

    def test_cli(self):
        ws = make_repo(self.tmp.name)
        ham = [str(HERE.parent / "bin" / "ham"), "-C", str(ws.root)]
        sh = lambda *a: subprocess.run([*ham, *a], capture_output=True, text=True)
        self.assertIn("score -38.0", sh("score", "base.json").stdout)
        v = engine.step(ws)
        self.assertEqual([t["id"] for t in v["tasks"]], ["R001.survey.L001", "R001.survey.L002"])
        self.assertEqual(sh("check", "R001.survey.L001").returncode, 1)
        fake_agent.act(v["tasks"][0]["prompt_file"][:-3] + ".json")
        self.assertEqual(sh("check", "R001.survey.L001").stdout.strip(), "OK")
        self.assertIn("round 1 of 6", sh("status").stdout)
        self.assertIn("not a git repository", sh("doctor").stdout)      # work travels as commits
        subprocess.run(["git", "init", "-q"], cwd=ws.root, check=True)
        self.assertEqual(sh("doctor").returncode, 0)
        # run from a subdirectory without -C: the workspace is found by walking up, even when HAM_ROOT points elsewhere
        (ws.root / "sub").mkdir()
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        engine.init(Path(other.name), "other", "none", "")
        with_env = {**os.environ, "HAM_ROOT": other.name}
        p = subprocess.run([ham[0], "status"], cwd=ws.root / "sub", capture_output=True, text=True, env=with_env)
        self.assertIn("toy: running", p.stdout)
        self.assertNotIn("other:", p.stdout)
        # outside any workspace, HAM_ROOT still finds the task; an explicit -C never falls back to it
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        p = subprocess.run([ham[0], "status"], cwd=outside.name, capture_output=True, text=True, env=with_env)
        self.assertIn("other:", p.stdout)
        self.assertNotEqual(subprocess.run([ham[0], "-C", outside.name, "status"], capture_output=True, text=True,
                                           env=with_env).returncode, 0)


class Divergence(unittest.TestCase):
    """What keeps a run from settling on the first method that works: it spreads out until it can be sure of a
    good result, no two provers of a round take the same approach, and only then does it build on its best."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def slots(self, ws, r):
        return [(s["mode"], s["base"]) for s in ws.read_json(ws.p("rounds", f"R{r:03d}", "slots.json"))]

    def ham(self, ws, *a):
        return subprocess.run([str(HERE.parent / "bin" / "ham"), "-C", str(ws.root), *a], capture_output=True, text=True).stdout

    def test_a_run_spreads_out_until_it_is_sure_and_then_builds_on_its_best(self):
        ws = make_repo(self.tmp.name, rounds=9)
        sc = {"slots": 3}
        run(ws, sc, until=lambda v: v["phase"] == "plan")
        st = ws.state()
        t = engine.tasks_for(ws, st)[0]
        dirs = [{"id": d, "title": d, "claim": "c", "source": "L001"} for d in ("D1", "D2")]
        plan = lambda slots: (t.outputs["plan"].write_text(json.dumps({"rationale": "r", "directions": dirs, "slots": slots})),
                              t.problems(ws, st))[1]
        self.assertTrue(any("every slot of this round takes a different direction" in e
                            for e in plan([{"direction": "D1"}, {"direction": "D1"}])))
        self.assertTrue(any("from: names an unfinished or rejected attempt" in e
                            for e in plan([{"direction": "D1", "from": "R009/P1"}])))
        self.assertEqual(plan([{"direction": "D1"}, {"direction": "D2"}]), [])
        self.assertIn("**This round spreads out.**", ws.p("prompts", "R001.plan.md").read_text())
        run(ws, sc, until=lambda v: v["round"] == 3 and v["phase"] == "verify")
        p = lambda tid: ws.p("prompts", f"{tid}.md").read_text()
        # rounds 1 and 2: nothing is sure yet, so every slot starts afresh and is kept away from the champion
        self.assertEqual(self.slots(ws, 1), [("explore", None)] * 3)
        self.assertEqual(self.slots(ws, 2), [("explore", None)] * 3)        # three families scored: not four yet
        first = p("R002.prove.P1")
        self.assertIn("This slot **starts afresh**", first)
        self.assertIn("The score to beat is the champion's", first)
        self.assertIn("- R001/P2 [familyR001P2: variantR001P2] accepted, gate -9.5", first)     # what is taken
        for gone in ("champion/R001-P1", "rounds/R001/P1/work", "briefing"):
            self.assertNotIn(gone, first)
        self.assertNotIn(".brief.", " ".join(ws.state()["issued"]))         # nobody writes a prover a briefing
        # round 3: six families scored and a verified champion, so the slots build on the best of the best
        # families, and one still starts afresh
        self.assertIn("**This round deepens.**", p("R003.plan"))
        self.assertEqual(self.slots(ws, 3), [("refine", "R002/P1"), ("refine", "R002/P2"), ("explore", None)])
        deep = p("R003.prove.P2")
        self.assertIn("This slot **builds on** the result below", deep)
        self.assertIn("- R002/P2: gate score -2.375", deep)
        self.assertIn("The evaluator's output on R002/P2, exactly as the harness captured it:\n\n```\nscore -2.375", deep)
        run(ws, sc, until=lambda v: v["round"] == 4)
        by = {engine.key(e): e for e in ws.record()}
        self.assertEqual((by["R003/P2"]["mode"], by["R003/P2"]["parent"]), ("refine", "R002/P2"))
        self.assertAlmostEqual(by["R003/P2"]["gate_score"], -2.375 * 0.25)   # it did build on that result
        self.assertIn("Approach: familyR003P2: variantR003P2; refine from R002/P2", ws.p("record.md").read_text())
        self.assertIn("Method families tried so far: 9", ws.p("rounds", "R004", "digest.md").read_text())
        # the last third of the budget: nothing starts afresh any more
        run(ws, sc, until=lambda v: v["round"] == 7 and v["phase"] == "prove")
        self.assertEqual({m for m, _ in self.slots(ws, 7)}, {"refine"})
        self.assertEqual(self.slots(ws, 7)[0][1], ws.state()["champion"]["source"])
        self.assertIn("**This round finishes.**", p("R007.plan"))

    def test_two_provers_of_a_round_do_not_take_the_same_approach(self):
        ws = make_repo(self.tmp.name, rounds=9)
        run(ws, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        a = "simulated annealing: swap two coordinates"
        self.assertIn("It is yours", self.ham(ws, "approach", "R002.prove.P1", a))
        self.assertIn("is new to the run", self.ham(ws, "approach", "R002.prove.P1", a))        # asking again changes nothing
        took = self.ham(ws, "approach", "R002.prove.P2", "simulated annealing: swap two coordinates at random")
        self.assertIn("P1 of this round has already taken nearly this approach", took)
        self.assertEqual(ws.state()["tasks"]["R002.prove.P1"]["approach"], a)
        self.assertNotIn("approach", ws.state()["tasks"]["R002.prove.P2"])
        self.assertIn("R001/P2 already tried nearly this", self.ham(ws, "approach", "R002.prove.P2", "familyR001P2: variantR001P2 again"))
        self.assertIn("Write the label as", self.ham(ws, "approach", "R002.prove.P2", "annealing"))
        self.assertIn("is not a draft being written now", self.ham(ws, "approach", "R001.plan", a))
        # and at hand-in: the one who reserved it has it, whoever hands in first
        ws2 = make_repo(self.tmp.name + "/b", rounds=9) if os.makedirs(self.tmp.name + "/b") is None else None
        same = {"approach": {"R002.P1": "tabu search: short memory", "R002.P2": "tabu search: short memory list"}}
        run(ws2, same, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        self.ham(ws2, "approach", "R002.prove.P2", "tabu search: short memory list")
        run(ws2, same, until=lambda v: v["round"] == 3)
        by = {engine.key(e): e["status"] for e in ws2.record()}
        self.assertEqual((by["R002/P1"], by["R002/P2"]), ("no_draft", "accepted"))
        self.assertIn("approach: P2 of this round took nearly this approach first", ws2.p("prompts", "R002.prove.P1.md").read_text())

    def test_an_approach_an_earlier_round_took_has_to_say_how_it_differs(self):
        ws = make_repo(self.tmp.name, rounds=9)
        same = {"approach": {"R002.P1": "familyR001P2: variantR001P2"}}
        run(ws, same, until=lambda v: v["round"] == 2 and v["phase"] == "verify")
        self.assertIn("R002.prove.P1", ws.state()["failed"])    # it repeated R001/P2 and never said why
        again = ws.p("prompts", "R002.prove.P1.md").read_text()
        self.assertIn("approach: R001/P2 already tried nearly this ('familyR001P2: variantR001P2'; it ended accepted)", again)
        ws2 = make_repo(self.tmp.name + "/b", rounds=9) if os.makedirs(self.tmp.name + "/b") is None else None
        run(ws2, {**same, "differs": {"R002.P1": "a different step length, so the plateau P2 hit does not apply"}},
            until=lambda v: v["round"] == 3)
        e = next(e for e in ws2.record() if engine.key(e) == "R002/P1")
        self.assertEqual((e["status"], e["near"]), ("accepted", "R001/P2"))
        self.assertIn("Its approach repeats that of R001/P2.", ws2.p("rounds", "R003", "digest.md").read_text())
        from hamstercule import metrics
        m = metrics.compute(ws2)["rounds"]
        self.assertEqual((m["attempts_repeating_an_earlier_approach"], m["method_families_per_round"]), (1, {1: 3, 2: 2}))
        # a claim needs a label, and the list of what was weighed before choosing
        run(ws2, until=lambda v: v["phase"] == "prove")
        st = ws2.state()
        t = engine.task(ws2, st, "R003.prove.P1")
        fake_agent.act(str(ws2.p("prompts", "R003.prove.P1.json")))
        claim = json.loads(t.outputs["claim"].read_text())
        t.outputs["claim"].write_text(json.dumps({**claim, "approach": "just trying things"}))
        self.assertTrue(any("<method family>: <what this attempt changes>" in e for e in t.problems(ws2, st)))
        t.outputs["claim"].write_text(json.dumps({**claim, "considered": [claim["approach"]]}))
        self.assertTrue(any("considered: list the approaches you weighed" in e for e in t.problems(ws2, st)))

    def test_a_stall_spreads_the_run_again_and_adds_a_combination(self):
        ws = make_repo(self.tmp.name, rounds=12)
        sc = {"prover": {f"R{r:03d}.P{p}": "regress" for r in range(1, 12) for p in range(1, 4)}, "slots": 3}
        sc["prover"]["R003.P4"] = "better"
        run(ws, sc, until=lambda v: v["round"] == 4)
        st = ws.state()
        # nothing beat the baseline, so nothing was verified: the gate scored the drafts and that was all
        self.assertEqual({e["status"] for e in ws.record() if e["round"] < 3}, {"scored"})
        self.assertFalse([k for k in st["issued"] if k.startswith(("R001.verify", "R002.verify"))])
        third = ws.read_json(ws.p("rounds", "R003", "slots.json"))     # stalled twice: the harness adds a slot of its own
        self.assertEqual([s["mode"] for s in third], ["explore", "explore", "explore", "combine"])
        self.assertIn("The harness adds one slot of its own this round", ws.p("prompts", "R003.plan.md").read_text())
        self.assertEqual([e["kind"] for e in ws.literature()][-1], "targeted")         # and the plan had to ask a question
        combo = third[3]
        d = ws.directions()[combo["direction"]]
        self.assertEqual((d["kind"], d["source"]), ("combine", "stall"))
        self.assertEqual(len({combo["base"], *combo["also"]}), 2)
        self.assertIn("This slot **combines** two results", ws.p("prompts", "R003.prove.P4.md").read_text())
        by = {engine.key(e): e for e in ws.record()}
        self.assertEqual((by["R003/P4"]["status"], by["R003/P4"]["champion"]), ("accepted", True))
        self.assertEqual(st["stall"], 0)
        # a combination that does not beat both of its parents is not kept
        ws2 = make_repo(self.tmp.name + "/b", rounds=12) if os.makedirs(self.tmp.name + "/b") is None else None
        sc["prover"]["R003.P4"] = "regress"
        run(ws2, sc, until=lambda v: v["round"] == 4)
        e = next(e for e in ws2.record() if engine.key(e) == "R003/P4")
        self.assertEqual(e["status"], "rejected")
        self.assertIn("a combination is kept only if it scores better than both", e["objections"][0]["text"])
        # with something verified the run deepens; a round without improvement then adds a second fresh start
        run(ws, sc, until=lambda v: v["round"] == 6 and v["phase"] == "prove")
        self.assertEqual([m for m, _ in self.slots(ws, 4)], ["refine", "refine", "explore"])
        self.assertEqual([m for m, _ in self.slots(ws, 5)], ["refine", "explore", "explore"])
        # two such rounds, and the run spreads out again
        self.assertEqual([m for m, _ in self.slots(ws, 6)], ["explore", "explore", "explore", "combine"])

    def test_a_result_nobody_improved_on_three_times_is_no_longer_built_on(self):
        ws = make_repo(self.tmp.name, rounds=9)
        run(ws, {"slots": 3}, until=lambda v: v["round"] == 3 and v["phase"] == "plan")
        st, asked = ws.state(), [{"direction": "D1"}] * 3
        self.assertEqual([s["base"] for s in engine.starts(ws, st, asked)], ["R002/P1", "R002/P2", None])
        for n in range(3):                                      # three attempts built on R002/P2, none better
            ws.append_jsonl(ws.p("record.jsonl"), {**ws.record()[0], "round": 8, "slot": f"P{n + 1}", "parent": "R002/P2",
                                                   "gate_score": -20.0, "objections": [{"severity": "fatal", "text": "x"}]})
        self.assertEqual([s["base"] for s in engine.starts(ws, st, asked)], ["R002/P1", "R002/P3", None])
        # a slot the plan says continues an unfinished attempt starts from that attempt
        self.assertEqual(engine.starts(ws, st, [{"direction": "D1", "from": "R001/P3"}, {"direction": "D2"}])[0],
                         {"mode": "refine", "base": "R001/P3", "also": []})

    def test_champions_from_a_fresh_start_are_counted(self):
        ws = make_repo(self.tmp.name, rounds=9)
        run(ws, {"slots": 3}, until=lambda v: v["round"] == 4)
        from hamstercule import metrics
        m = metrics.compute(ws)
        self.assertEqual((m["rounds"]["champions"], m["rounds"]["champions_that_started_away"]), (3, 2))
        self.assertEqual(m["rounds"]["started_away_from_the_champion"], 7)
        self.assertIn("2 of 3 champions came that way (67%)", metrics.text(m))

    def test_a_noisy_score_is_confirmed_before_it_promotes_and_the_last_evaluation_chooses(self):
        ws = make_repo(self.tmp.name, rounds=1, confirm=3)
        # an evaluator whose score moves from run to run, and a second one that only the end of the run uses
        (ws.root / "score.py").write_text(SCORE_PY.replace(
            'print("score",', 'import os\nn = len(os.listdir("runs"))\nopen(f"runs/{n}", "w").close()\nprint("score", (n % 3 - 1) * 0.3 +'))
        (ws.root / "runs").mkdir()
        (ws.root / "final.py").write_text(SCORE_PY.replace('print("score", -sum', 'print("score", sum'))    # prefers far from the target
        cfg = ws.p("config.toml").read_text().replace('final_cmd = ""', 'final_cmd = "python3 final.py {artifact}"')
        ws.p("config.toml").write_text(cfg)
        ws = Workspace(ws.root)
        ws.freeze()
        run(ws, {"prover": {"R001.P1": "better", "R001.P2": "regress"},         # verifiers who do not mind the noise
                 "verifier": {f"R001.P{n}": "sloppy" for n in (1, 2, 3)}})
        g = ws.read_json(ws.p("rounds", "R001", "P1", "gate.json"))
        self.assertEqual(len(g["runs"]), 3)                     # it would have replaced the champion: scored three times
        self.assertAlmostEqual(g["score"], sum(g["runs"]) / 3)
        self.assertNotIn("runs", ws.read_json(ws.p("rounds", "R001", "P2", "gate.json")))      # no threat to the champion
        st = ws.state()
        # the run's last evaluation used the second evaluator, and its ranking decided what the report presents
        self.assertIn("final.py", ws.read_json(ws.p("final", "rescore.R001-P1.json"))["cmd"])
        self.assertEqual(st["selected"], "R001/P3")
        self.assertEqual(st["champion"]["source"], "R001/P3")
        self.assertIn("which the run's last evaluation put behind it", st["champion"]["reason"])

    def test_a_verifier_says_first_whether_the_draft_answers_the_claim_it_was_given(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, {"prover": {"R001.P1": "better"}}, until=lambda v: v["phase"] == "verify")
        st = ws.state()
        t = engine.task(ws, st, "R001.verify.P1")
        prompt = ws.p("prompts", "R001.verify.P1.md").read_text()
        self.assertIn("### First: is this the claim that was asked for?", prompt)
        self.assertIn("That would be the best score of the run", prompt)
        self.assertIn("You are the only check this draft gets", prompt)
        fake_agent.act(str(ws.p("prompts", "R001.verify.P1.json")))
        v = json.loads(t.outputs["verdict"].read_text())
        self.assertEqual(t.problems(ws, st), [])
        bad = lambda **kw: (t.outputs["verdict"].write_text(json.dumps({**v, **kw})), t.problems(ws, st))[1]
        t.outputs["verdict"].write_text(json.dumps({k: x for k, x in v.items() if k != "reading"}))
        self.assertTrue(any("reading: expected str" in e for e in t.problems(ws, st)))
        self.assertTrue(any("verdict accept contradicts reading no" in e for e in bad(reading="no: it bounds an easier problem")))
        self.assertTrue(any("start with yes, partly or no" in e for e in bad(reading="it looks fine")))
        # what it confirms goes into the ledger as written, so it is held to a form
        item = v["confirmed"][0]
        self.assertTrue(any("kind: result, fact or dead_end" in e for e in bad(confirmed=[{**item, "kind": "proven"}])))
        self.assertTrue(any("only a dead_end can exclude a direction" in e for e in bad(confirmed=[{**item, "excludes": ["D1"]}])))
        self.assertTrue(any("too short to stand on its own" in e for e in bad(confirmed=[{**item, "statement": "it works"}])))

    def test_standing_instructions_are_added_and_retired_and_never_reworded(self):
        ws = make_repo(self.tmp.name, rounds=4)
        sc = {"standing": {"R003": {"retire": [{"id": "S001", "why": "no draft has drifted since"}],
                                    "add": [{"role": "prover", "text": "Say how many seeds you ran.", "evidence": ["R002/P1"]}]},
                           "R004": {"add": []}}}
        run(ws, sc, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        self.assertEqual(ws.standing("prover"), "- [S001] Quote the output of ham score verbatim (since R002).")
        verifier = ws.standing("verifier")
        run(ws, sc)
        self.assertEqual(ws.standing("prover"), "- [S003] Say how many seeds you ran.")
        self.assertEqual(ws.standing("verifier"), verifier)                 # untouched: the same words, two rounds on
        log = {x["id"]: x for x in engine.standing_items(ws)}
        self.assertEqual(log["S001"]["retired"], {"round": 3, "why": "no draft has drifted since"})
        self.assertEqual((log["S003"]["round"], log["S003"]["evidence"]), (3, ["R002/P1"]))
        self.assertIn('- "Say how many seeds you ran." (standing instruction S003)',      # word for word, at the end
                      ws.p("prompts", "R004.prove.P1.md").read_text())
        self.assertIn("- [S002] Re-run the evaluator", ws.p("rounds", "R004", "digest.md").read_text())    # the planner sees them
        # what the orchestrator may not do to them
        st = ws.state()
        st.update(status="running", phase="plan")
        t = engine.tasks_for(ws, st)[0]
        bad = lambda standing: (t.outputs["plan"].write_text(json.dumps(
            {"rationale": "r", "slots": [{"direction": "D1"}], "standing": standing})), t.problems(ws, st))[1]
        self.assertTrue(any("complete new list per role is not accepted" in e for e in bad({"prover": ["Rewritten."]})))
        self.assertTrue(any("not an instruction in force" in e for e in bad({"retire": [{"id": "S001", "why": "again"}]})))
        self.assertTrue(any("evidence: name the attempts" in e for e in bad({"add": [{"role": "prover", "text": "x"}]})))
        many = [{"role": "verifier", "text": f"rule {i}", "evidence": ["R001"]} for i in range(25)]
        self.assertTrue(any("verifier would have 26 instructions" in e for e in bad({"add": many})))
        self.assertEqual(bad({"add": many, "retire": [{"id": "S002", "why": "covered by the new ones"}]}), [])

    def test_a_plan_can_ask_the_task_board_for_work(self):
        ws = make_repo(self.tmp.name, rounds=2)
        want = [{"title": "Plot the score along the line to the target", "body": "A script and its output.", "direction": "D1"}]
        run(ws, {"plan": {"R002": {"build": want}}}, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        asked = ws.read_json(ws.p("rounds", "R002", "build.json"))
        self.assertEqual((asked[0]["title"], asked[0]["kind"], asked[0]["direction"]), (want[0]["title"], "do", "D1"))
        st = ws.state()
        st.update(phase="plan")
        t = engine.tasks_for(ws, st)[0]
        bad = lambda build: (t.outputs["plan"].write_text(json.dumps(
            {"rationale": "r", "slots": [{"direction": "D1"}], "build": build})), t.problems(ws, st))[1]
        self.assertTrue(any("at most 3 tasks for the board" in e for e in bad(want * 4)))
        self.assertTrue(any("unknown direction 'D77'" in e for e in bad([{**want[0], "direction": "D77"}])))
        self.assertTrue(any("not one of the project's checks" in e for e in bad([{**want[0], "check": "tests"}])))

    def test_a_control_run_gives_every_prover_the_same_bare_start(self):
        ws = make_repo(self.tmp.name, rounds=4, control="independent")
        sc = {"prover": {f"R{r:03d}.P{p}": "regress" for r in range(1, 5) for p in range(1, 4)}}
        run(ws, sc)
        self.assertEqual({m for r in (1, 2, 3, 4) for m, _ in self.slots(ws, r)}, {"control"})     # a stall adds nothing to it
        prompt = ws.p("prompts", "R002.prove.P1.md").read_text()
        self.assertIn("This round is a control", prompt)
        self.assertIn("the list of approaches already tried is withheld", prompt)
        self.assertIn("The score to beat is the champion's", prompt)
        self.assertNotIn("R001/P", prompt)
        self.assertEqual(ws.state()["status"], "done")
        ws2 = make_repo(self.tmp.name + "/b", rounds=2, control="random") if os.makedirs(self.tmp.name + "/b") is None else None
        run(ws2)
        self.assertEqual([len(s["also"]) for s in ws2.read_json(ws2.p("rounds", "R002", "slots.json"))], [3, 3])
        self.assertIn("except these earlier accepted results, drawn at random", ws2.p("prompts", "R002.prove.P1.md").read_text())
        with self.assertRaises(HamError):
            make_repo(self.tmp.name + "/c", control="debate") if os.makedirs(self.tmp.name + "/c") is None else None


class Gate(unittest.TestCase):
    def test_parse_score(self):
        plain = {"score_json": "", "score_regex": ""}
        self.assertEqual(gate.parse_score("loading\ntotal 4242 of 1000\n", plain), 1000.0)
        self.assertEqual(gate.parse_score("BA 0.7241 time 3.2\nfinal: 0.7241\n", plain), 0.7241)
        self.assertEqual(gate.parse_score("x\ntotal 4242, lower bound 9\n", {**plain, "score_regex": r"total (\d+)"}), 4242.0)
        self.assertEqual(gate.parse_score('log\n{"ba": 0.5, "n": 3}\n', {**plain, "score_json": "ba"}), 0.5)
        self.assertIsNone(gate.parse_score("no numbers here\n", plain))
        self.assertEqual(gate.parse_score("score -1.5e-3\n", plain), -0.0015)

    def test_better(self):
        self.assertTrue(gate.better(2, 1, "max"))
        self.assertFalse(gate.better(1.0005, 1, "max", 0.001))
        self.assertTrue(gate.better(1, 2, "min"))
        self.assertFalse(gate.better(2, 2, "min"))
        self.assertTrue(gate.better(5, None, "min"))
        self.assertFalse(gate.better(None, 1, "max"))


class SharedMaterial(unittest.TestCase):
    def test_what_members_shared_reaches_the_planner_and_can_become_a_direction(self):
        from hamstercule import library
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_repo(tmp, rounds=1)
            k = library.share(ws, "problem", "is the optimum unique?", summary="Two x could score the same.",
                              by="sam", now=5)["id"]
            library.share(ws, "note", "lunch", summary="Not research.", by="sam", now=6)
            run(ws, {"plan": {"R001": {"directions": [
                {"id": "D1", "title": "descend", "claim": "moving x toward the target raises the score", "source": f"library:{k}"},
                {"id": "D3", "title": "descend faster", "claim": "a longer step raises the score more", "source": "L001"},
                {"id": "D2", "title": "random", "claim": "random x beats the champion", "source": "L002"}]}}},
                until=lambda v: v["phase"] == "brief")
            digest = ws.p("rounds", "R001", "digest.md").read_text()
            self.assertIn(f'- [problem] <shared-entry id="{k}" from="sam, origin not recorded" trust="provisional">'
                          "is the optimum unique?", digest)
            self.assertNotIn("lunch", digest)                   # a note is not research material
            self.assertEqual(ws.directions()["D1"]["source"], f"library:{k}")
            entry = library.get(ws, k)
            self.assertEqual((entry["status"], entry["direction"]), ("adopted", "D1"))
            self.assertEqual(run(ws)["status"], "done")


class Scoring(unittest.TestCase):
    def test_a_hub_never_runs_the_evaluator_while_advancing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = make_repo(tmp, rounds=1)
            run(ws, until=lambda v: v["phase"] == "prove" and v["tasks"])
            work(ws)
            gates = lambda: sorted(ws.p("rounds", "R001").glob("P*/gate.json"))
            v = engine.step(ws, gates=False)                    # what a hub does inside a request
            self.assertEqual((v["phase"], gates()), ("prove", []))
            self.assertTrue(ws.state()["gates_due"])
            self.assertIn("scored", v["note"])
            v = engine.step(ws)                                 # what its worker does
            self.assertEqual(len(gates()), 3)
            self.assertEqual(v["phase"], "verify")
            self.assertFalse(ws.state()["gates_due"])


class Knowledge(unittest.TestCase):
    """What the ledger records about each entry: how it is known, by whom, and what it replaced."""
    NEG = {"prover": {"R001.P3": "negative"}}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_how_an_entry_is_known_is_recorded_and_never_overstated(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, self.NEG)
        led = ws.ledger()
        kinds = {e["kind"]: e for e in led}
        self.assertEqual(kinds["result"]["claim_type"], "checked")          # the harness's own gate scored it
        self.assertEqual(kinds["dead_end"]["claim_type"], "interpretive")   # nobody said it was re-run
        self.assertTrue(all(len(e["wording"]) == 16 for e in led))
        text = ws.p("ledger.md").read_text()
        self.assertIn("## Index", text)
        self.assertIn(f"- {kinds['result']['id']} [result, checked]", text)
        self.assertIn("How it is known: interpretive", text)

    def test_reproduced_needs_a_verifier_who_says_it_reran_it(self):
        for basis, want in (("reran", "reproduced"), ("read", "interpretive"), (None, "interpretive")):
            with tempfile.TemporaryDirectory() as tmp:
                ws = make_repo(tmp, rounds=1)
                run(ws, {**self.NEG, "basis": basis})
                dead = next(e for e in ws.ledger() if e["kind"] == "dead_end")
                self.assertEqual(dead["claim_type"], want, basis)
                gated = next(e for e in ws.ledger() if e["kind"] == "result")
                self.assertEqual(gated["claim_type"], "checked")            # a label cannot outrank the gate

    def test_an_entry_is_superseded_not_deleted_and_an_overturned_dead_end_reopens_its_direction(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, self.NEG)
        dead = next(e for e in ws.ledger() if e["kind"] == "dead_end")
        self.assertEqual(ws.directions()["D2"]["excluded_by"], dead["id"])
        with self.assertRaises(HamError):
            engine.ledger_add(ws, "fact", "x" * 50, "", [], supersedes=["E999"])
        new = engine.ledger_add(ws, "fact", "Random x does beat the champion once the draw count passes ten thousand.",
                                "toy quadratic", ["notes/rerun.log"], supersedes=[dead["id"]])
        led = ws.ledger()
        self.assertEqual(len(led), len([e for e in led]))                   # nothing was removed
        self.assertIn(dead["id"], [e["id"] for e in led])
        self.assertEqual(engine.superseded(led), {dead["id"]: new})
        d2 = ws.directions()["D2"]
        self.assertEqual((d2["status"], d2["reopened_by"]), ("open", new))
        self.assertNotIn("excluded_by", d2)
        text = ws.p("ledger.md").read_text()
        self.assertIn(f"### {dead['id']} (superseded by {new})", text)
        self.assertNotIn(f"- {dead['id']} [", text)                         # gone from the index agents load
        self.assertIn(f"- {new} [fact, vouched]", text)
        self.assertEqual(engine.near("random x does beat the champion once the draw count passes ten thousand", led), [new])

    def test_a_verdict_that_confirms_something_malformed_enters_nothing(self):
        for extra, needle in (({"kind": "proven"}, "kind: result, fact or dead_end"), ({"basis": "felt right"}, "basis: reran")):
            with tempfile.TemporaryDirectory() as tmp:
                ws = make_repo(tmp, rounds=1)
                run(ws, {"confirm_extra": extra})
                self.assertIn("R001.verify.P1", ws.state()["failed"])
                self.assertEqual(ws.ledger(), [])                           # fail closed: nothing entered,
                self.assertEqual({e["status"] for e in ws.record()}, {"rejected"})     # and nothing accepted
                problems = [p for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "task_failed"
                            for p in e["problems"]]
                self.assertTrue(any(needle in p for p in problems), problems)


class Settled(unittest.TestCase):
    """What a round has accepted stays accepted, and what an agent writes cannot break the steps after it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_an_accepted_draft_is_not_reopened_by_what_a_sibling_reserves_later(self):
        ws = make_repo(self.tmp.name, rounds=9)
        sc = {"approach": {"R002.P1": "tabu search: short memory"}}
        run(ws, sc, until=lambda v: v["round"] == 2 and v["phase"] == "prove")
        with ws.lock():
            st = ws.state()
            fake_agent.act(str(ws.p("prompts", "R002.prove.P1.json")), sc)
            st["tasks"]["R002.prove.P1"]["state"] = "submitted"
            ws.save_state(st)
        engine.step(ws)
        st = ws.state()
        self.assertEqual(st["tasks"]["R002.prove.P1"]["state"], "done")
        # P2 asks for nearly the same approach afterwards: P1 handed it in first, so it is not P2's
        ok, said = engine.reserve(ws, st, "R002.prove.P2", "annealing: long steps", 5)
        self.assertTrue(ok, said)
        ok, said = engine.reserve(ws, st, "R002.prove.P2", "tabu search: short memory list", 7)
        self.assertFalse(ok)
        self.assertIn("P1 of this round has already taken nearly this approach", said)
        rec = st["tasks"]["R002.prove.P2"]       # and what it had reserved before is still its own
        self.assertEqual((rec["approach"], rec["approach_t"]), ("annealing: long steps", 5))
        # a reservation that got in anyway (an older hub, a race) does not send P1's draft back
        rec.update(approach="tabu search: short memory list", approach_t=1)
        ws.save_state(st)
        engine.step(ws)
        st = ws.state()
        self.assertEqual((st["tasks"]["R002.prove.P1"]["state"], st["issued"]["R002.prove.P1"]), ("done", 1))

    def test_a_confirmed_statement_that_is_not_text_is_refused_before_it_reaches_the_ledger(self):
        ws = make_repo(self.tmp.name, rounds=1)
        path = ws.p("rounds", "v.json")
        t = engine.Task("R001.verify.P1", "verifier", {"verdict": path}, engine.check_verdict, {})
        good = {"kind": "fact", "statement": "the swap step never increases the cost on any instance tried",
                "evidence": "ran it", "basis": "reran"}
        for bad, field in (({"statement": ["the swap step never", "increases cost"]}, "statement"),
                           ({"evidence": {"ran": True}}, "evidence"), ({"conditions": ["n < 5"]}, "conditions"),
                           ({"supersedes": "E001"}, "supersedes")):
            ws.write_json(path, {"verdict": "accept", "summary": "ok", "reading": "yes, it does",
                                 "checks": [{"what": "ran", "result": "pass"}], "objections": [],
                                 "confirmed": [{**good, **bad}]})
            self.assertTrue(any(f"confirmed[0].{field}" in e for e in t.problems(ws, ws.state())), field)
        self.assertEqual(engine.near(["a", "list"], [{"id": "E001", "statement": ["already", "poisoned"]}]), [])

    def test_extending_a_run_in_its_final_phase_forgets_the_final_tasks(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, until=lambda v: v["phase"] == "write")
        self.assertIn("F.write", ws.state()["tasks"])
        engine.extend(ws, rounds=1)
        self.assertEqual([k for k in ws.state()["tasks"] if k.startswith("F.")], [])
        v = run(ws)
        self.assertEqual((v["status"], ws.state()["round"]), ("done", 2))


if __name__ == "__main__":
    unittest.main()
