"""What a node measures of its agent's runs: kept by the hub from heartbeats, reported by `ham metrics`."""
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import metrics  # noqa: E402
from hamstercule.hub import ABOUT_A_TASK, activity, measure  # noqa: E402
from test_board import BoardTeam, board_project  # noqa: E402

KINDS = {"read": 10, "search": 5, "edit": 6, "run": 4, "other": 3, "unknown": 2, "mixed": 10}


def M(**kw):
    """A measure as stream.Activity.take() sends it, with what a test changes."""
    m = {"v": 1, "run": "3f9c0a1b2c4d", "seq": 7, "program": "claude", "elapsed_ms": 123456, "ended": False,
         "status": "", "calls": 40, "child": 3, "failed": 2, "kinds": dict(KINDS),
         "contains": {"read": 18, "search": 9, "edit": 8, "run": 7},
         "first_edit_attempt_ms": 61000, "first_edit_ms": 64000,
         "before_edit": {"calls": 12, "read": 7, "search": 4, "run": 1}}
    m.update(kw)
    return m


class Hub(unittest.TestCase):
    def test_a_measure_keeps_only_known_fields_of_known_types(self):
        self.assertEqual(measure(M()), M())             # the shape a node sends goes through as it is
        got = measure(M(program="gemini", calls=True, child=-4, failed=10 ** 12, ended=1, status="x" * 50, seq="7",
                        kinds={"read": 3, "write": 9, "edit": False}, contains={"run": 2, "mixed": 5},
                        first_edit_ms=None, first_edit_attempt_ms="soon", before_edit={"calls": 2, "evil": 1},
                        evil="y"))
        self.assertEqual(got, {**M(), "program": "other", "calls": 0, "child": 0, "failed": 10 ** 9, "ended": False,
                               "status": "x" * 20, "seq": 0,
                               "kinds": {"read": 3, "search": 0, "edit": 0, "run": 0, "other": 0, "unknown": 0,
                                         "mixed": 0},
                               "contains": {"read": 0, "search": 0, "edit": 0, "run": 2},
                               "first_edit_ms": None, "first_edit_attempt_ms": None,
                               "before_edit": {"calls": 2, "read": 0, "search": 0, "run": 0}})
        for bad in ("nope", M(run=None), M(run="XYZ"), M(run="abc"), M(run="a" * 33), M(program=None), M(program="")):
            self.assertIsNone(measure(bad))
        no_program = M()
        del no_program["program"]
        self.assertIsNone(measure(no_program))
        # a bad measure is dropped and the rest kept; a good one alone is still something to say
        self.assertEqual(activity({"calls": 3, "measure": M(run="BAD")}), {"calls": 3})
        self.assertEqual(activity({"measure": M()}), {"measure": M()})
        self.assertIsNone(activity({"calls": True, "measure": "x"}))


