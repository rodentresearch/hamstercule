"""Break one safeguard of the ablation at a time, in a copy of the tree: does the test that is there for it notice?

    python3 .hamstercule/board/T045/files/mutate.py SHARD SHARDS          # from the repository root

Each mutant is run against the tests named beside it only; exit 1 when one of them survives or no longer applies."""
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E, R = "hamstercule/engine.py", "hamstercule/render.py"
MUTANTS = [     # what is broken, the file, its text, what it becomes, words of the names of the tests that must fail
    ("the whole winner is not scored again first", E, "    if short > max(plan.keep_margin, plan.min_delta):", "    if False:", "compared_with_the_whole"),
    ("a better second score of the whole is not used", E, "    lift = t.score - before if short < -slack else 0.0", "    lift = 0.0", "compared_with_the_whole"),
    ("the old champion is not taken to do better too", E, "            plan.incumbent_score += lift", "            pass", "compared_with_the_whole"),
    ("later candidates have to beat a score taken alone", E, "else left - lift, ", "else left, ", "compared_with_the_whole"),
    ("the walk back stops at a former champion", E, '        if x and key(x) != st["champion"]["source"]:', '        if x and not x.get("champion"):', "repairs_a_rejected"),
    ("a reduced one that is behind the champion is let through", E, '    if not gate.better(score, (st.get("champion") or {}).get("score"), mode,', '    if False and not gate.better(score, (st.get("champion") or {}).get("score"), mode,', "what_a_candidate_is"),
    ("no control run of the old champion", E, '        return () in plan.trials or not sat and "{artifact}" in ev["cmd"] and any(', "        return True or any(", "does_not_read"),
    ("nor in mode satisfy", E, ' or not sat and "{artifact}" in', ' or "{artifact}" in', "mode_satisfy"),
    ("a retry cuts the change in another way", E, 'for whole in [every] if saved.get("by_file") else [large, every]:', "for whole in [large, every]:", "compared_by_line"),
    ("a removal is named as what it removed", E, 'f"the removal of {path}" if b.content is None else', 'f"{path}" if b.content is None else', "folder_loses"),
    ("the confirmed mean is not checked", E, '    if not plan.accepts(ablation.Trial("scored", left)):', "    if False:", "worse_when_confirmed"),
    ("no repeats to confirm", E, '    repeats = ev["confirm"] - 1 if cfg["confirm_pruned"] and not sat else 0', "    repeats = 0", "worse_when_confirmed"),
    ("a rounding counts as a loss", E, "    slack = 1e-9 * abs(before) ", "    slack = 0.0 ", "mean_of_equal"),
    ("the held-out verdict is ignored", E, '        if not heldout_confirms(ws, {"champion": champ}, res) or its.get("ok")', '        if False and its.get("ok")', "held_out_evaluator"),
    ("the held-out reference is not moved", E, "    if its.exists():\n        its.replace(now)", "    if False:\n        its.replace(now)", "held_out_evaluator"),
    ("trials are not saved", E, "        with ws.lock():\n            save()\n", "        with ws.lock():\n", "restart_does_not"),
    ("NoVerdict is taken for an answer", E, "    except gate.NoVerdict:\n        raise\n    except Exception as x:\n        out = {\"why\": f\"it could not be taken",
     "    except Exception as x:\n        out = {\"why\": f\"it could not be taken", "restart_does_not"),
    ("trials run under the lock", E, "        out = take_apart(ws, e, path)\n", "        with ws.lock():\n            out = take_apart(ws, e, path)\n", "does_not_move_the_score"),
    ("on when it is off", E, '    if (best and ws.cfg["ablation"]["enabled"]\n', "    if (best and True\n", "off_a_round"),
    ("emptied folders stay", E, "                    d.rmdir()", "                    break", "folder_loses"),
    ("the ledger's limit is ignored", E, 'facts[:cfg["max_ledger_entries"]]', "facts", "costs_score move_the_score each_enough folder_loses"),
    ("facts from trials that say nothing", E, '(a.get("blocks") or []) if a.get("sound") else []', 'a.get("blocks") or []', "does_not_read worse_when_confirmed"),
    ("a prover's own line in the ledger", E, 'return {"what": where, "text": messages.label(first, 60, code=True)}', 'return {"what": f"{where}: `{messages.label(first, 60, code=True)}`"}', "folder_loses"),
    ("file names as they are", E, 're.sub(r"[^\\w./+-]+", "_", b.path, flags=re.ASCII)[-80:]', "b.path", "folder_loses"),
    ("every untried block is listed", E, 'if chosen.classes[b.id] == "unablated_kept"][5:]}', 'if chosen.classes[b.id] == "unablated_kept"][99:]}', "gains_many"),
    ("no event for a win in commits", E, '        ws.event("ablation_skipped", source=key(e), why=out["why"])\n', "", "only_in_commits"),
    ("scratch is left behind", E, "            shutil.rmtree(at.parent, ignore_errors=True)\n", "            pass\n", "hangs_without"),
    ("eval_timeout is not used", E, '    if cfg["eval_timeout"]:', "    if False:", "hangs_without"),
    ("no limit on the time a comparison takes", E, "    except subprocess.TimeoutExpired:\n        return None\n", "    except subprocess.TimeoutExpired:\n        raise\n", "compared_by_line"),
    ("a restored file keeps its old time", E, "            at.chmod(mode)  ", "            at.chmod(mode); shutil.copystat(was, at)  ", "restored_file"),
    ("an old output passes for a new one", E, "    repeats = max(repeats, len(made) > 0)", "    repeats = max(repeats, 0)", "old_output"),
    ("a folder the run writes into is taken apart", E, '    if ws.abs(e["draft"]).resolve().is_relative_to(', "    if False and (", "run_itself_writes"),
    ("a block is said to stand in for others that does not", E, '            if cls == "coupled_kept" and not plan.accepts(t):', "            if False:", "below_what_it_wins"),
    ("no artifact is looked at after the trials", E, 'if e["slot"] not in seals or sealed(ws, e["artifact"]) == seals[e["slot"]]:', "if True:", "scored_is_held_back"),
    ("only the winner's artifact is", E, '    seals = {**saved["others"], best["slot"]:', '    seals = {best["slot"]:', "another_draft"),
    ("a part that changes a protected file is tried again", E, '            raise ValueError("protected files changed', '            raise gate.NoVerdict("protected files changed', "halts_the_run_once"),
    ("a copy is not compared with what was verified", E, "        if digests(dst) != self.now:", "        if False:", "is_held_back whatever_goes_wrong"),
    ("a repair is taken apart", E, '            if x["status"] == "rejected" and any(', "            if False and any(", "repairs_a_rejected"),
    ("a new champion or evaluator is not seen at the end", E, "    why = stale(ws, st, saved)\n", '    why = ""\n', "compared_with_changes"),
    ("a new champion or evaluator is not seen at the start", E, 'stale(ws, ws.state(), saved)\n', '""\n', "compared_with_changes"),
    ("a jump of the reduced one is let through", E, '    if surprise(ws, st, score) and not surprise(ws, st, e["gate_score"]):', "    if False:", "what_a_candidate_is"),
    ("a reduced combination need not beat both", E, "    if not all(gate.better(score, stands(x)[1], mode) for x in combined(", "    if False and not all(gate.better(score, stands(x)[1], mode) for x in combined(", "what_a_candidate_is"),
    ("the target may be given up", E, '    if gate.reached(e["gate_score"], target, mode) and not', "    if False and not", "below_what_it_wins"),
    ("it may fall behind another accepted attempt", E, "        if gate.better(stands(x)[1], score, mode) and not", "        if False and not", "below_what_it_wins"),
    ("eval.final_cmd scores the reduced one only", E, '        if e and cfg["final_cmd"] and sealed(', "        if False and sealed(", "last_evaluation"),
    ("the champion is not put back", E, '    if champ.get("source") == src and champ["artifact"] != e["artifact"]:', "    if False:", "last_evaluation"),
    ("the whole winner is promoted", R, 'return (a["artifact"], a["after"]) if a.get("adopted") else', 'return (a["artifact"], a["after"]) if False else', "does_not_move_the_score"),
    ("the dropped blocks are not named", R, 'for name, mine in (("Kept", kept), ("Dropped", gone)):', 'for name, mine in (("Kept", kept),):', "does_not_move_the_score"),
    ("the final prompts do not tell of it", R, '            if a.get("adopted") else "")', '            if False else "")', "last_evaluation below_what_it_wins held_out_evaluator does_not_move_the_score"),
]
NAMES = re.findall(r"    def (test_\w+)", Path("tests/test_ablation_engine.py").read_text())


