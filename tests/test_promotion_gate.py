"""With eval.noise_gate on, a candidate replaces the champion only when its gain is more than noise: what is promoted, what
the record says, which scores are paid for once, and what stays as it was with the setting off. Scripted agents, and a
noisy evaluator that really runs."""
import collections
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import engine, gate  # noqa: E402
from hamstercule.ws import HamError, Workspace, load_config  # noqa: E402

# A solver's scores scatter around its mean, always in the same order; one that is not calm scatters more the better it is.
# It fails while the harness holds the workspace's lock, and for the solver named in the file `broken`.
SCORE = """import fcntl, pathlib, sys
with open(".hamstercule/.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
ns = {}
exec(pathlib.Path(sys.argv[1]).read_text(), ns)
mean, calm, note = ns["mean"](), ns["calm"](), ns["note"]()
name = f"{mean:g}" + ("" if calm else ",wild") + ("" if note == "plain" else "," + note)
with open("runs.txt", "a+") as f:
    f.seek(0)
    n = f.read().split().count(name)
    print(name, file=f)
broken = pathlib.Path("broken")
assert not broken.exists() or broken.read_text() != name
print("score", mean + (1 if calm else 1 + 8 * abs(mean)) * [0, 0.5, -0.5, 0.25, -0.25][n % 5])
"""


def solver(mean, calm=True, note="plain"):
    """A solver with each value in a function of its own, so that every value that changes is one block of its change."""
    return "\n\n".join(f"def {k}():\n    return {v!r}\n" for k, v in (("mean", mean), ("calm", calm), ("note", note)))


