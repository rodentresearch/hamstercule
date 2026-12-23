"""The round prompts' pointer to the shared library: every task has it but a blind control prover's (render.prompt)."""
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import engine, render  # noqa: E402
from test_rounds import make_repo, run  # noqa: E402

HINTS = ("library/INDEX.md", "ham recall", "ham read")
BULLET = """\
- Shared by members, unverified (ideas, papers, open problems): `.hamstercule/library/INDEX.md`; `{ham} recall <words>`
  searches it together with the ledger, and `{ham} read <id>` prints an entry in full. Entries marked
  `confirmed` were checked by a person; `verified` ones by an agent of another model family, or borne out by
  tasks; `provisional` ones are claims to check before you build on them.
- The score comes from"""


class LibraryHint(unittest.TestCase):
    """One round of three slots, the last two a blind pair."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = make_repo(self.tmp.name)
        self.ws.cfg["round"]["blind_pair_percent"] = 100

    def prompt(self, tid):
        return self.ws.p("prompts", f"{tid}.md").read_text()

    def assert_told(self, tid):
        self.assertIn(BULLET.format(ham=shlex.quote(str(render.HAM))), self.prompt(tid), tid)

    def assert_blind(self, text):
        self.assertIn("This slot is a control", text)
        for hint in HINTS:
            self.assertNotIn(hint, text)
        self.assertRegex(text, r"outrank this file\.\n- The score comes from")          # no blank or empty bullet

    def test_only_the_blind_provers_are_not_pointed_at_the_library(self):
        run(self.ws, until=lambda v: v["round"] == 2)
        self.assertEqual([render.blind(s) for s in engine.slots(self.ws, 1)], [False, True, True])
        for tid in ("R001.prove.P2", "R001.prove.P3"):
            self.assert_blind(self.prompt(tid))
        for tid in ("R001.plan", "R001.prove.P1", *(f"R001.verify.P{n}" for n in (1, 2, 3))):    # P2, P3: blind slots
            self.assert_told(tid)

    def test_a_blind_revisit_is_not_pointed_at_it_either(self):
        run(self.ws, until=lambda v: v["phase"] == "prove")
        st = self.ws.state()
        t = engine.task(self.ws, st, "R001.prove.P1")
        t.ctx["slot"] = {**t.ctx["slot"], "mode": "control", "base": None, "note": "", "revisit_of": "R000/P1"}
        self.assert_blind(render.prompt(self.ws, st, t, []))


if __name__ == "__main__":
    unittest.main()
