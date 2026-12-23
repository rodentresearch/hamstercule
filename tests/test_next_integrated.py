"""The whole path of an audited attempt: scored in a round, sampled, listed by `ham audits`, replayed, kept as evidence."""
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import cli, compute, engine, gate, hub, replay  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_rounds import SCORE_PY, make_repo, run  # noqa: E402

WRAP = "sh -c {cmd}"
# The same wrap, but one that reports another score while HAM_TEST_DRIFT is set: an evaluator that does not repeat
# itself, with no file, setting or fingerprint changed.
DRIFTING = 'sh -c {cmd} && if [ -n "$HAM_TEST_DRIFT" ]; then echo "score $HAM_TEST_DRIFT"; fi'
AUDITED = {"audit_runs_per_day": 5, "audit_tolerance": 0.0, "gap_limit": 0.1}
ONE_WINS = {"prover": {"R001.P1": "good", "R001.P2": "regress", "R001.P3": "regress"}}
OFF = {"round": {"audit_percent": 0, "audit_runs_per_day": 0, "audit_tolerance": 0.0, "independent_dead_ends": False,
                 "blind_pair_percent": 0, "revisit_percent": 0, "gap_limit": 0.0},
       "runner": {"require_wrap": False, "wrap": ""},
       "compute": {"node_seconds_per_day": 0, "node_jobs": 0}}


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def audited_repo(tmp, wrap=WRAP):
    """`make_repo` with audits on. The template has most of these settings commented out, where `make_repo` cannot set
    them, so they are written here and the config is frozen again."""
    ws = make_repo(tmp, wrap=wrap, rounds=1, audit_percent=100)
    path = ws.p("config.toml")
    text = path.read_text()
    for k, v in AUDITED.items():
        text, n = re.subn(rf"(?m)^# {k} = .*$", f"{k} = {json.dumps(v)}", text)
        assert n == 1, k
    path.write_text(text)
    ws = Workspace(ws.root)
    ws.freeze()
    return ws


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def ham(self, ws, *args, code=0):
        """What a `ham` command prints; for one that is refused, what it says on stderr."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = cli.main(["-C", str(ws.root), *args])
        self.assertEqual(got, code, err.getvalue())
        return err.getvalue() if code else out.getvalue()

    def ham_json(self, ws, *args):
        return json.loads(self.ham(ws, *args, "--json"))


class EndToEnd(Case):
    def play(self, scenario=ONE_WINS, wrap=WRAP):
        """One scripted round, to the end of the run."""
        self.ws = ws = audited_repo(self.tmp, wrap)
        self.assertEqual(run(ws, scenario)["status"], "done")
        self.by = {e["slot"]: e for e in ws.record()}
        self.before = self.kept()
        return ws

    def kept(self) -> dict:
        """Every file of the repository but those in local/, which is where a replay may write."""
        local = self.ws.p("local")
        return {str(f.relative_to(self.ws.root)): f.read_bytes() for f in sorted(self.ws.root.rglob("*"))
                if f.is_file() and local not in f.parents and f.name != ".lock" and "__pycache__" not in f.parts}

    def assert_untouched(self):
        now = self.kept()
        self.assertEqual([k for k in {**self.before, **now} if self.before.get(k) != now.get(k)], [])

    def evidence(self):
        return self.ws.read_jsonl(self.ws.p("local", "audit-results.jsonl"))

    def replays(self):
        return [r for r in self.ham_json(self.ws, "audits") if r["kind"] == "replay"]

    def test_a_round_records_what_was_scored_and_by_what(self):
        with mock.patch.object(engine, "run_gates", wraps=engine.run_gates) as gates:
            ws = self.play()
        self.assertEqual([j["source"] for c in gates.call_args_list for j in c.args[1] if not j.get("final")],
                         ["R001/P1", "R001/P2", "R001/P3"])
        fingerprint = replay.evaluator_digest(ws)
        for slot, e in self.by.items():
            with self.subTest(slot):
                g = json.loads(ws.p("rounds", "R001", slot, "gate.json").read_text())
                self.assertEqual((g["artifact_sha256"], g["evaluator_sha256"]),
                                 (sha(ws.root / e["artifact"]), fingerprint))
                self.assertEqual((e["artifact_sha256"], e["evaluator_sha256"], e["gate_score"]),
                                 (g["artifact_sha256"], g["evaluator_sha256"], g["score"]))
        self.assertEqual({k: (e["status"], e["champion"], e.get("audit_sample")) for k, e in self.by.items()},
                         {"P1": ("accepted", True, None), "P2": ("scored", False, True), "P3": ("scored", False, True)})
        self.assertEqual(ws.state()["champion"]["source"], "R001/P1")

    def test_audits_lists_the_sampled_attempts_and_changes_nothing(self):
        ws = self.play()
        rows = self.ham_json(ws, "audits")
        self.assertEqual([(r["source"], r["kind"], r["gate_score"]) for r in rows],
                         [("R001/P2", "sample", -85.5), ("R001/P3", "sample", -85.5)])
        text = self.ham(ws, "audits")
        for src in ("R001/P2", "R001/P3"):
            self.assertIn(f"{src} sample: random audit sample\n", text)
        self.assertIn("gate_score -85.5", text)
        self.assertNotIn("R001/P1", text)
        self.assertEqual(self.evidence(), [])
        self.assert_untouched()

    def test_replays_match_go_through_the_wrap_and_are_listed(self):
        ws = self.play()
        with mock.patch.object(gate.subprocess, "Popen", wraps=gate.subprocess.Popen) as popen:
            text = self.ham(ws, "audits", "--run-one")
            second = self.ham_json(ws, "audits", "--run-one")
        self.assertEqual([c.args[0] for c in popen.call_args_list],
                         [f"sh -c 'python3 score.py {self.by[s]['artifact']}'" for s in ("P2", "P3")])
        self.assertEqual(text, "R001/P2 replay matched: the scores differ by 0 (tolerance 0)\n"
                               "  original_score -85.5; rerun_score -85.5\n")
        rows = self.evidence()
        self.assertEqual(rows[1], second)
        self.assertEqual([(r["source"], r["status"], r["original_score"], r["rerun_score"]) for r in rows],
                         [("R001/P2", "matched", -85.5, -85.5), ("R001/P3", "matched", -85.5, -85.5)])
        for r, slot in zip(rows, ("P2", "P3")):
            self.assertEqual((r["artifact_sha256"], r["fingerprint"]),
                             (self.by[slot]["artifact_sha256"], self.by[slot]["evaluator_sha256"]))
        self.assert_untouched()

        self.assertEqual(self.replays(), [{**r, "kind": "replay"} for r in rows])
        text = self.ham(ws, "audits")
        for src in ("R001/P2", "R001/P3"):
            self.assertIn(f"{src} replay: the scores differ by 0 (tolerance 0)\n"
                          "  status matched; original_score -85.5; rerun_score -85.5\n", text)
            self.assertIn(f"{src} sample: random audit sample\n", text)

        # each attempt is replayed once
        self.assertEqual(self.ham(ws, "audits", "--run-one"), "no replay ready within budget\n")
        self.assertIsNone(self.ham_json(ws, "audits", "--run-one"))
        self.assertEqual(self.evidence(), rows)

    def test_a_score_that_does_not_repeat_is_a_mismatch_and_only_evidence(self):
        ws = self.play(wrap=DRIFTING)
        with mock.patch.dict(os.environ, HAM_TEST_DRIFT="-1.5"):       # better than the champion's -9.5
            got = self.ham_json(ws, "audits", "--run-one")
            text = self.ham(ws, "audits", "--run-one")
        self.assertEqual((got["source"], got["status"], got["original_score"], got["rerun_score"]),
                         ("R001/P2", "mismatch", -85.5, -1.5))
        self.assertIn("R001/P3 replay mismatch: the scores differ by 84 (tolerance 0)", text)
        self.assertEqual([r["status"] for r in self.evidence()], ["mismatch"] * 2)
        self.assert_untouched()
        self.assertEqual(ws.state()["champion"]["source"], "R001/P1")
        self.assertEqual([r["status"] for r in self.replays()], ["mismatch"] * 2)
        self.assertIn("status mismatch; original_score -85.5; rerun_score -1.5", self.ham(ws, "audits"))

    def test_an_artifact_changed_since_is_inconclusive_and_not_scored(self):
        ws = self.play()
        for slot in ("P2", "P3"):
            (ws.root / self.by[slot]["artifact"]).write_text('{"x": [3.0, -2.0, 5.0]}')
        self.before = self.kept()
        with mock.patch.object(gate, "run_eval") as ran:
            text = self.ham(ws, "audits", "--run-one")
            got = self.ham_json(ws, "audits", "--run-one")
        ran.assert_not_called()     # an exception from it would be caught, and end as inconclusive too
        self.assertIn("R001/P2 replay inconclusive: the artifact is not the file that was scored", text)
        self.assertIn("original_score -85.5; rerun_score none", text)
        self.assertEqual((got["source"], got["status"], got["rerun_score"]), ("R001/P3", "inconclusive", None))
        self.assertEqual([r["status"] for r in self.evidence()], ["inconclusive"] * 2)
        self.assertFalse(ws.p("local", "audit-state.json").exists())       # nothing ran: none of the day's runs is used
        self.assert_untouched()
        self.assertIn("status inconclusive; original_score -85.5", self.ham(ws, "audits"))

    def test_a_claim_far_from_its_score_is_listed_and_replayed_first(self):
        ws = self.play({"prover": {**ONE_WINS["prover"], "R001.P1": "liar"}})
        self.assertEqual((self.by["P1"]["status"], self.by["P1"].get("audit_sample")), ("rejected", None))
        self.assertIn(("R001/P1", "signal"), [(r["source"], r["kind"]) for r in self.ham_json(ws, "audits")])
        got = self.ham_json(ws, "audits", "--run-one")
        self.assertEqual((got["source"], got["status"]), ("R001/P1", "matched"))
        self.assertEqual(self.ham_json(ws, "metrics")["comparisons"]["investigate"], ["R001/P1"])
        self.assert_untouched()

    def test_metrics(self):
        ws = self.play()
        m = self.ham_json(ws, "metrics")
        self.assertEqual(m["comparisons"], {"groups": [], "investigate": []})      # scripted agents name no model
        self.assertEqual(m["activity"], [])
        self.assertEqual(len(m["research"]), 1)
        self.assertEqual({k: m["research"][0][k] for k in ("attempts", "measured", "champions", "rejected", "sampled")},
                         {"attempts": 3, "measured": 3, "champions": 1, "rejected": 0, "sampled": 2})
        text = self.ham(ws, "metrics")
        self.assertIn("Research attempts by node / family / model", text)
        self.assertIn("3 attempts, 3 measured, 1 champions, 0 rejected, 2 sampled; gap 0 (n=3)", text)
        self.assertNotIn("Activity alerts", text)
        self.assert_untouched()

    def test_metrics_with_labelled_attempts_and_an_alert(self):
        ws = self.play()
        records = [{**e, "direction": "D1", "family": f, "model": "m"} for e, f in zip(ws.record(), "aba")]
        ws.write_text(ws.p("record.jsonl"), "".join(json.dumps(e) + "\n" for e in records))
        for _ in range(3):
            ws.event("lease_expired", node="n1")
        m = self.ham_json(ws, "metrics")
        self.assertEqual([(g["family"], g["wins"], g["losses"], g["ties"]) for g in m["comparisons"]["groups"]],
                         [("a", 1, 0, 1), ("b", 0, 1, 1)])
        self.assertEqual([(a["source"], a["count"]) for a in m["activity"]], [("n1", 3)])
        text = self.ham(ws, "metrics")
        self.assertIn("'a' / 'm' over 1 comparable rounds: 1 wins, 0 losses, 1 ties", text)
        self.assertIn("Activity alerts (last hour):\n  n1: 3 lease_expired in the last hour", text)


class Fingerprints(Case):
    """`run_gates` says what was scored, and by what, only when both stood still the whole time."""

    def setUp(self):
        super().setUp()
        self.ws = audited_repo(self.tmp)
        self.score, self.artifact = self.ws.root / "score.py", self.ws.root / "base.json"

    def gated(self, before=None, after=None, artifact="base.json", **job):
        """Score one candidate, with something happening just before the evaluator runs or just after it."""
        path, real = self.ws.p("rounds", "R001", "P1", "gate.json"), engine.evaluate

        def evaluate(*args):
            if before:
                before()
            res = real(*args)
            if after:
                after()
            return res
        with mock.patch.object(engine, "evaluate", evaluate):
            engine.run_gates(self.ws, [{"source": "R001/P1", "artifact": artifact, "path": path, **job}])
        return json.loads(path.read_text())

    def assert_bare(self, res):
        self.assertTrue(res["ok"], res)         # it is scored as always
        self.assertEqual({"artifact_sha256", "evaluator_sha256"} & set(res), set())

    def tamper(self):
        self.score.write_text(SCORE_PY + "# changed\n")

    def restore(self):
        self.score.write_text(SCORE_PY)

    def test_a_clean_run_has_both(self):
        res = self.gated()
        self.assertEqual((res["ok"], res["score"]), (True, -38.0))
        self.assertEqual((res["artifact_sha256"], res["evaluator_sha256"]),
                         (sha(self.artifact), replay.evaluator_digest(self.ws)))

    def test_none_with_replays_off(self):
        self.ws.cfg["round"]["audit_runs_per_day"] = 0
        with mock.patch.object(replay, "artifact_digest") as digest:
            self.assert_bare(self.gated())
        digest.assert_not_called()

    def test_none_for_the_final_evaluation(self):
        self.assert_bare(self.gated(final=True))

    def test_none_when_protected_files_were_changed_before(self):
        self.tamper()
        self.assert_bare(self.gated())

    def test_none_when_protected_files_change_during_the_run(self):
        for when in ("before", "after"):
            with self.subTest(when):
                self.restore()
                self.assert_bare(self.gated(**{when: self.tamper}))

    def test_none_when_protected_files_were_changed_before_and_put_back_during_the_run(self):
        self.tamper()
        self.assert_bare(self.gated(after=self.restore))
        self.assertEqual(self.ws.tampered(), [])        # nothing is left to see afterwards

    def test_none_when_the_artifact_changes_during_the_run(self):
        self.assert_bare(self.gated(after=lambda: self.artifact.write_text('{"x": [3.0, -2.0, 5.0]}')))

    def test_none_when_the_artifact_goes_during_the_run(self):
        self.assert_bare(self.gated(after=self.artifact.unlink))

    def test_none_when_the_artifact_is_a_link(self):
        os.symlink("base.json", self.ws.root / "link.json")
        self.assert_bare(self.gated(artifact="link.json"))

    def test_none_when_the_files_are_frozen_anew_during_the_run(self):
        def refreeze():
            self.tamper()
            self.ws.freeze()
        self.assert_bare(self.gated(after=refreeze))
        self.assertEqual(self.ws.tampered(), [])        # only the evaluator's fingerprint tells

    def test_none_when_the_evaluator_settings_change_during_the_run(self):
        for section, k, v in (("eval", "timeout", 1), ("eval", "score_regex", "score (.*)"), ("runner", "wrap", ""),
                              ("compute", "image", "other")):
            with self.subTest(f"{section}.{k}"), mock.patch.dict(self.ws.cfg[section]):    # put back afterwards
                self.assert_bare(self.gated(after=lambda: self.ws.cfg[section].update({k: v})))
        self.assertIn("evaluator_sha256", self.gated())

    def test_an_error_in_the_bookkeeping_costs_no_score(self):
        for owner, name in ((replay, "artifact_digest"), (replay, "evaluator_digest"), (Workspace, "tampered")):
            for good in (0, 1):         # it fails before the evaluator runs, or only after it
                calls, real = [], getattr(owner, name)

                def flaky(*args):
                    calls.append(args)
                    if len(calls) > good:
                        raise RuntimeError("broken")
                    return real(*args)
                with self.subTest(name, good=good), mock.patch.object(owner, name, flaky):
                    res = self.gated()
                    self.assert_bare(res)
                    self.assertEqual((res["score"], len(calls)), (-38.0, good + 1))

    def test_an_error_of_the_evaluator_is_still_raised(self):
        with mock.patch.object(gate, "run_eval", side_effect=gate.NoVerdict("down")), self.assertRaises(gate.NoVerdict):
            self.gated()


class Backend(Case):
    """`ham audits --run-one` and `ham score` run where the hub's own replays do."""
    CLUSTER = '[executors.a]\nagent = "a"\n'

    def on_cluster(self, isolated):
        """A hub's workspace whose evaluator goes to a cluster, with one sampled attempt scored there."""
        ws = audited_repo(self.tmp)
        path, text = ws.p("config.toml"), ws.p("config.toml").read_text()
        text, n = re.subn(r"(?m)^\[eval\]$", '[eval]\ncompute = "gpu"', re.sub(r"(?m)^compute = .*\n", "", text))
        self.assertEqual(n, 1)
        path.write_text(text.replace("[runner]\n", "[runner]\nrequire_wrap = true\n", 1) if isolated else text)
        ws.freeze()
        ws.p("local").mkdir(exist_ok=True)
        ws.p("local", "cluster.toml").write_text(self.CLUSTER)
        ws.write_json(ws.p("team.json"), {"check_on": "hub", "members": {}})
        ws = Workspace(ws.root)
        self.assertEqual((ws.cfg["eval"]["compute"], ws.cfg["runner"]["require_wrap"]), ("gpu", isolated))
        ws.append_jsonl(ws.p("record.jsonl"), {
            "round": 1, "slot": "P1", "status": "scored", "gate_ok": True, "gate_score": -38.0, "artifact": "base.json",
            "artifact_sha256": sha(ws.root / "base.json"), "evaluator_sha256": replay.evaluator_digest(ws),
            "audit_sample": True})
        return ws

    def test_run_one_goes_to_the_cluster_isolated(self):
        ws = self.on_cluster(True)
        got = {"exit": 0, "tail": "score -38", "log": "score -38", "executor": "a"}
        with mock.patch.object(hub.Hub, "offload_eval", return_value=got) as away, \
                mock.patch.object(gate.subprocess, "Popen", side_effect=AssertionError("it ran here")):
            self.assertEqual(self.ham_json(ws, "audits", "--run-one")["status"], "matched")
            self.assertEqual(self.ham_json(ws, "score", "base.json")["executor"], "a")
        self.assertEqual(away.call_count, 2)

    def test_run_one_is_refused_where_executors_are_not_isolated(self):
        ws = self.on_cluster(False)
        with mock.patch.object(compute.Broker, "submit", side_effect=AssertionError("it was sent")):
            self.assertIn("require_wrap", self.ham(ws, "audits", "--run-one", code=2))
        self.assertFalse(ws.p("local", "audit-results.jsonl").exists())