class Beats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.t.post("add mul", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        self.alice = self.t.nodes["alice"]
        self.tid = self.alice.next(1)["tasks"][0]["id"]

    def test_an_ended_run_is_logged_once_past_the_activity_cap(self):
        t, alice, tid = self.t, self.alice, self.tid
        t.hub.ws.cfg["drive"]["activity_events"] = 1
        lease = alice.cfg["leases"][tid]["lease"]
        beat = lambda act: self.assertTrue(alice.send("beat", {"task": tid, "lease": lease, "activity": act})["ok"])
        beat({"calls": 2, "measure": M(seq=1, calls=2)})
        beat({"calls": 3, "measure": M(seq=2)})             # past the cap: not logged
        (said,) = t.events("agent_activity")
        self.assertEqual((said["calls"], said["measure"]["seq"], said["measure"]["run"]), (2, 1, "3f9c0a1b2c4d"))
        self.assertEqual(t.events("agent_measure"), [])     # not ended yet
        beat({"measure": M(seq=3, ended=True, status="success")})
        beat({"measure": M(seq=3, ended=True, status="success")})   # the final beat again
        (m,) = t.events("agent_measure")
        self.assertEqual({k: m[k] for k in ("task", "node", "run", "seq", "ended", "status", "calls")},
                         {"task": tid, "node": "alice", "run": "3f9c0a1b2c4d", "seq": 3, "ended": True,
                          "status": "success", "calls": 40})
        self.assertEqual(len(t.events("agent_activity")), 1)
        beat({"measure": M(run="0123456789ab", seq=1, ended=True)})    # another run of the same lease
        self.assertEqual([e["run"] for e in t.events("agent_measure")], ["3f9c0a1b2c4d", "0123456789ab"])
        self.assertNotIn("agent_measure", ABOUT_A_TASK)      # agents are not told of it


class Compute(unittest.TestCase):
    def test_runs_are_reported_with_what_became_of_their_work(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, _ = board_project(Path(tmp.name), board={"triage": False})
        A, B, C, D = "aaaaaaaa0001", "bbbbbbbb0002", "cccccccc0003", "dddddddd0004"
        ev = [
            {"event": "leased", "task": "T001.do", "node": "n1"},
            {"event": "agent_activity", "task": "T001.do", "node": "n1", "calls": 4,
             "measure": M(run=A, seq=2, calls=4, elapsed_ms=5000)},
            {"event": "agent_activity", "task": "T001.do", "node": "n1", "calls": 9,
             "measure": M(run=A, seq=5, calls=9, elapsed_ms=9000)},
            {"event": "agent_activity", "task": "T001.do", "node": "n1", "calls": 1,
             "measure": M(run=A, seq=3, calls=1)},                  # late and out of order: lower seq loses
            {"event": "agent_measure", "task": "T001.do", "node": "n1",
             **M(run=A, seq=6, ended=True, calls=10, elapsed_ms=100000, first_edit_ms=20000)},
            {"event": "agent_activity", "task": "T001.do", "node": "n1", "measure": M(run=A, seq=6, calls=999)},
            {"event": "submitted", "task": "T001.do", "node": "n1"},
            {"event": "task_completed", "task": "T001"},            # landed
            {"event": "agent_measure", "task": "T002.do", "node": "n2",
             **M(run=B, seq=4, ended=True, calls=30, elapsed_ms=300000, first_edit_ms=None, before_edit=None)},
            {"event": "submitted", "task": "T002.do", "node": "n2"},
            {"event": "task_sent_back", "task": "T002", "why": ["the check `tests` failed (exit 1)"]},
            {"event": "agent_measure", "task": "T003.do", "node": "n1",
             **M(run=C, seq=1, ended=True, calls=20, elapsed_ms=200000, first_edit_ms=60000)},
            {"event": "lease_released", "task": "T003.do", "node": "n1"},
            {"event": "submitted", "task": "T003.do", "node": "n1"},     # after the release: another hand-in
            {"event": "agent_measure", "task": "T004.review", "node": "n3",
             **M(run=D, program="codex", ended=True, first_edit_ms=None)},
            {"event": "agent_activity", "task": "T005.do", "node": "old", "calls": 7},
            {"event": "agent_activity", "task": "T005.do", "node": "old", "calls": 2},
        ]
        ws.p("events.jsonl").write_text("".join(json.dumps({"t": 100, **e}) + "\n" for e in ev))
        m = metrics.compute(ws)
        self.assertIn("board", m)                           # the rest is as it was
        runs = {r["run"]: r for r in m["agents"]["runs"]}
        self.assertEqual({k: (r["outcome"], r.get("reason")) for k, r in runs.items()},
                         {A: ("landed", None), B: ("sent_back", "check"), C: ("not_handed_in", None),
                          D: ("not_handed_in", None)})
        self.assertEqual((runs[A]["seq"], runs[A]["calls"], runs[A]["ended"]), (6, 10, True))   # measure wins the tie
        self.assertEqual((runs[A]["kind"], runs[D]["kind"]), ("do", "review"))
        self.assertEqual(m["agents"]["by_program"]["claude"]["versions"], {"v1": 3})
        c = m["agents"]["by_program"]["claude"]["v1"]
        self.assertEqual({k: c[k] for k in ("runs", "ended", "with_edit", "no_edit", "landed", "sent_back", "settled",
                                            "rework_rate")},
                         {"runs": 3, "ended": 3, "with_edit": 2, "no_edit": 1, "landed": 1, "sent_back": 1,
                          "settled": 2, "rework_rate": 0.5})
        self.assertEqual(c["first_edit_ms"], {"median": 40000, "p90": 60000, "n": 2})    # B's null is skipped
        self.assertEqual(c["elapsed_ms"], {"median": 200000, "p90": 300000, "n": 3})
        self.assertEqual(c["before_edit"], {"calls": 12, "read": 7, "search": 4, "n": 2})
        self.assertEqual((c["kinds"]["unknown"], c["unknown_share"]), (6, 0.1))
        self.assertEqual(list(m["agents"]["by_program_other_kinds"]), ["codex"])
        self.assertEqual(m["agents"]["legacy"], {"tasks": 1, "calls": 9})
        out = metrics.text(m)
        self.assertIn("Agents (per run, measured on the node):", out)
        self.assertIn("  claude v1: 3 runs (3 ended), first edit median 40s p90 60s (n=2), elapsed median 200s", out)
        self.assertIn("before first edit median 7 reads, 4 searches (n=2); unknown 10%; sent back 1 of 2 settled (50%)",
                      out)
        self.assertIn("T002.do | claude | n/a | 300 | 30 | 10/5/6/4/3/2/10 | sent_back (check)", out)
        json.dumps(m)                                       # `ham metrics --json` can print it


    def test_a_no_change_completion_is_settled_but_not_landed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, _ = board_project(Path(tmp.name), board={"triage": False})
        A, B = "aaaaaaaa0011", "bbbbbbbb0012"
        ev = [
            {"event": "agent_measure", "task": "T001.do", "node": "n1", **M(run=A, seq=1, ended=True)},
            {"event": "submitted", "task": "T001.do", "node": "n1"},
            {"event": "task_completed", "task": "T001", "commit": None, "outcome": "no change"},
            {"event": "agent_measure", "task": "T002.do", "node": "n1", **M(run=B, seq=1, ended=True)},
            {"event": "submitted", "task": "T002.do", "node": "n1"},
            {"event": "task_completed", "task": "T002", "commit": "abc"},     # an old event: no outcome, landed
        ]
        ws.p("events.jsonl").write_text("".join(json.dumps({"t": 100, **e}) + "\n" for e in ev))
        m = metrics.compute(ws)
        runs = {r["run"]: r for r in m["agents"]["runs"]}
        self.assertEqual((runs[A]["outcome"], runs[A]["settled_at"]), ("no_change", 2))
        self.assertEqual((runs[B]["outcome"], runs[B]["settled_at"]), ("landed", 5))
        c = m["agents"]["by_program"]["claude"]["v1"]
        self.assertEqual({k: c[k] for k in ("landed", "no_change", "sent_back", "settled")},
                         {"landed": 1, "no_change": 1, "sent_back": 0, "settled": 2})
        self.assertEqual({k: m["board"][k] for k in ("completed", "landed", "no_change")},
                         {"completed": 2, "landed": 1, "no_change": 1})
        self.assertEqual(metrics.units(m["agents"]["runs"], "claude", 1, need_arms=False)[0], [runs[A], runs[B]])
        cells = metrics.ab_block([dict(r, arms={"seed": "on", "map": "on"}) for r in (runs[A], runs[B])])["cells"]
        self.assertEqual({k: cells["seed_on/map_on"][k] for k in ("n", "landed", "no_change", "sent_back")},
                         {"n": 2, "landed": 1, "no_change": 1, "sent_back": 0})
        self.assertIn("2 completed (1 landed, 1 no change)", metrics.text(m))

    def test_give_backs_by_reason_and_node_with_old_events_as_no_reason_given(self):
        # T213: every lease_released by reason class and node, over the run and the last 7 days
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, _ = board_project(Path(tmp.name), board={"triage": False})
        now, old = 2_000_000_000, 2_000_000_000 - 30 * 86400
        rel = lambda node, t, **kw: {"event": "lease_released", "task": "T001.do", "node": node, "t": t, **kw}  # noqa
        ev = [{"event": "leased", "task": "T001.do", "node": "n1", "t": old} for _ in range(4)] + [
            {"event": "leased", "task": "T001.do", "node": "n2", "t": now} for _ in range(3)] + [
            rel("n1", old), rel("n1", old),                                          # old nodes: no why
            rel("n1", old, why="this node's claude account is out of usage"),
            rel("n2", now, why="its agent quit at once (2.0 s, no tool calls); its output was not valid: missing "
                                "file: .hamstercule/board/T001/report.md", unexplained=True),
            rel("n2", now, why="its output was not valid: missing file: x; its agent ran 90 s and made 12 calls",
                unexplained=True),
            rel("n2", now, why="its agent (claude) was stopped as stuck: same call", stuck=True),
            rel("n2", now, why="it could not be set up on this node: no git"),
            rel("n2", now, why="it failed on this node: KeyError: 'x'", unexplained=True),
            rel("n2", now, why="something new"),
            {"event": "submitted", "task": "T001.do", "node": "n1", "t": old},
            {"event": "submitted", "task": "T001.do", "node": "n1", "t": old},
        ]
        ws.p("events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ev))
        with mock.patch.object(metrics.time, "time", return_value=now + 60):
            m = metrics.compute(ws)
        g = m["give_backs"]
        self.assertEqual(g["run"]["by_reason"], {"out of usage": 1, "quit at once": 1, "output not valid": 1,
                                                 "failed on the node": 1, "could not be set up": 1, "stuck": 1,
                                                 "other": 1, "no reason given": 2})
        self.assertEqual(g["run"]["by_node"]["n1"], {"leases": 4, "handed_in": 2, "given_back": 3,
                                                     "leases_per_hand_in": 2.0,
                                                     "by_reason": {"out of usage": 1, "no reason given": 2}})
        self.assertEqual(g["recent"]["given_back"], 6)
        self.assertEqual(list(g["recent"]["by_node"]), ["n2"])
        self.assertIsNone(g["recent"]["by_node"]["n2"]["leases_per_hand_in"])   # nothing handed in
        out = metrics.text(m)
        self.assertIn("Give-backs", out)
        self.assertIn("  whole run: 9 given back (out of usage 1, quit at once 1, output not valid 1, failed on the "
                      "node 1, could not be set up 1, stuck 1, other 1, no reason given 2)", out)
        self.assertIn("    n1: 4 leases, 2 handed in, 3 given back (out of usage 1, no reason given 2); leases per "
                      "hand-in 2.0", out)
        self.assertIn("  last 7 days: 6 given back", out)


class Arms(unittest.TestCase):
    """Classifier versions never pooled, and the seed x code-map A/B arms read from events, never from parity."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, _ = board_project(Path(tmp.name), board={"triage": False})

    def run_(self, n, task, arms=None, v=2, fe=60000, el=100000, read=7, land=True, calls=None, difficulty=None,
             t=1, **kw):
        tid = f"{task}.do"
        if difficulty is not None:
            self.ws.write_json(self.ws.p("board", f"{task}.json"),
                               {"id": task, "kind": "do", "title": task, "difficulty": difficulty})
        if calls is not None:
            kw["calls"] = calls
        ev = [{"event": "task_open", "task": tid, **({"arms": arms} if arms is not None else {})},
              {"event": "leased", "task": tid, "node": "n1", **({"t": t} if t is not None else {})}]
        ev.append({"event": "agent_measure", "task": tid, "node": "n1",
                   **M(run=f"{n:012x}", v=v, seq=1, ended=True, first_edit_ms=fe, elapsed_ms=el,
                       before_edit={"calls": 9, "read": read, "search": 1, "run": 0}, **kw)})
        if land is not None:
            ev.append({"event": "submitted", "task": tid, "node": "n1"})
            if land != "pending":
                ev.append({"event": "task_completed" if land else "task_sent_back", "task": task,
                           "why": ["the check x"]})
        return ev

    def test_versions_are_kept_apart(self):
        ev = self.run_(1, "T101", v=1) + self.run_(2, "T102", v=2) + self.run_(3, "T103", v=2)
        a = metrics.agents(self.ws, ev)
        c = a["by_program"]["claude"]
        self.assertEqual(c["versions"], {"v1": 1, "v2": 2})
        self.assertEqual((c["v1"]["runs"], c["v2"]["runs"]), (1, 2))
        self.assertEqual(c["v1"]["runs"] + c["v2"]["runs"], len(a["runs"]))
        self.assertEqual(sorted(r["v"] for r in a["runs"]), [1, 2, 2])
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn("  claude v1: 1 runs", out)
        self.assertIn("  claude v2: 2 runs", out)
        self.assertNotIn("  claude: ", out)
        self.assertFalse(a["ab"]["claude"]["v1"]["prereg"])
        self.assertTrue(a["ab"]["claude"]["v2"]["prereg"])
        self.assertIn("claude v1 (not pre-registered) A/B cells (first settled attempts):", out)

    def test_missing_times_print_n_a_without_a_unit(self):
        a = metrics.agents(self.ws, self.run_(1, "T101", fe=None) + self.run_(2, "T102", fe=None))
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn("first edit median n/a p90 n/a (n=0), elapsed median 100s p90 100s", out)
        self.assertNotIn("n/as", out)
        out = "\n".join(metrics.agent_lines(metrics.agents(self.ws, self.run_(1, "T101") + self.run_(2, "T102"))))
        self.assertIn("first edit median 60s p90 60s (n=2)", out)

    def test_arms_from_task_open_then_seed_scored_else_unknown(self):
        ev = (self.run_(1, "T101", arms={"seed": True, "map": False})
              + self.run_(2, "T102", arms={"seed": "yes", "map": 1})                # not bools: not taken
              + [{"event": "seed_scored", "task": "T102", "off": True},
                 {"event": "seed_scored", "task": "T103", "off": False},
                 {"event": "task_open", "task": "T101.do", "arms": {"seed": False, "map": True}}]  # after the run
              + self.run_(3, "T103") + self.run_(4, "T104"))
        runs = {r["task"]: r["arms"] for r in metrics.agents(self.ws, ev)["runs"]}
        self.assertEqual(runs, {"T101.do": {"seed": "on", "map": "off"}, "T102.do": {"seed": "off", "map": "unknown"},
                                "T103.do": {"seed": "on", "map": "unknown"},
                                "T104.do": {"seed": "unknown", "map": "unknown"}})
        # An arms-less task_open still resets arms to unknown, unlike an arms-less leased.
        reset_ev = ([{"event": "task_open", "task": "T105.do", "arms": {"seed": True, "map": True}}]
                    + self.run_(5, "T105"))
        self.assertEqual(metrics.agents(self.ws, reset_ev)["runs"][0]["arms"],
                         {"seed": "unknown", "map": "unknown"})

    def test_exclusions_attempts_and_units(self):
        on = {"seed": True, "map": True}
        ev = (self.run_(1, "T101", arms=on, calls=0, difficulty="easy")                # never started
              + self.run_(2, "T102", arms=on, land=False, difficulty="medium")         # attempt 1, sent back (kept)
              + self.run_(3, "T102", arms=on, land=True)                               # attempt 2 after sent_back
              + self.run_(4, "T103", arms=on, land=None, difficulty="hard")            # not handed in
              + [{"event": "lease_expired", "task": "T103.do", "node": "n1"}]          # lease expired before reissue
              + self.run_(5, "T103", arms=on, land=True)                               # reissued attempt 1 (kept)
              + self.run_(6, "T104", arms=on, land="pending")                          # pending, unlabelled
              + self.run_(7, "T105", land=True)                                        # arms unknown
              + self.run_(8, "T92", arms=on, land=True)                                # kept, sorts before T102 by int
              + self.run_(9, "T92", arms=on, land=True))                               # duplicate settled attempt 1
        a = metrics.agents(self.ws, ev)
        by_run = {r["run"]: r for r in a["runs"]}
        self.assertFalse(by_run["000000000001"]["started"])
        self.assertEqual((by_run["000000000001"]["item"], by_run["000000000001"]["difficulty"]), ("T101", "easy"))
        self.assertEqual((by_run["000000000002"]["attempt"], by_run["000000000003"]["attempt"]), (1, 2))
        self.assertEqual((by_run["000000000004"]["attempt"], by_run["000000000005"]["attempt"]), (1, 1))
        self.assertEqual(by_run["000000000006"]["difficulty"], "unlabelled")
        b = a["ab"]["claude"]["v2"]
        self.assertEqual(b["units"], ["T92", "T102", "T103"])
        self.assertEqual(b["excluded"], {"never started": 1, "arms unknown": 1, "attempt > 1": 1,
                                         "not handed in": 1, "pending": 1, "duplicate": 1, "after window": 0,
                                         "after final": 0})
        kept_no_arms, excl_no_arms = metrics.units(a["runs"], "claude", 2, need_arms=False)
        self.assertEqual([r["item"] for r in kept_no_arms], ["T92", "T102", "T103", "T105"])
        self.assertEqual(excl_no_arms["arms unknown"], 0)
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn("    excluded: never started 1, arms unknown 1, attempt > 1 1, not handed in 1, pending 1, "
                      "duplicate 1", out)

    def test_effect_stratified_exact_dropped_and_sampled(self):
        # 3 strata x 6 units (3 on, 3 off): 20^3 = 8000 <= 20000 exact relabellings, known x0.5 shift.
        y, on, strata = [], [], []
        for s, base in (("easy", 10.0), ("medium", 11.0), ("hard", 12.0)):
            for j, off_v in enumerate((base - 0.1, base, base + 0.1)):
                y.extend([off_v + math.log(0.5), off_v])
                on.extend([True, False])
                strata.extend([s, s])
        res = metrics.effect(y, on, strata)
        self.assertTrue(res["exact"])
        self.assertEqual((res["relabellings"], res["n_on"], res["n_off"], res["dropped"]), (8000, 9, 9, []))
        self.assertEqual(res["ratio"], 0.5)
        self.assertIsNotNone(res["ci"])
        self.assertTrue(res["ci"][0] <= 0.5 <= res["ci"][1] < 1.0)
        self.assertLess(res["p"], 0.05)
        # Adding a one-sided stratum drops it without changing n_on, n_off, ratio or p.
        res2 = metrics.effect(y + [15.0, 16.0], on + [True, True], strata + ["unlabelled", "unlabelled"])
        self.assertEqual(res2["dropped"], ["unlabelled"])
        self.assertEqual((res2["n_on"], res2["n_off"], res2["ratio"], res2["p"]), (9, 9, res["ratio"], res["p"]))
        # 30 units in 3 strata of 10 (5 on, 5 off each): comb(10,5)^3 > 20000 -> sampled path, reproducible.
        sy, son, ss = [], [], []
        for s, base in (("easy", 10.0), ("medium", 11.0), ("hard", 12.0)):
            for j in range(5):
                sy.extend([base + 0.05 * j + math.log(0.5), base + 0.05 * j])
                son.extend([True, False])
                ss.extend([s, s])
        samp1 = metrics.effect(sy, son, ss)
        samp2 = metrics.effect(sy, son, ss)
        self.assertFalse(samp1["exact"])
        self.assertEqual(samp1["relabellings"], metrics.SAMPLE_DRAWS + 1)
        self.assertEqual(samp1, samp2)
        self.assertEqual(samp1["ratio"], 0.5)
        # value() works on both live runs and replay baseline rows, returning None for missing values.
        row = replayed(1, calls=40, fe=None, read=6)
        self.assertIsNone(metrics.value(row, "first_edit_ms"))
        self.assertAlmostEqual(metrics.value(row, "elapsed_ms"), math.log(200000))
        self.assertAlmostEqual(metrics.value(row, "calls"), math.log1p(40))
        self.assertAlmostEqual(metrics.value(row, "before_read"), math.log1p(6))
        self.assertAlmostEqual(metrics.value(row, "before_search"), math.log1p(1))

    def test_prereg_digest_is_pinned(self):
        # PREREG_DIGEST pins PREREG so any edit during the A/B window fails the suite;
        # it may change only by a deliberate re-registration before the window.
        self.assertEqual(metrics.PREREG_DIGEST, "fa555fc75447")
        self.assertIsInstance(metrics.prereg_commit(), str)
        self.assertTrue(len(metrics.prereg_commit()) > 0)

    def test_amend_digest_is_pinned(self):
        # AMEND_DIGEST pins the one declared amendment of PREREG (T135); it may not change once landed.
        self.assertEqual(metrics.AMEND_DIGEST, "74bdf4b7a253")
        self.assertEqual(metrics.PREREG_DIGEST, "fa555fc75447")
        self.assertEqual(metrics.AMEND["amends"], metrics.PREREG_DIGEST)
        self.assertIsInstance(metrics.amend_commit(), str)
        self.assertTrue(len(metrics.amend_commit()) > 0)

    def test_amend2_digest_is_pinned(self):
        # AMEND2_DIGEST pins the second declared amendment (T146); PREREG and AMEND keep their pinned digests.
        self.assertEqual(metrics.AMEND2_DIGEST, "6fad69d5f6f6")
        self.assertEqual(metrics.AMEND2["amends"], metrics.AMEND_DIGEST)
        self.assertEqual((metrics.PREREG_DIGEST, metrics.AMEND_DIGEST), ("fa555fc75447", "74bdf4b7a253"))

    def test_landing_commits_are_stamped(self):
        # T139: a copy without .git (a compute job) names the PREREG and AMEND landings from the stamps;
        # AMEND-2: every stamp is the 7-character short sha.
        for sha in (metrics.PREREG_COMMIT, metrics.AMEND_COMMIT):
            self.assertRegex(sha, r"^[0-9a-f]{7}$")
        here = Path(metrics.__file__).resolve()
        if not any((d / ".git").exists() for d in here.parents):
            self.skipTest("no .git: cannot compare the stamps with git")
        rc = subprocess.run(["git", "log", "--format=%h", "-SPREREG = {", "--", here.name], cwd=here.parent,
                            capture_output=True, text=True)
        if rc.returncode != 0 or not rc.stdout.strip():
            self.skipTest("git log does not find the PREREG commit here")
        for f in (metrics.prereg_commit, metrics.amend_commit):
            f.cache_clear()
        try:
            self.assertEqual(metrics.prereg_commit(), metrics.PREREG_COMMIT)
            self.assertEqual(metrics.amend_commit(), metrics.AMEND_COMMIT)
        finally:
            for f in (metrics.prereg_commit, metrics.amend_commit):
                f.cache_clear()

    def test_landing_commits_without_git(self):
        a = dict(metrics.agents(self.ws, []), ab={"claude": {}})
        commits = (metrics.prereg_commit, metrics.amend_commit, metrics.amend2_commit)
        for fail in (mock.Mock(side_effect=OSError("no git")), mock.Mock(return_value=(128, "", "not a git repo"))):
            for f in commits:
                f.cache_clear()
            try:
                with mock.patch.object(metrics.gitio, "git_rc", fail):
                    self.assertEqual(metrics.prereg_commit(), metrics.PREREG_COMMIT)
                    self.assertEqual(metrics.amend_commit(), metrics.AMEND_COMMIT)
                    out = "\n".join(metrics.agent_lines(a))
                self.assertIn(f"A/B pre-registered: PREREG {metrics.PREREG_DIGEST} (landed in 1f07d9d)", out)
                self.assertIn(f"A/B amended: AMEND {metrics.AMEND_DIGEST} (landed in b7640a6)", out)
                self.assertIn(f"A/B amended: AMEND-2 {metrics.AMEND2_DIGEST} (landed in "
                              f"{metrics.AMEND2_COMMIT or metrics.UNSTAMPED})", out)
                self.assertNotIn("unknown", out.split("Without measures")[0])
            finally:
                for f in commits:
                    f.cache_clear()
        # With git, the sha is cut to 7 characters whatever git's own abbreviation (b7640a62 on a large repo).
        full = mock.Mock(return_value=(0, "b7640a622ca4d239696928ca26ec44cd70c1e299\n", ""))
        with mock.patch.object(metrics.gitio, "git_rc", full):
            self.assertEqual(metrics.landed_in("AMEND = {", metrics.AMEND_COMMIT), "b7640a6")

    def test_frozen_fixture_estimator_and_final_blocks_unmasked(self):
        # T124 computed these through ab_block at 1667ea0 (board/T124/files/out/fixture.json, analysis.txt §6).
        fx, diffs, k = [], ("easy", "medium", "hard"), 0
        for c in metrics.CELLS:
            s, m = c.split("/")
            for j in range(5):
                k += 1
                base = {"easy": 60000, "medium": 150000, "hard": 300000}[diffs[j % 3]]
                fe = int(base * (0.7 if s == "seed_on" else 1.0) * (1.1 if m == "map_on" else 1.0)
                         * (1 + 0.13 * ((k * 7) % 5)))
                fx.append({"item": f"T{900 + k}", "program": "claude", "v": 2, "kind": "do", "started": True,
                           "attempt": 1, "outcome": "landed", "difficulty": diffs[j % 3],
                           "arms": {"seed": s.split("_")[1], "map": m.split("_")[1]}, "first_edit_ms": fe,
                           "elapsed_ms": fe * 3, "calls": 20 + k, "before_edit": {"read": 5 + k % 4, "search": 3 + k % 3}})
        b = metrics.ab_block(fx)
        self.assertEqual(b["status"], "final")
        seed, mp = b["effects"]["seed"]["first_edit_ms"], b["effects"]["map"]["first_edit_ms"]
        self.assertEqual((seed["ratio"], seed["ci"], seed["p"]), (0.7, [0.6208, 0.7892], 0.0004))
        self.assertEqual((mp["ratio"], mp["ci"], mp["p"]), (1.1, [0.9188, 1.3169], 0.3818))
        self.assertEqual(b["verdict"], {"seed": "success", "map": "not shown"})
        a = {"ab": {"claude": {"v2": {**b, "units": [r["item"] for r in fx], "excluded": {}, "prereg": True}}},
             "ab_pooled": {}, "ab_window_ended": True}
        # AMEND-2: a final block stays masked while the A/B window is open, whatever the count rule says.
        open_ = metrics.mask({**a, "ab_window_ended": False})["ab"]["claude"]["v2"]
        self.assertTrue(open_["masked"])
        self.assertEqual(open_["verdict"], {"seed": metrics.MASKED2, "map": metrics.MASKED2})
        self.assertFalse(metrics.mask({**a, "ab_window_ended": False}, window=False)["ab"]["claude"]["v2"]["masked"])
        m = metrics.mask(a)
        mb = m["ab"]["claude"]["v2"]
        self.assertFalse(mb["masked"])
        self.assertEqual(mb["effects"], b["effects"])
        self.assertEqual(mb["verdict"], {"seed": "success", "map": "not shown"})
        self.assertNotIn("masked", a["ab"]["claude"]["v2"])         # a deep copy: the input is untouched

    def test_skill_and_context_arms_beside_seed_and_map(self):
        # T193: four runs from before the skill and context arms (no such keys), four from after.
        cells = [{"seed": c.startswith("seed_on"), "map": "map_on" in c} for c in metrics.CELLS]
        ev = []
        for k in range(8):
            arms = dict(cells[k % 4], **({"skill": k % 2 == 0, "context": k == 4} if k >= 4 else {}))
            ev += self.run_(k + 1, f"T{300 + k}", arms=arms)
        a = metrics.agents(self.ws, ev)
        old = {r["item"]: r["arms"] for r in a["runs"]}["T300"]
        self.assertEqual(old, {"seed": "on", "map": "on"})       # not in the skill or context experiment
        b = a["ab"]["claude"]["v2"]
        # The old runs still count in the seed and map comparisons.
        self.assertEqual((b["summary"]["n"], b["excluded"]["arms unknown"]), (8, 0))
        self.assertEqual(b["guardrail"]["seed"]["on"]["n"] + b["guardrail"]["seed"]["off"]["n"], 8)
        self.assertEqual(b["srm"]["units"], {c: 2 for c in metrics.CELLS})
        # T304: seed on, map on, skill on, context on; T305: seed on, map off, skill off, context off ...
        n = {k: c["n"] for k, c in b["cells"].items()}
        self.assertEqual(n, {**{c: 2 for c in metrics.CELLS}, "unknown": 0,
                             "skill_on": 2, "skill_off": 2, "context_on": 1, "context_off": 3})
        self.assertEqual(set(b["effects"]), set(metrics.ARMS) - {"refocus", "feed"})     # not in those experiments
        self.assertEqual(b["guardrail"]["skill"]["on"]["n"] + b["guardrail"]["skill"]["off"]["n"], 4)
        self.assertEqual(b["verdict"]["skill"], "not pre-registered")
        # A run with skill on and context off lands in skill_on and context_off.
        one = metrics.ab_block([r for r in a["runs"] if r["item"] == "T306"])
        self.assertEqual({k for k, c in one["cells"].items() if c["n"]},
                         {"seed_off/map_on", "skill_on", "context_off"})
        out = "\n".join(metrics.agent_lines(a))
        for f in ("skill", "context"):
            self.assertIn(f"{f} guardrail:", out)
            self.assertIn(f"{f} verdict (first edit):", out)
        # Without either arm in the data, the block is the seed x map 2x2 it always was.
        self.assertEqual(set(metrics.ab_block([r for r in a["runs"] if r["item"] < "T304"])["effects"]), {"seed", "map"})

    def test_sensitivity_split_by_period_beside_each_block(self):
        # (a) The period of a run comes from its item's first leased t, split at T119's landing (AMEND sensitivity).
        T = metrics.AMEND_SPLIT_T
        self.assertEqual(T, 1796163266)
        self.assertEqual([metrics.period({"leased_t": T - 1}), metrics.period({"leased_t": T}),
                          metrics.period({"leased_t": None}), metrics.period({})], ["before", "after", "unknown", "unknown"])
        ev = self.run_(1, "T101", t=T - 1) + [{"event": "leased", "task": "T101.do", "node": "n2", "t": T + 5}]
        ev += self.run_(2, "T102", t=None)
        self.assertEqual({r["item"]: r["leased_t"] for r in metrics.agents(self.ws, ev)["runs"]},
                         {"T101": T - 1, "T102": None})
        # (b) 20 final units, 10 before and 10 after, 5 per cell, seed on 30s and off 60s.
        cells = [{"seed": c.startswith("seed_on"), "map": "map_on" in c} for c in metrics.CELLS]
        ev = []
        for k in range(20):
            arms = cells[k % 4]
            ev += self.run_(k + 1, f"T{200 + k}", arms=arms, fe=(30000 if arms["seed"] else 60000) + 500 * k,
                            difficulty="medium", t=T - 100 + k if k < 10 else T + k)
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual(b["status"], "final")
        # AMEND-2: the count rule first holds at the 16th unit (4 per cell); the last 4 are after final.
        self.assertEqual((b["summary"]["n"], b["excluded"]["after final"], b["frozen_at"]["n"]), (16, 4, 16))
        sens = b["sensitivity"]
        self.assertEqual(sens["label"], "sensitivity (AMEND)")
        self.assertEqual(sens["periods"], {"before": 10, "after": 6, "unknown": 0})
        e = sens["effects"]["seed"]["first_edit_ms"]
        self.assertIn("ratio", e)
        self.assertEqual((e["n_on"], e["n_off"], e["dropped"]), (8, 8, []))
        self.assertNotIn("sensitivity", a["ab_pooled"]["v2"])
        # (d) The block's own effects and verdict are ab_block's, and the split is ab_block with period x difficulty.
        us, _ = metrics.freeze(metrics.units(a["runs"], "claude", 2)[0])
        own = metrics.ab_block(us, opened=b["srm"]["opened"], not_settled=b["srm"]["not_settled"])
        self.assertEqual((b["effects"], b["verdict"]), (own["effects"], own["verdict"]))
        split = metrics.ab_block(us, strata_of=lambda r: f"{metrics.period(r)}/{r['difficulty']}")
        self.assertEqual((sens["effects"], sens["verdict"]), (split["effects"], split["verdict"]))
        out = "\n".join(metrics.agent_lines(metrics.mask(a, window=False)))
        self.assertIn(f"    sensitivity (AMEND {metrics.AMEND_DIGEST}), strata period x difficulty "
                      "(before n=10, after n=6, unknown n=0):", out)
        self.assertIn("      seed first_edit_ms: ratio ", out)
        self.assertIn(f"      seed verdict (first edit): {sens['verdict']['seed']}", out)
        self.assertIn(f"      map verdict (first edit): {sens['verdict']['map']}", out)
        lines = out.splitlines()
        i = lines.index(f"    map verdict (first edit): {b['verdict']['map']}")
        self.assertTrue(lines[i + 1].startswith("    sensitivity (AMEND "))
        self.assertEqual(sum(x.startswith("      ") and "first_edit_ms" in x for x in lines[i + 2:i + 12]), 2)
        # (c) An interim block masks its sensitivity split in compute() too; agents() still has the numbers.
        ev = []
        for k in range(10):
            ev += self.run_(k + 1, f"T{400 + k}", arms={"seed": k % 2 == 0, "map": k % 4 < 2},
                            fe=30000 if k % 2 == 0 else 60000 + 1000 * k, t=T + k if k < 6 else T - k)
        self.assertIn("ratio", metrics.agents(self.ws, ev)["ab"]["claude"]["v2"]["sensitivity"]["effects"]["seed"]
                      ["first_edit_ms"])
        self.ws.p("events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in ev))
        m = metrics.compute(self.ws)
        mb = m["agents"]["ab"]["claude"]["v2"]
        self.assertEqual((mb["status"], mb["masked"]), ("interim", True))
        self.assertEqual(mb["sensitivity"]["effects"]["seed"]["first_edit_ms"],
                         {"why": metrics.MASKED, "n_on": 5, "n_off": 5})
        self.assertEqual(mb["sensitivity"]["verdict"], {"seed": metrics.MASKED, "map": metrics.MASKED})
        out = metrics.text(m)
        self.assertIn(f"      seed first_edit_ms: {metrics.MASKED} (on n=5, off n=5)", out)
        self.assertIn(f"      seed verdict (first edit): {metrics.MASKED}", out)
        self.assertNotIn(": ratio ", out)

    def test_agents_json_is_deterministic_across_hash_seeds(self):
        ev = []
        diffs = ("easy", "medium", "hard")
        n = 0
        for i in range(6):
            for seed in (True, False):
                n += 1
                ev += self.run_(n, f"T{n:03d}", arms={"seed": seed, "map": i % 2 == 0},
                                fe=(30000 if seed else 60000) + 1000 * i, land=i != 0,
                                difficulty=diffs[i % 3])
        ev += self.run_(99, "T099", arms={"seed": True, "map": True}, calls=0, difficulty="easy")
        j1 = json.dumps(metrics.agents(self.ws, ev), sort_keys=True)
        j2 = json.dumps(metrics.agents(self.ws, ev), sort_keys=True)
        self.assertEqual(j1, j2)
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
        code = (f"import json, sys; sys.path.insert(0, {str(HERE.parent)!r}); "
                f"from hamstercule import metrics; from hamstercule.ws import Workspace; "
                f"ws = Workspace({str(self.ws.root)!r}); "
                f"ev = [e for e in ws.read_jsonl(ws.p('events.jsonl')) if isinstance(e, dict) and 'event' in e]; "
                f"sys.stdout.write(json.dumps(metrics.agents(ws, ev), sort_keys=True))")
        outs = [subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                               env={**os.environ, "PYTHONHASHSEED": s}).stdout for s in ("1", "2")]
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(outs[0], j1)

    def test_effects_need_five_a_side_and_the_p_value_is_fixed(self):
        def ev_for(per_side):
            ev, n = [], 0
            for i in range(per_side):
                for seed in (True, False):
                    n += 1
                    ev += self.run_(n, f"T{n:03d}", arms={"seed": seed, "map": i % 2 == 0},
                                    fe=(30000 if seed else 60000) + 1000 * i, land=i != 0)
            return ev
        small = metrics.agents(self.ws, ev_for(4))
        b = small["ab"]["claude"]["v2"]
        self.assertEqual({k: c["n"] for k, c in b["cells"].items()},
                         {"seed_on/map_on": 2, "seed_on/map_off": 2, "seed_off/map_on": 2, "seed_off/map_off": 2,
                          "unknown": 0})
        for f in ("seed", "map"):
            for m_name in metrics.METRICS:
                self.assertEqual(b["effects"][f][m_name]["why"], "n too small")
                self.assertEqual((b["effects"][f][m_name]["n_on"], b["effects"][f][m_name]["n_off"]), (4, 4))
        self.assertIn("n too small", "\n".join(metrics.agent_lines(small)))
        big = metrics.agents(self.ws, ev_for(5))
        e = big["ab"]["claude"]["v2"]["effects"]["seed"]["first_edit_ms"]
        self.assertEqual((e["n_on"], e["n_off"]), (5, 5))
        self.assertTrue(0.45 < e["ratio"] < 0.55)
        self.assertTrue(e["exact"])
        self.assertEqual(e["relabellings"], 252)
        self.assertEqual(e["p"], round(2 / 252, 4))
        self.assertTrue(0 < e["p"] < 0.05)
        self.assertEqual(big["ab"]["claude"]["v2"]["effects"]["seed"]["elapsed_ms"]["ratio"], 1.0)
        self.assertEqual(big["ab"]["claude"]["v2"]["cells"]["seed_on/map_on"]["sent_back"], 1)
        pooled = big["ab_pooled"]["v2"]
        self.assertEqual(pooled["label"], "exploratory")
        p = pooled["effects"]["seed"]["first_edit_ms"]["p"]
        self.assertTrue(0 < p < 0.05)
        self.assertEqual(metrics.agents(self.ws, ev_for(5))["ab_pooled"]["v2"]["effects"]["seed"]["first_edit_ms"]["p"], p)
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev_for(5)))
        m = metrics.compute(self.ws)
        out = metrics.text(m)
        self.assertIn(f"A/B pre-registered: PREREG {metrics.PREREG_DIGEST}", out)
        self.assertIn("claude v2 A/B cells (first settled attempts): seed_on/map_on 3, seed_on/map_off 2", out)
        self.assertIn("    excluded: never started 0, arms unknown 0, attempt > 1 0, not handed in 0, pending 0, "
                      "duplicate 0", out)
        # AMEND: the interim per-program block and the pooled block print no ratio, p or verdict.
        self.assertIn(f"    seed first_edit_ms: masked until final (AMEND {metrics.AMEND_DIGEST}) (on n=5, off n=5)",
                      out)
        self.assertIn(f"    seed verdict (first edit): masked until final (AMEND {metrics.AMEND_DIGEST})", out)
        self.assertNotIn(": ratio ", out)
        self.assertNotIn("(model-based: the arms follow task-number bits)", out)
        self.assertIn(f"  A/B amended: AMEND {metrics.AMEND_DIGEST} (landed in ", out)
        self.assertIn("    status: exploratory (n=10; unmasked when the A/B window ends)", out)
        self.assertNotIn("status: final", out)

        def no_ratio(x):
            return (all(k != "ratio" and no_ratio(v) for k, v in x.items()) if isinstance(x, dict)
                    else all(map(no_ratio, x)) if isinstance(x, list) else True)
        j = json.loads(json.dumps(m))
        self.assertTrue(no_ratio(j["agents"]["ab"]) and no_ratio(j["agents"]["ab_pooled"]))
        self.assertTrue(j["agents"]["ab"]["claude"]["v2"]["masked"] and j["agents"]["ab_pooled"]["v2"]["masked"])
        self.assertTrue(0.45 < metrics.agents(self.ws, ev_for(5))["ab"]["claude"]["v2"]["effects"]["seed"]
                        ["first_edit_ms"]["ratio"] < 0.55)       # agents() itself still gives every number

    def test_window_ends_at_the_loop_4_ab_final_test_task(self):
        def ev_for(per_side):           # the pattern of test_effects_need_five_a_side_and_the_p_value_is_fixed
            ev, n = [], 0
            for i in range(per_side):
                for seed in (True, False):
                    n += 1
                    ev += self.run_(n, f"T{n:03d}", arms={"seed": seed, "map": i % 2 == 0},
                                    fe=(30000 if seed else 60000) + 1000 * i, land=i != 0)
            return ev

        def test_task(loop):
            self.ws.write_json(self.ws.p("board", "T300.json"),
                               {"id": "T300", "kind": "research", "title": "Loop 4 ab-final: test", "loop": loop})
            return [{"event": "task_open", "task": "T300.do"}]

        def shown(ev):
            self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
            m = metrics.compute(self.ws)
            return m, metrics.text(m)

        # (c) Without T300: interim and masked.
        ev = ev_for(5)
        self.assertIsNone(metrics.window_end(self.ws, ev))
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual((b["status"], b["final_by"], a["ab_window_ended"]), ("interim", None, False))
        m, out = shown(ev)
        self.assertTrue(m["agents"]["ab"]["claude"]["v2"]["masked"] and m["agents"]["ab_pooled"]["v2"]["masked"])
        self.assertIn(f"    seed first_edit_ms: masked until final (AMEND {metrics.AMEND_DIGEST}) (on n=5, off n=5)",
                      out)
        self.assertIn("    status: interim (n=10; AMEND", out)
        # (d) Another loop, or another stage of the track, does not end the window.
        for loop in ({"n": 3, "track": "ab-final", "stage": "test"},
                     {"n": 4, "track": "ab-final", "stage": "research"}):
            ev = ev_for(5) + test_task(loop)
            self.assertIsNone(metrics.window_end(self.ws, ev))
            self.assertEqual(metrics.agents(self.ws, ev)["ab"]["claude"]["v2"]["status"], "interim")
        # (a) All 10 units opened before T300's task_open: final by window end, estimates shown.
        ev = ev_for(5) + test_task({"n": 4, "track": "ab-final", "stage": "test"})
        self.assertEqual(metrics.window_end(self.ws, ev), len(ev) - 1)
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual((b["status"], b["final_by"], a["ab_window_ended"]), ("final", "window end", True))
        self.assertEqual((a["ab_pooled"]["v2"]["status"], a["ab_pooled"]["v2"]["final_by"]), ("interim", None))
        m, out = shown(ev)
        self.assertFalse(m["agents"]["ab"]["claude"]["v2"]["masked"])
        self.assertFalse(m["agents"]["ab_pooled"]["v2"]["masked"])
        seed_line = next(x for x in out.splitlines() if x.startswith("    seed first_edit_ms: "))
        self.assertIn(": ratio ", seed_line)
        self.assertNotIn("masked", seed_line)
        self.assertIn("    status: final by window end (n=10; AMEND", out)
        self.assertIn("    status: exploratory (n=10; unmasked when the A/B window ends)", out)
        self.assertNotIn(metrics.MASKED, out)
        # (b) An item first opened after T300's task_open is after the window: not a unit, not in the SRM counts.
        late = self.run_(11, "T011", arms={"seed": True, "map": True}, fe=30000)
        late_never = self.run_(12, "T012", arms={"seed": False, "map": False}, calls=0)
        a = metrics.agents(self.ws, ev + late + late_never)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual(b["excluded"]["after window"], 2)
        self.assertEqual(b["excluded"]["never started"], 0)
        self.assertNotIn("T011", b["units"])
        self.assertEqual(len(b["units"]), 10)
        self.assertEqual(sum(b["srm"]["opened"].values()), 10)
        self.assertEqual(sum(b["srm"]["not_settled"].values()), 0)
        self.assertEqual(b["srm"], metrics.agents(self.ws, ev)["ab"]["claude"]["v2"]["srm"])
        self.assertEqual(a["ab_pooled"]["v2"]["excluded"]["after window"], 2)
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn("    excluded: never started 0, arms unknown 0, attempt > 1 0, not handed in 0, pending 0, "
                      "duplicate 0, after window 2", out)
        # A unit's item opened before the window ended keeps it even if a later reissue opens again after.
        reopened = ev + [{"event": "task_open", "task": "T001.do", "arms": {"seed": True, "map": True}}]
        self.assertIn("T001", metrics.agents(self.ws, reopened)["ab"]["claude"]["v2"]["units"])

    def test_amend2_freezes_the_count_rule_and_masks_until_the_window_ends(self):
        # 20 units cycling through the 4 cells; the count rule first holds when the 16th settles (event 79).
        cells = [{"seed": c.startswith("seed_on"), "map": "map_on" in c} for c in metrics.CELLS]
        ev = []
        for k in range(20):
            ev += self.run_(k + 1, f"T{500 + k}", arms=cells[k % 4], fe=(30000 if k % 4 < 2 else 60000) + 500 * k)
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual((b["status"], b["final_by"], b["summary"]["n"]), ("final", "count", 16))
        self.assertEqual(b["units"], [f"T{500 + k}" for k in range(16)])
        self.assertEqual(b["excluded"]["after final"], 4)
        self.assertEqual(b["frozen_at"], {"event": 79, "name": "task_completed", "task": "T515", "n": 16})
        self.assertEqual(a["ab_pooled"]["v2"]["summary"]["n"], 16)
        # A prefix that ends where the rule first held gives the same block (T143's strict freeze).
        pre = metrics.agents(self.ws, ev[:80])["ab"]["claude"]["v2"]
        self.assertEqual((pre["units"], pre["effects"], pre["verdict"]), (b["units"], b["effects"], b["verdict"]))
        # A unit opened before the freeze that settles after it is after final too.
        late = self.run_(30, "T530", arms=cells[0], land=None)
        a2 = metrics.agents(self.ws, late + ev + [{"event": "submitted", "task": "T530.do", "node": "n1"},
                                                  {"event": "task_completed", "task": "T530"}])
        self.assertEqual((a2["ab"]["claude"]["v2"]["summary"]["n"],
                          a2["ab"]["claude"]["v2"]["excluded"]["after final"]), (16, 5))
        # Window open: final by count, but no effect, ratio, interval, p or verdict in text or --json.
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
        m = metrics.compute(self.ws)
        out = metrics.text(m)
        mb = m["agents"]["ab"]["claude"]["v2"]
        self.assertTrue(mb["masked"])
        self.assertEqual(mb["verdict"], {"seed": metrics.MASKED2, "map": metrics.MASKED2})
        self.assertIn(f"    seed first_edit_ms: {metrics.MASKED2} (on n=8, off n=8)", out)
        self.assertNotIn(": ratio ", out)
        self.assertIn("    status: final by count (n=16; AMEND", out)
        self.assertIn(f"    frozen (AMEND-2 {metrics.AMEND2_DIGEST}): units fixed at n=16, where the count rule first "
                      "held (event 79, T515 task_completed); 4 later unit(s) after final", out)
        self.assertIn("duplicate 0, after window 0, after final 4", out)
        self.assertIn("p=n/a; opened and not settled are run-wide (every program's window items), units are this "
                      "block's", out)
        self.assertEqual(mb["srm"]["scope"], {"opened": "run-wide", "units": "block", "not_settled": "run-wide"})
        self.assertIn(f"  A/B amended: AMEND-2 {metrics.AMEND2_DIGEST} (landed in ", out)
        self.assertNotIn('"ratio"', json.dumps(m["agents"]["ab"]))
        # Window ended: the frozen block (n=16) is shown.
        self.ws.write_json(self.ws.p("board", "T600.json"), {"id": "T600", "kind": "research", "title": "test",
                                                             "loop": metrics.AB_FINAL_TEST})
        ev += [{"event": "task_open", "task": "T600.do"}]
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
        m = metrics.compute(self.ws)
        mb = m["agents"]["ab"]["claude"]["v2"]
        self.assertFalse(mb["masked"])
        self.assertEqual((mb["summary"]["n"], mb["final_by"]), (16, "count"))
        self.assertIn("ratio", mb["effects"]["seed"]["first_edit_ms"])
        self.assertNotIn(metrics.MASKED2, metrics.text(m))


class ABTrust(unittest.TestCase):
    """Exact SRM, attrition, difficulty balance, unit summary, guardrail, status, verdict and missing programs."""

    run_ = Arms.run_

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, _ = board_project(Path(tmp.name), board={"triage": False})

    def test_srm_p_exact_multinomial(self):
        self.assertIsNone(metrics.srm_p([0, 0, 0, 0]))
        self.assertEqual(metrics.srm_p([3, 3, 3, 3]), 1.0)
        self.assertLess(metrics.srm_p([12, 0, 0, 0]), 0.001)
        self.assertEqual(metrics.srm_p([2, 1, 0, 0]), 0.625)

    def test_srm_flag_zero_cell_at_eight_and_never_started_item(self):
        cells = ({"seed": True, "map": True}, {"seed": True, "map": False}, {"seed": False, "map": True})
        ev, n = [], 0
        # 8 settled units across 3 cells (3, 3, 2, 0): zero in seed_off/map_off sets the SRM flag at n >= 8.
        for count, arms in zip((3, 3, 2), cells):
            for _ in range(count):
                n += 1
                ev += self.run_(n, f"T{100 + n}", arms=arms, difficulty="medium")
        # T201: never started once, then re-leased and settled -> 1 opened, 1 unit, 0 not settled (not counted twice).
        ev += self.run_(90, "T201", arms=cells[0], calls=0)
        ev += [{"event": "lease_expired", "task": "T201.do", "node": "n1"}]
        ev += self.run_(91, "T201", arms=cells[0], calls=20)
        # T202: opened in seed_off/map_off with only a never-started run -> 1 opened, 0 units, 1 not settled.
        ev += self.run_(92, "T202", arms={"seed": False, "map": False}, calls=0)
        # T080: first task_open has no arms, second has arms -> pre-window, not counted in opened.
        ev += [{"event": "task_open", "task": "T080.do"},
               {"event": "task_open", "task": "T080.do", "arms": {"seed": False, "map": False}}]
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        srm = b["srm"]
        self.assertEqual(srm["opened"], {"seed_on/map_on": 4, "seed_on/map_off": 3,
                                         "seed_off/map_on": 2, "seed_off/map_off": 1})
        self.assertEqual(srm["units"], {"seed_on/map_on": 4, "seed_on/map_off": 3,
                                        "seed_off/map_on": 2, "seed_off/map_off": 0})
        self.assertEqual(srm["not_settled"], {"seed_on/map_on": 0, "seed_on/map_off": 0,
                                              "seed_off/map_on": 0, "seed_off/map_off": 1})
        self.assertTrue(srm["flag"])
        self.assertIn("(untrusted: sample ratio mismatch)", b["verdict"]["seed"])
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn(" SRM: do not read the effects", out)
        json.dumps(a)

    def test_srm_leaves_out_canceled_and_superseded_items(self):
        on, off = {"seed": True, "map": True}, {"seed": False, "map": True}
        ev = self.run_(1, "T201", arms=on) + self.run_(2, "T202", arms=off)
        # (a) T205 opened with arms, then superseded by T206, no run: neither opened nor not settled.
        ev += [{"event": "task_open", "task": "T205.do", "arms": off},
               {"event": "task_superseded", "task": "T205", "by": "n1", "replacement": "T206"}]
        # (b) T207 opened with arms, then canceled (task field with the .do suffix): left out the same way.
        ev += [{"event": "task_open", "task": "T207.do", "arms": on},
               {"event": "task_canceled", "task": "T207.do", "by": "n1"}]
        # (c) T208 opened with arms and failed without a settled run: real attrition, still counted.
        ev += [{"event": "task_open", "task": "T208.do", "arms": {"seed": False, "map": False}},
               {"event": "task_failed", "task": "T208", "why": ["x"]}]
        srm = metrics.agents(self.ws, ev)["ab"]["claude"]["v2"]["srm"]
        self.assertEqual(srm["opened"], {"seed_on/map_on": 1, "seed_on/map_off": 0,
                                         "seed_off/map_on": 1, "seed_off/map_off": 1})
        self.assertEqual(srm["not_settled"], {"seed_on/map_on": 0, "seed_on/map_off": 0,
                                              "seed_off/map_on": 0, "seed_off/map_off": 1})
        self.assertEqual(srm["units"], {"seed_on/map_on": 1, "seed_on/map_off": 0,
                                        "seed_off/map_on": 1, "seed_off/map_off": 0})

    def test_balance_guardrail_and_no_live_units(self):
        specs = [
            (True, True, "easy", False),    # sent back (seed_on)
            (True, True, "medium", True),
            (True, True, "hard", True),
            (True, False, "medium", True),
            (True, False, "hard", True),
            (False, True, "easy", True),
            (False, True, "medium", True),
            (False, False, "medium", True),
            (False, False, "hard", True),
        ]
        ev = []
        for i, (seed, mp, diff, land) in enumerate(specs, 1):
            ev += self.run_(i, f"T{100 + i}", arms={"seed": seed, "map": mp},
                            fe=120000, el=410000, calls=38, read=9, land=land, difficulty=diff)
        # codex only has a never-started run: 0 units, must print 'no live units'.
        ev += self.run_(50, "T250", arms={"seed": True, "map": True}, program="codex", calls=0)
        a = metrics.agents(self.ws, ev)
        b = a["ab"]["claude"]["v2"]
        self.assertEqual(b["balance"], {
            "easy": {"seed_on/map_on": 1, "seed_on/map_off": 0, "seed_off/map_on": 1, "seed_off/map_off": 0},
            "medium": {"seed_on/map_on": 1, "seed_on/map_off": 1, "seed_off/map_on": 1, "seed_off/map_off": 1},
            "hard": {"seed_on/map_on": 1, "seed_on/map_off": 1, "seed_off/map_on": 0, "seed_off/map_off": 1},
            "unlabelled": {"seed_on/map_on": 0, "seed_on/map_off": 0, "seed_off/map_on": 0, "seed_off/map_off": 0},
        })
        self.assertTrue(b["guardrail"]["seed"]["ok"])
        self.assertEqual(b["guardrail"]["seed"]["on"], {"sent_back": 1, "n": 5, "rate": 0.2})
        self.assertEqual(b["guardrail"]["seed"]["off"], {"sent_back": 0, "n": 4, "rate": 0.0})
        self.assertIn("codex", a["ab_no_units"])
        out = "\n".join(metrics.agent_lines(a))
        self.assertIn("  codex: no live units in the A/B window", out)
        self.assertIn("    by difficulty: easy 1/0/1/0, medium 1/1/1/1, hard 1/1/0/1, unlabelled 0/0/0/0", out)
        self.assertIn("    seed guardrail: sent back on 1 of 5 (20%), off 0 of 4 (0%): ok", out)
        # Sending back a second seed-on task fails the guardrail (diff 2 > 1 and rate 40% > 25%).
        specs_bad = [(seed, mp, diff, False if i in (1, 2) else land) for i, (seed, mp, diff, land) in enumerate(specs, 1)]
        ev_bad = []
        for i, (seed, mp, diff, land) in enumerate(specs_bad, 1):
            ev_bad += self.run_(i, f"T{300 + i}", arms={"seed": seed, "map": mp}, land=land, difficulty=diff)
        a_bad = metrics.agents(self.ws, ev_bad)
        self.assertFalse(a_bad["ab"]["claude"]["v2"]["guardrail"]["seed"]["ok"])
        self.assertIn("    seed guardrail: sent back on 2 of 5 (40%), off 0 of 4 (0%): failed",
                      "\n".join(metrics.agent_lines(a_bad)))

    def test_status_verdict_and_all_new_lines(self):
        cell_arms = [
            {"seed": True, "map": True},
            {"seed": True, "map": False},
            {"seed": False, "map": True},
            {"seed": False, "map": False},
        ]
        diffs = ("easy", "medium", "medium", "hard")

        def make_ev(count, seed_on_fe=30000, seed_off_fe=60000, sb_on=0, v=2, start_id=100):
            ev, on_seen = [], 0
            for i in range(count):
                arms = cell_arms[i % 4]
                diff = diffs[i // 4]
                base = {"easy": 1.0, "medium": 1.5, "hard": 2.0}[diff]
                fe = int((seed_on_fe if arms["seed"] else seed_off_fe) * base) + 200 * (i % 4)
                land = True
                if arms["seed"]:
                    on_seen += 1
                    if on_seen <= sb_on:
                        land = False
                ev += self.run_(start_id + i, f"T{start_id + i}", arms=arms, v=v,
                                fe=fe, el=200000, calls=30, read=8, land=land, difficulty=diff)
            return ev

        # 15 units -> interim; 16 units with 4 per cell -> final + seed verdict 'success'.
        a15 = metrics.agents(self.ws, make_ev(15, start_id=100))
        self.assertEqual(a15["ab"]["claude"]["v2"]["status"], "interim")
        a16 = metrics.agents(self.ws, make_ev(16, start_id=200))
        b16 = a16["ab"]["claude"]["v2"]
        self.assertEqual(b16["status"], "final")
        self.assertFalse(b16["srm"]["flag"])
        self.assertEqual(b16["verdict"]["seed"], "success")
        self.assertEqual(b16["verdict"]["map"], "not shown")
        out = "\n".join(metrics.agent_lines(a16))
        self.assertEqual(b16["final_by"], "count")
        self.assertIn(f"    status: final by count (n=16; AMEND {metrics.AMEND_DIGEST}: final at n>=16 with >=3 in "
                      "every cell, or when the loop-4 ab-final test task opens; one look)", out)
        self.assertIn("    units: first edit median ", out)
        self.assertIn("before first edit 8 reads 1 searches; sent back 0 of 16 (0%)", out)
        self.assertIn("    sample ratio (seed_on/map_on, seed_on/map_off, seed_off/map_on, seed_off/map_off): "
                      "opened 4/4/4/4 p=1.00, units 4/4/4/4 p=1.00, not settled 0/0/0/0 p=n/a", out)
        self.assertIn("    by difficulty: easy 1/1/1/1, medium 2/2/2/2, hard 1/1/1/1, unlabelled 0/0/0/0", out)
        self.assertIn("    seed guardrail: sent back on 0 of 8 (0%), off 0 of 8 (0%): ok", out)
        self.assertIn("    seed verdict (first edit): success", out)
        self.assertIn("    map guardrail: sent back on 0 of 8 (0%), off 0 of 8 (0%): ok", out)
        self.assertIn("    map verdict (first edit): not shown", out)
        # Failed guardrail on a success, harm when seed-on is 2x slower, and not pre-registered on v1.
        a_gf = metrics.agents(self.ws, make_ev(16, sb_on=2, start_id=300))
        self.assertEqual(a_gf["ab"]["claude"]["v2"]["verdict"]["seed"], "success (guardrail failed)")
        a_harm = metrics.agents(self.ws, make_ev(16, seed_on_fe=120000, seed_off_fe=60000, start_id=400))
        self.assertEqual(a_harm["ab"]["claude"]["v2"]["verdict"]["seed"], "harm")
        a_v1 = metrics.agents(self.ws, make_ev(16, v=1, start_id=500))
        self.assertEqual(a_v1["ab"]["claude"]["v1"]["verdict"]["seed"], "not pre-registered")
        json.dumps(a16)


def replayed(n, classifier=2, calls=40, unknown=4, fe=50000, read=6, digest="d1g3st", root_source="init"):
    """A line of `python3 -m hamstercule.stream replay` output."""
    return {"log": f"T{n:03d}.log", "program": "claude", "classifier": classifier, "rules_digest": digest,
            "root": "/wt/x", "root_source": root_source, "calls": calls, "child": 0,
            "kinds": {**{k: 0 for k in KINDS}, "read": calls - unknown, "unknown": unknown},
            "first_edit_ms": fe, "elapsed_ms": 200000,
            "before_edit": None if read is None else {"calls": read + 2, "read": read, "search": 1, "run": 1}}


class Baseline(unittest.TestCase):
    """Live runs against a frozen replay baseline in .hamstercule/measure/baseline.jsonl, and drift lines."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, _ = board_project(Path(tmp.name), board={"triage": False})
        # two v2 claude runs: first edit 60 s, 7 reads before it, 40 calls, unknown 2 of 40 (5%)
        ev = Arms.run_(self, 1, "T101") + Arms.run_(self, 2, "T102", land=False)
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
        for k, v in (("CLASSIFIER", 2), ("RULES_DIGEST", "d1g3st")):
            patch = mock.patch.object(metrics.stream, k, v)
            patch.start()
            self.addCleanup(patch.stop)

    def base(self, *rows, bad=()):
        self.ws.p("measure").mkdir(exist_ok=True)
        self.ws.p("measure", "baseline.jsonl").write_text("".join(list(bad) + [json.dumps(r) + "\n" for r in rows]))
        m = metrics.compute(self.ws)
        json.dumps(m)
        return m, metrics.text(m)

    def test_same_classifier_gives_after_minus_before(self):
        m, out = self.base(replayed(1, calls=30, unknown=3, fe=40000, read=5),
                           replayed(2, calls=40, unknown=4, fe=50000, read=6, root_source="path"),
                           replayed(3, calls=50, unknown=6, fe=None, read=7))
        b = m["agents"]["baseline"]["programs"]["claude"]
        self.assertEqual({k: b[k] for k in ("classifier", "rules_digest", "logs", "first_edit_ms", "before_edit_read",
                                            "calls", "unknown_share", "no_first_edit", "root_sources")},
                         {"classifier": 2, "rules_digest": "d1g3st", "logs": 3, "first_edit_ms": 45000,
                          "before_edit_read": 6, "calls": 40, "unknown_share": 0.1, "no_first_edit": 1,
                          "root_sources": {"init": 2, "path": 1}})
        c = m["agents"]["baseline"]["before_after"]["claude"]["v2"]
        self.assertTrue(c["compared"])
        self.assertEqual(c["delta"], {"first_edit_ms": 15000, "before_edit_read": 1, "calls": 0,
                                      "unknown_share": -0.05})
        self.assertEqual((c["rework_rate"], c["baseline_rework"]), (0.5, metrics.BASELINE_REWORK))
        # n_after counts settled units (first settled attempts, need_arms=False) now, not ended runs: T101 (landed)
        # and T102 (sent back) are both, so it stays 2 and only the words change.
        self.assertIn("claude v2 (3 logs before, 2 settled units after): first edit median +15s (60s vs 45s), reads "
                      "before edit +1 (7 vs 6), calls 0 (40 vs 40), unknown share -5 points (5% vs 10%); sent back "
                      "50% (loop 1 board 14% to 16%)", out)
        self.assertIn("claude runs by version: v2 2", out)
        self.assertIn("claude v2 unknown share 5% vs baseline v2 10%: gap -5 points\n", out)   # 5 is not past 5
        self.assertIn("claude rules digest: baseline d1g3st, running d1g3st (same)", out)
        self.assertIn("claude roots guessed from paths or none: 1 of 3 baseline logs (path 1)", out)
        self.assertNotIn("DRIFT", out)
        self.assertNotIn("MISMATCH", out)

    def test_a_baseline_without_first_edits_prints_n_a_without_a_unit(self):
        _, out = self.base(*(replayed(i, fe=None) for i in range(1, 4)))
        self.assertIn("2 settled units after): first edit median n/a (60s vs n/a), reads before edit", out)
        self.assertNotIn("n/as", out)

    def test_another_classifier_is_not_compared(self):
        m, out = self.base(*(replayed(i, classifier=1) for i in range(3)))
        self.assertEqual(m["agents"]["baseline"]["before_after"]["claude"]["v2"],
                         {"compared": False, "why": "baseline is v1, runs are v2"})
        self.assertIn("claude v2: not compared (baseline is v1, runs are v2)", out)
        self.assertIn("claude rules digest: not compared (baseline v1, running v2)", out)

    def test_an_unknown_share_gap_of_ten_points_is_drift(self):
        _, out = self.base(*(replayed(i, unknown=6) for i in range(3)))
        self.assertIn("claude v2 unknown share 5% vs baseline v2 15%: gap -10 points DRIFT", out)

    def test_a_different_rules_digest_is_flagged(self):
        _, out = self.base(*(replayed(i, digest="0ld") for i in range(3)))
        self.assertIn("claude rules digest: baseline 0ld, running d1g3st MISMATCH", out)

    def test_a_malformed_line_is_skipped(self):
        m, out = self.base(*(replayed(i) for i in range(3)),
                           bad=["not json\n", json.dumps({"log": "x.log", "error": "gone"}) + "\n",
                                json.dumps({**replayed(9), "calls": "many"}) + "\n"])
        self.assertEqual((m["agents"]["baseline"]["lines"], m["agents"]["baseline"]["skipped"]), (3, 3))
        self.assertEqual(m["agents"]["baseline"]["programs"]["claude"]["logs"], 3)
        # the header counts do logs and names the kinds it skipped (none here: no descriptors, so every log is do)
        self.assertIn("3 do logs, 0 other kinds skipped; 3 bad line(s) skipped", out)

    def test_no_baseline_changes_nothing_but_one_line(self):
        m = metrics.compute(self.ws)
        self.assertIsNone(m["agents"]["baseline"])
        out = metrics.text(m).splitlines()
        said = [x for x in out if "no baseline" in x]
        self.assertEqual(len(said), 1)
        with mock.patch.object(metrics, "baseline_lines", lambda a: []):
            self.assertEqual([x for x in out if x not in said], metrics.text(m).splitlines())
        self.assertNotIn("Drift", "\n".join(out))

    def describe(self, item, kind="do", difficulty=None):
        self.ws.write_json(self.ws.p("board", f"{item}.json"),
                           {"id": item, "kind": kind, "title": item, **({"difficulty": difficulty} if difficulty else {})})

    def test_other_kinds_are_skipped_and_counted(self):
        for n, kind in ((4, "steer"), (5, "steer"), (6, "intake")):
            self.describe(f"T{n:03d}", kind)
        m, out = self.base(*(replayed(i, fe=None if i > 3 else 50000, calls=10 if i > 3 else 40) for i in range(1, 7)))
        b = m["agents"]["baseline"]
        self.assertEqual((b["lines"], b["do_logs"], b["skipped_kinds"]), (6, 3, {"steer": 2, "intake": 1}))
        self.assertEqual((b["programs"]["claude"]["logs"], b["programs"]["claude"]["calls"],
                          b["programs"]["claude"]["no_first_edit"]), (3, 40, 0))     # the steer/intake logs not in
        self.assertIn("baseline.jsonl: 3 do logs, 3 other kinds skipped: steer 2, intake 1; 0 bad line(s) skipped), "
                      "after - before:", out)

    def test_no_live_runs_are_not_compared(self):
        codex = {**replayed(7), "program": "codex", "first_edit_ms": None, "elapsed_ms": None, "before_edit": None}
        m, out = self.base(replayed(1), codex)                  # live claude runs, codex only in the baseline
        self.assertEqual(m["agents"]["baseline"]["before_after"]["codex"],
                         {"compared": False, "why": "no live runs"})
        self.assertIn("\n    codex: no live runs: not compared\n", out)
        self.assertIn("\n    codex A/A (no treatment ran): no baseline first edits\n", out)
        self.assertNotIn("\n    no live runs: not compared", out)
        self.ws.p("events.jsonl").write_text("")
        m, out = self.base(replayed(1), codex)
        self.assertEqual(m["agents"]["baseline"]["before_after"],
                         {p: {"compared": False, "why": "no live runs"} for p in ("claude", "codex")})
        self.assertIn("after - before:\n    no live runs: not compared\n", out)
        self.assertNotIn("claude: no live runs", out)
        self.assertEqual(metrics.historical([], [{**codex, "item": "T007", "difficulty": "unlabelled"}])
                         ["effects"]["first_edit_ms"], {"why": "no baseline values"})

    def test_historical_and_aa_lines(self):
        # baseline first edits: T002/T004/T006 (bit 0 clear: would-be seed on) 30, 36, 25 s, geometric mean 30 s;
        # T001/T003/T005 100, 120, 144 s, geometric mean 120 s. All six: geometric mean 60 s.
        fe = {1: 100000, 2: 30000, 3: 120000, 4: 36000, 5: 144000, 6: 25000}
        off = {"seed": False, "map": False}
        ev = (Arms.run_(self, 1, "T107", arms=off, fe=50000) + Arms.run_(self, 2, "T108", arms=off, fe=60000)
              + Arms.run_(self, 3, "T111", arms=off, fe=72000)
              + Arms.run_(self, 4, "T112", arms={"seed": True, "map": True}, fe=60000))
        self.ws.p("events.jsonl").write_text("".join(json.dumps({"t": 1, **x}) + "\n" for x in ev))
        m, out = self.base(*(replayed(i, fe=fe[i]) for i in range(1, 7)))
        c = m["agents"]["baseline"]["before_after"]["claude"]["v2"]
        self.assertEqual((c["n_after"], c["rework_rate"], c["sent_back"]), (4, 0.0, 0))
        h = c["historical"]
        self.assertEqual((h["control"]["n"], h["all"]["n"], h["all"]["n_baseline"]), (3, 4, 6))
        e = h["control"]["effects"]
        self.assertEqual((e["first_edit_ms"]["ratio"], e["elapsed_ms"]["ratio"], e["calls"]["ratio"]),
                         (1.0, 0.5, 1.0))                       # live 100 s elapsed vs baseline 200 s
        self.assertEqual((e["first_edit_ms"]["n_on"], e["first_edit_ms"]["n_off"]), (3, 6))
        self.assertRegex(out, r"\n      historical, confounded with time, control cell \(n=3 vs baseline n=6\): "
                              r"first_edit_ms ratio 1\.00 \(90% CI [\d.]+-[\d.]+\) p=\d\.\d\d, elapsed_ms ratio "
                              r"0\.50 \(90% CI \d\.\d\d-\d\.\d\d\) p=\d\.\d\d, calls ratio 1\.00 ")
        self.assertIn("      historical, confounded with time, all units (n=4 vs baseline n=6): first_edit_ms ratio ",
                      out)
        aa = m["agents"]["baseline"]["aa"]["claude"]
        self.assertEqual((aa["n"], aa["seed"]["ratio"], aa["seed"]["n_on"], aa["seed"]["p"]), (6, 0.25, 3, 0.1))
        self.assertTrue(aa["seed"]["excludes_1"])               # the seed bit splits small from large here
        self.assertFalse(aa["map"]["excludes_1"])
        self.assertRegex(out, r"\n    claude A/A \(no treatment ran\) seed: ratio 0\.25 \(90% CI 0\.\d\d-0\.\d\d\): "
                              r"EXCLUDES 1: the task-number bits track task size; read the A/B effects with that\n")
        self.assertRegex(out, r"\n    claude A/A \(no treatment ran\) map: ratio 1\.79 \(90% CI [\d.]+-[\d.]+\): "
                              r"includes 1\n")

    def test_medians_by_difficulty_and_first_log_per_item(self):
        for item, d in (("T001", "easy"), ("T002", "easy"), ("T003", "hard")):
            self.describe(item, difficulty=d)
        m, _ = self.base(replayed(1, fe=40000, calls=30), replayed(2, fe=60000, calls=50),
                         replayed(3, fe=90000), replayed(4, fe=None))
        by = m["agents"]["baseline"]["programs"]["claude"]["by_difficulty"]
        self.assertEqual(by["easy"], {"n": 2, "first_edit_ms": {"median": 50000, "n": 2},
                                      "elapsed_ms": {"median": 200000, "n": 2}, "calls": {"median": 40, "n": 2}})
        self.assertEqual((by["hard"]["n"], by["hard"]["first_edit_ms"]), (1, {"median": 90000, "n": 1}))
        self.assertEqual(by["medium"]["n"], 0)
        self.assertEqual((by["unlabelled"]["n"], by["unlabelled"]["first_edit_ms"]), (1, {"median": None, "n": 0}))
        self.assertEqual(m["agents"]["baseline"]["programs"]["claude"]["elapsed_ms"], 200000)
        logs = ["T046.do.2.json", "T046.do.1.2.json", "T046.odd", "T046.do.1.json", "T009.do.1.json"]
        self.assertEqual([r["log"] for r in metrics.baseline_units([{"log": x, "item": x.split(".")[0]}
                                                                    for x in logs])],
                         ["T009.do.1.json", "T046.do.1.json"])


class ContextFocus(unittest.TestCase):
    """Each do task's hand-in as its node scored it (context_scored), by week and by A/B arm (T211)."""

    def scored(self, task, t, ctx, handed, used, chars, used_chars, off, attempt=1, arms=True):
        return {"t": t, "event": "context_scored", "task": task, "attempt": attempt,
                "arms": {"context": ctx, "skill": True, "seed": True, "map": True} if arms else None,
                "handed": handed, "used": used, "chars": chars, "used_chars": used_chars, "off_task": off,
                "longest_off": 2}

    def test_block_by_week_and_arm_masked_while_the_window_is_open(self):
        week = 7 * 86400
        ev = [{"event": "task_open", "task": "T3.do", "arms": {"context": False, "seed": False, "map": True}},
              self.scored("T1.do", 1796000000, True, 4, 1, 1000, 200, 0.1),
              self.scored("T1.do", 1796000001, True, 5, 2, 1000, 400, 0.2),      # the same attempt: the latest
              self.scored("T2.do", 1796000000 + week, True, 5, 3, 600, 600, 0.0),
              self.scored("T3.do", 1796000000 + week, None, 0, 0, 0, 0, None, arms=False)]
        cf = metrics.context_focus(ev, ended=True)
        self.assertEqual(cf["n"], 3)
        self.assertEqual(cf["all"]["precision"], 0.5)                          # (2 + 3) / (5 + 5)
        self.assertEqual(cf["all"]["unused_chars_per_task"], 200)              # (600 + 0 + 0) / 3
        self.assertEqual(cf["all"]["off_task_median"], 0.1)                    # T3's unknown share is left out
        self.assertEqual([c["n"] for c in cf["by_week"].values()], [1, 2])
        on, off = cf["by_arm"]["context"]["on"], cf["by_arm"]["context"]["off"]   # T3 by its task_open
        self.assertEqual((on["n"], on["precision"], on["unused_chars_per_task"]), (2, 0.5, 300))
        self.assertEqual((off["n"], off["precision"]), (1, None))
        out = "\n".join(metrics.context_focus_lines(cf))
        self.assertIn("Context and focus", out)
        self.assertIn("arm context: context=on precision 0.50, unused chars/task 300, off-task share median 0.10, n=2",
                      out)
        masked = metrics.context_focus(ev, ended=False)
        self.assertEqual(masked["by_arm"]["context"]["on"]["n"], 2)
        self.assertEqual(masked["by_arm"]["context"]["on"]["precision"], metrics.MASKED2)
        self.assertEqual(masked["all"]["precision"], 0.5)                       # pooled over arms: no effect to hide
        self.assertIn(f"context=on n=2 ({metrics.MASKED2})", "\n".join(metrics.context_focus_lines(masked)))

    def test_ham_metrics_prints_the_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, _ = board_project(Path(tmp), board={"triage": False})
            ws.append_jsonl(ws.p("events.jsonl"), self.scored("T1.do", 1796000000, True, 4, 1, 1000, 200, 0.25))
            m = metrics.compute(ws)
            json.dumps(m)
            out = metrics.text(m)
            self.assertIn("Context and focus", out)
            self.assertIn("precision 0.25, unused chars/task 800", out)
            self.assertIn("arm context: context=on n=1", out)


if __name__ == "__main__":
    unittest.main()
