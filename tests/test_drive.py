"""drive.run_task keeps, beside each attempt's log, the AGENTS.md and prompt its agent was handed; census context
--agents <logs folder> reads them back by task and attempt."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import census, drive  # noqa: E402

BEGIN = "<!-- hamstercule: begin. Written by the harness -->\n# Shared by the Hamstercule run\n\n"
END = "<!-- hamstercule: end -->\n"


def agents_md(entries):
    return ("# notes\n\n" + BEGIN + "## Library entries checked without a person\n\n"
            + "".join(f"- {k} t: s\n" for k in entries)
            + "\n## Code map (generated)\n\n- `hamstercule/a.py` (3L)\n  f:3\n" + END)


class HandedKept(unittest.TestCase):
    def test_each_attempt_keeps_its_agents_md_at_start_and_census_reads_it(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        # The agent rewrites AGENTS.md as it runs: what is kept is the file as it was when the agent started.
        script = d / "agent.py"
        script.write_text("import sys\nopen('AGENTS.md', 'w').write('changed by the agent')\n"
                          "print('{\"num_turns\": 1}', flush=True)\n")

        class WS:
            root, cfg = d, {"drive": {"task_timeout": 30}}

            def p(self, *a):
                return d.joinpath(".hamstercule", *a)
        h = drive.harness(cmd=f"{sys.executable} {script} {{prompt}}")
        logs = d / "logs"
        handed = {1: agents_md(["K001"]), 2: agents_md(["K001", "K002", "K003"])}
        for attempt, text in handed.items():
            (d / "AGENTS.md").write_text(text)
            drive.run_task(WS(), {"id": "T7.do", "attempt": attempt, "prompt": f"do it, attempt {attempt}"},
                           logs=logs, h=h)
        self.assertEqual((d / "AGENTS.md").read_text(), "changed by the agent")
        for attempt, text in handed.items():
            self.assertEqual((logs / f"T7.do.{attempt}.AGENTS.md").read_text(), text)
            self.assertIn(f"attempt {attempt}", (logs / f"T7.do.{attempt}.prompt.md").read_text())
        for attempt, n in ((1, 1), (2, 3)):
            r = census.context_row("T7", logs / f"T7.do.{attempt}.json", root=d, agents_dir=logs)
            self.assertEqual(r["agents_source"], "file")
            self.assertTrue(r["prompt"])                            # the kept prompt, with no prompts folder
            self.assertEqual(r["parts"]["agents_library"]["items"], n)
            self.assertEqual(r["parts"]["map"]["items"], 1)

    def test_a_missing_agents_md_keeps_only_the_prompt(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        log = drive.new_log(d / "logs", "T8.do.1")
        drive.keep_handed(log, d, "hello")
        self.assertFalse((d / "logs" / "T8.do.1.AGENTS.md").exists())
        self.assertEqual((d / "logs" / "T8.do.1.prompt.md").read_text(), "hello")


if __name__ == "__main__":
    unittest.main()
