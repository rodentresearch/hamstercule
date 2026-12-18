"""A node's hand-in: what it scores of its agent's attempt and sends with the submission (T211)."""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import drive  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_census import write_log  # noqa: E402

PICKED = ("\n## Context picked for this task\n\nThe hub picked these, best first.\n\n"
          "- K050 (lesson; helped 1, hurt 0): <shared-entry id=\"K050\">see `calc.py`</shared-entry>\n"
          "- T12 (earlier task: x; changed `other.py`): <member-note>DID y</member-note>\n")


class HandIn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.t.post("add mul")
        self.t.hub.cycle(now=self.t.clock)
        self.n = self.t.nodes["alice"]
        self.n.harness = drive.harness("claude")
        self.task = self.n.next(1)["tasks"][0]
        fake_agent.act(self.task["prompt_file"][:-3] + ".json", None)
        self.wt = self.task["worktree"]     # the path the node scores its log against

    def scored_events(self):
        return [e for e in self.t.ws.read_jsonl(self.t.ws.p("events.jsonl")) if e.get("event") == "context_scored"]

    def test_a_readable_log_is_scored_and_logged_once(self):
        with open(self.task["prompt_file"], "a") as f:
            f.write(PICKED)
        log = write_log(Path(self.tmp.name) / "T001.do.1.json", self.wt, [
            ("Bash", {"command": "ham read K050"}), ("Read", {"file_path": f"{self.wt}/calc.py"}),
            ("Read", {"file_path": "/etc/hosts"})])
        said = []
        scored = self.n.context_scored(self.task["id"], types.SimpleNamespace(log=str(log)), said.append)
        self.assertEqual(said, [])
        self.assertEqual((scored["handed"], scored["used"]), (4, 2))       # K050, T12, calc.py, other.py
        self.assertEqual(scored["chars"], len(PICKED) - 1)
        self.assertEqual(scored["used_chars"], len(PICKED.split("\n")[5]) + 1)   # K050's line names both used
        self.assertEqual((scored["off_task"], scored["longest_off"]), (0.5, 1))   # /etc/hosts of 2 placed calls
        self.assertTrue(self.n.submit(self.task["id"], scored=scored)["ok"])
        (ev,) = self.scored_events()
        self.assertEqual({k: ev[k] for k in ("task", "attempt", "handed", "used", "chars", "used_chars", "off_task",
                                              "longest_off")},
                         {"task": self.task["id"], "attempt": 1, **scored})
        self.assertIsInstance(ev["arms"], dict)

    def test_an_unreadable_log_still_hands_in_and_logs_nothing(self):
        said = []
        gone = types.SimpleNamespace(log=str(Path(self.tmp.name) / "no-such-log.json"))
        scored = self.n.context_scored(self.task["id"], gone, said.append)
        self.assertEqual(scored, {})
        self.assertEqual(len(said), 1)
        self.assertIn("not scored", said[0])
        self.assertTrue(self.n.submit(self.task["id"], **({"scored": scored} if scored else {}))["ok"])
        self.assertEqual(self.scored_events(), [])


if __name__ == "__main__":
    unittest.main()