class OffByDefault(Case):
    def assert_off(self, cfg):
        for section, keys in OFF.items():
            for k, v in keys.items():
                with self.subTest(f"{section}.{k}"):
                    self.assertEqual((type(cfg[section][k]), cfg[section][k]), (type(v), v))

    def test_a_fresh_workspace_has_every_new_setting_off(self):
        root = Path(self.tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["-C", self.tmp, "init", "--name", "toy", "--eval", "python3 score.py {artifact}"]), 0)
        ws = Workspace(root)
        self.assert_off(ws.cfg)
        self.assertIn("round.audit_runs_per_day is 0", self.ham(ws, "audits", "--run-one", code=2))
        self.assertIn("no audits yet", self.ham(ws, "audits"))
        # and none has to be named: a config.toml without them loads, with all of them off
        path, names = ws.p("config.toml"), "|".join(k for keys in OFF.values() for k in keys)
        path.write_text(re.sub(rf"(?m)^(# )?({names}) = .*\n", "", path.read_text()))
        self.assertNotIn("audit_percent", path.read_text())
        self.assert_off(Workspace(root).cfg)

    def test_a_default_round_samples_fingerprints_and_replays_nothing(self):
        ws = make_repo(self.tmp, rounds=1)
        self.assert_off(ws.cfg)
        run(ws, ONE_WINS)
        self.assertEqual([e["status"] for e in ws.record()], ["accepted", "scored", "scored"])
        for e in ws.record():
            self.assertEqual({"audit_sample", "artifact_sha256", "evaluator_sha256", "blind_pair", "revisit_of"} & set(e), set())
        self.assertEqual(self.ham_json(ws, "audits"), [])
        self.assertFalse(ws.p("local", "audit-results.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