def one(mutant):
    what, path, old, new, words = mutant
    tests = [n for n in NAMES if any(w in n for w in words.split())]
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("hamstercule", "tests"):
            shutil.copytree(d, Path(tmp, d), ignore=shutil.ignore_patterns("__pycache__"))
        f = Path(tmp, path)
        text = f.read_text()
        if text.count(old) != 1 or not tests:
            return False, f"{what}: NOT APPLIED ({text.count(old)} places, {len(tests)} tests)"
        f.write_text(text.replace(old, new))
        p = subprocess.run([sys.executable, "-m", "unittest", *(f"test_ablation_engine.Ablation.{n}" for n in tests)],
                           cwd=Path(tmp, "tests"), capture_output=True, text=True)
    failed = sorted(set(re.findall(r"^(?:FAIL|ERROR): (test_\w+)", p.stderr, re.M)))
    return bool(failed), f"{what}: " + ("noticed by " + ", ".join(failed) if failed else f"SURVIVED {' '.join(tests)}")


if __name__ == "__main__":
    with ThreadPoolExecutor(3) as pool:
        res = list(pool.map(one, MUTANTS[int(sys.argv[1])::int(sys.argv[2])]))
    print(*(said for _, said in res), f"{sum(ok for ok, _ in res)} of {len(res)} noticed", sep="\n")
    sys.exit(not all(ok for ok, _ in res))
