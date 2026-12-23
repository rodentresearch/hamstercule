"""Near copies of scored candidates are not evaluated (round.skip_repeats): what is skipped, what never is, what the
record says, and what a restart leaves as it was. Scripted agents, and an evaluator that really runs."""
import os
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
from hamstercule import engine, gate, lineage  # noqa: E402
from hamstercule.ws import HamError, Workspace, load_config  # noqa: E402

SCORE = """import pathlib, sys
with open("runs.txt", "a") as f:
    print(sys.argv[1], file=f)
at, ns = pathlib.Path(sys.argv[1]), {}
exec((at / "solver.py" if at.is_dir() else at).read_bytes().decode("latin-1").replace(chr(0), ""), ns)
print("score", ns["solve"]([1, 2, 3]))
"""
BASE = "def solve(xs):\n    return 0\n"
ONE = """def solve(xs):
    total = 0
    for x in xs:
        if x > 1:
            total += x * x
    return total
"""
RENAMED = """# my own idea
def solve(values):
    acc = 0
    for item in values:
        if item > 1:
            acc += item * item      # squares
    return acc
"""
OTHER = "def solve(xs):\n    return max(sorted(xs)[-1] * 7, len(xs)) + sum(map(abs, xs))\n"
BROKEN = ONE.replace("return total", "return total / 0")


