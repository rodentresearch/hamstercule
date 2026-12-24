"""Repo-commit ablation through Hub: scratch worktrees, [runner] wrap, offload_eval, pruning, fallback,
NoVerdict retry through Hub.score(), and ham/champion + ham/main landing via Hub.move_refs()."""
import copy
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, engine, gate, hub as hubmod  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main"]


def sh(cwd, *args):
    p = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise AssertionError(f"git {' '.join(args)} failed:\n{p.stdout}{p.stderr}")
    return p.stdout.strip()


def solver(step=0, jump=0, note="plain"):
    return "\n\n".join(f"def {name}():\n    return {value!r}\n" for name, value in
                       (("step", step), ("jump", jump), ("note", note)))


SCORE = """import fcntl, os, pathlib, sys
lock_path = os.environ.get("HAM_TEST_LOCK")
if lock_path:
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
log_path = os.environ.get("HAM_TEST_LOG")
if log_path:
    with open(log_path, "a") as f:
        print(pathlib.Path.cwd().as_posix(), file=f)
ns = {}
exec(pathlib.Path("solver.py").read_text(), ns)
"""
PRINT = 'print("score", max(ns["step"](), ns["jump"]()))\n'
SECRET = SCORE + 'print("score", ns["step"]() + 0.5 * (ns["note"]() == "fancy"))\n'


