"""T214: an agent whose task's check passed after its last edit is told, once (twice at most), to write its report and
stop (drive.CheckWatch), and every run logs how long it went on after that (`check_passed_in_run`), which
`ham metrics` shows as termination lag."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive, metrics  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_refocus import calls  # noqa: E402
from test_stream import WS, program  # noqa: E402

CHECK = "python3 tests/run.py -j 16"
BEHAVIOURS = ["mul(2, 3) is 6", "add is unchanged"]
EDIT = {"file_path": "/w/calc.py", "old_string": "a", "new_string": "b"}
RUN = {"command": f"ham compute run --heavy --timeout 900 -- {CHECK}"}


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def watch(notes=True, clock=None):
    return drive.CheckWatch("T7", "tests", CHECK, BEHAVIOURS, "/w", notes, "claude", clock=clock or Clock())


def edit(start):
    return calls(1, name="Edit", args=lambda i: EDIT, start=start)


def check(start, ok=True):
    raw = calls(1, args=lambda i: RUN, start=start)
    return raw if ok else raw.replace(b'"content": "ok"', b'"content": "FAILED", "is_error": true')


class Watch(unittest.TestCase):
    def test_a_check_passing_at_call_20_of_50_gives_one_note_and_a_lag_of_30_calls(self):
        clock = Clock()
        w = watch(clock=clock)
        w.feed(calls(4) + edit(4) + calls(13, start=5))
        w.feed(check(18, ok=False))                                     # call 19 fails: nothing
        self.assertEqual(w.due(), [])
        w.feed(check(19))                                               # call 20 passes
        notes = w.due()
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("Your task's check `tests` passed after your last edit. If every "
                                            "behaviour below is met, write the report and stop now; do not polish "
                                            "or widen the change."))
        for b in BEHAVIOURS:
            self.assertIn(b, notes[0])
        self.assertLessEqual(len(notes[0]), drive.STOP_NOTE_MAX)
        clock.t = 90.0
        w.feed(calls(25, start=20) + check(45) + calls(4, start=46))   # passes again, with no edit between: no note
        self.assertEqual(w.due(), [])
        self.assertIsNone(w.take())                                     # not over yet
        clock.t = 150.0
        w.end()
        self.assertEqual(w.take(), {"run": w.run, "program": "claude", "call": 20, "calls_total_at_end": 50,
                                    "seconds_after": 150.0, "notes": 1, "note_on": True})
        self.assertIsNone(w.take())                                     # said once

    def test_an_edit_and_a_later_pass_give_a_second_note_never_a_third(self):
        w = watch()
        given = []
        for k in range(4):                                              # edit, then a passing check, four times
            w.feed(edit(10 * k) + check(10 * k + 1))
            given.append(len(w.due()))
        self.assertEqual(given, [1, 1, 0, 0])
        w.end()
        self.assertEqual((w.take()["call"], w.take()), (8, None))       # the first pass after the last edit
        w = watch()                                                     # a run that edited nothing: nothing counts
        w.feed(check(0) + calls(5, start=1))
        w.end()
        self.assertEqual((w.due(), w.take()), ([], None))

    def test_with_stop_note_off_there_is_no_note_but_the_lag_is_measured(self):
        w = watch(notes=False)
        w.feed(edit(0) + check(1) + calls(3, start=2))
        self.assertEqual(w.due(), [])
        w.end()
        r = w.take()
        self.assertEqual((r["call"], r["calls_total_at_end"], r["notes"], r["note_on"]), (2, 5, 0, False))

    def test_the_task_s_own_check_whole_counts_and_nothing_else(self):
        yes = [CHECK, f"cd /w && {CHECK}", f"{CHECK} 2>&1 > /tmp/out", f"ham compute run --heavy -- {CHECK}",
               f"ham compute run -- '{CHECK}'", f"X=1 {CHECK}", f"{CHECK} && echo done", f"git diff; {CHECK}"]
        no = [f"{CHECK} test_x", f"{CHECK} | tail -5", f"{CHECK} || true", f"{CHECK}; echo done",
              f"echo {CHECK}", f"grep '{CHECK}' notes", "python3 tests/run.py -j 8"]
        self.assertEqual([c for c in yes if not drive.runs_check(c, CHECK)], [])
        self.assertEqual([c for c in no if drive.runs_check(c, CHECK)], [])

    def test_codex_runs_are_measured_from_their_log(self):
        w = drive.CheckWatch("T7", "tests", CHECK, BEHAVIOURS, "/w", False, "codex")
        items = [{"type": "item.completed", "item": {"id": "a", "type": "file_change", "status": "completed",
                                                     "changes": [{"path": "/w/calc.py", "kind": "update"}]}},
                 {"type": "item.started", "item": {"id": "b", "type": "command_execution", "command": CHECK}},
                 {"type": "item.completed", "item": {"id": "b", "type": "command_execution", "command": CHECK,
                                                     "status": "completed", "exit_code": 0}},
                 {"type": "item.completed", "item": {"id": "c", "type": "command_execution", "command": "ls",
                                                     "status": "completed", "exit_code": 0}}]
        w.feed("".join(json.dumps(x) + "\n" for x in items).encode())
        w.end()
        r = w.take()
        self.assertEqual((r["call"], r["calls_total_at_end"], r["program"]), (2, 3, "codex"))


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def fake(self):
        """A Claude Code that edits, passes its check at call 20, goes on to call 50, and keeps what it is given."""
        return program(self.d, "claude", f"""
