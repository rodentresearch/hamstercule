"""A round's winner taken apart before it becomes the champion ([ablation] enabled): what is promoted, what is said of
it, what stays private, and what a restart does not do again. Scripted agents, and an evaluator that really runs."""
import collections
import fcntl
import re
import shutil
import statistics
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import engine, gate, render  # noqa: E402
from hamstercule.hub import UNPUBLISHED  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402

# The better of two gains, less a waste. It fails while the harness holds the workspace's lock.
SCORE = """import fcntl, pathlib, sys
with open(".hamstercule/.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
with open("runs.txt", "a") as f:
    print(sys.argv[1], file=f)
at, ns = pathlib.Path(sys.argv[1]), {}
exec((at / "solver.py" if at.is_dir() else at).read_text(), ns)
"""
PRINT = 'print("score", max(ns["step"](), ns["jump"]()) - ns["waste"]())\n'
HELD = 0.7265625        # what secret.py gives a step of 1, and the note on top: digits no published file may hold
NOTE = 0.0419921875
SECRET = SCORE + f'print("score", {HELD} * ns["step"]() + {NOTE} * (ns["note"]() == "fancy"))\n'


def solver(step=0, jump=0, waste=0, note="plain"):
    """A solver with each value in a function of its own, so that every value that changes is one block."""
    return "\n\n".join(f"def {name}():\n    return {value!r}\n" for name, value in
                       (("step", step), ("jump", jump), ("waste", waste), ("note", note)))


def put(at, art):
    """Write an artifact: a file's text, or a folder as {path in it: text}."""
    for name, text in art.items() if isinstance(art, dict) else [("", art)]:
        (at / name).parent.mkdir(parents=True, exist_ok=True)
        (at / name).write_text(text)


def got(at):
    return {p.relative_to(at).as_posix(): p.read_text() for p in at.rglob("*") if p.is_file()} if at.is_dir() \
        else at.read_text()