class RepoAblationHub(unittest.TestCase):
    def make_hub(self, score=SCORE + PRINT, ablation="enabled = true", wrap="", **cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        remote = base / "remote.git"
        root = base / "hub"
        root.mkdir()
        self.log = base / "runs.txt"
        self.wrap_log = base / "wraps.txt"
        sh(base, "init", "-q", "--bare", str(remote))
        sh(root, "init", "-q")
        (root / "solver.py").write_text(solver())
        (root / "score.py").write_text(score)
        (root / "secret.py").write_text(SECRET)
        (root / "base.txt").write_text("base\n")
        ws = engine.init(root, "toy", "max", "python3 score.py {artifact}")
        text = ws.p("config.toml").read_text()
        if ablation:
            text = text.replace("[ablation]\n", f"[ablation]\n{ablation}\n", 1)
        if wrap:
            text = text.replace("[runner]\n", f"[runner]\nwrap = {json.dumps(wrap)}\n", 1)
        for k, v in {"protected": '["score.py", "secret.py"]', "rounds": "2", **cfg}.items():
            text = re.sub(rf"(?m)^(# )?{k} = .*$", f"{k} = {v}", text, count=1)
        ws.p("config.toml").write_text(text)
        ws.p("problem.md").write_text("# toy\n\nMaximise the score.\n")
        ws = Workspace(root)
        ws.freeze()
        env_patch = unittest.mock.patch.dict(os.environ, {
            "HAM_TEST_LOCK": str(ws.p(".lock")),
            "HAM_TEST_LOG": str(self.log),
            "HAM_TEST_WRAP_LOG": str(self.wrap_log),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        engine.set_baseline(ws, "base.txt")
        sh(root, "add", "-A")
        sh(root, "commit", "-qm", "project")
        sh(root, "remote", "add", "origin", str(remote))
        sh(root, "push", "-q", "origin", "main")
        hub = hubmod.init(root, remote="origin")
        hub.clock = lambda: self.clock
        self.clock = 1_000_000
        self.hub, self.remote, self.base = hub, remote, base
        return hub

    def events(self, *kinds):
        rows = self.hub.ws.read_jsonl(self.hub.ws.p("events.jsonl"))
        return [e for e in rows if not kinds or e["event"] in kinds]

    def runs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def worktree_count(self):
        return len([ln for ln in sh(self.hub.root, "worktree", "list", "--porcelain").splitlines()
                    if ln.startswith("worktree ")])

    def run_repo_round(self, code_files, art_text="cand\n", art_name="cand.txt", score=1.0,
                       board_commit=None, stop_on_ablate_wait=False):
        """Drive one round through Hub: lease prover, commit repo changes, score submitted commit, verify, and run
        Hub.score() + Hub.publish()."""
        hub = self.hub
        ws = hub.ws
        head_before = sh(hub.root, "rev-parse", "HEAD")
        solver_before = (hub.root / "solver.py").read_text()
        submitted_sha = None
        for _ in range(20):
            hub.advance(self.clock)
            st = ws.state()
            if st["round"] > 1 or st["status"] == "done":
                hub.publish(push=False)
                return submitted_sha, head_before, solver_before
            if st.get("gates_due") and st["phase"] == "ablate":
                hub.score(self.clock)
                st = ws.state()
                if stop_on_ablate_wait and st["phase"] == "ablate" and st.get("gates_due"):
                    return submitted_sha, head_before, solver_before
                hub.publish(push=False)
                st = ws.state()
                if st["round"] > 1 or st["status"] == "done":
                    return submitted_sha, head_before, solver_before
                continue
            acted = False
            for tid, rec in st["tasks"].items():
                if rec["state"] != "open":
                    continue
                acted = True
                if ".prove." in tid:
                    R, _, slot = tid.split(".")
                    lease_base = sh(hub.root, "rev-parse", board.MAIN)
                    rec.update(state="leased", node="alice", lease="L1", base=lease_base, until=self.clock + 600)
                    ws.save_state(st)
                    # Build a real commit on top of lease_base with both repo edits and slot-scoped artifact.
                    wt = self.base / f"prover-{R}-{slot}"
                    sh(hub.root, "worktree", "add", "--detach", str(wt), lease_base)
                    try:
                        for rel, content in code_files.items():
                            p = wt / rel
                            if content is None:
                                p.unlink(missing_ok=True)
                            else:
                                p.parent.mkdir(parents=True, exist_ok=True)
                                p.write_text(content)
                        slot_dir = wt / ".hamstercule" / "rounds" / R / slot
                        (slot_dir / "work").mkdir(parents=True, exist_ok=True)
                        art_rel = f".hamstercule/rounds/{R}/{slot}/work/{art_name}"
                        (wt / art_rel).write_text(art_text)
                        fake_agent.act(str(ws.p("prompts", f"{tid}.json")), {
                            "prover": {f"{R}.{slot}": "negative"},
                        })
                        claim = ws.read_json(ws.p("rounds", R, slot, "claim.json"))
                        claim["candidate"] = {"artifact": art_rel, "claimed_score": score, "repro": "python3 score.py"}
                        (slot_dir / "draft.md").write_bytes(ws.p("rounds", R, slot, "draft.md").read_bytes())
                        (slot_dir / "claim.json").write_text(json.dumps(claim))
                        sh(wt, "add", "-f", "-A")
                        sh(wt, "commit", "-qm", f"submit {R}/{slot}")
                        submitted_sha = sh(wt, "rev-parse", "HEAD")
                        # Score the submitted commit directly (just as a verifier/gate checking out sub_sha does).
                        sub_ws = copy.copy(ws)
                        sub_ws.root = wt
                        gate_res = gate.run_eval(sub_ws, art_rel)
                        ws.write_json(ws.p("rounds", R, slot, "gate.json"), gate_res)
                        if ws.cfg["eval"]["heldout_cmd"]:
                            held_res = gate.run_eval(sub_ws, art_rel, ws.cfg["eval"]["heldout_cmd"])
                            ws.write_json(ws.p("local", "heldout", f"{R}-{slot}.json"),
                                          {"source": f"{R}/{slot}", **held_res})
                    finally:
                        sh(hub.root, "worktree", "remove", "--force", str(wt))
                    # Mirror Hub.on_submit: record sub + draft ref + ingest slot files (without touching repo files).
                    with ws.lock():
                        st = ws.state()
                        for rel in (f".hamstercule/rounds/{R}/{slot}/draft.md",
                                    f".hamstercule/rounds/{R}/{slot}/claim.json",
                                    art_rel):
                            dst = hub.root / rel
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(subprocess.run(
                                [*GIT, "show", f"{submitted_sha}:{rel}"], cwd=hub.root, check=True,
                                capture_output=True).stdout)
                        st["tasks"][tid].update(state="submitted", sub=submitted_sha, node="alice", family="fam-a")
                        ws.save_state(st)
                    sh(hub.root, "update-ref", f"refs/heads/ham/draft/{R}-{slot}", submitted_sha)
                    if board_commit:
                        # Land an unrelated board commit on ham/main after the prover leased.
                        bwt = self.base / "board-wt"
                        sh(hub.root, "worktree", "add", "--detach", str(bwt), lease_base)
                        try:
                            for rel, content in board_commit.items():
                                (bwt / rel).parent.mkdir(parents=True, exist_ok=True)
                                (bwt / rel).write_text(content)
                            sh(bwt, "add", "-A")
                            sh(bwt, "commit", "-qm", "board change")
                            sh(hub.root, "update-ref", board.MAIN, sh(bwt, "rev-parse", "HEAD"))
                        finally:
                            sh(hub.root, "worktree", "remove", "--force", str(bwt))
                else:
                    fake_agent.act(str(ws.p("prompts", f"{tid}.json")), {
                        "slots": 1, "plan": {"R001": {"slots": [{"direction": "D1"}]}},
                    })
                    st["tasks"][tid]["state"] = "submitted"
                    st["tasks"][tid]["node"] = "bob"
                    st["tasks"][tid]["family"] = "fam-b"
                    ws.save_state(st)
            hub.publish(push=False)
            if not acted and not st.get("gates_due"):
                if st["round"] > 1 or st["status"] == "done":
                    return submitted_sha, head_before, solver_before
        self.fail("round did not finish")

    def test_repo_commit_prunes_neutral_block_and_lands_on_refs(self):
        wrap = 'echo {dir} >> "$HAM_TEST_WRAP_LOG" && sh -c {cmd}'
        for surface in ("auto", "repo"):
            with self.subTest(surface=surface):
                hub = self.make_hub(ablation=f'enabled = true\nsurface = "{surface}"', wrap=wrap)
                sub_sha, head_before, solver_before = self.run_repo_round(
                    {"solver.py": solver(step=1, note="fancy"), "unused.py": "X = 1\n"},
                    board_commit={"docs.txt": "landed from board\n"},
                )
                ws = hub.ws
                st = ws.state()
                champ = st["champion"]
                self.assertEqual(sh(hub.root, "rev-parse", "HEAD"), head_before)
                self.assertEqual((hub.root / "solver.py").read_text(), solver_before)
                self.assertEqual(self.worktree_count(), 1)
                self.assertFalse(list(ws.p("wt").glob("*")))
                # Every ablation trial ran wrapped in a scratch worktree under .hamstercule/wt/.
                wt_runs = [r for r in self.runs() if "/.hamstercule/wt/ablate-" in r]
                self.assertEqual(len(wt_runs), 5)
                wrapped = self.wrap_log.read_text().splitlines()
                self.assertTrue(all(r in wrapped for r in wt_runs))
                self.assertEqual(champ["unpruned_commit"], sub_sha)
                self.assertNotEqual(champ["commit"], sub_sha)
                # Pruned commit lands only the useful block on ham/champion and ham/main, without .hamstercule/.
                for ref in ("refs/heads/ham/champion", board.MAIN):
                    self.assertEqual(sh(hub.root, "show", f"{ref}:solver.py") + "\n", solver(step=1))
                    self.assertNotIn("unused.py", sh(hub.root, "ls-tree", "-r", "--name-only", ref).splitlines())
                    self.assertNotIn(".hamstercule", sh(hub.root, "ls-tree", "-r", "--name-only", ref))
                # Concurrent board commit stayed on ham/main.
                self.assertEqual(sh(hub.root, "show", f"{board.MAIN}:docs.txt"), "landed from board")
                # Original unpruned submission remains on ham/draft/R001-P1.
                self.assertEqual(sh(hub.root, "show", "refs/heads/ham/draft/R001-P1:solver.py") + "\n",
                                 solver(step=1, note="fancy"))
                ev, = self.events("ablated")
                self.assertTrue(ev["adopted"])
                self.assertEqual((ev["surface"], ev["commit"], ev["unpruned_commit"]),
                                 ("repo", champ["commit"], sub_sha))
                self.assertEqual(sorted(ev["dropped"]), ["B02", "B03"])
                record = ws.p("record.md").read_text()
                self.assertIn("Kept: B01", record)
                self.assertIn("Dropped: B02", record)
                facts = [x for x in ws.ledger() if x["verified_by"] == "hub:ablation"]
                self.assertTrue(facts and all(x["claim_type"] == "checked" for x in facts))
                self.assertIn("scratch worktree", facts[0]["conditions"])

    def test_fallback_on_drop_tolerance_confirm_heldout_and_timeout(self):
        cases = (
            ("drop_tolerance", SCORE + 'print("score", ns["step"]() + 0.2 * (ns["note"]() == "fancy"))\n',
             'enabled = true\nsurface = "repo"\nkeep_margin = 0.25\ndrop_tolerance = 0.05', {}, 1.2,
             "no smaller patch keeps the win"),
            ("heldout", SCORE + PRINT, 'enabled = true\nsurface = "repo"',
             {"heldout_cmd": '"python3 secret.py {artifact}"', "heldout_margin": "0"}, 1.0,
             "held-out evaluator"),
        )
        for name, score_src, ablation, cfg, claimed, why in cases:
            with self.subTest(name):
                hub = self.make_hub(score=score_src, ablation=ablation, **cfg)
                sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy")}, score=claimed)
                champ = hub.ws.state()["champion"]
                self.assertEqual(champ["commit"], sub_sha)
                self.assertNotIn("unpruned_commit", champ)
                for ref in ("refs/heads/ham/champion", board.MAIN):
                    self.assertEqual(sh(hub.root, "show", f"{ref}:solver.py") + "\n", solver(step=1, note="fancy"))
                ev, = self.events("ablated")
                self.assertFalse(ev["adopted"])
                self.assertIn(why, ev["why"])
                self.assertIn(why, hub.ws.p("record.md").read_text())
                self.assertEqual(self.worktree_count(), 1)

        with self.subTest("confirm_failure"):
            hub = self.make_hub(ablation='enabled = true\nsurface = "repo"', confirm="3")
            real, seen = gate.run_eval, {"pruned": 0}

            def run_eval(there, art, cmd=None):
                res = real(there, art, cmd)
                if "/.hamstercule/wt/ablate-" in str(there.root) and \
                        (there.root / "solver.py").read_text() == solver(step=1):
                    seen["pruned"] += 1
                    if seen["pruned"] > 1:
                        return {**res, "score": 0.25}
                return res

            with unittest.mock.patch.object(gate, "run_eval", run_eval):
                sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy")})
            champ = hub.ws.state()["champion"]
            self.assertEqual(champ["commit"], sub_sha)
            self.assertNotIn("unpruned_commit", champ)
            self.assertIn("scored 3 times", self.events("ablated")[0]["why"])
            self.assertEqual(seen["pruned"], 3)

        with self.subTest("timeout"):
            hub = self.make_hub(ablation='enabled = true\nsurface = "repo"\neval_timeout = 123')
            real = gate.run_eval

            def run_eval(there, art, cmd=None):
                if "/.hamstercule/wt/ablate-" in str(there.root):
                    self.assertEqual(there.cfg["eval"]["timeout"], 123)
                    if (there.root / "solver.py").read_text() == solver(step=1):
                        return {"ok": False, "score": None, "error": "evaluator timed out after 123s"}
                return real(there, art, cmd)

            with unittest.mock.patch.object(gate, "run_eval", run_eval):
                sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy")})
            champ = hub.ws.state()["champion"]
            self.assertEqual(champ["commit"], sub_sha)
            self.assertNotIn("unpruned_commit", champ)
            self.assertIn("times out without it", hub.ws.p("record.md").read_text())

    def test_offload_eval_uses_scratch_worktree_and_refuses_github(self):
        hub = self.make_hub(ablation='enabled = true\nsurface = "repo"', compute='"gpu"')
        seen_tars = []

        def fake_place(_hub, _spec):
            return "cluster" if hub.ws.state()["phase"] == "ablate" else "local"

        def fake_remote(_hub, _spec, tar, cmd, _prio):
            with tarfile.open(fileobj=io.BytesIO(tar), mode="r:gz") as tf:
                names = tf.getnames()
                seen_tars.append({
                    "solver": tf.extractfile("solver.py").read().decode(),
                    "has_extra": "extra.py" in names,
                    "has_art": any(n.endswith("/work/cand.txt") for n in names),
                })
            # Score the unpacked solver.py content directly.
            ns = {}
            exec(seen_tars[-1]["solver"], ns)
            score = float(ns["step"]())
            return {"exit": 0, "log": f"score {score}\n", "tail": f"score {score}\n", "stderr": "", "executor": "gpu0"}

        with unittest.mock.patch.object(board, "place", fake_place), \
                unittest.mock.patch.object(board, "run_remote", fake_remote):
            sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy"), "extra.py": "V = 1\n"})
        self.assertGreaterEqual(len(seen_tars), 4)
        self.assertTrue(any(t["has_extra"] and t["has_art"] and "fancy" in t["solver"] for t in seen_tars))
        self.assertTrue(any(not t["has_extra"] and "fancy" in t["solver"] for t in seen_tars))
        champ = hub.ws.state()["champion"]
        self.assertEqual(champ["unpruned_commit"], sub_sha)
        self.assertEqual(sh(hub.root, "show", "refs/heads/ham/champion:solver.py") + "\n", solver(step=1))
        self.assertNotIn("extra.py", sh(hub.root, "ls-tree", "-r", "--name-only", "refs/heads/ham/champion").splitlines())

        # GitHub Actions cannot evaluate a scratch worktree: raise NoVerdict rather than scoring hub.root.
        with unittest.mock.patch.object(board, "place", return_value="github"):
            with self.assertRaises(gate.NoVerdict):
                hub.offload_eval("python3 score.py base.txt", "base.txt", root=self.base / "other")

    def test_hub_score_checkpoints_and_retries_noverdict(self):
        hub = self.make_hub(ablation='enabled = true\nsurface = "repo"')
        real, calls = gate.run_eval, []

        def flaky(there, art, cmd=None):
            if "/.hamstercule/wt/ablate-" in str(there.root):
                calls.append(there.root)
                if len(calls) == 2:
                    raise gate.NoVerdict("executor vanished")
            return real(there, art, cmd)

        with unittest.mock.patch.object(gate, "run_eval", flaky):
            sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy")}, stop_on_ablate_wait=True)
        st = hub.ws.state()
        self.assertEqual((st["phase"], st["gates_due"]), ("ablate", True))
        self.assertEqual(len(hub.ws.read_json(hub.ws.p("rounds", "R001", "ablation.json"))["trials"]), 1)
        self.assertEqual(len(self.events("score_infra")), 1)
        self.assertEqual(self.worktree_count(), 1)
        # Backoff skips immediate retry.
        self.assertFalse(hub.score(self.clock + 1))
        # After backoff, Hub.score resumes from checkpoint without re-running trial 1.
        self.clock = int(hub.score_at) + 1
        self.assertTrue(hub.score(self.clock))
        hub.publish(push=False)
        champ = hub.ws.state()["champion"]
        self.assertEqual(champ["unpruned_commit"], sub_sha)
        self.assertEqual(sh(hub.root, "show", "refs/heads/ham/champion:solver.py") + "\n", solver(step=1))
        self.assertEqual(sh(hub.root, "show", f"{board.MAIN}:solver.py") + "\n", solver(step=1))
        self.assertEqual(len(self.events("ablated")), 1)
        self.assertEqual(self.events("ablated")[0]["evals"], 3)
        self.assertEqual(len([r for r in self.runs() if "/.hamstercule/wt/ablate-" in r]), 3)

    def test_disabled_ablation_preserves_repo_commits_refs_and_events(self):
        snapshots = []
        for ablation in ("", "enabled = false"):
            with self.subTest(ablation=ablation or "<omitted>"):
                hub = self.make_hub(ablation=ablation)
                sub_sha, _, _ = self.run_repo_round({"solver.py": solver(step=1, note="fancy")})
                st = hub.ws.state()
                champ = st["champion"]
                self.assertEqual(champ["commit"], sub_sha)
                self.assertNotIn("unpruned_commit", champ)
                self.assertFalse(hub.ws.p("rounds", "R001", "ablation.json").exists())
                for ref in ("refs/heads/ham/champion", board.MAIN):
                    self.assertEqual(sh(hub.root, "show", f"{ref}:solver.py") + "\n", solver(step=1, note="fancy"))
                ev_names = [e["event"] for e in self.events()]
                for name in ("ablated", "ablation_trial", "ablation_skipped", "ablation_undone"):
                    self.assertNotIn(name, ev_names)
                snapshots.append(ev_names)
        self.assertEqual(snapshots[0], snapshots[1])


if __name__ == "__main__":
    unittest.main()
