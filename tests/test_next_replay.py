"""Background replays of audited attempts: what they conclude, and what they leave alone."""
import fcntl
import hashlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import compute, gate, hub, replay  # noqa: E402
from test_rounds import make_repo  # noqa: E402


class Replay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = make_repo(tmp.name)
        self.ws.cfg["round"].update(audit_runs_per_day=5, audit_tolerance=0.5)
        self.ws.cfg["runner"]["wrap"] = "sh -c {cmd}"
        self.sha = hashlib.sha256((self.ws.root / "base.json").read_bytes()).hexdigest()

    def record(self, slot="P1", **kw):
        self.ws.append_jsonl(self.ws.p("record.jsonl"), {
            "round": 1, "slot": slot, "status": "scored", "gate_ok": True, "gate_score": -38.0, "artifact": "base.json",
            "artifact_sha256": self.sha, "evaluator_sha256": replay.evaluator_digest(self.ws), "audit_sample": True, **kw})

    def rows(self):
        return self.ws.read_jsonl(self.ws.p("local", "audit-results.jsonl"))

    def unrun(self):
        return mock.patch.object(gate, "run_eval", side_effect=AssertionError("the evaluator ran"))

    def test_match_is_kept_once_and_changes_nothing_else(self):
        self.record()
        files = [self.ws.p(n) for n in ("state.json", "record.jsonl", "events.jsonl")] + [self.ws.root / "base.json"]
        before = [f.read_bytes() for f in files]
        got = replay.run_once(self.ws)
        self.assertEqual((got["source"], got["status"], got["original_score"], got["rerun_score"]),
                         ("R001/P1", "matched", -38.0, -38.0))
        self.assertEqual(got["fingerprint"], replay.evaluator_digest(self.ws))
        self.assertEqual(self.rows(), [got])
        with self.unrun():
            self.assertIsNone(replay.run_once(self.ws))
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_tolerance_is_absolute(self):
        self.record("P1", gate_score=-37.5)
        self.record("P2", gate_score=-37.4)
        self.assertEqual([replay.run_once(self.ws)["status"] for _ in range(2)], ["matched", "mismatch"])

    def test_only_marked_attempts_investigate_first(self):
        self.record("P1")
        self.record("P2", audit_sample=False)
        self.record("P3", audit_sample=False, investigate=True)
        self.assertEqual([(replay.run_once(self.ws) or {}).get("source") for _ in range(3)], ["R001/P3", "R001/P1", None])

    def test_off_unwrapped_or_private_never_runs(self):
        self.record()
        with self.unrun():
            for section, key, value in (("round", "audit_runs_per_day", 0), ("runner", "wrap", ""),
                                        ("eval", "cmd", "cat .hamstercule/local/x {artifact}")):
                with mock.patch.dict(self.ws.cfg[section], {key: value}):
                    self.assertTrue(replay.blocked(self.ws))
                    self.assertIsNone(replay.run_once(self.ws))
        self.assertEqual(self.rows(), [])

    def test_github_goes_through_offload_without_a_wrap(self):
        self.ws.cfg["runner"]["wrap"] = ""
        self.ws.write_json(self.ws.p("team.json"), {"check_on": "github"})
        self.ws.p("local").mkdir(exist_ok=True)
        self.record()  # Capture the fingerprint after selecting the GitHub backend.
        self.ws.offload = mock.Mock(return_value={"exit": 0, "tail": "score -38", "log": "score -38"})
        self.assertEqual(replay.run_once(self.ws)["status"], "matched")
        self.ws.offload.assert_called_once()

    def test_cluster_compute_needs_a_wrap_even_with_checks_on_github(self):
        self.record()
        self.ws.write_json(self.ws.p("team.json"), {"check_on": "github"})
        self.ws.p("local").mkdir(exist_ok=True)
        self.ws.offload = mock.Mock(side_effect=AssertionError("the evaluator was sent away"))
        for kind in ("gpu", "cpu-heavy"):
            with self.subTest(kind), mock.patch.dict(self.ws.cfg["eval"], compute=kind):
                self.assertEqual(replay.blocked(self.ws), "")
                with mock.patch.dict(self.ws.cfg["runner"], wrap=""), self.unrun():
                    self.assertIn("compute cluster", replay.blocked(self.ws))
                    self.assertIsNone(replay.run_once(self.ws))
        with mock.patch.dict(self.ws.cfg["runner"], wrap=""):
            self.assertEqual(replay.blocked(self.ws), "")
        self.assertEqual(self.rows(), [])

    def test_blank_command_is_not_set(self):
        for cmd in ("", " \n"):
            with mock.patch.dict(self.ws.cfg["eval"], cmd=cmd):
                self.assertEqual(replay.blocked(self.ws), "eval.cmd is not set")

    def test_fingerprint_covers_where_and_how_it_runs(self):
        self.ws.write_json(self.ws.p("team.json"), {"check_on": "hub"})
        with mock.patch.dict(self.ws.cfg["eval"], compute="gpu"), \
                mock.patch.object(compute, "inventory", return_value={"executors": {}}) as inventory:
            seen = [replay.evaluator_digest(self.ws)]
            self.assertEqual(replay.evaluator_digest(self.ws), seen[0])
            for section, k, v in (("compute", "image", "x"), ("compute", "dockerfile", "D"), ("eval", "timeout", 1),
                                  ("problem", "mode", "min"), ("runner", "wrap", "")):
                with mock.patch.dict(self.ws.cfg[section], {k: v}):
                    seen.append(replay.evaluator_digest(self.ws))
            inventory.return_value = {"executors": {"a": {}}}
            seen.append(replay.evaluator_digest(self.ws))
            self.ws.write_json(self.ws.p("team.json"), {"check_on": "github"})
            seen.append(replay.evaluator_digest(self.ws))
            self.ws.write_json(self.ws.p("frozen.json"), {"score.py": {"sha": "0"}})
            seen.append(replay.evaluator_digest(self.ws))
        self.assertEqual(len(set(seen)), len(seen))

    def test_damaged_files_do_not_stop_replays(self):
        self.record()
        path = self.ws.p("local", "audit-state.json")
        for text in ("{", "[]", '{"runs": 1, "tries": []}', '{"runs": ["x", null], "tries": {"R001/P1": "x"}}'):
            with self.subTest(text):
                path.parent.mkdir(exist_ok=True)
                path.write_text(text)
                self.ws.p("local", "audit-results.jsonl").write_text("[]\n{\n")
                self.assertEqual(replay.run_once(self.ws)["status"], "matched")
                self.assertEqual(len(self.ws.read_json(path)["runs"]), 1)

    def test_scores_that_are_not_finite_are_passed_over(self):
        for i, score in enumerate((float("nan"), float("inf"), 10 ** 400, True, None, "1")):
            self.record(f"P{i}", gate_score=score)
        with self.unrun():
            self.assertIsNone(replay.run_once(self.ws))
        self.record("P9")
        self.assertEqual(replay.run_once(self.ws)["source"], "R001/P9")

    def test_evaluator_output_is_not_kept(self):
        self.record()
        res = {"ok": False, "score": None, "error": "SECRET", "stdout_tail": "SECRET", "stderr_tail": "SECRET"}
        with mock.patch.object(gate, "run_eval", return_value=res):
            self.assertEqual(replay.run_once(self.ws)["status"], "inconclusive")
        for f in self.ws.p("local").glob("audit*"):
            self.assertNotIn("SECRET", f.read_text(), f.name)

    def test_daily_limit(self):
        self.ws.cfg["round"]["audit_runs_per_day"] = 1
        self.record("P1")
        self.record("P2")
        self.assertEqual(replay.run_once(self.ws)["source"], "R001/P1")
        self.assertIsNone(replay.run_once(self.ws))
        with mock.patch.object(replay.time, "time", return_value=replay.time.time() + replay.DAY + 1):
            self.assertEqual(replay.run_once(self.ws)["source"], "R001/P2")

    def test_changed_or_unknown_original_is_inconclusive_without_a_run(self):
        self.record("P1", artifact_sha256=None)
        self.record("P2", artifact_sha256="0" * 64)
        self.record("P3", evaluator_sha256="0" * 64)
        with self.unrun():
            self.assertEqual([replay.run_once(self.ws)["status"] for _ in range(3)], ["inconclusive"] * 3)
        self.assertFalse(any(r.get("retry") for r in self.rows()))

    def test_change_during_the_run_is_inconclusive(self):
        for name in ("base.json", "score.py"):
            with self.subTest(name):
                self.record(name)
                path, old = self.ws.root / name, (self.ws.root / name).read_bytes()

                def run(ws, artifact):
                    path.write_bytes(old + b"\n")
                    return {"ok": True, "score": -38.0}
                with mock.patch.object(gate, "run_eval", run):
                    got = replay.run_once(self.ws)
                path.write_bytes(old)
                self.assertEqual((got["status"], got["rerun_score"]), ("inconclusive", None))

    def test_tampered_evaluator_is_not_run(self):
        self.record()
        (self.ws.root / "score.py").write_text("print('score 99')\n")
        with self.unrun():
            self.assertEqual(replay.run_once(self.ws)["status"], "inconclusive")

    def test_no_verdict_is_retried_a_few_times_and_quotes_nothing(self):
        self.record()
        now = replay.time.time()
        with mock.patch.object(gate, "run_eval", side_effect=gate.NoVerdict("SECRET")) as ran, \
                mock.patch.object(replay.time, "time") as clock:
            for i in range(replay.TRIES):
                clock.return_value = now + i * (replay.RETRY + 1)
                self.assertEqual(replay.run_once(self.ws)["status"], "inconclusive")
                self.assertIsNone(replay.run_once(self.ws))         # not again right away
            clock.return_value = now + 2 * replay.DAY
            self.assertIsNone(replay.run_once(self.ws))
        self.assertEqual(ran.call_count, replay.TRIES)
        self.assertEqual([r.get("retry", False) for r in self.rows()], [True] * (replay.TRIES - 1) + [False])
        self.assertNotIn("SECRET", str(self.rows()))

    def test_interrupted_run_counts(self):
        self.record()
        with mock.patch.object(gate, "run_eval", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            replay.run_once(self.ws)
        state = self.ws.read_json(self.ws.p("local", "audit-state.json"))
        self.assertEqual((len(state["runs"]), state["tries"]["R001/P1"][0]), (1, 1))
        self.assertIsNone(replay.run_once(self.ws))

    def test_lock_held_elsewhere_does_not_wait(self):
        self.record()
        self.ws.p("local").mkdir(exist_ok=True)
        with open(self.ws.p("local", "audit.lock"), "w") as f, self.unrun():
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIsNone(replay.run_once(self.ws))
        self.assertEqual(replay.run_once(self.ws)["status"], "matched")

    def test_artifact_digest_takes_plain_files_only(self):
        root = self.ws.root
        (root / "d").mkdir()
        (root / "d" / "a.json").write_text("1")
        os.symlink("base.json", root / "link.json")
        os.symlink("d", root / "e")
        os.mkfifo(root / "pipe")
        self.assertEqual(replay.artifact_digest(self.ws, "base.json"), self.sha)
        self.assertEqual(replay.artifact_digest(self.ws, str(root / "base.json")), self.sha)
        for bad in ("link.json", "e/a.json", "d", "pipe", "missing", "../x", None):
            self.assertIsNone(replay.artifact_digest(self.ws, bad), bad)

    def test_large_artifact_is_neither_hashed_nor_run(self):
        self.record()
        size = (self.ws.root / "base.json").stat().st_size
        with mock.patch.object(replay, "MAX_ARTIFACT_BYTES", size):
            self.assertEqual(replay.artifact_digest(self.ws, "base.json"), self.sha)
        with mock.patch.object(replay, "MAX_ARTIFACT_BYTES", size - 1), self.unrun():
            with mock.patch.object(replay.hashlib, "sha256", side_effect=AssertionError("it was read")):
                self.assertIsNone(replay.artifact_digest(self.ws, "base.json"))
            got = replay.run_once(self.ws)
        self.assertEqual((got["status"], got["rerun_score"]), ("inconclusive", None))
        self.assertEqual(self.rows(), [got])

    def test_artifact_that_grows_while_read_is_cut_off_at_the_limit(self):
        path, read = self.ws.root / "base.json", []
        path.write_bytes(b"x" * (3 * replay.CHUNK))
        small = path.stat().st_size

        class Growing(io.FileIO):       # every read finds more: only the cap can end it
            def read(self, n=-1):
                read.append(n)
                return b"x" * n
        with mock.patch.object(replay, "MAX_ARTIFACT_BYTES", small), \
                mock.patch.object(replay, "open", lambda p, *a, **kw: Growing(p), create=True):
            self.assertIsNone(replay.artifact_digest(self.ws, "base.json"))
        self.assertEqual(sum(read), small + 1)
        self.assertLessEqual(max(read), 64 * 1024)

    def test_artifact_changed_while_read_has_no_digest(self):
        path, real = self.ws.root / "base.json", os.fstat
        for what in ("st_dev", "st_ino", "st_size", "st_mtime_ns"):
            calls = []

            def fstat(fd):
                st = real(fd)
                calls.append(fd)
                got = {k: getattr(st, k) for k in ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns")}
                return types.SimpleNamespace(**{**got, what: got[what] + (len(calls) > 1)})
            with self.subTest(what), mock.patch.object(replay.os, "fstat", fstat):
                self.assertIsNone(replay.artifact_digest(self.ws, "base.json"))
                self.assertEqual(len(calls), 2)
        self.assertEqual(replay.artifact_digest(self.ws, "base.json"), hashlib.sha256(path.read_bytes()).hexdigest())

    def test_digest_of_several_chunks(self):
        data = os.urandom(2 * replay.CHUNK + 7)
        (self.ws.root / "base.json").write_bytes(data)
        self.assertEqual(replay.artifact_digest(self.ws, "base.json"), hashlib.sha256(data).hexdigest())

    def cluster(self, executors=("a",)):
        """A hub's workspace whose evaluator asks for a GPU, on a cluster of these executors."""
        self.ws.write_json(self.ws.p("team.json"), {"check_on": "hub"})
        self.ws.p("local").mkdir(exist_ok=True)
        self.ws.cfg["eval"]["compute"] = "gpu"
        patch = mock.patch.object(compute, "inventory", return_value={"executors": dict.fromkeys(executors, {})})
        patch.start()
        self.addCleanup(patch.stop)

    def test_cluster_replay_needs_isolated_executors(self):
        self.cluster()
        self.record()
        self.ws.offload = mock.Mock(return_value={"exit": 0, "tail": "score -38", "log": "score -38"})
        for kind in replay.CLUSTER:
            with self.subTest(kind), mock.patch.dict(self.ws.cfg["eval"], compute=kind):
                self.assertIn("require_wrap", replay.blocked(self.ws))
                self.assertIsNone(replay.run_once(self.ws))
        self.ws.offload.assert_not_called()
        self.ws.cfg["runner"]["require_wrap"] = True
        self.assertEqual(replay.blocked(self.ws), "")
        self.assertEqual(replay.run_once(self.ws)["status"], "matched")
        self.ws.offload.assert_called_once()

    def test_no_executors_or_no_team_runs_in_the_wrap(self):
        self.cluster(executors=())
        self.assertEqual(replay.blocked(self.ws), "")
        compute.inventory.return_value = {"executors": {"a": {}}}
        self.assertTrue(replay.blocked(self.ws))
        self.ws.p("team.json").unlink()                 # one player: nothing is sent anywhere
        self.assertEqual(replay.blocked(self.ws), "")
        self.ws.write_json(self.ws.p("team.json"), {"check_on": "hub"})
        self.ws.cfg["eval"]["compute"] = ""
        self.assertEqual(replay.blocked(self.ws), "")

    def test_plain_workspace_scores_where_the_hub_does(self):
        self.cluster(executors=())
        got = {"exit": 0, "tail": "score 7", "log": "score 7", "executor": "a"}
        with mock.patch.object(hub.Hub, "offload_eval", return_value=got) as away:
            for kind in replay.CLUSTER:
                with self.subTest(kind), mock.patch.dict(self.ws.cfg["eval"], compute=kind):
                    self.assertEqual(gate.run_eval(self.ws, "base.json")["score"], 7.0)
            self.assertEqual(away.call_count, 2)
            with mock.patch.dict(self.ws.cfg["eval"], compute=""):
                self.assertEqual(gate.run_eval(self.ws, "base.json")["score"], -38.0)
            self.ws.p("team.json").unlink()
            self.assertEqual(gate.run_eval(self.ws, "base.json")["score"], -38.0)
            self.ws.write_json(self.ws.p("team.json"), {"check_on": "hub"})
            self.ws.p("local").rename(self.ws.p("elsewhere"))       # a member's copy
            self.assertEqual(gate.run_eval(self.ws, "base.json")["score"], -38.0)
            self.assertEqual(away.call_count, 2)

    def results(self, *scores):
        return mock.patch.object(gate, "run_eval", side_effect=[
            s if isinstance(s, Exception) else {"ok": s is not None, "score": s} for s in scores])

    def test_confirm_takes_the_mean_and_spends_every_run(self):
        self.ws.cfg["eval"]["confirm"] = 3
        self.record("P1")
        self.record("P2")
        with self.results(-38.0, -38.0, -36.8) as ran:         # the median would be -38
            got = replay.run_once(self.ws)
            self.assertEqual((ran.call_count, got["status"], got["runs"]), (3, "matched", 3))
            self.assertAlmostEqual(got["rerun_score"], -37.6)
            self.assertEqual(len(self.ws.read_json(self.ws.p("local", "audit-state.json"))["runs"]), 3)
            self.assertIsNone(replay.run_once(self.ws))        # 2 of 5 left, and it takes 3
            self.assertEqual(ran.call_count, 3)

    def test_confirm_stops_at_the_first_run_without_a_score(self):
        self.ws.cfg["eval"]["confirm"] = 3
        self.ws.cfg["round"]["audit_runs_per_day"] = 9
        for slot, bad, retry in (("P1", None, None), ("P2", gate.NoVerdict("x"), True)):
            self.record(slot)
            with self.subTest(slot), self.results(-38.0, bad) as ran:
                got = replay.run_once(self.ws)
                self.assertEqual((got["source"], got["status"], got["rerun_score"], got.get("retry")),
                                 (f"R001/{slot}", "inconclusive", None, retry))
                self.assertEqual(ran.call_count, 2)
        self.record("P3")

        def run(ws, artifact):
            (self.ws.root / "base.json").write_text("{}")
            return {"ok": True, "score": -38.0}
        with mock.patch.object(gate, "run_eval", side_effect=run) as ran:
            self.assertEqual(replay.run_once(self.ws)["status"], "inconclusive")
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(len(self.ws.read_json(self.ws.p("local", "audit-state.json"))["runs"]), 9)

    def test_confirm_in_the_fingerprint_and_the_reasons(self):
        was = replay.evaluator_digest(self.ws)
        self.ws.cfg["eval"]["confirm"] = 6
        self.assertNotEqual(replay.evaluator_digest(self.ws), was)
        self.assertIn("eval.confirm = 6", replay.blocked(self.ws))
        self.ws.cfg["problem"]["mode"] = "satisfy"      # evaluated once, as `engine.evaluate` does
        self.assertEqual(replay.blocked(self.ws), "")

    def test_state_keeps_only_sound_numbers(self):
        now, nan, inf = 1_000_000, float("nan"), float("inf")
        bad = [nan, inf, -inf, True, False, now + 61, 10 ** 400, -10 ** 400, "1", None, now - replay.DAY]
        runs, tries = replay._state({"runs": [now, now + 60, now - 1.5, *bad], "tries": {
            "ok": [2, now], "zero": [0, now + 60], "neg": [-1, now], "bool": [True, now], "float": [1.0, now],
            "nan": [1, nan], "inf": [1, inf], "future": [1, now + 61], "t": [1, True], "huge": [1, 10 ** 400],
            "short": [1]}}, now)
        self.assertEqual(runs, [now, now + 60, now - 1.5])
        self.assertEqual(tries, {"ok": [2, now], "zero": [0, now + 60]})

    def test_lost_state_does_not_give_the_day_back(self):
        self.ws.cfg["round"]["audit_runs_per_day"] = 2
        path = self.ws.p("local", "audit-state.json")
        for slot in ("P1", "P2", "P3"):
            self.record(slot)
        self.assertIs(replay.run_once(self.ws)["ran"], True)
        path.unlink()
        self.assertEqual(replay.run_once(self.ws)["source"], "R001/P2")
        self.assertEqual(len(self.ws.read_json(path)["runs"]), 2)       # what was lost is back in it
        for text in (None, "{", '{"runs": [NaN, Infinity, true]}', '{"runs": []}'):
            with self.subTest(text), self.unrun():
                path.unlink(missing_ok=True) if text is None else path.write_text(text)
                self.assertIsNone(replay.run_once(self.ws))
        with mock.patch.object(replay.time, "time", return_value=replay.time.time() + replay.DAY + 1):
            self.assertEqual(replay.run_once(self.ws)["source"], "R001/P3")

    def test_what_counts_as_spent(self):
        now = 1_000_000
        rows = [{"t": now, "status": "matched"}, {"t": now, "status": "mismatch", "runs": 3},
                {"t": now, "status": "inconclusive", "ran": True}, {"t": now, "status": "inconclusive", "retry": True},
                {"t": now, "status": "inconclusive"}, {"t": now - replay.DAY, "ran": True}, {"t": now + 61, "ran": True},
                {"t": float("nan"), "ran": True}, {"ran": True}, {"t": now, "ran": True, "runs": 10 ** 12}]
        self.assertEqual(len(replay._spent(rows, now)), 1 + 3 + 1 + 1 + 1)

    def test_damaged_lines_are_passed_over(self):
        self.record()
        junk = '[]\n1\n"x"\nnull\n{"source": ["R001/P1"]}\n{"source": {}}\n{"source": null}\n{\n'
        self.ws.p("local").mkdir(exist_ok=True)
        self.ws.p("local", "audit-results.jsonl").write_text(junk)
        with self.ws.p("record.jsonl").open("a") as f:
            f.write('[]\n1\n"x"\nnull\n{\n')
        self.assertEqual([e["slot"] for e in self.ws.record()], ["P1"])
        self.assertEqual(replay.run_once(self.ws)["status"], "matched")
        self.assertIsNone(replay.run_once(self.ws))

    def test_worker_survives_a_failure_and_stops(self):
        hub = types.SimpleNamespace(ws=self.ws, stop=mock.Mock())
        hub.stop.wait.side_effect = [False, False, True]
        with mock.patch.object(replay, "run_once", side_effect=[OSError("SECRET"), None]) as once, \
                mock.patch.object(replay.sys, "stderr", io.StringIO()) as err:
            replay.worker(hub)
        self.assertEqual(err.getvalue(), "audit replay failed: OSError\n")
        self.assertEqual(once.call_count, 2)
        hub.stop.wait.assert_called_with(15)


if __name__ == "__main__":
    unittest.main()