class NoiseGate(unittest.TestCase):
    def start(self, on=True, base=solver(0), mode="max", ablation="", **cfg):
        """A toy run whose champion is `base`, scored once. `ablation`: lines of that section; `cfg`: any other setting."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "solver.py").write_text(base)
        (root / "score.py").write_text(SCORE)
        ws = engine.init(root, "toy", mode, "python3 score.py {artifact}")
        text = ws.p("config.toml").read_text().replace("[ablation]\n", f"[ablation]\n{ablation}\n", 1)
        for k, v in {"protected": '["score.py"]', "rounds": "9", "stall_rounds": "0", "confirm": "5",
                     "noise_gate": str(on).lower(), **cfg}.items():
            text, n = re.subn(rf"(?m)^(# )?{k} = .*$", f"{k} = {v}", text, count=1)
            self.assertEqual(n, 1, k)
        ws.p("config.toml").write_text(text)
        ws.p("problem.md").write_text("# toy\n\nImprove the score.\n")
        ws = Workspace(root)
        ws.freeze()
        engine.set_baseline(ws, "solver.py")
        return ws

    def hand_in(self, ws, solvers):
        """Do what is open with the scripted agent; the round's provers hand in `solvers`, and each verifier accepts."""
        with ws.lock():
            st = ws.state()
            for tid, rec in st["tasks"].items():
                if rec["state"] != "open":
                    continue
                R, *_, slot = tid.split(".")
                fake_agent.act(str(ws.p("prompts", f"{tid}.json")), {
                    "slots": len(solvers), "verifier": {f"{R}.{p}": "sloppy" for p in ("P1", "P2")},
                    "plan": {"R001": {"slots": [{"direction": d} for d in ("D1", "D3")[:len(solvers)]]}},
                    "prover": {f"{R}.P1": "negative", f"{R}.P2": "negative"}})
                if ".prove." in tid:
                    d = ws.p("rounds", R, slot)
                    (d / "work" / "solver.py").write_text(solvers[int(slot[1:]) - 1])
                    claim = ws.read_json(d / "claim.json")
                    claim["claims"][0]["statement"] = "the candidate scores what is claimed"
                    ws.write_json(d / "claim.json", {**claim, "method": "scripted", "candidate": {
                        "artifact": ws.rel(d / "work" / "solver.py"), "claimed_score": 1, "repro": "python3 score.py"}})
                rec["state"] = "submitted"
            ws.save_state(st)

    def round(self, ws, *solvers, until=None):
        """Run the round that is on to its end; its attempts. `until`: or to when a task with this in its id is open."""
        n = ws.state()["round"]
        for _ in range(14):
            v = engine.step(ws)
            if v["round"] > n or v["done"]:
                return [e for e in ws.record() if e["round"] == n]
            if until and any(until in t for t, rec in ws.state()["tasks"].items() if rec["state"] == "open"):
                return []
            self.hand_in(ws, solvers)
        self.fail("the round did not end")

    def champion(self, ws):
        """Where the champion comes from, and the solver it is."""
        champ = ws.state()["champion"]
        return champ["source"], (ws.root / champ["stored"]).read_text()

    def runs(self, ws):
        """How often the evaluator ran on each solver."""
        return collections.Counter((ws.root / "runs.txt").read_text().split())

    def events(self, ws, kind):
        return [e for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == kind]

    def told(self, ws, R="R001"):
        """What a reader of the record, and one of the round's summary, is told."""
        return ws.p("record.md").read_text(), ws.p("rounds", R, "summary.md").read_text()

    # ---- what is promoted

    def test_only_a_gain_above_the_noise_is_promoted(self):
        for mode, up in (("max", 1), ("min", -1)):
            with self.subTest(mode=mode):
                ws = self.start(mode=mode)
                e, = self.round(ws, solver(0.2 * up))
                self.assertAlmostEqual(e["gate_score"], 0.2 * up)       # better on the mean of its five runs
                self.assertEqual(self.champion(ws), ("baseline", solver(0)))
                n = e["noise"]
                self.assertAlmostEqual(n["improvement"], 0.2)
                self.assertTrue(n["low"] < 0 < n["improvement"] < n["high"], n)
                self.assertEqual((n["passed"], n["failed"], n["scores"]), (False, ["bootstrap_ci"], [5, 5]))
                for text in self.told(ws):
                    self.assertIn(f"its gain over the champion (baseline) is 0.2, with a 95% interval of {n['low']:.6g} to "
                                  f"{n['high']:.6g} (5 scores against 5, not paired); failed: bootstrap_ci", text)
                # it is no failure and no dead end, and no agent was asked to verify it
                self.assertEqual((e["status"], e["objections"], e["champion"], e["confirmed"]), ("scored", [], False, 0))
                self.assertEqual((ws.directions()["D1"]["status"], ws.ledger()), ("open", []))
                self.assertFalse(list(ws.p("prompts").glob("*.verify.*")))
                e, = self.round(ws, solver(1 * up))
                prompt = ws.p("prompts", "R002.prove.P1.md").read_text()
                for text in (ws.p("rounds", "R002", "digest.md").read_text(), prompt):      # planner and prover know why
                    self.assertIn("Not promoted, since it may be noise: its gain over the champion (baseline) is 0.2", text)
                self.assertIn("better than the old one by more than noise: the 95% interval of its gain, from at least 5 "
                              "scores a side", prompt)
                self.assertEqual(self.champion(ws), ("R002/P1", solver(1 * up)))
                self.assertTrue(e["champion"] and e["noise"]["passed"] and e["noise"]["low"] > 0)
                self.assertIn("Noise gate passed: its gain over the champion (baseline) is 1, ", self.told(ws, "R002")[1])
                self.assertEqual([(x["source"], x["passed"], x["failed"]) for x in self.events(ws, "weighed")],
                                 [("R001/P1", False, ["bootstrap_ci"]), ("R002/P1", True, [])])

    def test_with_the_setting_off_both_are_promoted_and_nothing_is_added(self):
        ws = self.start(on=False)
        for mean, R in ((0.2, "R001"), (1, "R002")):
            e, = self.round(ws, solver(mean))
            self.assertEqual((self.champion(ws), e["status"]), ((f"{R}/P1", solver(mean)), "accepted"))
            self.assertNotIn("noise", e)
            self.assertEqual({"noise", "evaluator_sha256"} & set(ws.read_json(ws.p("rounds", R, "P1", "gate.json"))), set())
        self.assertEqual(self.runs(ws), {"0": 1, "0.2": 5, "1": 5})
        self.assertEqual((self.events(ws, "weighed"), ws.p("local").exists()), ([], False))
        self.assertNotIn("evaluator_sha256", ws.read_json(ws.p("baseline.json")))
        ws = self.start(mode="satisfy")         # nor where there is no score to compare
        self.round(ws, solver(0.2))
        self.assertEqual((self.champion(ws)[0], self.runs(ws)["0"]), ("R001/P1", 1))

    def test_the_config_says_how_sure_and_from_how_many_scores(self):
        for sure, champion in (("0.5", "R001/P1"), ("0.95", "baseline")):
            with self.subTest(sure):        # nor does a min_delta that lets a worse one through ask for less than a gain
                ws = self.start(confirm="3", noise_samples="3", noise_confidence=sure, min_delta="-0.1")
                e, = self.round(ws, solver(0.5))
                self.assertEqual((self.champion(ws)[0], e["noise"]["scores"], self.runs(ws)["0"]), (champion, [3, 3], 3))
                self.assertIn(f"with a {100 * float(sure):g}% interval of ", self.told(ws)[0])

    # ---- which scores are paid for

    def test_the_champion_is_scored_again_once(self):
        ws = self.start()
        self.round(ws, solver(0.2), solver(0.3))
        self.assertEqual(self.runs(ws), {"0": 5, "0.2": 5, "0.3": 5})   # the baseline's own score is the first of its five
        ws = Workspace(ws.root)                                         # a restart
        self.round(ws, solver(0.25))
        self.assertEqual(self.runs(ws)["0"], 5)
        (ws.root / "score.py").write_text(SCORE + "# a new version\n")  # what the old one gave says nothing now
        ws.freeze()
        self.round(ws, solver(0.15))
        self.assertEqual(self.runs(ws)["0"], 10)
        self.round(ws, solver(1))
        e, = self.round(ws, solver(1.2))        # the new champion was scored five times when it was a candidate
        self.assertEqual((e["noise"]["champion"][0], e["noise"]["scores"], e["status"]), ("R004/P1", [5, 5], "scored"))
        self.assertEqual((self.runs(ws)["1"], self.runs(ws)["0"]), (5, 10))
        self.assertFalse(ws.tampered())

    def test_a_run_the_machinery_lost_is_done_again_and_no_other(self):
        ws, real, again = self.start(), gate.run_eval, []

        def run_eval(there, artifact, cmd=None):
            if "/champion/" in artifact:
                again.append(artifact)
                if len(again) == 3:
                    raise gate.NoVerdict("no machine to run it on")
            return real(there, artifact, cmd)
        with unittest.mock.patch.object(gate, "run_eval", run_eval):
            with self.assertRaises(gate.NoVerdict):
                self.round(ws, solver(1))
            self.assertTrue(ws.state()["gates_due"])        # a hub tries again later
            self.assertIn("waiting to be scored", engine.step(ws, gates=False)["note"])
            self.round(ws)
        self.assertEqual((self.runs(ws), self.champion(ws)[0]), ({"0": 5, "1": 5}, "R001/P1"))

    def test_scores_of_two_evaluators_are_not_compared(self):
        for new, runs in ((SCORE, {"0": 5, "0.2": 5}), (SCORE + "# a new version\n", {"0": 6, "0.2": 10})):
            with self.subTest(restored=new == SCORE):
                ws, real = self.start(), gate.run_eval

                def run_eval(there, artifact, cmd=None):
                    if "/champion/" in artifact:            # written over while the champion is scored
                        (ws.root / "score.py").write_text("print(-100)")
                    return real(there, artifact, cmd)
                with unittest.mock.patch.object(gate, "run_eval", run_eval), self.assertRaises(gate.NoVerdict):
                    self.round(ws, solver(0.2))
                self.assertEqual(engine.step(ws)["status"], "halted")
                (ws.root / "score.py").write_text(new)
                ws.freeze()
                engine.resume(ws)
                self.round(ws)
                self.assertEqual((self.champion(ws)[0], self.runs(ws)), ("baseline", runs))

    def test_a_champion_that_fails_now_blocks_no_run(self):
        ws, real = self.start(), gate.run_eval

        def run_eval(there, artifact, cmd=None):
            if "/champion/" in artifact and self.runs(ws)["0"] == 3:
                (ws.root / "broken").write_text("0")
            return real(there, artifact, cmd)
        with unittest.mock.patch.object(gate, "run_eval", run_eval):
            e, = self.round(ws, solver(1))
        self.assertEqual((e["status"], e["noise"]["failed"], e["noise"]["scores"]), ("scored", ["samples"], [5, 3]))
        self.assertIn("(5 scores against 3, not paired); failed: samples: the champion failed when it was scored again: "
                      "evaluator exited 1", self.told(ws)[0])
        (ws.root / "broken").unlink()
        self.round(ws, solver(1.5))
        self.assertEqual(self.champion(ws)[0], "R002/P1")

    # ---- the other ways to become the champion

    def test_the_last_evaluation_replaces_only_a_champion_that_fails_it(self):
        both = solver(1), solver(2)
        for on, final, stays in ((False, "print(-mean())", "R001/P1"), (True, "print(-mean())", "R001/P2"),
                                 (True, "assert mean() < 2; print(-mean())", "R001/P1")):
            with self.subTest(on=on, final=final):
                ws = self.start(on, rounds="1", final_cmd='"python3 final.py {artifact}"')
                (ws.root / "final.py").write_text(f"import sys\nexec(open(sys.argv[1]).read())\n{final}\n")
                self.assertEqual([e["status"] for e in self.round(ws, *both)], ["accepted"] * 2)
                self.assertEqual((ws.state()["selected"], self.champion(ws)[0]), (stays, stays))
                self.assertEqual("The champion comes first" in ws.p("prompts", "F.write.md").read_text(), on)
        ws = self.start(rounds="1")             # nor is one that fell short presented
        self.round(ws, solver(0.2))
        self.assertEqual((ws.state()["selected"], self.champion(ws)[0]), (None, "baseline"))

    def test_a_champion_set_during_the_round_is_compared_with_too(self):
        for mean, stays in ((0.9, "baseline"), (0.3, "R002/P1")):
            with self.subTest(mean=mean):
                ws = self.start(rounds="2")
                self.round(ws, solver(0.2))
                self.round(ws, solver(1), until=".verify.")     # it beat the first baseline, and a verifier has it
                (ws.root / "other.py").write_text(solver(mean))
                engine.set_baseline(ws, "other.py")
                e, = self.round(ws)
                self.assertEqual((e["noise"]["champion"][2], len(self.events(ws, "weighed"))), (mean, 3))
                self.assertEqual((self.champion(ws)[0], ws.state()["selected"] or "baseline"), (stays, stays))

    def test_what_ablation_leaves_has_to_be_better_by_more_than_noise(self):
        ws = self.start(ablation="enabled = true\nconfirm_pruned = false")
        self.round(ws, solver(1, note="fancy"))
        self.assertEqual(self.champion(ws), ("R001/P1", solver(1)))
        self.assertEqual(self.runs(ws)["1"], 5)         # as a part, and four times more
        e, = self.round(ws, solver(1.2))                # its scores as it was handed in are not those of what is left
        self.assertEqual((e["noise"]["scores"], e["status"], self.runs(ws)["1"]), ([5, 5], "scored", 10))
        # without its calm the winner is as good on average, but no longer beyond doubt
        ws = self.start(base=solver(0, calm=False), ablation="enabled = true")
        e, = self.round(ws, solver(1))
        self.assertEqual((self.champion(ws), e["ablation"]["adopted"], self.runs(ws)["1,wild"]),
                         (("R001/P1", solver(1)), False, 5))
        for text in self.told(ws):
            self.assertRegex(text, r"the reduced change is not better by more than noise: its gain over the champion "
                                   r"\(baseline\) is 1, with a 95% interval of -[\d.]+ to [\d.]+ .*failed: bootstrap_ci")

    def test_a_champion_set_during_an_ablation_is_compared_with_too(self):
        ws, real = self.start(ablation="enabled = true", rounds="1"), engine.run_ablation
        (ws.root / "other.py").write_text(solver(0.9))

        def run_ablation(there, todo):
            engine.set_baseline(there, "other.py")
            real(there, todo)
        with unittest.mock.patch.object(engine, "run_ablation", run_ablation):
            e, = self.round(ws, solver(1, note="fancy"))
        self.assertEqual((e["noise"]["champion"][2], e["noise"]["failed"]), (0.9, ["bootstrap_ci"]))
        # it was verified and beat the champion before, yet the run's end does not make it the champion either
        self.assertEqual((e["status"], e["champion"], ws.state()["selected"], self.champion(ws)),
                         ("accepted", False, None, ("baseline", solver(0.9))))

    # ---- the settings

    def test_what_can_never_pass_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            at = Path(tmp) / "config.toml"

            def load(mode, text):
                at.write_text(f'[problem]\nmode = "{mode}"\n[eval]\n{text}\n')
                return load_config(at)["eval"]
            for mode, text, why in (
                    ("max", "noise_gate = true", "eval.confirm = 1 times, and eval.noise_samples asks for 5"),
                    ("min", "noise_gate = true\nconfirm = 3\nnoise_samples = 4", "eval.confirm = 3 times"),
                    ("max", "noise_samples = 1", "whole number of at least 2"),
                    ("max", "noise_samples = 2.5", "whole number of at least 2"),
                    ("max", "noise_confidence = 1", "from 0.5 to 0.999"),
                    ("max", "noise_confidence = nan", "from 0.5 to 0.999"),
                    ("max", "noise_gate = 1", "eval.noise_gate must be")):
                with self.subTest(text), self.assertRaisesRegex(HamError, why):
                    load(mode, text)
            self.assertTrue(load("max", "noise_gate = true\nconfirm = 5")["noise_gate"])
            self.assertFalse(load("max", "confirm = 1")["noise_gate"])          # off unless asked for
            load("satisfy", "noise_gate = true")                                # which has no score to compare


if __name__ == "__main__":
    unittest.main()
