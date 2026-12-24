"""Every task of one role opens with the same words. Providers reuse a cached prompt only from its first byte up
to the first difference, so whatever is particular to a task (its id, its paths, its text, the score to beat)
belongs after everything that is the same for all of them."""
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import drive, meta_analyst, render  # noqa: E402
from test_board import BoardTeam  # noqa: E402
from test_team import Team  # noqa: E402

SHARED = 2000       # characters, about 500 tokens: the frame's rules, at least


def shared(a: str, b: str) -> int:
    return len(os.path.commonprefix([a, b]))


class Openings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_two_provers_on_two_machines_are_told_the_same_first(self):
        t = Team(self.tmp.name, names=("alice", "bob"), rounds=1)
        self.addCleanup(t.close)
        t.play(until=lambda v: v["phase"] == "prove")
        texts = []
        for name in ("alice", "bob"):
            task = t.nodes[name].next(1)["tasks"][0]
            self.assertIn(".prove.", task["id"])
            texts.append(Path(task["prompt_file"]).read_text())
        self.assertNotEqual(texts[0], texts[1])
        self.assertGreater(shared(*texts), SHARED)
        opening = texts[0][:shared(*texts)].replace(shlex.quote(str(render.HAM)), "<ham>")
        self.assertNotIn("R001", opening)     # nothing of the task's own in the shared part

    def test_two_board_tasks_are_told_the_same_first(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        t.hub.ws.p("local", "cluster.toml").write_text(    # a run with a cluster tells every agent its machines
            '[executors.pve9-gpu]\nagent = "x"\ncpus = 8\nram_gb = 10\nnote = "torch is in /opt/py"\n'
            'gpus = [{ name = "RTX 9090", vram_gb = 24, arch = "sm_120" }]\n')
        from hamstercule import hub as hubmod
        hubmod.Hub(t.hub.root)                              # a hub starting publishes the list
        t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        t.post("add sub", body="Add sub(a, b) to calc.py.", check="tests")
        t.hub.cycle(now=t.clock)
        texts = [Path(task["prompt_file"]).read_text() for n in t.nodes.values() for task in n.next(1)["tasks"]]
        self.assertEqual(len(texts), 2)
        self.assertGreater(shared(*texts), texts[0].index("## The task"))     # everything before the task is shared
        opening = texts[0][:shared(*texts)].replace(shlex.quote(str(render.HAM)), "<ham>")
        self.assertNotIn("T001", opening)
        self.assertIn("No run happens on this machine", texts[0])
        self.assertIn("ham compute status", texts[0])
        self.assertIn('"pve9-gpu"', Path(t.hub.ws.p("cluster.json")).read_text())
        self.assertNotIn('"x"', Path(t.hub.ws.p("cluster.json")).read_text())       # no agent ids or keys

    def test_a_known_program_is_given_the_text_and_a_command_of_ones_own_the_pointer(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("# A Hamstercule task\n\nrules\n")
        self.addCleanup(os.unlink, f.name)
        task = {"prompt_file": f.name, "prompt": f"Read {f.name} and follow it exactly."}
        said = drive.first_words(drive.HARNESSES["claude"], task)
        self.assertTrue(said.startswith("# A Hamstercule task"))
        self.assertIn(f.name, said)                             # the path comes last
        own = drive.harness(cmd="my-agent run {prompt}")         # its words may be a shell line
        self.assertEqual(drive.first_words(own, task), task["prompt"])

    def test_meta_analyst_prompt_shares_rules_prefix_and_states_scorable_surface(self):
        base = {"allow_paths": ["hamstercule/context.py", "hamstercule/prompts/*.md"],
                "scorable": meta_analyst.SCORABLE_NOTE, "discovery_before_utc": "2026-01-01 00:00 UTC"}
        a = meta_analyst.render_prompt(base, "/d1", "/t1", "/r1", "/o1", "parent A", "T101")
        b = meta_analyst.render_prompt({**base, "discovery_before_utc": "2026-02-01 00:00 UTC"},
                                       "/d2", "/t2", "/r2", "/o2", "parent B", "T202")
        self.assertNotIn("{{", a)
        self.assertGreater(shared(a, b), a.index("## This cycle"))
        for name in ("BUDGET", "PER_SOURCE", "FLOOR", "WEIGHTING", "prompts alone"):
            self.assertIn(name, a)


class NoPersonInTheLoop(unittest.TestCase):
    def test_nothing_an_agent_reads_tells_it_to_ask_or_wait_for_a_person(self):
        import re
        from hamstercule import mcp
        root = Path(__file__).resolve().parents[1]
        said = re.compile(r"\bwaits? for (a|the) (person|human)|only a person can (answer|decide)"
                          r"|\bask (a|the) person|waits for them|\bwait for (a|the) reply", re.I)
        told = lambda text: [m.group(0) for m in said.finditer(text)                 # "never ask ..." is fine
                             if "never" not in text[max(0, m.start() - 80):m.start()].lower()]
        texts = {str(p.relative_to(root)): p.read_text() for p in [*(root / "hamstercule" / "prompts").glob("*.md"),
                                                                 root / "skills" / "work" / "SKILL.md",
                                                                 root / "skills" / "run" / "SKILL.md"]}
        texts.update({f"MCP tool {name}": text for name, text, _ in mcp.TOOLS})
        self.assertEqual({k: told(v) for k, v in texts.items() if told(v)}, {})
        for skill in ("work", "run"):           # the work goes to the runner first
            self.assertIn("Hand the work to the runner first", texts[f"skills/{skill}/SKILL.md"])


if __name__ == "__main__":
    unittest.main()
