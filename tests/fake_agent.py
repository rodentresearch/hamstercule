#!/usr/bin/env python3
"""A scripted stand-in for an LLM agent, for tests. Reads a task's sidecar JSON and writes plausible outputs.

Usable as a function (`act`) or as a fake `claude` executable: `fake_agent.py -p "Read <prompt>.md and …"`.
Behaviour is steered by a scenario JSON file named in $FAKE_SCENARIO (see tests for the keys).
"""
import json
import os
import re
import sys
from pathlib import Path

FILLER = "This is filler text standing in for what a real agent would write after doing the work. " * 4


def jdump(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, indent=1))


def act(sidecar, scenario=None):
    sc = scenario or {}
    t = json.loads(Path(sidecar).read_text())
    tid, role, ctx = t["id"], t["role"], t["ctx"]
    ws = Path(sidecar).resolve().parent.parent
    root = ws.parent
    out = {k: str(root / v) for k, v in t["outputs"].items()}   # descriptors carry repo-relative paths
    if isinstance(ctx.get("slot"), dict):
        ctx["slot"] = {**ctx["slot"], "dir": str(root / ctx["slot"]["dir"]), "work": str(root / ctx["slot"]["work"])}
    st = json.loads((ws / "state.json").read_text())
    R = tid.split(".")[0]
    key = lambda slot: f"{R}.{slot}"
    if tid in sc.get("skip", []):
        return
    if tid in sc.get("malformed_once", []) and t["attempt"] == 1:
        for p in out.values():
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_text("{not json")
        return

    if role in ("reviewer", "writer"):
        Path(out["report"]).parent.mkdir(parents=True, exist_ok=True)
        Path(out["report"]).write_text(f"# {tid}\n\n{FILLER}\n\n## Candidate directions\n\n- move x toward the target\n")

    elif role == "planner":
        dirs = json.loads((ws / "directions.json").read_text())
        plan = {"rationale": "allocation follows the record", "directions": [], "slots": [], "literature": []}
        if not dirs:
            plan["directions"] = [
                {"id": "D1", "title": "descend", "claim": "moving x toward the target raises the score", "source": "L001"},
                {"id": "D3", "title": "descend faster", "claim": "a longer step raises the score more", "source": "L001"},
                {"id": "D2", "title": "random", "claim": "random x beats the champion", "source": "L002"}]
            plan["slots"] = [{"direction": "D1"}, {"direction": "D3", "note": "second line"}, {"direction": "D2"}]
        else:
            live, n = [d for d, v in dirs.items() if v["status"] == "open"], sc.get("slots", 2)
            while len(live) < n:            # a direction of its own for every slot
                new = f"D{len(dirs) + len(plan['directions']) + 1}"
                plan["directions"].append({"id": new, "title": f"line {new}", "claim": f"line {new} raises the score", "source": "L001"})
                live.append(new)
            plan["slots"] = [{"direction": live[i]} for i in range(n)]
            plan["standing"] = sc.get("standing", {}).get(R) or {"add": [
                {"role": "prover", "text": f"Quote the output of ham score verbatim (since {R}).", "evidence": [R]},
                {"role": "verifier", "text": f"Re-run the evaluator yourself before reading the draft's numbers ({R}).",
                 "evidence": [R]}]}
        if st.get("lit_due") and not sc.get("ignore_stall"):
            plan["literature"] = [{"question": "why has the score stopped improving?", "why": "stalled"}]
        plan.update(sc.get("plan", {}).get(R, {}))
        jdump(out["plan"], plan)

    elif role == "prover":
        slot = ctx["slot"]
        how = sc.get("prover", {}).get(key(slot["slot"]), "good")
        Path(out["draft"]).write_text(f"# {slot['slot']} draft\n\n{FILLER}\n\n" + "".join(f"## {s}\n\n(scripted)\n\n" for s in (
            "Claim addressed", "Method", "Results", "Claims", "Candidate", "What did not work", "Open issues and next steps")))
        if key(slot["slot"]) in sc.get("lessons", {}):          # what this prover leaves for later ones
            jdump(Path(out["draft"]).with_name("lessons.json"), sc["lessons"][key(slot["slot"])])
        label = sc.get("approach", {}).get(key(slot["slot"]), f"family{R}{slot['slot']}: variant{R}{slot['slot']}")
        claim = {"status": "complete", "method": f"scripted prover ({how})", "summary": f"{how} attempt",
                 "approach": label, "considered": [label, "random restarts: 20%", "exact search: 10%"],
                 **({"differs": sc["differs"][key(slot["slot"])]} if key(slot["slot"]) in sc.get("differs", {}) else {}),
                 "claims": [{"id": "C1", "statement": "stepping x halfway to the target raises the score",
                             "evidence": "evidence/run.log", "repro": "python3 score.py x.json"}],
                 "candidate": None, "proposed_directions": [{"title": "finer step", "claim": "a smaller step also helps"}]}
        if how == "in_progress":
            claim.update(status="in_progress", resume="job 42 running; output will be in work/out.json", claims=[])
        elif how == "negative":
            claim["claims"] = [{"id": "C1", "statement": "random x never beat the champion in 100 draws",
                                "evidence": "evidence/random.log", "repro": "python3 rand.py"}]
        else:
            target = json.loads((root / "target.json").read_text())
            champ = st.get("champion") or {}
            src = champ.get("stored") or champ.get("artifact")
            base = slot.get("base")             # a slot that starts elsewhere than the champion builds on that
            if base and base != champ.get("source"):
                r0, p0 = base.split("/")
                src = json.loads((ws / "rounds" / r0 / p0 / "claim.json").read_text())["candidate"]["artifact"]
            x = json.loads(Path(src if os.path.isabs(src) else root / src).read_text())["x"] if src else [0.0] * len(target)
            frac = {"good": 0.5, "better": 0.9, "regress": -0.5}.get(how, 0.5)
            x = [a + frac * (b - a) for a, b in zip(x, target)]
            art = Path(slot["work"]) / "x.json"
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text("garbage" if how == "invalid" else json.dumps({"x": x}))
            real = -sum((a - b) ** 2 for a, b in zip(x, target))
            claim["candidate"] = {"artifact": os.path.relpath(art, root), "claimed_score": real + (10 if how == "liar" else 0),
                                  "repro": "python3 step.py"}
        jdump(out["claim"], claim)
        for name, text in sc.get("code", {}).get(key(slot["slot"]), {}).items():    # a prover that changes the project
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)

    elif role == "verifier":
        slot = ctx["slot"]
        d = Path(slot["dir"])
        how = sc.get("verifier", {}).get(key(slot["slot"]), "honest")
        claim = json.loads((d / "claim.json").read_text())
        g = json.loads((d / "gate.json").read_text()) if (d / "gate.json").exists() else None
        cand = claim.get("candidate")
        neg = "negative" in claim["method"]
        good = how == "sloppy" or (how == "honest" and (cand is None or (g and g["ok"] and abs(g["score"] - cand["claimed_score"]) < 1e-9)))
        v = {"verdict": "accept" if good else "reject", "summary": f"{how} verifier", "reading": "yes: it is the claim",
             "checks": [{"what": "re-ran the evaluator", "how": "ham score", "result": "pass" if good else "fail"}],
             "tried": [{"input": "x one step further from the target", "expected": "a lower score", "got": "a lower score"}],
             "objections": [] if good else [{"severity": "fatal", "target": "candidate",
                                             "text": "claimed score does not match what the evaluator reports"}],
             "confirmed": [{"claim": c["id"], "statement": f"In {R}/{slot['slot']} it was verified that {c['statement']}",
                            "kind": "dead_end" if neg else "result", "conditions": "toy quadratic objective, three coordinates",
                            "evidence": "re-ran it", **({"basis": sc["basis"]} if sc.get("basis") else {}),
                            **({"excludes": [slot["direction"]]} if neg else {}), **sc.get("confirm_extra", {})}
                           for c in claim["claims"]] if how != "reject" else [],
             "refuted": []}
        jdump(out["verdict"], v)

    elif role == "final_auditor":
        verdicts = sc.get("final_audit", ["accept"])
        v = verdicts[min(ctx["n"], len(verdicts)) - 1]
        jdump(out["audit"], {"verdict": v, "errors": [] if v == "accept" else [{"where": "Result", "text": "score misquoted"}]})

    elif role == "worker":
        # scenario: {"worker": {"T001": {...} or [{... attempt 1}, {... attempt 2}]}} with keys write / append / remove
        # (and lessons: what it writes to lessons.json)
        plan = sc.get("worker", {}).get(ctx["item"], {"write": {f"notes/{ctx['item']}.txt": f"done by {tid}\n"}})
        if isinstance(plan, list):
            plan = plan[min(t["attempt"], len(plan)) - 1]
        if ctx["kind"] == "do":
            for path, text in plan.get("write", {}).items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
            for path, text in plan.get("append", {}).items():
                with open(root / path, "a") as f:
                    f.write(text)
            for path in plan.get("remove", []):
                (root / path).unlink()
        Path(out["report"]).parent.mkdir(parents=True, exist_ok=True)
        stage = (ctx.get("loop") or {}).get("stage")
        heads = {"research": ("Short answer", "Prior art", "Approaches compared", "Recommendation", "Sources"),
                 "test": ("Results", "Verdict", "What to change")}.get(stage, ("What changed", "How it was checked"))
        Path(out["report"]).write_text(f"# {tid}\n\n" + "\n\n".join(
            f"## {h}\n\n" + ("works" if h == "Verdict" else FILLER if i == 0 else "scripted")
            for i, h in enumerate(heads)) + "\n")
        if plan.get("lessons") is not None:                     # what this worker leaves for later ones
            jdump(Path(out["report"]).with_name("lessons.json"), plan["lessons"])
        for name, text in plan.get("files", {}).items():       # what the report relies on, handed in with it
            f = Path(out["report"]).parent / "files" / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)

    elif role == "steward":
        lib = sorted((ws / "library").glob("K*.json"))
        todo = [e for e in (json.loads(f.read_text()) for f in lib) if e["status"] == "open" and e["kind"] in ("idea", "problem")]
        plan = sc.get("steward") or {"tasks": [{"title": f"work on: {e['title']}", "body": e["summary"], "kind": "research",
                                                "source": e["id"]} for e in todo], "notes": "one task per open entry"}
        jdump(out["plan"], plan)

    elif role == "intake":
        jdump(out["intake"], sc.get("intake") or {
            "overview": "# The project\n\n" + FILLER * 2,
            "library": [{"kind": "problem", "title": "add() has no tests for negative numbers",
                         "summary": "calc.py:1 add() is only tested on positives (tests/test_calc.py)"},
                        {"kind": "idea", "title": "a mul() beside add()", "summary": "README asks for multiplication next"}],
            "tasks": [{"title": "Test add() on negative numbers", "kind": "do", "check": next(iter(t["ctx"].get("checks", [])), None),
                       "body": "tests/test_calc.py covers add() for negative and mixed-sign operands, and passes.", "source": 0},
                      {"title": "Add mul(a, b)", "kind": "do", "after": [0], "source": 1,
                       "body": "calc.mul(a, b) returns a * b; tests/test_calc.py covers it; README mentions it."}],
            "notes": "scripted"})

    elif role == "brainstormer":        # an R&D loop's stages, scripted: one track that adds mul(), then stop
        jdump(out["brainstorm"], sc.get("brainstorm") or {
            "overview": "One track: the multiplication the README asks for.", "notes": "scripted",
            "tracks": [{"key": "mul", "title": "mul(a, b)", "question": "How should calc multiply?",
                        "why": "the README asks for it", "builds_on": [], "search_hints": [], "scope": ["calc.py"]}]})

    elif role == "architect":
        jdump(out["blueprint"], sc.get("blueprint") or {
            "approach": "Add mul(a, b) beside add().",
            "tasks": [{"title": "Add mul(a, b)", "kind": "do", "scope": ["calc.py"],
                       "body": "calc.mul(a, b) returns a * b, beside add() in calc.py."}],
            "test": {"what": "mul()", "how": "call it", "success": "mul(2, 3) == 6"}, "checks": []})

    elif role == "analyst":
        prompt = Path(sidecar).with_suffix(".md").read_text()
        jdump(out["feedback"], sc.get("feedback") or {
            "summary": "The track worked.", "lessons": [], "next": [], "continue": False, "why": "scripted: one loop",
            "tracks": {k: {"verdict": "works", "evidence": "it landed", "keep": "all", "drop": "nothing"}
                       for k in dict.fromkeys(re.findall(r"### Track `([^`]+)`", prompt))}})

    elif role == "orchestrator":
        jdump(out["decision"], sc.get("orchestrator") or {
            "action": "answer", "text": "Go ahead: keep add() as it is and add mul(a, b) beside it, tested in check.py."})

    elif role == "scout":
        jdump(out["finds"], sc.get("scout") or {"finds": [], "searched": [{"command": "rsrc hn search x", "items": 0}],
                                                "notes": "nothing new"})

    elif role == "board_reviewer":
        verdicts = sc.get("reviewer", {}).get(ctx["item"], "accept")
        if isinstance(verdicts, list):
            verdicts = verdicts[min(t["attempt"], len(verdicts)) - 1]
        ok = verdicts == "accept"
        jdump(out["verdict"], {
            "verdict": "accept" if ok else "reject", "summary": "scripted review",
            "checks": [{"what": "read the diff and ran the check", "result": "pass" if ok else "fail"}],
            "tried": [{"input": "add(-2, 3)", "expected": "1", "got": "1"}] if ok and ctx["kind"] == "do" else [],
            "objections": [] if ok else [{"severity": "major", "text": f"{verdicts}"}], "confirmed": [], "refuted": []})


