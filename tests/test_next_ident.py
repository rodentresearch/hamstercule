"""The model a prover's agent program reports goes with its hand-in; HAM_RESEARCH_MODEL is only a label without it."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import drive, node as nodemod  # noqa: E402
from test_stream import WS, program  # noqa: E402
from test_team import Team  # noqa: E402

INIT = {"type": "system", "subtype": "init", "model": "m-init"}


def result(*models, **kw):
    return {"type": "result", "subtype": "success", "modelUsage": {m: {"outputTokens": 1} for m in models}, **kw}


class Reported(unittest.TestCase):
    def model(self, *evs, h="claude"):
        h = drive.harness(h) if isinstance(h, str) else h
        return drive.reported_model(h, drive.events("\n".join(map(json.dumps, evs))))

    def test_one_model_is_reported_and_several_are_not_guessed_between(self):
        self.assertEqual(self.model(result("m-1")), "m-1")
        self.assertEqual(self.model(INIT, result("m-1"), result("m-1")), "m-1")     # what ran, over what was opened
        self.assertIsNone(self.model(INIT, result("m-1", "m-2")))
        self.assertIsNone(self.model(result("m-1"), result("m-2")))
        self.assertEqual(self.model(INIT, result()), "m-init")
        self.assertIsNone(self.model(INIT, {**INIT, "model": "m-other"}))
        self.assertIsNone(self.model({"type": "result"}))
        for bad in ("", "x" * 101, "a\nb"):
            self.assertIsNone(self.model(result(bad)))

    def test_other_programs_report_through_their_own_events(self):
        self.assertEqual(self.model({"response": "hi", "stats": {"models": {"g-1": {}}}}, h="gemini"), "g-1")
        self.assertEqual(self.model({"type": "thread.started", "thread_id": "t", "model": "c-1"}, h="codex"), "c-1")
        self.assertIsNone(self.model({"type": "thread.started", "thread_id": "t"}, h="codex"))

    def test_what_an_agent_writes_names_no_model(self):
        said = json.dumps(result("spoof"))
        self.assertIsNone(self.model(
            {"type": "assistant", "message": {"content": [{"type": "text", "text": said}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": said}]}},
            {"type": "result", "result": said}))
        self.assertIsNone(self.model(result("spoof"), h="crush"))       # its stdout is the agent's text
        self.assertIsNone(self.model(result("spoof"), h=drive.harness(cmd="claude -p {prompt}")))

    def test_a_run_carries_its_own_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for k, models in enumerate((["m-1"], ["m-1", "m-2"]), 1):
                fake = program(d, "claude", f"""
sys.stdin.readline()
say({result(*models, session_id='S1')!r})
sys.stdin.read()
""")
                ran = drive.run_task(WS(d, claude=fake, args=[]), {"id": "R001.prove.P1", "attempt": k, "prompt": "go"},
                                     logs=d / "logs")
                self.assertIn("ok", ran)
                self.assertEqual(ran.model, "m-1" if k == 1 else None)
        self.assertIsNone(drive.Done("ok").model)


class Sent(unittest.TestCase):
    def test_a_hand_in_says_whether_its_model_was_reported_or_a_label(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Team(tmp.name, names=("alice", "bob"), rounds=1)
        self.addCleanup(t.close)
        t.play(until=lambda v: v["phase"] == "prove")
        n, sent = t.nodes["alice"], []
        task = n.next(1)["tasks"][0]
        self.assertEqual(task["role"], "prover")
        fake_agent.act(task["prompt_file"][:-3] + ".json")

        def send(kind, body, wait=None):
            sent.append((body.get("model"), body.get("model_source"), "model_source" in body))
            return {"ok": False, "error": "kept for the next try"}
        with unittest.mock.patch.object(n, "send", send), unittest.mock.patch.dict(os.environ):
            os.environ.pop("HAM_RESEARCH_MODEL", None)
            n.submit(task["id"])
            os.environ["HAM_RESEARCH_MODEL"] = "mine"
            n.submit(task["id"])
            n.submit(task["id"], model="m-1")
        self.assertEqual(sent, [(None, None, False), ("mine", "label", True), ("m-1", "reported", True)])

    def test_serve_hands_each_prover_its_own_model_and_nothing_to_others(self):
        n = nodemod.Node.__new__(nodemod.Node)
        n.paused, n.beat_every, n.cfg, n.harness = 0, 999, {"leases": {}}, drive.harness("codex")
        todo = [("R001.prove.P1", "prover", "m-1"), ("R001.prove.P2", "prover", "m-2"),
                ("R001.prove.P3", "prover", None), ("T001.do", "worker", "m-3")]
        models, got, stop = {t: m for t, _, m in todo}, {}, threading.Event()
        together = threading.Barrier(len(todo), timeout=20)     # all at work at once: nothing is shared between them

        def ask(k, skip=()):
            new = [{"id": t, "role": r, "worktree": "/w"} for t, r, _ in todo]
            todo.clear()
            n.cfg["leases"].update({t["id"]: {} for t in new})
            return {"tasks": new}

        def agent(t):
            ran = drive.Done("ok")
            ran.model = models[t["id"]]
            together.wait()
            return ran

        def submit(tid, **kw):
            got[tid] = kw
            n.cfg["leases"].pop(tid, None)
            if len(got) == len(models):
                stop.set()
            return {"ok": True}
        n.ask, n.idle, n.beat, n.submit = ask, lambda s: time.sleep(0.01), lambda *a, **k: {}, submit
        n.release = lambda tid, **kw: self.fail(f"{tid} released: {kw}")
        late = threading.Timer(30, stop.set)
        late.start()
        self.addCleanup(late.cancel)
        n.serve(parallel=4, agent=agent, out=lambda *a: None, stop=stop)
        self.assertEqual(got, {"R001.prove.P1": {"model": "m-1"}, "R001.prove.P2": {"model": "m-2"},
                               "R001.prove.P3": {}, "T001.do": {}})


if __name__ == "__main__":
    unittest.main()
