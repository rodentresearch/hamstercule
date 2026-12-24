"""An effort the program's model does not have: agy's map, reading the refusal, and the one retry of run_task."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive, stream  # noqa: E402

LEVELS = ("low", "medium", "high", "xhigh", "max")
SAID = 'invalid model selection (--model "" --effort "{}"): gemini-4-neon has no "{}" effort (available: {})'


def refusal(effort="max", available="low, medium, high, xhigh"):
    return SAID.format(effort, effort, available)


def agy_error(text):
    return json.dumps({"conversation_id": "", "status": "ERROR", "response": "", "error": text})


class Efforts(unittest.TestCase):
    def mapped(self, name):
        return [drive.task_model(drive.HARNESSES[name], {"effort": e})[1] for e in LEVELS]

    def test_agy_and_codex_stop_at_xhigh_and_the_others_are_as_they_were(self):
        for name in ("agy", "codex"):
            self.assertEqual(self.mapped(name), ["low", "medium", "high", "xhigh", "xhigh"])
        self.assertEqual(self.mapped("claude"), list(LEVELS))
        self.assertEqual(self.mapped("crush"), ["low", "medium", "high", "high", "high"])
        self.assertEqual(self.mapped("gemini"), [None] * 5)


class Unsupported(unittest.TestCase):
    def test_reads_json_and_plain_errors(self):
        for out, err, asked, want in (
                (agy_error(refusal()), "", "max", "xhigh"),
                (agy_error(refusal("xhigh", "low, medium, high")) + "\n", "", "xhigh", "high"),
                ('{"type":"init"}\n' + agy_error(refusal("max", "low, medium")), "", "max", "medium"),
                ("", agy_error(refusal()), "max", "xhigh"),
                ("", "Error: " + refusal("high", "low, xhigh"), "high", "low"),
                (refusal(), "", "max", "xhigh"),
                ("", "error: invalid value 'max' for '--effort <EFFORT>'\n  [possible values: low, medium, high]\n",
                 "max", "high"),
                ("", "error: option '--effort <level>' argument 'max' is invalid. Allowed choices are low, medium.",
                 "max", "medium"),
                ("", "argument --effort: invalid choice: 'max' (choose from 'low', 'medium', 'high')", "max", "high"),
                (json.dumps({"type": "error", "message": "Unsupported value: 'xhigh' is not supported with the "
                             "'gpt-5.1' model. Supported values are: 'low', 'medium', and 'high'. (reasoning.effort)"}),
                 "", "xhigh", "high")):
            with self.subTest(out=out, err=err):
                self.assertEqual(drive.unsupported_effort(out, err, asked), want)

    def test_no_effort_supported(self):
        msg = 'invalid model selection (--model "flash" --effort "low"): --effort is not supported for model "flash"'
        for out, err, asked in (
                (agy_error(msg), "", "low"),
                ("", msg, "low"),
                ("", '--effort is not supported for model "flash"', "high"),
                ("", 'model "flash" does not support --effort', "low")):
            with self.subTest(out=out, err=err):
                self.assertEqual(drive.unsupported_effort(out, err, asked), drive.NO_EFFORT)

    def test_none_for_anything_else(self):
        for out, err, asked in (
                ("", "", "max"),
                ("", "Traceback: connection refused", "max"),
                ("", 'invalid verbosity "max" (available: low, medium, high)', "max"),
                ("", 'invalid model selection (--model "x" --effort "max"): unknown model (available: Neon 4 (High), '
                     'Neon 4 (Low))', "max"),
                ("", 'has no "max" effort', "max"),
                (agy_error(refusal("low", "medium, high")), "", "low"),
                (agy_error(refusal("medium", "high, xhigh")), "", "medium"),
                (agy_error(refusal()), "", None),
                (json.dumps({"type": "tool_result", "output": refusal()}), "", "max")):
            with self.subTest(out=out, err=err):
                self.assertIsNone(drive.unsupported_effort(out, err, asked))


class Retry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_task(self, answers, streaming=True, effort="max", **kw):
        """Run a fake agy whose nth start prints answers[n] = (stdout, stderr, exit code): (Done, its efforts, argvs)."""
        (self.tmp / "answers.json").write_text(json.dumps(answers))
        calls = self.tmp / "calls"
        calls.write_text("")
        fake = self.tmp / "agent.py"
        fake.write_text("import json, sys\nfrom pathlib import Path\nd = Path(__file__).parent\n"
                        "n = len((d / 'calls').read_text().splitlines())\n"
                        "open(d / 'calls', 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                        "out, err, code = json.loads((d / 'answers.json').read_text())[n]\n"
                        "print(out)\nprint(err, file=sys.stderr)\nsys.exit(code)\n")
        ws = SimpleNamespace(root=self.tmp, cfg={"board": {"copies": 0}, "drive": {
            "task_timeout": 300, "stream": streaming, "agy": {"exe": [sys.executable, str(fake)]}}})
        task = {"id": "T1.do", "attempt": 1, "role": "worker", "prompt": "go", "effort": effort}
        done = drive.run_task(ws, task, logs=self.tmp / "logs", h=drive.harness("agy"), **kw)
        argvs = [json.loads(x) for x in calls.read_text().splitlines()]
        return done, [a[a.index("--effort") + 1] if "--effort" in a else None for a in argvs], argvs

    NO = (agy_error(refusal("xhigh", "low, medium, high")), "", 1)
    OK = (json.dumps({"type": "result", "status": "SUCCESS", "response": "done"}), "", 0)

    def test_retries_once_with_the_lower_effort(self):
        for streaming in (True, False):
            for code in (0, 1):
                with self.subTest(streaming=streaming, code=code):
                    act = stream.Activity()
                    watch = drive.CheckWatch("T1", "tests", "true", program="agy")
                    done, efforts, argvs = self.run_task([(*self.NO[:2], code), self.OK], streaming, activity=act,
                                                         watch=watch)
                    self.assertEqual(efforts, ["xhigh", "high"])
                    self.assertTrue(done.startswith("T1.do ok"), done)
                    self.assertEqual(done.effort, "high")
                    self.assertIn("SUCCESS", done.log.read_text())
                    self.assertEqual(watch.t_end is not None, streaming)    # read, and ended, only as a stream
                    a, b = ([w for w in v if w not in ("xhigh", "high") and not w.endswith("s")] for v in argvs)
                    self.assertEqual(a, b)              # the same command but for the effort and the time left

    def test_the_second_run_has_only_the_time_that_was_left(self):
        _, efforts, argvs = self.run_task([self.NO, self.OK], deadline=time.time() + 200)
        self.assertEqual(len(efforts), 2)
        first, second = (int(a[a.index("--print-timeout") + 1][:-1]) for a in argvs)
        self.assertLessEqual(second, first)

    def test_never_a_third_run(self):
        done, efforts, _ = self.run_task([self.NO, (agy_error(refusal("high", "low, medium")), "", 1), self.OK])
        self.assertEqual(efforts, ["xhigh", "high"])
        self.assertIn("exit 1", done)

    def test_no_retry(self):
        call = json.dumps({"type": "step_update", "step_type": "tool", "step_index": 1, "state": "DONE",
                           "tool_info": {"name": "view_file", "parameters": {"Path": "a"}}})
        for why, answer in (("tool call", (call + "\n" + self.NO[0], "", 1)),
                            ("usage limit", (self.NO[0], "usage limit reached", 1)),
                            ("login", (self.NO[0], "not logged in", 1)),
                            ("other error", (agy_error("it crashed"), "", 1)),
                            ("nothing lower", (agy_error(refusal("xhigh", "max")), "", 1)),
                            ("it worked", self.OK)):
            for streaming in (True, False):
                with self.subTest(why=why, streaming=streaming):
                    done, efforts, _ = self.run_task([answer, self.OK], streaming)
                    self.assertEqual(efforts, ["xhigh"])
                    self.assertEqual(bool(done.limited), why == "usage limit")
                    self.assertEqual(bool(done.login), why == "login")

    def test_no_retry_without_an_effort_or_once_stopped(self):
        self.assertEqual(self.run_task([self.NO, self.OK], effort=None)[1], [None])
        stop = threading.Event()
        stop.set()
        self.assertLessEqual(len(self.run_task([self.NO, self.OK], stop=stop)[1]), 1)

    def test_retries_once_without_effort_flag(self):
        msg = 'invalid model selection (--model "flash" --effort "low"): --effort is not supported for model "flash"'
        no_effort = (agy_error(msg), "", 1)
        for streaming in (True, False):
            with self.subTest(streaming=streaming):
                done, efforts, argvs = self.run_task([no_effort, self.OK], streaming, effort="low")
                self.assertEqual(efforts, ["low", None])
                self.assertTrue(done.startswith("T1.do ok"), done)
                self.assertIsNone(done.effort)
                self.assertNotIn("--effort", argvs[1])
        done, efforts, _ = self.run_task([no_effort, no_effort, self.OK], effort="low")
        self.assertEqual(efforts, ["low", None])
        self.assertIn("exit 1", done)


if __name__ == "__main__":
    unittest.main()