import select
sys.stdin.readline()
say({{'type': 'system', 'subtype': 'init', 'session_id': 'S1'}})
got = []
for i in range(50):
    name, args = ('Edit', {{'file_path': {str(self.d / 'calc.py')!r}, 'old_string': 'a', 'new_string': 'b'}}) \\
        if i == 4 else ('Bash', {{'command': {CHECK!r} if i == 19 else f'echo {{i}}'}})
    say({{'type': 'assistant', 'parent_tool_use_id': None, 'message': {{'content': [
        {{'type': 'tool_use', 'id': f'u{{i}}', 'name': name, 'input': args}}]}}}})
    say({{'type': 'user', 'parent_tool_use_id': None, 'message': {{'content': [
        {{'type': 'tool_result', 'tool_use_id': f'u{{i}}', 'content': 'ok'}}]}}}})
    if i == 19:
        end = time.time() + 3
        while time.time() < end and not got:
            if select.select([sys.stdin], [], [], 0.2)[0]:
                got.append((i + 1, json.loads(sys.stdin.readline())['message']['content']))
open({str(self.d / 'notes.json')!r}, 'w').write(json.dumps(got))
say({{'type': 'result', 'subtype': 'success', 'session_id': 'S1'}})
sys.stdin.read()
""")

    def run_one(self, notes):
        w = drive.CheckWatch("T1", "tests", CHECK, BEHAVIOURS, self.d, notes, "claude")
        ran = drive.run_task(WS(self.d, claude=self.fake(), args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs", watch=w)
        self.assertIn("T1.do ok", ran)
        return w, json.loads((self.d / "notes.json").read_text())

    def test_the_running_agent_is_told_after_call_20_and_the_lag_is_30_calls(self):
        w, got = self.run_one(True)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][0], 20)
        self.assertIn("passed after your last edit", got[0][1])
        r = w.take()
        self.assertEqual((r["call"], r["calls_total_at_end"] - r["call"], r["notes"]), (20, 30, 1))

    def test_with_the_note_off_nothing_is_said_and_the_lag_is_still_measured(self):
        w, got = self.run_one(False)
        self.assertEqual(got, [])
        r = w.take()
        self.assertEqual((r["call"], r["calls_total_at_end"], r["notes"], r["note_on"]), (20, 50, 0, False))


class Hub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)

    def test_the_node_logs_check_passed_in_run_and_metrics_prints_termination_lag(self):
        t = self.t
        t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests", scope=["calc.py"], behaviours=BEHAVIOURS)
        alice = t.nodes["alice"]
        task = alice.next(1)["tasks"][0]
        tid = task["id"]
        ws = t.hub.ws
        w = alice.watcher(task, ws)
        self.assertIsInstance(w, drive.CheckWatch)
        self.assertEqual((w.name, w.cmd, w.behaviours), ("tests", "python3 check.py", BEHAVIOURS))
        ws.cfg["drive"]["stop_note"] = False
        self.assertFalse(alice.watcher(task, ws).notes)                 # off: no note, still watched
        del ws.cfg["drive"]["stop_note"]
        alice.watching[tid] = w = drive.CheckWatch("T001", "tests", "python3 check.py", [], "/w", True, "claude")
        w.feed(edit(0) + calls(1, args=lambda i: {"command": "python3 check.py"}, start=1) + calls(8, start=2))
        self.assertTrue(alice.beat()[tid]["ok"])
        self.assertEqual(t.events("check_passed_in_run"), [])           # the run has not ended
        w.end()
        self.assertTrue(alice.beat()[tid]["ok"])
        self.assertTrue(alice.beat()[tid]["ok"])                        # said once
        said = t.events("check_passed_in_run")
        self.assertEqual([{k: e[k] for k in ("task", "attempt", "call", "calls_total_at_end", "program", "notes")}
                          for e in said], [{"task": tid, "attempt": 1, "call": 2, "calls_total_at_end": 10,
                                            "program": "claude", "notes": 1}])
        lease = alice.cfg["leases"][tid]["lease"]                       # what is not whole is not logged
        alice.send("beat", {"task": tid, "lease": lease, "check_passed": {"run": "0123456789ab", "call": 9,
                                                                          "calls_total_at_end": 3,
                                                                          "seconds_after": 1}})
        self.assertEqual(len(t.events("check_passed_in_run")), 1)
        m = metrics.compute(t.hub.ws)
        self.assertEqual(m["termination_lag"]["by_program"]["claude"]["with note"]["calls"]["median"], 8)
        self.assertIn("Termination lag", metrics.text(m))
        self.assertIn("claude, with note: calls median 8", metrics.text(m))
        self.assertIn("n=1", metrics.text(m))

    def test_lag_per_program_with_and_without_the_note(self):
        ev = [{"event": "check_passed_in_run", "task": f"T{i}.do", "attempt": 1, "run": f"r{i}", "call": 20,
               "calls_total_at_end": 20 + i, "seconds_after": 60 * i, "program": "codex" if i > 7 else "claude",
               "note_on": i % 2 == 0} for i in range(10)]
        tl = metrics.termination_lag(ev)
        self.assertEqual(tl["n"], 10)
        on = tl["by_program"]["claude"]["with note"]
        self.assertEqual((on["n"], on["calls"]["median"], on["calls"]["p90"], on["minutes"]["p90"]), (4, 3, 6, 6.0))
        self.assertEqual(tl["by_program"]["codex"]["without note"]["n"], 1)
        lines = metrics.termination_lag_lines(tl)
        self.assertTrue(any(x.startswith("  codex, with note:") and x.endswith("n=1") for x in lines))
        self.assertIn("no agent run", metrics.termination_lag_lines(metrics.termination_lag([]))[0])


if __name__ == "__main__":
    unittest.main()
