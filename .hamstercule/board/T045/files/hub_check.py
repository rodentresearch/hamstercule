"""One round of a shared run with [ablation] enabled: a real Hub, a real node that joins and hands in over HTTP, a git remote.

    python3 .hamstercule/board/T045/files/hub_check.py          # from the repository root

Shows that the round waits in phase `ablate` until Hub.score runs the trials, that the hub answers while one runs, that
a NoVerdict backs off and goes on after the finished trials, and what of all this is ever published to ham/state."""
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path[:0] = [".", "tests"]
import fake_agent  # noqa: E402
import test_ablation_engine as t  # noqa: E402
from hamstercule import gate  # noqa: E402
from test_team import Team, sh  # noqa: E402

WINNER = t.solver(step=1, note="fancy")        # B01 is what it needs; B02, the note, moves only the held-out score a little


class Case(t.Ablation):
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
    """The node does whatever is open, one task at a time, until `until(view)`; its prover hands in WINNER."""
    for _ in range(60):
        v = team.hub.cycle(now=team.clock)
        if v["done"] or until(v):
            return v
        for task in team.nodes["alice"].next(1)["tasks"]:
            side = Path(task["prompt_file"]).with_suffix(".json")
            info = json.loads(side.read_text())
            fake_agent.act(str(side), {"slots": 1, "plan": {"R001": {"slots": [{"direction": "D1"}]}},
                                       "prover": {"R001.P1": "negative"}})
            if info["role"] == "prover":
                root = side.resolve().parents[2]
                folder = root / info["ctx"]["slot"]["dir"]
                t.put(folder / "work" / "solver.py", WINNER)
                claim = json.loads((folder / "claim.json").read_text())
                claim.update(method="scripted", candidate={"artifact": (folder / "work" / "solver.py").relative_to(root).as_posix(),
                                                           "claimed_score": 1, "repro": "python3 score.py"})
                (folder / "claim.json").write_text(json.dumps(claim))
            res = team.nodes["alice"].submit(task["id"])
            assert res.get("ok"), res
    raise AssertionError("the round did not get there")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        team = Team(tmp, names=("alice",), make=make, wrap='"sh -c {cmd}"', heldout_margin="0.05",
                    heldout_cmd='"python3 secret.py {artifact}"')
        hub, ws, t0 = team.hub, team.ws, team.clock
        hub.inline = False                                      # as served: only its own thread scores
        for _ in range(8):                                      # up to the scoring of the draft, which work() does
            v = play(team, lambda v: ws.state().get("gates_due") or v["phase"] == "ablate")
            if v["phase"] == "ablate":
                break
            assert hub.work(t0)
        st = ws.state()
        print("waits for Hub.score:", v["phase"], "| gates_due", st["gates_due"], "| champion still", st["champion"]["source"])

        real, seen, answered = gate.run_eval, [], []

        def run_eval(there, artifact, cmd=None):
            if "/wt/" in artifact:
                seen.append(artifact)
                if len(seen) == 2:
                    raise gate.NoVerdict("no machine to run it on")
                began = time.monotonic()                        # another thread, while this trial is under way
                other = threading.Thread(target=lambda: answered.append((hub.cycle(now=t0)["phase"], hub.flush(), hub.publish())))
                other.start()
                other.join(60)
                assert not other.is_alive(), "the hub did not answer while a trial ran"
                print(f"  while trial {len(seen)} is laid out the hub steps and publishes in {time.monotonic() - began:.1f} s")
            return real(there, artifact, cmd)
        with mock.patch.object(gate, "run_eval", run_eval):
            hub.work(t0)
            infra = team.events("score_infra")
            saved = json.loads(ws.p("rounds", "R001", "ablation.json").read_text())
            print("NoVerdict:", infra[-1]["why"], "| waits", infra[-1]["wait"], "s | trials saved", len(saved["trials"]),
                  "| phase", ws.state()["phase"])
            tried = len(seen)
            hub.work(t0 + 30)
            assert len(seen) == tried, "it did not wait"
            hub.work(t0 + 61)
        play(team, lambda v: v["round"] == 2)
        st, e = ws.state(), ws.record()[0]
        ablated, = team.events("ablated")
        print("champion:", st["champion"]["source"], st["champion"]["score"], st["champion"]["artifact"])
        print("ablated:", {k: ablated[k] for k in ("adopted", "kept", "dropped", "before", "after", "evals", "why")})
        assert case.champion(ws) == t.solver(step=1), case.champion(ws)
        runs = [json.dumps(x["without"]) for x in team.events("ablation_trial")]       # [] is the whole winner
        assert len(runs) == len(set(runs)), runs
        print("trials without:", *runs, "| none twice; evaluator runs", e["ablation"]["evals"])

        hub.flush()
        hub.publish()
        commits = sh(ws.root, "rev-list", "ham/state").split()
        paths, text = set(), []
        for c in commits:
            names = sh(ws.root, "ls-tree", "-r", "--name-only", c).split("\n")
            paths |= set(names)
        blobs = {ln.split()[2] for c in commits for ln in sh(ws.root, "ls-tree", "-r", c).split("\n")}
        for b in blobs:
            text.append(subprocess.run(["git", "cat-file", "blob", b], cwd=ws.root, capture_output=True, check=True).stdout.decode(errors="replace"))
        held = {p.stem: json.loads(p.read_text())["score"] for p in sorted(ws.p("local", "heldout").glob("*.json"))}
        print(f"published: {len(commits)} commits of ham/state, {len(blobs)} blobs; held-out scores (in local/ only): {held}")
        secret = {d[:7] for s in held.values() if len(d := str(s).split(".")[-1]) >= 5}     # long enough not to be there by chance
        assert len(secret) == 2, held       # the winner as it was handed in, and as it was reduced
        assert not [p for p in paths if re.match(r"\.hamstercule/(wt|local)/", p)], paths
        assert not re.search("|".join(secret), "\n".join(text)), "a held-out score was published"
        mine = sorted(p for p in paths if re.search("ablation|reduced|champion/", p))
        print("  of the ablation:", *mine)
        assert ".hamstercule/rounds/R001/P1/reduced/solver.py" in mine and ".hamstercule/champion/R001-P1/solver.py" in mine
        print("scratch left:", [p.name for p in ws.p("wt").glob("*")])
        team.close()
    case.doCleanups()
    print("OK")


if __name__ == "__main__":
    main()
