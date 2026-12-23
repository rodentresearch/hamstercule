"""Two rounds of a shared run with eval.noise_gate on: a real Hub, a real node that hands in over HTTP, a git remote.

    python3 .hamstercule/board/T054/files/hub_check.py          # from the repository root

Shows that no verifier is asked before the candidate was compared with the champion, that the hub answers while the
champion is scored again, that a NoVerdict backs off and repeats no run, and that the kept scores are never published."""
import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path[:0] = [".", "tests"]
import fake_agent  # noqa: E402
import test_promotion_gate as t  # noqa: E402
from hamstercule import gate  # noqa: E402
from test_team import Team, sh  # noqa: E402

SOLVERS = {"R001": t.solver(1), "R002": t.solver(1.2)}      # a clear gain over the baseline (0), then one within the noise


class Case(t.NoiseGate):
    def runTest(self):
        pass


case = Case()


def make(tmp, **cfg):
    """A run as the unit tests set it up, in git, with a bare remote beside it."""
    ws = case.start(**cfg)
    remote = tmp / "remote.git"
    sh(tmp, "init", "-q", "--bare", str(remote))
    (ws.root / ".gitignore").write_text("runs.txt\n__pycache__/\n")
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-qm", "project"), ("remote", "add", "origin", str(remote)),
                 ("push", "-q", "origin", "main")):
        sh(ws.root, *args)
    return ws, remote


def play(team, until):
    """The node does whatever is open, one task at a time, until `until(view)`."""
    for _ in range(60):
        v = team.hub.cycle(now=team.clock)
        if v["done"] or until(v):
            return v
        for task in team.nodes["alice"].next(1)["tasks"]:
            side = Path(task["prompt_file"]).with_suffix(".json")
            info, R = json.loads(side.read_text()), task["id"].split(".")[0]
            fake_agent.act(str(side), {"slots": 1, "plan": {"R001": {"slots": [{"direction": "D1"}]}},
                                       "prover": {f"{R}.P1": "negative"}, "verifier": {f"{R}.P1": "sloppy"}})
            if info["role"] == "prover":
                root = side.resolve().parents[2]
                at = root / info["ctx"]["slot"]["dir"]
                (at / "work").mkdir(parents=True, exist_ok=True)
                (at / "work" / "solver.py").write_text(SOLVERS[R])
                claim = json.loads((at / "claim.json").read_text())
                claim["claims"][0]["statement"] = "the candidate scores what is claimed"
                claim.update(method="scripted", candidate={"artifact": (at / "work" / "solver.py").relative_to(root).as_posix(),
                                                           "claimed_score": 1, "repro": "python3 score.py"})
                (at / "claim.json").write_text(json.dumps(claim))
            res = team.nodes["alice"].submit(task["id"])
            assert res.get("ok"), res
    raise AssertionError("the round did not get there")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        team = Team(tmp, names=("alice",), make=make, wrap='"sh -c {cmd}"')
        hub, ws, t0 = team.hub, team.ws, team.clock
        hub.inline = False                                      # as served: only its own thread scores
        play(team, lambda v: ws.state().get("gates_due"))
        print("waits for Hub.score: phase", ws.state()["phase"], "| runs so far", dict(case.runs(ws)))
        real, seen, answered = gate.run_eval, [], []

        def run_eval(there, artifact, cmd=None):
            if "/champion/" in artifact:
                seen.append(artifact)
                if len(seen) == 2:
                    raise gate.NoVerdict("no machine to run it on")
                began = time.monotonic()                        # another thread, while the champion is scored again
                other = threading.Thread(target=lambda: answered.append((hub.cycle(now=t0)["phase"], hub.flush(), hub.publish())))
                other.start()
                other.join(60)
                assert not other.is_alive(), "the hub did not answer while the champion was scored"
                if len(seen) == 1:
                    print(f"  while the champion is scored again the hub steps and publishes in {time.monotonic() - began:.1f} s")
            return real(there, artifact, cmd)
        with mock.patch.object(gate, "run_eval", run_eval):
            hub.work(t0)
            st, infra = ws.state(), team.events("score_infra")
            print("NoVerdict:", infra[-1]["why"], "| waits", infra[-1]["wait"], "s | runs", dict(case.runs(ws)),
                  "| gates_due", st["gates_due"], "| verifier asked", any(".verify." in x for x in st["tasks"]))
            assert not any(".verify." in x for x in st["tasks"])
            tried = len(seen)
            hub.work(t0 + 30)
            assert len(seen) == tried, "it did not wait"
            hub.work(t0 + 61)
        assert dict(case.runs(ws)) == {"0": 5, "1": 5}, case.runs(ws)       # none twice
        w, = team.events("weighed")
        print("compared:", {k: w[k] for k in ("source", "passed", "improvement", "low", "high", "failed")})
        play(team, lambda v: v["round"] == 2)
        assert case.champion(ws) == ("R001/P1", SOLVERS["R001"]), case.champion(ws)
        asked = {e["task"] for e in team.events("task_open")}
        for _ in range(4):
            if play(team, lambda v: v["round"] == 3 or ws.state().get("gates_due"))["round"] == 3:
                break
            assert hub.work(t0)
        e = ws.record()[-1]
        asked = {x["task"] for x in team.events("task_open")} - asked
        print("round 2:", e["status"], e["gate_score"], "| champion", ws.state()["champion"]["source"], "| tasks", *sorted(asked))
        print(" ", t.engine.render._noise(e))
        assert (e["status"], ws.state()["champion"]["source"]) == ("scored", "R001/P1")
        assert not any(".verify." in x for x in asked), asked
        assert dict(case.runs(ws)) == {"0": 5, "1": 5, "1.2": 5}, case.runs(ws)     # the champion's own runs were enough
        hub.flush()
        hub.publish()
        paths = {n for c in sh(ws.root, "rev-list", "ham/state").split()
                 for n in sh(ws.root, "ls-tree", "-r", "--name-only", c).split("\n")}
        assert ws.p("local", "champion-scores.json").exists()
        assert not [p for p in paths if re.match(r"\.hamstercule/local/", p)], paths
        print("published:", len(paths), "files, none of local/ (where the champion's scores are kept)")
        team.close()
    case.doCleanups()
    print("OK")


if __name__ == "__main__":
    main()
