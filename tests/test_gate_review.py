"""What the hub is willing to believe from a score, a check or a review: a held-out evaluator agents never see, a
jump in score that needs a verifier of another model family, changes to the files that decide how a check runs,
and reviews that have to name an input of their own."""
import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, engine, gate, hub as hubmod, render  # noqa: E402
from hamstercule.ws import Workspace, globbed  # noqa: E402
from test_board import CALC, MUL, Hub  # noqa: E402
from test_meet import Steps, kinds, said  # noqa: E402
from test_rounds import SCORE_PY, make_repo, run, work  # noqa: E402
from test_team import Team  # noqa: E402

SECRET = "4242.5"           # what the held-out evaluator prints: easy to look for where it must not be


def held_out(ws, script, margin=0.0):
    """Give a round workspace a held-out evaluator whose files live under .hamstercule/local/, and re-freeze."""
    path = ws.p("local", "heldout.py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    cfg = ws.p("config.toml").read_text()
    cfg = cfg.replace('heldout_cmd = ""', 'heldout_cmd = "python3 .hamstercule/local/heldout.py {artifact}"')
    cfg = cfg.replace("heldout_margin = 0.0", f"heldout_margin = {margin}")
    ws.p("config.toml").write_text(cfg)
    ws = Workspace(ws.root)
    ws.freeze()
    return ws


def published(ws) -> str:
    """Everything in the workspace an agent can read: all of it except local/."""
    return "\n".join(f.read_text(errors="replace") for f in ws.dir.rglob("*")
                     if f.is_file() and "local" not in f.relative_to(ws.dir).parts[:1])


class HeldOut(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_gain_the_held_out_evaluator_does_not_confirm_is_held_back_and_its_score_never_shown(self):
        ws = held_out(make_repo(self.tmp.name, rounds=1), f'print("score", {SECRET})\n')     # never improves
        run(ws)
        st = ws.state()
        self.assertEqual(st["champion"]["source"], "baseline")              # nothing was promoted
        rec = {e["slot"]: e for e in ws.record()}
        for e in rec.values():
            self.assertEqual(e["status"], "rejected")
            self.assertIn("held-out evaluator", e["held_back"])
            self.assertTrue(any(o["by"] == "heldout" for o in e["objections"]))
        self.assertEqual(ws.read_json(ws.p("local", "heldout", "R001-P1.json"))["score"], float(SECRET))
        self.assertTrue(ws.p("local", "heldout", "baseline.json").exists())   # what it was compared with
        events = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "held_back"]
        self.assertEqual(sorted(e["source"] for e in events), ["R001/P1", "R001/P2", "R001/P3"])
        # with nobody in the loop, each gets a research task on the board instead of waiting for a person
        for _ in range(2):                                                  # once each, however often it steps
            with ws.lock():
                bst = board.load(ws)
                board.step(ws, bst, 0)
                board.save(ws, bst)
        asked = [board.descriptor(ws, i) for i in bst["items"]]
        self.assertEqual(sorted(d["title"] for d in asked if d["kind"] == "research"),
                         [f"Is the held-back candidate R001/P{n} a real gain?" for n in (1, 2, 3)])
        # the score is in no prompt, digest, record, gate result or event: only in local/, and in the hub's status
        self.assertNotIn(SECRET, published(ws))
        status = render.status_text(ws, st)
        self.assertIn("held back", status)
        self.assertIn(SECRET, status)
        self.assertIn("held-out evaluator", ws.p("record.md").read_text())

    def test_a_gain_it_confirms_is_promoted_and_a_margin_lets_a_level_score_through(self):
        better = SCORE_PY.replace('"target.json"', '".hamstercule/local/secret.json"')
        ws = held_out(make_repo(self.tmp.name, rounds=1), better)
        ws.p("local", "secret.json").write_text("[3.5, -2.0, 4.5]")
        run(ws)
        self.assertEqual(ws.state()["champion"]["source"][:4], "R001")
        self.assertFalse(any(e.get("held_back") for e in ws.record()))

        with tempfile.TemporaryDirectory() as tmp:     # a score that stays level is let through by a margin
            ws = held_out(make_repo(tmp, rounds=1), f'print("score", {SECRET})\n', margin=0.5)
            run(ws)
            self.assertEqual(ws.state()["champion"]["source"][:4], "R001")


class Surprise(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_jump_far_past_earlier_gains_is_told_to_its_verifier_and_flagged_when_nobody_else_can_check(self):
        ws = make_repo(self.tmp.name, rounds=1)
        run(ws, until=lambda v: v["phase"] == "prove")
        with ws.lock():                 # as if two earlier champions had each gained a little
            st = ws.state()
            st["gains"] = [0.5, 1.0]
            ws.save_state(st)
        run(ws, until=lambda v: v["phase"] == "verify")
        tid = next(t for t in ws.state()["tasks"] if ".verify." in t)
        self.assertTrue(ws.state()["tasks"][tid]["other_family"])          # the hub waits for another family
        prompt = ws.p("prompts", f"{tid}.md").read_text()
        self.assertIn("more than 3 times the largest gain any earlier champion made (1)", prompt)
        self.assertIn("Special-casing", prompt)
        run(ws)
        st = ws.state()
        self.assertEqual(st["champion"]["source"][:4], "R001")             # no team: promoted, and said so
        champ = next(e for e in ws.record() if e.get("champion"))
        self.assertIn("No verifier of another model family", champ["surprise"])
        self.assertTrue(any(e["event"] == "surprise" for e in ws.read_jsonl(ws.p("events.jsonl"))))
        self.assertIn("Score jump", ws.p("record.md").read_text())

    def test_a_jump_is_promoted_only_when_another_family_accepted_it_if_the_run_has_one(self):
        ws = make_repo(self.tmp.name, rounds=1)
        members = {"alice": {"owner": "alice", "family": "claude", "roles": ["prove", "verify"], "qualified": True},
                   "bob": {"owner": "bob", "family": "claude", "roles": ["verify"], "qualified": True},
                   "carol": {"owner": "carol", "family": "openai", "roles": ["verify"], "qualified": True}}
        ws.write_json(ws.p("team.json"), {"members": members})
        st = ws.state()
        st.update(gains=[0.5, 1.0], round=1)
        st["tasks"] = {"R001.prove.P1": {"node": "alice"}}

        def entry():
            return {"round": 1, "slot": "P1", "gate_score": -9.5, "status": "accepted", "objections": []}
        e = entry()
        engine.hold(ws, st, e, {"claude"})                                  # only the prover's own family looked
        self.assertEqual(e["status"], "rejected")
        self.assertIn("needs one of another family", e["held_back"])
        self.assertEqual(e["objections"][0]["severity"], "major")
        e = entry()
        engine.hold(ws, st, e, {"openai"})
        self.assertEqual(e["status"], "accepted")
        self.assertIn("(openai) accepted it", e["surprise"])
        members["carol"]["family"] = "claude"                              # nobody else on the run to ask
        ws.write_json(ws.p("team.json"), {"members": members})
        e = entry()
        engine.hold(ws, st, e, {"claude"})
        self.assertEqual(e["status"], "accepted")
        self.assertIn("No verifier of another model family", e["surprise"])
        e = entry()
        engine.hold(ws, {**st, "gains": [10.0, 20.0]}, e, {"claude"})      # an ordinary gain: nothing to say
        self.assertEqual((e["status"], e.get("surprise")), ("accepted", None))


class SurpriseShared(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_the_hub_keeps_a_surprising_draft_for_another_family_and_promotes_only_what_it_accepted(self):
        t = Team(self.tmp.name, rounds=1)
        self.addCleanup(t.close)
        alice, bob, carol = (t.nodes[n] for n in ("alice", "bob", "carol"))
        team = t.hub.team()
        team["members"]["carol"]["family"] = "other"
        t.hub.save_team(team)
        t.play(until=lambda v: v["phase"] == "prove", nodes=[alice])
        with t.ws.lock():               # as if two earlier champions had each gained a little
            st = t.ws.state()
            st["gains"] = [0.5, 1.0]
            t.ws.save_state(st)
        t.play(until=lambda v: v["phase"] == "verify", nodes=[alice])   # alice wrote every draft, on a claude model
        self.assertEqual(len(carol.next(1)["tasks"]), 1)                # carol is around, and takes one
        t.hub.cycle(now=t.clock)
        t.clock += 60                                                   # long past the usual moment's wait
        self.assertEqual(bob.next(4)["tasks"], [])                      # still left for a family other than alice's
        t.clock += 200                                                  # carol has not been heard from since
        self.assertGreaterEqual(len(bob.next(4)["tasks"]), 1)
        for n in (bob, carol):
            for tid in list(n.cfg["leases"]):
                fake_agent.act(str(n.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
                self.assertTrue(n.submit(tid)["ok"], tid)
        t.play()
        rec = t.ws.record()
        champ = next(e for e in rec if e.get("champion"))           # the draft carol accepted
        self.assertIn("(other) accepted it", champ["surprise"])
        held = [e for e in rec if e.get("held_back")]                # those only bob, of alice's family, accepted
        self.assertTrue(held)
        self.assertTrue(all("needs one of another family" in e["held_back"] for e in held))


class Guarded(Steps):
    def submitted(self, title, sub, base, check="tests", kind="do"):
        with self.ws.lock():
            st = board.load(self.ws)
            a = board.post(self.ws, st, title, "x", kind, check, (), "human", True, 0)
            board.step(self.ws, st, 1)
            rec = st["tasks"][f"{a}.do"]
            path = self.ws.abs(rec["files"][0])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# report\n\n## What changed\n\n" + "What I did and how I checked it. " * 30 + "\n\n## How it was checked\n\nRan it.\n")
            rec.update(state="submitted", node="alice", sub=sub, base=base)
            board.step(self.ws, st, 2)
            board.save(self.ws, st)
        return a

    def test_the_default_globs_cover_test_configuration_at_any_depth(self):
        pats = self.ws.cfg["board"]["guarded"]
        for f in ("conftest.py", "tests/unit/conftest.py", "pytest.ini", "pkg/tox.ini", "setup.cfg", "jest.config.ts",
                  "web/vitest.config.mjs", ".mocharc.yml", ".github/workflows/ci.yml"):
            self.assertTrue(globbed(pats, f), f)
        for f in ("myconftest.py", "calc.py", "docs/pytest.md", ".github/CODEOWNERS"):
            self.assertFalse(globbed(pats, f), f)

    def test_a_change_to_how_checks_run_is_checked_alone_and_said(self):
        ws = self.ws
        base, (conf, cold1, cold2) = self.changes(("tests/conftest.py", "collect_ignore = ['test_calc.py']\n"),
                                                  ("A.md", "a\n"), ("B.md", "b\n"))
        g = self.submitted("speed up tests", conf, base)
        c1, c2 = self.submitted("a", cold1, base), self.submitted("b", cold2, base)
        st = board.load(ws)
        self.assertEqual(st["items"][g]["guarded"], ["tests/conftest.py"])
        self.assertIn("tests/conftest.py", said(ws, g, "guarded"))
        board.work(Hub(ws), 100)
        st = board.load(ws)
        self.assertEqual([st["items"][i]["state"] for i in (g, c1, c2)], ["completed"] * 3)
        self.assertNotIn("batch", json.dumps(ws.read_json(ws.p("board", g, "check.1.json"))))   # checked alone

    def test_a_change_without_such_files_is_not_marked(self):
        base, (sub,) = self.changes(("calc.py", CALC + MUL))
        a = self.submitted("mul", sub, base)
        self.assertNotIn("guarded", board.load(self.ws)["items"][a])
        self.assertNotIn("guarded", kinds(self.ws, a))


class NoVerdict(unittest.TestCase):
    """The machinery failed, not the candidate: nothing is written about it, and the board goes on."""
    DOWN = {"ok": False, "exit": None, "tail": "not run on the cluster: down", "error": "not run on the cluster: down",
            "log": ""}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def drafted(self, **cfg):
        """A round whose three drafts are written and not scored yet."""
        ws = make_repo(self.tmp.name, rounds=1, **cfg)
        run(ws, until=lambda v: v["phase"] == "prove" and v["tasks"])
        work(ws)
        return ws

    def test_only_the_candidate_without_a_verdict_stays_unscored_and_it_is_scored_later(self):
        ws = self.drafted()
        path = lambda n: ws.p("rounds", "R001", f"P{n}", "gate.json")
        art = lambda n: ws.read_json(path(n).with_name("claim.json"))["candidate"]["artifact"]
        first, crash = art(1), art(2)
        local = {n: gate.run_eval(ws, art(n))["score"] for n in (1, 2, 3)}

        def away(cmd, artifact, crashes=False):
            if artifact == first:
                raise gate.NoVerdict("down")
            if crashes and artifact == crash:
                raise ValueError("a real crash")
            return {"exit": 0, "tail": "", "log": f"score {local[2 if artifact == crash else 3]}"}
        ws.offload = lambda *a: away(*a, crashes=True)
        with self.assertRaises(ValueError):                 # not hidden behind the NoVerdict before it
            engine.step(ws)
        self.assertEqual([path(n).exists() for n in (1, 2, 3)], [False, False, True])
        ws.offload = away
        with self.assertRaises(gate.NoVerdict):
            engine.step(ws)
        self.assertEqual([path(n).exists() for n in (1, 2, 3)], [False, True, True])
        ws.offload = lambda *a: None                        # it works again
        engine.step(ws)
        self.assertEqual({n: ws.read_json(path(n))["score"] for n in (1, 2, 3)}, local)

    def test_no_verdict_in_a_repeat_or_the_held_out_run_leaves_the_candidate_unscored(self):
        ws = self.drafted(confirm=2)
        gates = lambda: list(ws.p("rounds", "R001").glob("P*/gate.json"))
        real, seen = gate.run_eval, set()

        def repeat(ws, artifact, cmd=None):
            if artifact in seen:
                raise gate.NoVerdict("down")
            seen.add(artifact)
            return real(ws, artifact, cmd)
        with mock.patch.object(gate, "run_eval", repeat), self.assertRaises(gate.NoVerdict):
            engine.step(ws)
        self.assertEqual(gates(), [])
        ws.cfg["eval"]["heldout_cmd"] = "python3 score.py {artifact} # held out"

        def heldout(ws, artifact, cmd=None):
            if cmd and artifact not in ("base.json", ws.state()["champion"]["stored"]):
                raise gate.NoVerdict("down")
            return real(ws, artifact, cmd)
        with mock.patch.object(gate, "run_eval", heldout), self.assertRaises(gate.NoVerdict):
            engine.step(ws)
        self.assertEqual(gates(), [])

    def test_a_job_the_cluster_lost_is_no_verdict_and_one_it_timed_out_is_a_failed_score(self):
        t = Team(self.tmp.name, names=())
        self.addCleanup(t.close)
        ws = t.hub.ws
        with mock.patch.object(board, "offloaded", return_value=True), \
                mock.patch.object(board, "run_remote", return_value=self.DOWN) as remote:
            with self.assertRaisesRegex(gate.NoVerdict, "not run on the cluster: down"):
                t.hub.offload_eval("true", "base.json")
            with mock.patch.object(gate.subprocess, "Popen", side_effect=AssertionError("scored on the hub")), \
                    mock.patch.object(hubmod, "git", return_value="score.py\0"), self.assertRaises(gate.NoVerdict):
                gate.run_eval(ws, "base.json")
            # what a hanging candidate printed does not make it the machinery's failure
            for tail in ("", "went silent"):
                remote.return_value = {**self.DOWN, "error": "", "tail": tail, "timed_out": 900, "executor": "pve1"}
                res = gate.run_eval(ws, "base.json")
                self.assertEqual((res["ok"], res["error"]), (False, "evaluator timed out after 900s on pve1"))

    def test_the_board_goes_on_while_scoring_waits_longer_each_time_and_says_why_once(self):
        t = Team(self.tmp.name, names=("alice",), rounds=1)
        self.addCleanup(t.close)
        hub, t0 = t.hub, t.clock
        t.play(until=lambda v: v["phase"] == "prove")
        hub.inline = False                                  # as served: work() is called by its own thread
        for _ in range(10):
            for task in t.nodes["alice"].next(1)["tasks"]:
                fake_agent.act(task["prompt_file"][:-3] + ".json")
                self.assertTrue(t.nodes["alice"].submit(task["id"])["ok"])
            hub.cycle(now=t0)
        self.assertTrue(t.ws.state()["gates_due"])
        gates = lambda: list(t.ws.p("rounds", "R001").glob("P*/gate.json"))
        with mock.patch.object(board, "offloaded", return_value=True), \
                mock.patch.object(board, "run_remote", return_value=self.DOWN) as remote, \
                mock.patch.object(board, "work", return_value=False) as landing:
            def asked(at):
                remote.reset_mock(), landing.reset_mock()
                did = hub.work(t0 + at)
                landing.assert_called_once()                # whatever became of the scoring
                self.assertEqual(did, remote.called)
                return remote.called
            at = 0
            for wait in (60, 120, 240, 480, 900, 900):
                self.assertTrue(asked(at))
                self.assertFalse(asked(at + 2))
                self.assertFalse(asked(at + wait - 1))
                at += wait
            self.assertEqual(gates(), [])
            (said,) = t.events("score_infra")
            self.assertEqual((said["why"], said["wait"]), (self.DOWN["error"], 60))
            self.assertIn("could not score: not run on the cluster: down", hubmod.log_line(said))
            remote.return_value = {**self.DOWN, "error": "it ran past its time"}
            self.assertTrue(asked(at))                      # another reason is said too
            self.assertEqual(len(t.events("score_infra")), 2)
            at += 900
            with mock.patch.object(engine, "step", side_effect=ValueError("a real crash")), \
                    self.assertRaises(ValueError):
                hub.work(t0 + at)
        hub.work(t0 + at)                                   # scoring works again
        self.assertEqual(len(gates()), 3)
        self.assertEqual((hub.score_at, hub.score_wait, hub.score_told), (0, 60, set()))


if __name__ == "__main__":
    unittest.main()