class Repeats(unittest.TestCase):
    def start(self, on=True, **cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "solver.py").write_text(BASE)
        (root / "score.py").write_text(SCORE)
        ws = engine.init(root, "toy", "max", "python3 score.py {artifact}")
        text = ws.p("config.toml").read_text()
        for k, v in {"protected": '["score.py"]', "rounds": "4", "skip_repeats": str(on).lower(), **cfg}.items():
            text, n = re.subn(rf"(?m)^(# )?{k} = .*$", f"{k} = {v}", text, count=1)
            self.assertEqual(n, 1, k)
        ws.p("config.toml").write_text(text)
        ws.p("problem.md").write_text("# toy\n\nMaximise the score.\n")
        ws = Workspace(root)
        ws.freeze()
        engine.set_baseline(ws, "solver.py")
        (root / "runs.txt").unlink()
        return ws

    def switch(self, ws, on):
        """The owner changes the setting during the run."""
        at = ws.p("config.toml")
        at.write_text(re.sub(r"(?m)^skip_repeats = .*$", f"skip_repeats = {str(on).lower()}", at.read_text()))
        ws = Workspace(ws.root)
        ws.freeze()
        return ws

    def hand_in(self, ws, arts):
        """Do what is open with the scripted agent; the round's provers hand in `arts`: text, bytes or {name: text}."""
        with ws.lock():
            st = ws.state()
            for tid, rec in st["tasks"].items():
                if rec["state"] != "open":
                    continue
                R, *_, slot = tid.split(".")
                fake_agent.act(str(ws.p("prompts", f"{tid}.json")), {
                    "slots": len(arts), "verifier": {f"{R}.{p}": "sloppy" for p in ("P1", "P2")},
                    "plan": {"R001": {"slots": [{"direction": d} for d in ("D1", "D3")[:len(arts)]]}},
                    "prover": {f"{R}.P1": "negative", f"{R}.P2": "negative"}})
                if ".prove." in tid:
                    art, d = arts[int(slot[1:]) - 1], ws.p("rounds", R, slot)
                    at = d / "work" / ("pkg" if isinstance(art, dict) else "solver.py")
                    for name, body in art.items() if isinstance(art, dict) else [("", art)]:
                        (at / name).parent.mkdir(parents=True, exist_ok=True)
                        (at / name).write_bytes(body if isinstance(body, bytes) else body.encode())
                    claim = ws.read_json(d / "claim.json")
                    claim["claims"][0]["statement"] = "the candidate scores what is claimed"
                    ws.write_json(d / "claim.json", {**claim, "method": "scripted", "candidate": {
                        "artifact": ws.rel(at), "claimed_score": 1, "repro": "python3 score.py"}})
                rec["state"] = "submitted"
            ws.save_state(st)

    def round(self, ws, *arts):
        """Run the round that is on to its end; its attempts."""
        n = ws.state()["round"]
        for _ in range(12):
            v = engine.step(ws)
            if v["round"] > n or v["done"]:
                return [e for e in ws.record() if e["round"] == n]
            self.hand_in(ws, arts)
        self.fail("the round did not end")

    def to_gate(self, ws, *arts):
        """Go on until this round's drafts wait for the evaluator, and stop there."""
        for _ in range(12):
            engine.step(ws, gates=False)
            if ws.state().get("gates_due"):
                return
            self.hand_in(ws, arts)
        self.fail("no candidate came to the gate")

    def runs(self, ws):
        """Which attempts the evaluator ran on, in order."""
        at = ws.root / "runs.txt"
        return ["/".join(a.split("/")[2:4]) for a in at.read_text().split()] if at.exists() else []

    def test_a_renamed_copy_is_not_evaluated_and_the_record_names_what_it_repeats(self):
        ws = self.start()
        self.assertEqual(self.round(ws, ONE)[0]["status"], "accepted")
        e, = self.round(ws, RENAMED)
        self.assertEqual(self.runs(ws), ["R001/P1"])
        self.assertEqual((e["status"], e["gate_ok"], e["gate_score"], e["champion"], e["objections"]),
                         ("repeat", None, None, False, []))
        self.assertEqual(e["repeats"], {"source": "R001/P1", "similarity": 1.0, "score": 13.0})
        self.assertEqual(ws.state()["champion"]["source"], "R001/P1")
        said = "Not evaluated: its candidate is nearly the same as that of R001/P1, which scored 13.0 (similarity 1.000)"
        engine.step(ws)
        for at in (ws.p("record.md"), ws.p("rounds", "R002", "summary.md"), ws.p("rounds", "R003", "digest.md")):
            self.assertIn(said, at.read_text(), at.name)
        # neither a failure nor a dead end
        self.assertFalse(lineage.LineageGraph.from_records(ws.record()).get("R002/P1").failed)
        self.assertFalse([x for x in ws.ledger() if x["kind"] == "dead_end" or x["origin"] == "R002/P1"])
        self.assertEqual(ws.directions()[e["direction"]]["status"], "open")
        self.assertFalse([x for x in ws.read_jsonl(ws.p("events.jsonl")) if x["event"] == "scored" and not x["ok"]])

    def test_with_the_setting_off_the_copy_is_evaluated(self):
        ws = self.start(on=False)
        self.round(ws, ONE)
        e, = self.round(ws, RENAMED)
        self.assertEqual(self.runs(ws), ["R001/P1", "R002/P1"])
        self.assertEqual((e["status"], e["gate_score"]), ("scored", 13.0))
        self.assertNotIn("repeats", e)
        self.assertFalse(ws.p("local", "novelty").exists())

    def test_of_two_alike_in_one_round_the_first_is_evaluated(self):
        ws = self.start()
        a, b = self.round(ws, ONE, RENAMED)
        self.assertEqual(self.runs(ws), ["R001/P1"])
        self.assertEqual((a["status"], b["status"], b["repeats"]["source"]), ("accepted", "repeat", "R001/P1"))

    def test_a_copy_of_one_that_failed_is_evaluated(self):
        ws = self.start()
        a, b = self.round(ws, BROKEN, BROKEN.replace("total", "t"))
        self.assertEqual((a["status"], b["status"]), ("rejected", "rejected"))
        self.assertEqual(self.runs(ws), ["R001/P1", "R001/P2"])

    def test_what_differs_or_cannot_be_compared_is_evaluated(self):
        for first, then in ((ONE, OTHER), (ONE.encode() + b"#\0", ONE.encode() + b"#\0"),
                            ({"solver.py": ONE}, {"solver.py": ONE}), (ONE.encode() + b"#\xff", ONE.encode() + b"#\xff")):
            with self.subTest(then=str(then)[:40]):
                ws = self.start()
                self.round(ws, first)
                self.round(ws, then)
                self.assertEqual(self.runs(ws), ["R001/P1", "R002/P1"])

    def test_the_threshold_is_the_configured_one(self):
        tuned = ONE.replace("x > 1", "x > 2")
        for limit, status in (("0.3", "repeat"), ("1.0", "scored")):
            ws = self.start(repeat_similarity=limit)
            self.round(ws, ONE)
            self.assertEqual(self.round(ws, tuned)[0]["status"], status)
        at = ws.root / "bad.toml"
        at.write_text("[round]\nrepeat_similarity = 1.5\n")
        with self.assertRaises(HamError):
            load_config(at)

    def test_a_restart_changes_no_decision_and_makes_no_profile_again(self):
        ws = self.start()
        self.to_gate(ws, ONE, RENAMED)
        with unittest.mock.patch.object(gate, "run_eval", side_effect=gate.NoVerdict("no machine")):
            with self.assertRaises(gate.NoVerdict):
                engine.step(ws)
        self.assertFalse(ws.p("rounds", "R001", "P2", "gate.json").exists())    # nothing to repeat yet
        ws = Workspace(ws.root)
        with unittest.mock.patch.object(engine, "profiled", wraps=engine.profiled) as made:
            a, b = self.round(ws, ONE, RENAMED)
            self.assertEqual({c.args[1] for c in made.call_args_list}, {b["artifact"]})     # P1's was kept
        self.assertEqual((a["status"], b["status"]), ("accepted", "repeat"))
        # one that was to be evaluated still is, whatever has been scored since
        self.to_gate(ws, OTHER)
        with unittest.mock.patch.object(gate, "run_eval", side_effect=gate.NoVerdict("no machine")):
            with self.assertRaises(gate.NoVerdict):
                engine.step(ws)
        kept = engine.novelty_file(ws, "R001/P1")
        ws.write_json(kept, {**ws.read_json(kept), "profile": ws.read_json(engine.novelty_file(ws, "R002/P1"))["profile"]})
        self.assertEqual(self.round(ws, OTHER)[0]["status"], "accepted")
        # and one that was not stays so with the setting off
        self.to_gate(ws, OTHER.replace("xs", "ys"))
        with unittest.mock.patch.dict(engine.EXIT, verify=unittest.mock.Mock(side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                engine.step(ws)
        self.assertEqual(self.round(self.switch(ws, False))[0]["status"], "repeat")

    def test_switched_on_later_it_knows_what_was_scored_before_unless_the_file_changed(self):
        for touch, status in ((False, "repeat"), (True, "scored")):
            with self.subTest(changed=touch):
                ws = self.start(on=False)
                e, = self.round(ws, ONE)
                if touch:
                    os.utime(ws.root / e["artifact"], (e["t"] + 60, e["t"] + 60))
                self.assertEqual(self.round(self.switch(ws, True), RENAMED)[0]["status"], status)


if __name__ == "__main__":
    unittest.main()
