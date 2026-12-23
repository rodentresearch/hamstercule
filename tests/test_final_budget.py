"""eval.final_budget limits how many candidates eval.final_cmd scores in a whole run: who gets the uses, what counts as
one, and what the result is presented by. The toy run of test_promotion_gate, with an evaluator of its own for the end."""
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import test_promotion_gate as toy  # noqa: E402
from hamstercule import engine, gate, render  # noqa: E402
from hamstercule.ws import HamError, load_config  # noqa: E402

solver = toy.solver
# Notes each candidate it runs on, and likes best what the rounds' evaluator likes least.
FINAL = """import sys
ns = {}
exec(open(sys.argv[1]).read(), ns)
print(f"{ns['mean']():g}" + ("" if ns["note"]() == "plain" else "," + ns["note"]()), file=open("final.txt", "a"))
"""


class FinalBudget(unittest.TestCase):
    hand_in, round, champion, runs = (getattr(toy.NoiseGate, k) for k in ("hand_in", "round", "champion", "runs"))

    def start(self, budget, final='print(-ns["mean"]())', **cfg):
        ws = toy.NoiseGate.start(self, False, **{"rounds": "2", "final_cmd": '"python3 final.py {artifact}"',
                                                 "final_budget": str(budget), **cfg})
        (ws.root / "final.py").write_text(FINAL + final + "\n")
        return ws

    def finish(self, ws):
        """Two rounds and the end, with three finalists: they score 3 (the champion), 2 and 1."""
        self.assertEqual([e["status"] for e in self.round(ws, solver(1), solver(2))], ["accepted"] * 2)
        self.round(ws, solver(3))
        self.assertEqual(ws.state()["status"], "done")

    def again(self, ws, mean):
        engine.extend(ws, rounds=1)
        self.round(ws, solver(mean))
        self.assertEqual(ws.state()["status"], "done")

    def seen(self, ws):
        """What eval.final_cmd ran on, in order."""
        at = ws.root / "final.txt"
        return at.read_text().split() if at.exists() else []

    def says(self, ws, text):
        """`ham status`, the final report, and who writes and who checks it are told this."""
        for told in (render.status_text(ws, ws.state()), ws.p("final", "report.md").read_text(),
                     ws.p("prompts", "F.write.md").read_text(), ws.p("prompts", "F.audit.md").read_text()):
            self.assertIn(text, told)

    def test_one_use_goes_to_the_champion_and_none_is_left_after_extend(self):
        ws = self.start(1)
        self.finish(ws)
        self.assertEqual((self.seen(ws), ws.state()["selected"]), (["3"], "R002/P1"))
        self.says(ws, "The result R002/P1 was scored by `eval.final_cmd`: -3.0. Uses of `eval.final_cmd` left: 0 of 1")
        self.again(ws, 0.5)                 # the same champion keeps its score
        self.says(ws, "The result R002/P1 was scored by `eval.final_cmd`: -3.0. Uses of `eval.final_cmd` left: 0 of 1")
        self.again(ws, 4)                   # a new one is the result all the same, by the score it has
        self.assertEqual((self.seen(ws), ws.state()["selected"], self.champion(ws)[0]), (["3"], "R004/P1", "R004/P1"))
        self.says(ws, "The result R004/P1 was not scored by `eval.final_cmd`: its score 4.0 is from `eval.cmd`. Uses of "
                      "`eval.final_cmd` left: 0 of 1")

    def test_off_every_finalist_is_scored_at_every_finish(self):
        ws = self.start(0)
        self.finish(ws)
        self.assertEqual((sorted(self.seen(ws)), ws.state()["selected"]), (["1", "2", "3"], "R001/P1"))
        self.again(ws, 4)
        self.assertEqual(len(self.seen(ws)), 6)
        self.assertNotIn("final_budget", render.status_text(ws, ws.state()) + ws.p("final", "report.md").read_text()
                         + ws.p("prompts", "F.write.md").read_text())
        self.assertFalse({"final_uses", "presented"} & set(ws.state()))

    def test_one_that_was_not_scored_is_not_chosen_over_one_that_was(self):
        ws = self.start(2)
        self.finish(ws)
        self.assertEqual((self.seen(ws), ws.state()["selected"]), (["3", "2"], "R001/P2"))
        for final, budget, stays, said in (
                ('assert ns["mean"]() < 3; print(1)', 1, "R002/P1", "The result R002/P1 failed `eval.final_cmd`: its score 3.0"),
                ('assert ns["mean"]() < 3; print(1)', 2, "R001/P2", "The result R001/P2 was scored by `eval.final_cmd`: 1.0")):
            with self.subTest(budget=budget):
                ws = self.start(budget, final)
                self.finish(ws)
                self.assertEqual((self.seen(ws), self.champion(ws)[0]), (["3", "2"][:budget], stays))
                self.says(ws, said)

    def test_a_reduced_champion_takes_two(self):
        for budget, seen in ((1, ["1"]), (3, ["1", "1,fancy"])):
            with self.subTest(budget=budget):
                ws = self.start(budget, rounds="1", ablation="enabled = true")
                self.round(ws, solver(1, note="fancy"))
                self.assertEqual((self.seen(ws), self.champion(ws)), (seen, ("R001/P1", solver(1))))
                self.says(ws, f"left: {budget - len(seen)} of {budget}")

    def test_a_stop_costs_the_use_and_no_verdict_does_not(self):
        for stop, seen, said in ((KeyboardInterrupt, [], "was not scored by"), (gate.NoVerdict, ["3"], "was scored by")):
            with self.subTest(stop=stop):
                ws, real = self.start(1), gate.run_eval

                def run_eval(there, artifact, cmd=None):
                    if cmd:
                        raise stop("cut short")
                    return real(there, artifact, cmd)
                with unittest.mock.patch.object(gate, "run_eval", run_eval), self.assertRaises(stop):
                    self.finish(ws)
                self.assertEqual(len(ws.state()["final_uses"]["entries"]), 1 - len(seen))
                self.round(ws)
                self.assertEqual((self.seen(ws), ws.state()["selected"]), (seen, "R002/P1"))
                self.says(ws, said)
                self.says(ws, "left: 0 of 1")

    def test_two_at_once_spend_one_use(self):
        ws, real, others = self.start(1), gate.run_eval, []

        def run_eval(there, artifact, cmd=None):
            if cmd and not others:
                others.append(threading.Thread(target=engine.step, args=(ws,)))
                others[0].start()
                engine.step(ws, gates=False)                    # as the hub does meanwhile: the phase waits
                self.assertEqual(ws.state()["phase"], "rescore")
            return real(there, artifact, cmd)
        with unittest.mock.patch.object(gate, "run_eval", run_eval):
            self.finish(ws)
        others[0].join()
        self.assertEqual((self.seen(ws), len(ws.state()["final_uses"]["entries"])), (["3"], 1))
        self.says(ws, "was scored by `eval.final_cmd`: -3.0")

    def test_it_needs_a_final_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            at = Path(tmp) / "config.toml"
            for text, why in (("final_budget = 1", "no final_cmd is set"), ('final_cmd = "x"\nfinal_budget = -1', "at least 0"),
                              ('final_cmd = "x"\nfinal_budget = 1.5', "whole number")):
                at.write_text(f"[eval]\n{text}\n")
                with self.subTest(text), self.assertRaisesRegex(HamError, why):
                    load_config(at)
            at.write_text('[eval]\nfinal_cmd = "x"\nfinal_budget = 1\n')
            self.assertEqual(load_config(at)["eval"]["final_budget"], 1)


if __name__ == "__main__":
    unittest.main()
