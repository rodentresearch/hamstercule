"""T212: an agent that runs long, reads a huge output or wanders off its task gets a short refocus note mid-run
(drive.Refocus), through the channel urgent notes take, as the A/B arm `refocus` (board.issue bit 4)."""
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
from test_stream import WS, program  # noqa: E402

TITLE = "Add mul to calc"
BEHAVIOURS = ["mul(2, 3) is 6", "add is unchanged"]


def calls(n, name="Bash", args=lambda i: {"command": f"echo {i}"}, out=lambda i: "ok", start=0) -> bytes:
    """Claude Code's stream-json for `n` tool calls of the agent's own, each followed by its result."""
    lines = []
    for i in range(start, start + n):
        lines.append({"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_use", "id": f"u{i}", "name": name, "input": args(i)}]}})
        lines.append({"type": "user", "parent_tool_use_id": None, "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"u{i}", "content": out(i)}]}})
    return "".join(json.dumps(x) + "\n" for x in lines).encode()


def refocus(root="/w", **cfg):
    return drive.Refocus("T7", TITLE, BEHAVIOURS, ["calc.py"], ["calc.py"], root, cfg)


class Triggers(unittest.TestCase):
    def test_a_run_of_41_calls_gets_one_note_at_call_40_naming_title_and_behaviours(self):
        r = refocus()
        r.feed(calls(39))
        self.assertEqual(r.due(), [])
        r.feed(calls(1, start=39))
        notes = r.due()
        self.assertEqual(len(notes), 1)
        self.assertIn(TITLE, notes[0])
        for b in BEHAVIOURS:
            self.assertIn(b, notes[0])
        self.assertIn("calc.py", notes[0])                      # its scope
        self.assertIn("Re-read .hamstercule/progress.md", notes[0])
        self.assertLessEqual(len(notes[0]), drive.REFOCUS_NOTE_MAX)
        r.feed(calls(1, start=40))
        self.assertEqual(r.due(), [])
        self.assertEqual(r.take(), [{"trigger": "calls", "call": 40}])
        self.assertEqual(r.take(), [])                          # taken: the next beat says only what is new

    def test_a_result_over_20000_characters_triggers_one_note(self):
        r = refocus()
        r.feed(calls(3, out=lambda i: "x" * 20000))             # not over
        self.assertEqual(r.due(), [])
        r.feed(calls(1, out=lambda i: [{"type": "text", "text": "y" * 25000}], start=3))
        self.assertEqual(len(r.due()), 1)
        self.assertEqual(r.take(), [{"trigger": "output", "call": 4}])

    def test_8_consecutive_reads_outside_the_footprint_trigger_one_note(self):
        r = refocus()
        read = lambda i: {"file_path": f"/w/lib/other{i}.py"}               # noqa: E731
        r.feed(calls(7, name="Read", args=read))
        r.feed(calls(1, args=lambda i: {"command": "make"}, start=7))      # names no path: neither on nor off
        self.assertEqual(r.due(), [])
        r.feed(calls(1, name="Read", args=read, start=8))
        self.assertEqual(len(r.due()), 1)
        self.assertEqual(r.take(), [{"trigger": "off_task", "call": 9}])
        # a read on the footprint ends the run, and files the run has edited join the footprint
        r = refocus()
        r.feed(calls(1, name="Edit", args=lambda i: {"file_path": "/w/lib/new.py", "old_string": "a",
                                                     "new_string": "b"}))
        for i in range(1, 30):
            r.feed(calls(1, name="Read", args=lambda i: {"file_path": "/w/lib/new.py" if i % 7 == 0 else
                                                         f"/w/lib/other{i}.py"}, start=i))
        self.assertEqual(r.take(), [])

    def test_no_attempt_gets_more_than_refocus_max_notes_at_least_10_calls_apart(self):
        r = refocus(refocus_max=2)
        r.feed(calls(5, out=lambda i: "z" * 30000))         # call 1 gives a note; 2 to 5 are too close to it
        r.feed(calls(200, out=lambda i: "z" * 30000, start=5))
        self.assertEqual(len(r.due()), 2)
        self.assertEqual([x["call"] for x in r.take()], [1, 11])
        # notes an earlier run of the attempt was given count against the cap
        r = drive.Refocus("T7", TITLE, BEHAVIOURS, [], [], "/w", {}, given=4)
        r.feed(calls(100, out=lambda i: "z" * 30000))
        self.assertEqual(r.due(), [])

    def test_a_long_task_still_gets_a_short_note(self):
        text = drive.refocus_note("T7", "t" * 500, ["b" * 400] * 5, [f"dir{i}/file.py" for i in range(40)], "why")
        self.assertLessEqual(len(text), drive.REFOCUS_NOTE_MAX)
        self.assertTrue(text.endswith(drive.REFOCUS_TAIL))
        self.assertIn("It must show: bbb", text)


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def fake(self):
        """A Claude Code that makes 41 calls, then keeps what the node gives it on stdin for a moment."""
        return program(self.d, "claude", f"""
import select
sys.stdin.readline()
say({{'type': 'system', 'subtype': 'init', 'session_id': 'S1'}})
for i in range(41):
    say({{'type': 'assistant', 'parent_tool_use_id': None, 'message': {{'content': [
        {{'type': 'tool_use', 'id': f'u{{i}}', 'name': 'Bash', 'input': {{'command': f'echo {{i}}'}}}}]}}}})
    say({{'type': 'user', 'parent_tool_use_id': None, 'message': {{'content': [
        {{'type': 'tool_result', 'tool_use_id': f'u{{i}}', 'content': 'ok'}}]}}}})
got, end = [], time.time() + 4
while time.time() < end:
    if select.select([sys.stdin], [], [], 0.2)[0]:
        got.append(json.loads(sys.stdin.readline())['message']['content'])
open({str(self.d / 'notes.json')!r}, 'w').write(json.dumps(got))
say({{'type': 'result', 'subtype': 'success', 'session_id': 'S1'}})
sys.stdin.read()
""")

    def test_a_running_agent_is_given_the_note_through_its_stdin(self):
        r = drive.Refocus("T1", TITLE, BEHAVIOURS, ["calc.py"], ["calc.py"], self.d, {})
        ran = drive.run_task(WS(self.d, claude=self.fake(), args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs", refocus=r)
        self.assertIn("T1.do ok", ran)
        got = json.loads((self.d / "notes.json").read_text())
        self.assertEqual(len(got), 1)
        self.assertIn(TITLE, got[0])
        self.assertIn("after 40 tool calls", got[0])
        self.assertEqual(r.take(), [{"trigger": "calls", "call": 40}])

    def test_without_a_refocus_the_run_is_given_nothing(self):
        ran = drive.run_task(WS(self.d, claude=self.fake(), args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs")
        self.assertIn("T1.do ok", ran)
        self.assertEqual(json.loads((self.d / "notes.json").read_text()), [])


class Arm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)

    def test_bit_4_puts_a_task_in_the_off_arm_which_gets_no_refocus_and_notes_are_logged(self):
        t = self.t
        self.assertEqual(metrics.ARM_BITS["refocus"], 4)
        self.assertIn("refocus", metrics.ARMS)
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            ws.cfg["board"]["refocus_ab"] = True
        ids = [t.post(f"add mul {i}", body="Add mul(a, b) to calc.py.", check="tests", scope=["calc.py"],
                      behaviours=BEHAVIOURS) for i in range(16)]
        self.assertEqual(ids[-1], "T016")
        t.hub.cycle(now=t.clock)
        arms = {e["task"]: e["arms"] for e in t.events("task_open")}
        self.assertEqual({a: arms[f"{a}.do"]["refocus"] for a in ("T001", "T015", "T016")},
                         {"T001": True, "T015": True, "T016": False})
        alice, ws = t.nodes["alice"], t.hub.ws
        on = alice.refocuser({"id": "T001.do", "role": "worker", "prompt": "go"}, ws)
        self.assertIsInstance(on, drive.Refocus)
        self.assertEqual((on.title, on.behaviours, on.scope), ("add mul 0", BEHAVIOURS, ["calc.py"]))
        self.assertIsNone(alice.refocuser({"id": "T016.do", "role": "worker", "prompt": "go"}, ws))
        # The notes an agent was given go to the hub with the next beat, as `refocus` events.
        task = alice.next(1)["tasks"][0]
        tid = task["id"]
        r = alice.refocusing[tid] = drive.Refocus("T001", TITLE, BEHAVIOURS, [], [], None, {})
        r.feed(calls(41, out=lambda i: "w" * 30000 if i == 4 else "ok"))
        self.assertEqual(len(r.due()), 2)
        self.assertTrue(alice.beat()[tid]["ok"])
        said = [{k: e[k] for k in ("task", "trigger", "call")} for e in t.events("refocus")]
        self.assertEqual(said, [{"task": tid, "trigger": "output", "call": 5},
                                {"task": tid, "trigger": "calls", "call": 40}])
        lease = alice.cfg["leases"][tid]["lease"]                # whatever a node sends, the log keeps it small
        alice.send("beat", {"task": tid, "lease": lease, "refocus": [{"trigger": "evil", "call": 1}, "x",
                                                                      {"trigger": "calls", "call": True}]})
        self.assertEqual(len(t.events("refocus")), 2)


if __name__ == "__main__":
    unittest.main()