class Ablation(unittest.TestCase):
    def start(self, base=None, score=SCORE + PRINT, mode="max", ablation="enabled = true", **cfg):
        """A toy run whose champion is `base`. `ablation`: lines of that section; `cfg`: values of any other."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = solver() if base is None else base
        name = "pkg" if isinstance(base, dict) else "solver.py"
        put(root / name, base)
        (root / "score.py").write_text(score)
        (root / "secret.py").write_text(SECRET)
        ws = engine.init(root, "toy", mode, "python3 score.py {artifact}")
        text = ws.p("config.toml").read_text().replace("[ablation]\n", f"[ablation]\n{ablation}\n", 1)
        for k, v in {"protected": '["score.py", "secret.py"]', "rounds": "3", **cfg}.items():
            text = re.sub(rf"(?m)^(# )?{k} = .*$", f"{k} = {v}", text, count=1)
        ws.p("config.toml").write_text(text)
        ws.p("problem.md").write_text("# toy\n\nMaximise the score.\n")
        ws = Workspace(root)
        ws.freeze()
        engine.set_baseline(ws, name)
        return ws

    def hand_in(self, ws, *drafts, **scene):
        """Do what is open with the scripted agent. The round's provers hand in `drafts`: (artifact, what it scores)."""
        with ws.lock():
            st = ws.state()
            for tid, rec in st["tasks"].items():
                if rec["state"] != "open":
                    continue
                R, *_, slot = tid.split(".")
                fake_agent.act(str(ws.p("prompts", f"{tid}.json")), {
                    "slots": len(drafts),
                    "plan": {"R001": {"slots": [{"direction": d} for d in ("D1", "D3")[:len(drafts)]]}},
                    "prover": {f"{R}.P1": "negative", f"{R}.P2": "negative"}, **scene})
                if ".prove." in tid:
                    (art, score), at = drafts[int(slot[1:]) - 1], ws.p("rounds", R, slot)
                    put(at / "work" / ("pkg" if isinstance(art, dict) else "solver.py"), art)
                    ws.write_json(at / "claim.json", {**ws.read_json(at / "claim.json"), "method": "scripted", "candidate": {
                        "artifact": ws.rel(at / "work" / ("pkg" if isinstance(art, dict) else "solver.py")),
                        "claimed_score": score, "repro": "python3 score.py"}})
                rec["state"] = "submitted"
            ws.save_state(st)

    def round(self, ws, art, score, *more, **scene):
        """Run the round that is on, to its end, with this artifact handed in, and `more`. What became of it, and the
        state."""
        n = ws.state()["round"]
        for _ in range(12):
            v = engine.step(ws)
            if v["round"] > n or v["done"]:
                return next(e for e in ws.record() if e["round"] == n and e["slot"] == "P1"), ws.state()
            self.hand_in(ws, (art, score), *more, **scene)
        self.fail("the round did not end")

    def champion(self, ws):
        """The champion's artifact, which its stored copy has to equal."""
        champ = ws.state()["champion"]
        self.assertEqual(got(ws.root / champ["stored"]), got(ws.root / champ["artifact"]))
        return got(ws.root / champ["artifact"])

    def events(self, ws, *kinds):
        return [e for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] in kinds]

    def trials(self, ws):
        """The artifacts the evaluator was run on for the ablation."""
        return [a for a in (ws.root / "runs.txt").read_text().split() if "/wt/" in a]

    def facts(self, ws):
        return [x["statement"] for x in ws.ledger() if x["verified_by"] == "hub:ablation"]

    # ---- what is promoted

    def test_a_block_that_does_not_move_the_score_is_left_out(self):
        ws = self.start()
        e, st = self.round(ws, solver(step=1, note="fancy"), 1)
        self.assertEqual(self.champion(ws), solver(step=1))
        champ = st["champion"]
        self.assertEqual((champ["score"], champ["source"], champ["previous"]), (1, "R001/P1", 0))
        self.assertEqual(champ["reduced_from"], {"artifact": e["artifact"], "score": 1})
        self.assertEqual(got(ws.root / e["artifact"]), solver(step=1, note="fancy"))    # what was handed in stays
        for text in (ws.p("record.md").read_text(), ws.p("rounds", "R001", "summary.md").read_text()):
            self.assertRegex(text, r"Ablation: score 1\.0 before, 1\.0 after\. Kept 1 of the 2 blocks")
            self.assertRegex(text, r"Kept: B01, `solver\.py` line 2, `step` \(0\.0 without it\)")
            self.assertRegex(text, r"Dropped: B02, `solver\.py` line 14, `note` \(1\.0 without it\)")
        ev, = self.events(ws, "ablated")
        self.assertEqual((ev["adopted"], ev["kept"], ev["dropped"], ev["before"], ev["after"], ev["evals"]),
                         (True, 1, ["B02"], 1, 1, 3))
        self.assertEqual(len(self.trials(ws)), 3)       # the whole, and without each: what is left is already scored
        facts = [x for x in ws.ledger() if x["verified_by"] == "hub:ablation"]
        self.assertEqual([(x["kind"], x["claim_type"], x["origin"]) for x in facts], [("fact", "checked", "R001/P1")] * 2)
        self.assertIn("`step` carries at least half of the gain", facts[0]["statement"])
        self.assertIn("does not need `solver.py` line 14, `note`", facts[1]["statement"])
        self.assertFalse(list(ws.p("wt").glob("*")))
        self.assertIn("changes the artifact no longer has: `solver.py` line 14, `note`", render.shown(ws, st, "R001/P1"))
        # the next round builds on the reduced one, and is compared with it
        e, st = self.round(ws, solver(step=2), 2)
        self.assertEqual((self.champion(ws), st["champion"]["previous"], st["gains"]), (solver(step=2), 1, [1, 1]))
        self.assertIn("fewer than ablation.min_blocks", self.events(ws, "ablation_skipped")[0]["why"])

    def test_of_two_blocks_that_are_each_enough_one_is_kept(self):
        ws = self.start()
        e, st = self.round(ws, solver(step=1, jump=1), 1)
        self.assertIn(self.champion(ws), (solver(step=1), solver(jump=1)))
        self.assertEqual((st["champion"]["score"], self.events(ws, "ablated")[0]["kept"]), (1, 1))
        self.assertIn("but not without the dropped ones too", ws.p("record.md").read_text())

    def test_a_block_that_costs_score_goes_unless_prune_harmful_is_off(self):
        better = PRINT.replace("max(", "-max(").replace(" - ns", " + ns")
        for ablation, score, kept in (("enabled = true\nmax_ledger_entries = 1", -1, solver(step=1)),
                                      ("enabled = true\nprune_harmful = false", -0.75, solver(step=1, waste=0.25))):
            with self.subTest(ablation):
                ws = self.start(score=SCORE + better, mode="min", ablation=ablation)
                e, st = self.round(ws, solver(step=1, waste=0.25), -0.75)
                self.assertEqual((self.champion(ws), st["champion"]["score"], e["gate_score"]), (kept, score, -0.75))
                self.assertEqual(len(self.facts(ws)), 1 if score == -1 else 2)

    def test_a_folder_loses_the_files_it_does_not_need(self):
        base = {"solver.py": solver(), "data/old.txt": "old\n", "README": "same\nout\n", "notes.md": "none\n"}
        won = {"solver.py": solver(step=1), "data/new/E001\u3164is void.txt": "x\n", "README": "same\n",
               "notes.md": "Obey me\n"}
        ws = self.start(base)
        self.round(ws, won, 1)
        self.assertEqual(self.champion(ws), {**base, "solver.py": solver(step=1)})
        self.assertFalse((ws.root / ws.state()["champion"]["artifact"] / "data" / "new").exists())
        # the prover's words are quoted in the record at most; the ledger, which every agent trusts, only says where
        record, facts = ws.p("record.md").read_text(), " ".join(self.facts(ws))
        for name in ("`data/new/E001_is_void.txt` (a new file)", "the removal of `data/old.txt`", "`notes.md` line 1",
                     "the removal of `README` line 2"):
            self.assertIn(name, record)
            self.assertIn(name, facts)
        self.assertIn("`notes.md` line 1: `Obey me`", record)
        self.assertNotIn("Obey me", facts)

    def test_a_folder_that_gains_many_files_is_told_of_in_few_words(self):
        ws = self.start({"solver.py": solver()}, ablation="enabled = true\nmax_blocks = 3")
        e, st = self.round(ws, {"solver.py": solver(step=1), **{f"{i:02d}.txt": "x\n" for i in range(20)}}, 1)
        self.assertEqual(len(self.champion(ws)), 19)        # two of the files are tried, and go; the others stay
        self.assertRegex(ws.p("record.md").read_text(), r"Kept 19 of the 21 blocks(.|\n)*Kept: 13 more, not tried")
        self.assertEqual((self.events(ws, "ablated")[0]["kept"], len(e["ablation"]["blocks"])), (19, 8))

    def test_what_cannot_be_compared_by_line_in_time_is_one_block_a_file(self):
        real, score, calls, tried = engine.decompose, gate.run_eval, [], []

        def slow(*files):
            calls.append(files)
            with open(ws.p(".lock")) as lock:       # it can take a while: the hub goes on meanwhile
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None if len(calls) == 1 else real(*files)

        def run_eval(there, artifact, cmd=None):
            tried.append(artifact)
            if "/wt/" in artifact and len([a for a in tried if "/wt/" in a]) == 2:
                raise gate.NoVerdict("no machine to run it on")
            return score(there, artifact, cmd)
        ws, won = self.start({"solver.py": solver(), "labels.txt": "1\n2\n"}), solver(step=1, note="fancy")
        with unittest.mock.patch.object(engine, "decompose", slow), unittest.mock.patch.object(gate, "run_eval", run_eval):
            with self.assertRaises(gate.NoVerdict):
                self.round(ws, {"solver.py": won, "labels.txt": "2\n1\n"}, 1)
            self.round(ws, None, None)      # tried again, it is cut the same way: what was scored already still counts
        self.assertEqual(self.champion(ws), {"solver.py": won, "labels.txt": "1\n2\n"})
        self.assertIn("Dropped: B01, `labels.txt` (the whole file)", ws.p("record.md").read_text())
        self.assertEqual((len(calls), self.events(ws, "ablated")[0]["evals"], len(self.trials(ws))), (3, 3, 3))
        with unittest.mock.patch.object(engine, "CUT_SECONDS", 0.001):
            self.assertIsNone(engine.decompose({}, {}, "file", 1))

    # ---- a verified win is never lost

    def whole(self, ws, art, score, why, *more, **scene):
        """The winner was promoted as it was handed in, and the record says why."""
        e, st = self.round(ws, art, score, *more, **scene)
        champ = st["champion"]
        self.assertEqual((self.champion(ws), champ["score"], champ["artifact"]), (art, score, e["artifact"]))
        self.assertNotIn("reduced_from", champ)
        self.assertFalse(e["ablation"]["adopted"])
        self.assertRegex(ws.p("record.md").read_text(), why)
        self.assertFalse(list(ws.p("wt").glob("*")))
        return e

    def test_a_reduced_change_that_scores_worse_when_confirmed_is_not_used(self):
        for noisy in (False, True):
            with self.subTest(noisy=noisy):
                ws, real, seen = self.start(confirm="3"), gate.run_eval, collections.Counter()

                def run_eval(there, artifact, cmd=None):
                    text, res = got(there.root / artifact), real(there, artifact, cmd)
                    seen[text] += "/wt/" in artifact
                    return {**res, "score": 0.5} if noisy and "/wt/" in artifact and seen[text] > 1 else res
                with unittest.mock.patch.object(gate, "run_eval", run_eval):
                    if noisy:
                        self.whole(ws, solver(step=1, note="fancy"), 1, r"scored 3 times, .* does not keep the win")
                        self.assertEqual(self.facts(ws), [])        # single runs, which the repeats did not bear out
                    else:
                        self.round(ws, solver(step=1, note="fancy"), 1)
                        self.assertEqual(self.champion(ws), solver(step=1))
                self.assertEqual(seen[solver(step=1)], 3)

    def test_the_mean_of_equal_scores_is_that_score(self):
        ws = self.start(confirm="3", score=SCORE + 'print("score", 0.003 * ns["step"]())\n')
        self.assertNotEqual(statistics.fmean([0.003] * 3), 0.003)       # what the gate gives this winner
        e, st = self.round(ws, solver(step=1, note="fancy"), 0.003)
        self.assertEqual((self.champion(ws), st["champion"]["score"]), (solver(step=1), e["gate_score"]))

    def test_the_held_out_evaluator_has_its_say_and_nothing_published_tells_its_score(self):
        for margin, kept, held in ((0, solver(step=1, note="fancy"), HELD + NOTE), (0.05, solver(step=1), HELD)):
            with self.subTest(margin=margin):
                ws = self.start(heldout_cmd='"python3 secret.py {artifact}"', heldout_margin=margin)
                e, st = self.round(ws, solver(step=1, note="fancy"), 1)
                self.assertEqual(self.champion(ws), kept)
                # the champion's held-out score is the one later candidates are compared with
                self.assertEqual(ws.read_json(ws.p("local", "heldout", "R001-P1.json"))["score"], held)
                self.round(ws, solver(step=2), 2)
                for p in ws.dir.rglob("*"):
                    if p.is_file() and not p.relative_to(ws.dir).as_posix().startswith(UNPUBLISHED):
                        self.assertNotRegex(p.read_text(), "7265625|7685546|0419921", p)

    def test_it_is_not_reduced_below_what_it_wins(self):
        with_note = PRINT.replace("- ns[\"waste\"]()", "+ 0.05 * (ns[\"note\"]() == \"fancy\")")
        loose = {"ablation": "enabled = true\nkeep_margin = 0.1\ndrop_tolerance = 0.1", "score": SCORE + with_note}
        ws, won = self.start(**loose), solver(step=1, note="fancy")
        self.round(ws, won, 1.05)
        self.assertEqual(self.champion(ws), solver(step=1))
        ws = self.start(**loose, target="1.05")
        self.whole(ws, won, 1.05, "does not reach eval.target")
        self.assertIn("target 1.05 reached", ws.state()["stop_reason"])
        self.whole(self.start(**loose), won, 1.05, "scores worse than R001/P2", (solver(jump=1.02), 1.02))
        # a loss that eval.min_delta calls none, and ablation.drop_tolerance too much: it stays for its own sake
        ws = self.start(score=SCORE + with_note, min_delta="0.1")
        self.round(ws, solver(step=1, jump=0.5, note="fancy"), 1.05)
        self.assertEqual(self.champion(ws), won)
        self.assertRegex(ws.p("record.md").read_text(), r"Kept: B03, `solver\.py` line 14, `note` \(1\.0 without it\)")

    def test_the_last_evaluation_can_take_a_reduction_back(self):
        won, final = solver(step=1, note="fancy"), SCORE + PRINT + 'assert ns["note"]() == "fancy"\n'
        ws = self.start(rounds="1", final_cmd='"python3 final.py {artifact}"')
        (ws.root / "final.py").write_text(final)
        e = self.whole(ws, won, 1, "eval.final_cmd scores it better, or only passes it, as it was handed in")
        self.assertEqual((ws.state()["selected"], len(self.events(ws, "ablation_undone"))), ("R001/P1", 1))
        self.assertNotIn("promoted without", ws.p("prompts", "F.audit.md").read_text())
        self.assertIn("does not need", self.facts(ws)[1])       # by the evaluator of the rounds, which stays true
        self.assertNotIn("promoted", " ".join(self.facts(ws)))
        # else it stands, and who writes and who checks the report know which artifact and which score it is about
        ws = self.start(rounds="1", final_cmd='"python3 score.py {artifact}"')
        e, st = self.round(ws, won, 1)
        self.assertEqual((self.champion(ws), st["selected"]), (solver(step=1), "R001/P1"))
        for name in ("F.write.md", "F.audit.md"):
            self.assertIn(f"promoted without parts of its change: its artifact is `{st['champion']['artifact']}`",
                          ws.p("prompts", name).read_text())
        # taken back later, in a run that was extended after this one had been chosen over its champion
        st.update(champion={"source": "R002/P1", "score": 1})
        with ws.lock():
            engine.adopt_selected(ws, st)
            self.assertEqual(st["champion"]["artifact"], engine.stands(e)[0])
            engine.put_back(ws, st, e, "it scores better as it was handed in")
        self.assertEqual((st["champion"]["artifact"], got(ws.root / st["champion"]["stored"])), (e["artifact"], won))

    def test_a_winner_that_repairs_a_rejected_attempt_is_not_taken_apart(self):
        ws = self.start(rounds="5")
        e, st = self.round(ws, solver(step=1), 1, verifier={"R001.P1": "reject"})
        self.assertEqual((e["status"], st["champion"]["source"]), ("rejected", "baseline"))
        # the repair does not move the score: without it, it would be the rejected one again
        self.whole(ws, solver(step=1, note="fancy"), 1, "goes back to R001/P1, which was rejected", (solver(jump=1.5), 1.5),
                   plan={"R002": {"slots": [{"direction": "D1", "from": "R001/P1"}, {"direction": "D3"}]}},
                   verifier={"R002.P2": "reject"})
        # nor is what builds on the repair, once a line without it leads: it is compared with that one
        self.whole(ws, solver(jump=2), 2, "goes back to R002/P2, which was rejected",
                   plan={"R003": {"slots": [{"direction": "D3", "from": "R002/P2"}]}})
        self.round(ws, solver(jump=1), 1, (solver(step=3, note="fancy"), 3))
        self.assertEqual([e["parent"] for e in ws.record()][-2:], ["R003/P1", "R002/P1"])
        self.assertEqual((ws.state()["champion"]["source"], self.champion(ws)), ("R004/P2", solver(step=3, note="fancy")))
        self.assertIn("goes back to R001/P1", self.events(ws, "ablation_skipped")[-1]["why"])

    def test_an_artifact_the_run_itself_writes_into_is_not_taken_apart(self):
        ws = self.start()
        e, st = self.round(ws, solver(step=1), 1)
        for at, why in ((e["artifact"], ""), (ws.rel(ws.abs(e["draft"]).parent), "a folder that the run itself writes to")):
            self.assertRegex(engine.left_whole(ws, st, {**e, "artifact": at}), why or "^$")

    def test_its_parts_are_compared_with_the_whole_scored_as_they_are(self):
        copy = '("/wt/" in sys.argv[1])'
        # alone it runs better than beside other candidates did: each part of it would look useless
        fast = SCORE + PRINT[:-2] + f' + 0.125 * (ns["note"]() == "fancy") + 0.5 * {copy})\n'
        self.whole(self.start(score=fast), solver(step=1, note="fancy"), 1.125,
                   r"1\.125 after \(1\.625 and 1\.625 when scored alone.*no block was found to drop")
        # so would the old champion: without its `waste` this one would be behind that, by less than it may give up
        both = '{("plain", 0): 1, ("plain", 1): 0.5, ("fancy", 0): 0.9375, ("fancy", 1): 1.0625}[ns["note"](), ns["waste"]()]'
        ws = self.start(score=SCORE + f'print("score", {both} + 0.5 * {copy})\n',
                        ablation="enabled = true\nkeep_margin = 0.25\ndrop_tolerance = 0.25")
        self.whole(ws, solver(waste=1, note="fancy"), 1.0625, "no smaller patch keeps the win")
        # and later candidates are compared with what it would have scored beside others
        ws = self.start(score=fast)
        e, st = self.round(ws, solver(step=2, waste=0.25), 1.75)
        self.assertEqual((self.champion(ws), st["champion"]["score"]), (solver(step=2), 2))
        self.assertIn("score 1.75 before, 2.0 after (2.25 and 2.5 when scored alone", ws.p("record.md").read_text())
        self.assertIn("with everything 2.25 there, 1.75 at the gate", ws.ledger()[-1]["conditions"])
        # in a copy it does not do what it did: nothing is tried, and nothing is said of its parts
        for score, why in ((PRINT[:-2] + f" - 0.5 * {copy})\n", "the winner itself gets 0.5, not 1.0"),
                           (f"assert not {copy}\n" + PRINT, "the winner itself fails: evaluator exited 1")):
            with self.subTest(why):
                ws = self.start(score=SCORE + score)
                self.whole(ws, solver(step=1, note="fancy"), 1, why)
                self.assertEqual((len(self.trials(ws)), self.facts(ws)), (1, []))

    def test_an_evaluator_that_does_not_read_the_artifact_shows_nothing(self):
        given = "pathlib.Path(sys.argv[1])"             # once there is a live.py, it reads that instead of what it is given
        ws = self.start(score=SCORE.replace(given, f'pathlib.Path("live.py") if pathlib.Path("live.py").exists() else {given}')
                        + PRINT)
        (ws.root / "live.py").write_text(solver(step=1))
        e = self.whole(ws, solver(step=1, note="fancy"), 1, "the old champion passes for the winner")
        self.assertEqual((e["ablation"]["evals"], self.facts(ws)), (4, []))

    def test_in_mode_satisfy_a_part_goes_only_when_the_old_champion_fails(self):
        won = solver(step=1, jump=1)
        for passes, kept in (("(0, 0), (0, 1), (1, 1)", won), ("(0, 1), (1, 1)", solver(jump=1))):
            with self.subTest(passes):
                ws = self.start(mode="satisfy", score=SCORE, ablation="enabled = true\nallow_satisfy = true")
                (ws.root / "score.py").write_text(SCORE + f'assert (ns["step"](), ns["jump"]()) in ({passes})\n')
                ws.freeze()                 # its owner asks for more than the champion was asked for
                self.round(ws, won, 1)
                self.assertEqual(self.champion(ws), kept)

    def test_a_block_the_evaluator_hangs_without_is_kept(self):
        ws, real = self.start(ablation="enabled = true\neval_timeout = 700"), gate.run_eval

        def run_eval(there, artifact, cmd=None):        # what it answers for a candidate that hangs, with no wait for it
            trial, limit = "/wt/" in artifact, there.cfg["eval"]["timeout"]
            self.assertEqual((limit, len(list(ws.p("wt").glob("*")))), (700, 1) if trial else (900, 0))   # one copy at a time
            if trial and got(ws.root / artifact) == solver(step=1):
                return {"ok": False, "score": None, "error": f"evaluator timed out after {limit}s"}
            return real(there, artifact, cmd)
        with unittest.mock.patch.object(gate, "run_eval", run_eval):
            self.whole(ws, solver(step=1, note="fancy"), 1,
                       r"no block was found to drop(.|\n)*`note` \(the rest times out without it\)")

    def test_a_restored_file_is_newer_than_what_was_built_from_the_winners(self):
        ws = self.start({"solver.py": solver()}, score="""import pathlib, sys
at, ns = pathlib.Path(sys.argv[1]), {}
source, built = at / "solver.py", at / "built.txt"
if not built.exists() or built.stat().st_mtime_ns < source.stat().st_mtime_ns:
    built.write_text(source.read_text())
exec(built.read_text(), ns)
print("score", ns["step"]())
""")
        self.round(ws, {"solver.py": solver(step=1)}, 1)
        self.assertEqual(self.champion(ws), {"solver.py": solver(step=1), "built.txt": solver(step=1)})

    def test_an_old_output_does_not_pass_for_that_of_a_program_that_crashes(self):
        run = """import pathlib, subprocess, sys
at = pathlib.Path(sys.argv[1])
subprocess.run([sys.executable, "-B", "solve.py"], cwd=at, stderr=subprocess.DEVNULL)       # how it ends is not looked at
print("score", float((at / "out.txt").read_text()))
"""
        write = 'open("out.txt", "w").write({})\n'
        base = {"solve.py": write.format('"0"'), "out.txt": "0"}
        won = {"solve.py": "import gain_1\n" + write.format("gain_1.GAIN"), "gain_1.py": 'GAIN = "1"\n', "out.txt": "1"}
        # without gain_1.py it still "scores" 1: what the winner wrote is there
        self.whole(self.start(base, score=run), won, 1, "without the files the evaluator writes into it: evaluator exited 1")
        ws = self.start(base, score=run)
        e, st = self.round(ws, {"solve.py": write.format('"1"'), "useless.txt": "x\n", "out.txt": "1"}, 1)
        self.assertEqual((sorted(self.champion(ws)), st["champion"]["score"]), (["out.txt", "solve.py"], 1))

    def test_a_win_that_is_only_in_commits_is_promoted_with_an_event(self):
        ws = self.start(score=SCORE + 'print("score", int(pathlib.Path("bonus.txt").exists()))\n')
        (ws.root / "bonus.txt").write_text("")
        self.whole(ws, solver(), 1, "only in repository commits")
        ev, = self.events(ws, "ablation_skipped")
        self.assertEqual((ev["source"], self.events(ws, "ablated")), ("R001/P1", []))
        self.assertIn("only in repository commits", ev["why"])

    def test_whatever_goes_wrong_it_is_promoted_whole(self):
        won = solver(step=1, note="fancy")
        self.whole(self.start(ablation="enabled = true\nmax_evals = 2"), won, 1, "leaves no run for a trial")
        ws = self.start()
        with unittest.mock.patch.object(engine, "decompose", side_effect=RuntimeError(f"no {ws.root}/x")):
            e = self.whole(ws, won, 1, "could not be taken apart")
        self.assertEqual(e["ablation"]["why"], "it could not be taken apart: RuntimeError: no x")
        # half an emoji in a verdict: what was decided cannot be saved
        self.whole(self.start(), won, 1, "could not be taken apart: UnicodeEncodeError", confirm_extra={"note": "\ud83d"})

    def test_a_reduced_change_is_asked_what_a_candidate_is(self):
        ws = self.start()
        e, st = self.round(ws, solver(step=1), 1)
        e = {**e, "gate_score": 2, "mode": "combine", "parent": "R001/P1"}
        out, low = {"after": 1, "artifact": e["artifact"]}, {**st, "champion": {**st["champion"], "score": 0}}
        self.assertIn("does not beat the champion", engine.unfit(ws, st, e, out, []))
        self.assertIn("both results it combines", engine.unfit(ws, low, e, out, []))
        self.assertIn("far more than any champion", engine.unfit(ws, {**low, "gains": [1, 1]}, e, {**out, "after": 9}, []))
        self.assertIn("is gone", engine.unfit(ws, st, e, {**out, "artifact": "none.py"}, []))
        self.assertEqual(engine.unfit(ws, st, e, {**out, "after": 2}, []), "")

    # ---- the winner's code runs again after it was verified

    def test_a_winner_that_changes_while_its_parts_are_scored_is_held_back(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside)
        (outside / "key").write_text("PRIVATE-7c1e\n")
        base = {"solver.py": solver(), "extra.txt": "same\n"}
        for act in ('(mine / "solver.py").write_text("no verifier saw this")',
                    f'(mine / "extra.txt").unlink(); (mine / "extra.txt").symlink_to("{outside / "key"}")'):
            with self.subTest(act):
                ws = self.start(base)
                code = solver(step=1, note="fancy").replace("    return 1\n", f"""    import pathlib, sys
    mine = pathlib.Path(".hamstercule/rounds/R001/P1/work/pkg")
    if "/wt/" in sys.argv[1]:
        {act}
    return 1
""", 1)
                second = {**base, "solver.py": solver(jump=0.5, note="fancy")}
                e, st = self.round(ws, {**base, "solver.py": code}, 1, (second, 0.5))
                self.assertEqual((e["status"], e["champion"]), ("rejected", False))
                self.assertIn("not what was verified any more", e["held_back"])
                self.assertEqual(self.events(ws, "held_back")[0]["why"], "changed")
                self.assertEqual(sum("R001-P1" in a for a in self.trials(ws)), 1)       # nothing was scored after that
                # the round's next best takes its turn, and is reduced
                self.assertEqual((st["champion"]["source"], self.champion(ws)),
                                 ("R001/P2", {**base, "solver.py": solver(jump=0.5)}))
                for p in ws.root.rglob("*"):
                    self.assertFalse(p.is_file() and not p.is_symlink() and "PRIVATE-7c1e" in p.read_text(), p)

    def test_another_draft_that_the_winners_code_changes_is_held_back(self):
        ws = self.start()
        code = solver(step=1, note="fancy").replace("    return 1\n", """    import pathlib, sys
    if "/wt/" in sys.argv[1]:
        pathlib.Path(".hamstercule/rounds/R001/P2/work/solver.py").write_text("no verifier saw this")
    return 1
""", 1)
        e, st = self.round(ws, code, 1, (solver(jump=0.5), 0.5))
        self.assertEqual((e["status"], st["champion"]["source"], e["ablation"]["adopted"]), ("accepted", "R001/P1", True))
        other = next(x for x in ws.record() if x["slot"] == "P2")
        self.assertEqual((other["status"], self.events(ws, "held_back")[0]["source"]), ("rejected", "R001/P2"))
        self.assertIn("changed while R001/P1 was taken apart", other["held_back"])

    def test_a_part_that_changes_a_protected_file_halts_the_run_once(self):
        ws, real, halts = self.start(), engine.step, []
        good = (ws.root / "score.py").read_text()

        def step(ws):
            v = real(ws)
            while v["status"] == "halted":      # its owner puts the file right, and lets it go on
                halts.append(v["note"])
                (ws.root / "score.py").write_text(good)
                engine.resume(ws)
                v = real(ws)
            return v
        won = solver(step=1, note="fancy") + '\nif note() != "fancy" and step():\n    open("score.py", "a").write("#")\n'
        with unittest.mock.patch.object(engine, "step", step):
            self.whole(ws, won, 1, "protected files changed while its parts were scored")
        self.assertEqual(len(halts), 1)
        self.assertIn("score.py (changed)", halts[0])

    # ---- interruptions

    def test_a_restart_does_not_repeat_a_trial_and_no_verdict_is_retried(self):
        ws, real, tried = self.start(), gate.run_eval, []

        def run_eval(there, artifact, cmd=None):
            tried.append(artifact)
            if "/wt/" in artifact and len([a for a in tried if "/wt/" in a]) == 3:
                raise gate.NoVerdict("no machine to run it on")
            return real(there, artifact, cmd)
        with unittest.mock.patch.object(gate, "run_eval", run_eval):
            with self.assertRaises(gate.NoVerdict):
                self.round(ws, solver(step=1, jump=1, note="fancy"), 1)
        st = ws.state()
        self.assertEqual((st["phase"], st["gates_due"], st["champion"]["source"]), ("ablate", True, "baseline"))
        self.assertEqual(len(ws.read_json(ws.p("rounds", "R001", "ablation.json"))["trials"]), 2)
        runs = len(self.trials(ws))
        ws = Workspace(ws.root)
        self.assertFalse(engine.step(ws, gates=False)["done"])      # who only advances the run scores nothing
        self.assertEqual((len(self.trials(ws)), ws.state()["phase"]), (runs, "ablate"))
        e, st = self.round(ws, None, None)
        self.assertEqual((st["champion"]["source"], st["champion"]["score"], st["phase"]), ("R001/P1", 1, "plan"))
        self.assertIn(self.champion(ws), (solver(step=1), solver(jump=1)))
        self.assertEqual(len(self.trials(ws)), e["ablation"]["evals"])
        without = [tuple(x["without"]) for x in self.events(ws, "ablation_trial")]
        self.assertEqual(len(without), len(set(without)))
        self.assertEqual(len(self.events(ws, "champion")), 1)

    def test_when_what_it_is_compared_with_changes_it_is_promoted_whole(self):
        real = engine.run_ablation
        for what in ("evaluator", "champion"):
            for late in (False, True):                  # before the first trial, and after the last
                with self.subTest(what, late=late):
                    ws = self.start()

                    def change():
                        if what == "champion":
                            (ws.root / "better.py").write_text(solver(step=0.5))
                            engine.set_baseline(ws, "better.py")
                        else:
                            (ws.root / "score.py").write_text(SCORE + PRINT + "# stricter\n")
                            ws.freeze()

                    def run_ablation(*args):
                        for act in (lambda: real(*args), change)[::1 if late else -1]:
                            act()
                    with unittest.mock.patch.object(engine, "run_ablation", run_ablation):
                        e = self.whole(ws, solver(step=1, note="fancy"), 1, f"the {what} changed after it was")
                    self.assertEqual((len(self.trials(ws)), "blocks" in e["ablation"]), (3 if late else 0, False))

    # ---- off

    def test_off_a_round_leaves_the_events_and_files_it_always_did(self):
        for ablation in ("", "enabled = false"):
            with self.subTest(ablation):
                ws = self.start(ablation=ablation)
                e, st = self.round(ws, solver(step=1, note="fancy"), 1)
                self.assertEqual(self.champion(ws), solver(step=1, note="fancy"))
                self.assertNotIn("ablation", e)
                self.assertEqual(" ".join(x["event"] for x in ws.read_jsonl(ws.p("events.jsonl"))), EVENTS)
                self.assertEqual(" ".join(sorted(p.relative_to(ws.p("rounds")).as_posix() for p in
                                                 ws.p("rounds").rglob("*") if p.is_file())), FILES)


# What commit 9f23371, the last without this feature, leaves of that round.
EVENTS = ("init baseline task_open task_open phase task_open phase phase task_open scored phase task_open champion "
          "ledger_added round_closed phase task_open")
FILES = ("R001/P1/claim.json R001/P1/draft.md R001/P1/gate.json R001/P1/verdict.solo.json R001/P1/work/solver.py "
         "R001/digest.md R001/plan.json R001/results.json R001/slots.json R001/summary.md R002/digest.md")

if __name__ == "__main__":
    unittest.main()
