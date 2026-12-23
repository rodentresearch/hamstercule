"""The real `ham` commands on a finished toy run with eval.final_budget = 1, then extended and stopped."""
import subprocess, sys
from pathlib import Path
R = Path.cwd(); sys.path[:0] = [str(R), str(R / "tests")]
import test_final_budget as t
class Cli(t.FinalBudget):
    def runTest(self):
        ws = self.start(1); self.finish(ws)
        ham = lambda *a: print("$ ham", *a, "\n" + subprocess.run(["sh", str(R / "bin/ham"), "-C", str(ws.root), *a], capture_output=True, text=True, check=True).stdout, flush=True)
        ham("status"); ham("extend", "--rounds", "2"); ham("status"); ham("stop")
        self.round(ws, t.solver(4)); ham("status")
        print(ws.p("final", "report.md").read_text()[-320:]); print("final_cmd ran on:", self.seen(ws))
t.unittest.TextTestRunner().run(Cli())