if __name__ == "__main__":
    if "--input-format" in sys.argv:            # streaming, as a node runs Claude Code: the prompt comes on stdin
        first = json.loads(sys.stdin.readline())
        prompt = first["message"]["content"]
        sid = sys.argv[sys.argv.index("--session-id") + 1] if "--session-id" in sys.argv else "resumed"
        print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
        hit = re.search(r"Read (/[^\n]+?\.md) and follow", prompt) or re.search(r"also in `([^`]+?\.md)`", prompt)
        scen = os.environ.get("FAKE_SCENARIO")
        act(hit.group(1)[:-3] + ".json", json.loads(Path(scen).read_text()) if scen else None)
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok",
                          "session_id": sid}), flush=True)
        sys.stdin.read()                        # it exits once its input is closed, as Claude Code does
        sys.exit(0)
    prompt = sys.argv[sys.argv.index("-p") + 1]
    hit = re.search(r"Read (/[^\n]+?\.md) and follow", prompt) or re.search(r"also in `([^`]+?\.md)`", prompt)
    md = hit.group(1)
    scen = os.environ.get("FAKE_SCENARIO")
    act(md[:-3] + ".json", json.loads(Path(scen).read_text()) if scen else None)
    print(json.dumps({"type": "result", "is_error": False, "result": "ok"}))
