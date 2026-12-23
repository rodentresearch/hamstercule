"""Repeating R&D tracks, advanced by the board without running work on the hub."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import board, library, messages
from . import standing as newcomers
from .ws import HamError

ROLES = {"brainstorm": "brainstormer", "blueprint": "architect", "feedback": "analyst"}


def limit(ws, st, name) -> int:
    """One of [loop]'s numbers (tracks, max_loops, max_build) for this run: `ham loop start --tracks K
    --max-loops N` keeps its own in the loop's state (`limits`), over the config's."""
    got = ((st.get("loop") or {}).get("limits") or {}).get(name)
    return int(got) if got else int(ws.cfg["loop"][name])


def live(st) -> bool:
    """Is an R&D loop posting its stages: started, not done, not stopped?"""
    p = st.get("loop")
    return p is not None and p.get("phase") != "done" and not p.get("stopped")


def start(st, tracks=None, max_loops=None) -> dict:
    """Begin an R&D loop on this board: a stopped one goes on from where it was; otherwise a new loop at
    brainstorm, numbered after any the run had. `tracks` and `max_loops` override [loop] for this run."""
    p = st.get("loop")
    limits = {k: v for k, v in (("tracks", tracks), ("max_loops", max_loops)) if v}
    if p and p.get("phase") != "done":
        p.pop("stopped", None)
    else:
        history = (p or {}).get("history", [])
        p = st["loop"] = {"n": (p or {}).get("n", 0) + 1 if p else 1, "phase": "brainstorm", "history": history,
                          **({"limits": p["limits"]} if p and p.get("limits") else {})}
    if limits:
        p["limits"] = {**p.get("limits", {}), **limits}
    return p


def stop(st) -> bool:
    """Post no new stage of the loop; what is live finishes. False when there is no loop running."""
    if not live(st):
        return False
    st["loop"]["stopped"] = True
    return True


def feedback_path(ws, st) -> str | None:
    """The latest loop's feedback.md, relative to the repository, or None before any feedback is in."""
    for h in reversed((st.get("loop") or {}).get("history", [])):
        f = ws.p("loops", f"L{h['n']:03}", "feedback.md")
        if f.exists():
            return ws.rel(f)
    return None


def line(st) -> str:
    """The loop in one line, for `ham status`, the board's text and the status page."""
    p = st.get("loop")
    if not p:
        return ""
    phase = "stopped (live tasks finish; `ham loop start` goes on)" if p.get("stopped") and p.get("phase") != "done" \
        else p.get("phase", "brainstorm")
    tracks = p.get("tracks") or {}
    stages = ", ".join(f"{k} {tr.get('stage')}" for k, tr in tracks.items()) if p.get("phase") == "tracks" else ""
    return f"R&D loop {p.get('n', 1)}: {phase}" + (f" ({stages})" if stages else "")


def read_output(ws, item_id, name):
    path = ws.p("board", item_id, name)
    try:
        return path.read_text()
    except OSError:
        return "(no output)"


def output(ws, t, kind):
    path = t.outputs[kind]
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        return {}, [f"{ws.rel(path)}: {e}"]
    if not isinstance(data, dict):
        return {}, [f"{kind}.json must be an object"]
    return data, []


def required_text(data, keys, prefix=""):
    return [f"{prefix}{k}: non-empty text required" for k in keys
            if not isinstance(data.get(k), str) or not data[k].strip()]


def check_brainstorm(ws, st, t):
    data, errs = output(ws, t, "brainstorm")
    if errs:
        return errs
    errs += required_text(data, ("overview",))
    tracks = data.get("tracks")
    cap = limit(ws, st, "tracks")
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= cap:
        return errs + [f"tracks: between 1 and {cap} tracks required"]
    keys, scopes = set(), []
    for i, track in enumerate(tracks):
        w = f"tracks[{i}]."
        if not isinstance(track, dict):
            errs.append(w + "an object required")
            continue
        errs += required_text(track, ("key", "title", "question", "why"), w)
        key = track.get("key")
        if isinstance(key, str):
            if key in keys:
                errs.append(w + "key: duplicate key")
            keys.add(key)
        errs += board.strings(track, ("builds_on", "search_hints", "scope"), w)
        scope = track.get("scope")
        if not isinstance(scope, list) or not scope or not all(isinstance(s, str) and s.strip() for s in scope):
            errs.append(w + "scope: at least one file, folder or glob required")
        else:
            scope = board.norm_scope(scope)
            if not scope:
                errs.append(w + "scope: paths within the repository required")
            if any(board.overlaps(scope, old) for old in scopes):
                errs.append(w + "scope: overlaps another track")
            scopes.append(scope)
    return errs


def check_blueprint(ws, st, t):
    data, errs = output(ws, t, "blueprint")
    if errs:
        return errs
    errs += required_text(data, ("approach",))
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return errs + ["tasks: a list required"]
    if len(tasks) > limit(ws, st, "max_build"):
        errs.append(f"tasks: at most {limit(ws, st, 'max_build')} tasks")
    for i, x in enumerate(tasks):
        w = f"tasks[{i}]."
        if not isinstance(x, dict):
            errs.append(w + "an object required")
            continue
        errs += required_text(x, ("title",), w)
        errs += board.proposal(ws.cfg["board"], st, x, w)
        after = x.get("after", [])
        if not isinstance(after, list) or not all(type(a) is int and 0 <= a < i for a in after):
            errs.append(w + "after: indexes of earlier tasks in this list")
        # Links that replace other board items would make a track's ownership ambiguous.
        if x.get("supersedes") or x.get("duplicates"):
            errs.append(w + "use after indexes, not supersedes or duplicates")
    test = data.get("test")
    if not isinstance(test, dict):
        errs.append("test: an object with what, how and success required")
    else:
        errs += required_text(test, ("what", "how", "success"), "test.")
        errs += board.shape({"compute": test.get("compute")}, "test.")
    errs += board.shape({"compute": data.get("compute")}, "")
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        errs.append("checks: a list of {name, cmd}")
    else:
        for i, check in enumerate(checks):
            errs += (required_text(check, ("name", "cmd"), f"checks[{i}].") if isinstance(check, dict)
                     else [f"checks[{i}]: an object required"])
    return errs


def feedback_text(n, data):
    lines = [f"# Loop {n} feedback", data["summary"]]
    for key, track in data["tracks"].items():
        lines += [f"## {key}"]
        lines += [f"{k.capitalize()}: " + (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                  for k, v in track.items()]
    for key in ("lessons", "next"):
        lines += [f"## {key.capitalize()}", json.dumps(data.get(key, []), ensure_ascii=False, indent=2)]
    lines += [f"Continue: {str(data['continue']).lower()}", data["why"]]
    return "\n\n".join(lines) + "\n"


def check_feedback(ws, st, t):
    data, errs = output(ws, t, "feedback")
    if errs:
        return errs
    errs += required_text(data, ("summary", "why"))
    if type(data.get("continue")) is not bool:
        errs.append("continue: true or false required")
    loop = st.get("loop") or {}
    loop_n = (getattr(t, "ctx", None) or {}).get("loop", {}).get("n") or loop.get("n") or 1
    expected_tracks = set(loop.get("tracks") or {}) if loop.get("n") == loop_n else None
    tracks = data.get("tracks")
    if not isinstance(tracks, dict) or (expected_tracks is not None and set(tracks) != expected_tracks) or not tracks:
        errs.append("tracks: a verdict for every track in this loop required")
    else:
        for key, track in tracks.items():
            if not isinstance(track, dict):
                errs.append(f"tracks.{key}: an object required")
            else:
                errs += required_text(track, ("verdict",), f"tracks.{key}.")
                for field in ("evidence", "keep", "drop"):
                    if not isinstance(track.get(field), (str, list)):
                        errs.append(f"tracks.{key}.{field}: text or a list required")
    for key in ("lessons", "next"):
        if not isinstance(data.get(key, []), list):
            errs.append(f"{key}: a list required")
    # Leave room for the goal beside the full feedback in the next brainstorm's board body.
    if not errs and len(feedback_text(loop_n, data)) > 16000:
        errs.append("feedback: at most 16000 characters; name files for additional evidence")
    return errs


CHECKERS = {"brainstorm": check_brainstorm, "blueprint": check_blueprint, "feedback": check_feedback}


def apply(ws, st, item_id, item, rec, t, now):
    """Accept structured output; loops() consumes each settled stage once on its next pass."""
    kind = t.ctx["kind"]
    if kind == "feedback" and not item.get("finding"):
        data = ws.read_json(t.outputs[kind])
        n = t.ctx["loop"]["n"]
        text = feedback_text(n, data)
        path = ws.p("loops", f"L{n:03}", "feedback.md")
        ws.write_text(path, text)
        team = ws.team() or {}
        entry = library.share(ws, "finding", f"Loop {n} feedback", text=text, summary=data["summary"][:600],
                              tags=["loop", "feedback"], links=[item_id], by=rec["node"],
                              owner=messages.owner(team, rec["node"]), now=now,
                              origin=library.origin(ws, team, rec["node"], t.id))
        item.update(finding=entry["id"], feedback=ws.rel(path))
    item.update(state="completed", done=now, by=rec["node"])
    ws.event("task_completed", task=item_id, by=rec["node"])


STAGES = ("brainstorm", "research", "blueprint", "test", "feedback")


def section(text, name):
    """The body of a report's `## <name>` section (any heading level, any case), or ""."""
    m = re.search(r"^#{1,6}\s+" + re.escape(name) + r"[^\n]*\n(.*?)(?=^#{1,6}\s|\Z)", text,
                  re.IGNORECASE | re.MULTILINE | re.DOTALL)
    return m[1].strip() if m else ""


def capped(text, cap, path=None):
    """Text cut to `cap` characters; a cut says so, and where the rest is."""
    text = text.strip()
    if len(text) <= cap:
        return text
    return text[:cap].rstrip() + f"\n[... cut at {cap} characters" + (f"; the whole is in `{path}`]" if path else "]")


def check_tail(ws, item_id):
    """The last 600 characters of the latest check output an item has, or ""."""
    files = sorted(ws.p("board", item_id).glob("check.*.json"),
                   key=lambda f: int(f.stem.split(".")[1]) if f.stem.split(".")[1].isdigit() else 0)
    res = ws.read_json(files[-1], {}) if files else {}
    return " ".join(str((res or {}).get("tail") or "").split())[-600:]


def loop_body(ws, st, stage, track=None):
    """What one stage is handed, inline: the earlier stages' outputs it needs, each capped, and the paths of the
    whole files. How to do the stage is the prompt's (`prompts/loop_<stage>.md`); this is only the material."""
    p = st["loop"]
    parts = [f"R&D loop {p['n']}, stage: {stage}" + (f", track `{track['idea']['key']}`" if track else "") + "."]
    rel = lambda item_id, name: ws.rel(ws.p("board", item_id, name))

    def idea(tr):
        x = tr["idea"]
        lines = [f"Track `{x.get('key')}`: {x.get('title', '')}", f"Question: {x.get('question', '')}",
                 f"Why: {x.get('why', '')}"]
        for k in ("builds_on", "search_hints", "scope"):
            if x.get(k):
                lines.append(f"{k.replace('_', ' ').capitalize()}: " + ", ".join(map(str, x[k])))
        return capped("\n".join(lines), 3000)

    if stage == "brainstorm":
        try:
            goal = ws.p("problem.md").read_text()
        except OSError:
            goal = "(no problem.md)"
        parts.append(f"### Goal ({ws.rel(ws.p('problem.md'))})\n\n" + capped(goal, 2000, ws.rel(ws.p("problem.md"))))
        old = [ws.p("loops", f"L{h['n']:03}", "feedback.md") for h in p["history"]]
        old = [f for f in old if f.exists()]
        if not old:     # loop 1: an adopted project's intake overview, when there is one
            for item_id, x in st["items"].items():
                if x["state"] == "completed" and (board.descriptor(ws, item_id) or {}).get("kind") == "intake":
                    overview = str((ws.read_json(ws.p("board", item_id, "intake.json"), {}) or {}).get("overview") or "")
                    if overview.strip():
                        parts.append(f"### Project overview, from intake ({rel(item_id, 'intake.json')})\n\n"
                                     + capped(overview, 4000, rel(item_id, "intake.json")))
            parts.append("This is the first loop: there is no earlier feedback.")
        else:
            if len(old) > 1:
                parts.append("### Earlier loops' feedback, by path\n\n"
                             + "\n".join(f"- `{ws.rel(f)}`" for f in old[:-1]))
            # In full: check_feedback keeps it under 16000 characters so that it fits here beside the goal.
            parts.append(f"### The previous loop's feedback, in full ({ws.rel(old[-1])})\n\n" + old[-1].read_text().strip())
    elif stage == "research":
        bs = ws.read_json(ws.p("board", p["brainstorm"], "brainstorm.json"), {}) or {}
        parts.append(idea(track))
        parts.append(f"### The brainstorm's overview ({rel(p['brainstorm'], 'brainstorm.json')})\n\n"
                     + capped(str(bs.get("overview") or "(none)"), 3000, rel(p["brainstorm"], "brainstorm.json")))
        others = [f"- `{k}`: {tr['idea'].get('title', '')}" for k, tr in p["tracks"].items() if tr is not track]
        if others:
            parts.append("### The other tracks of this loop (researched by others)\n\n" + "\n".join(others))
    elif stage == "blueprint":
        path = rel(track["research"], "report.md")
        report = read_output(ws, track["research"], "report.md")
        parts.append(idea(track))
        for name in ("Short answer", "Recommendation"):
            parts.append(f"### Research: {name} (from `{path}`)\n\n"
                         + capped(section(report, name) or "(the report has no such section)", 4000, path))
        parts.append(f"The whole research report, with the approaches compared and the sources: `{path}`.")
    elif stage == "test":
        bp = ws.read_json(ws.p("board", track["blueprint"], "blueprint.json"), {}) or {}
        path = rel(track["blueprint"], "blueprint.json")
        parts.append(idea(track))
        parts.append(f"### Approach (from `{path}`)\n\n" + capped(str(bp.get("approach") or "(none)"), 1500, path))
        parts.append(f"### The test to run (from `{path}`)\n\n"
                     + capped(json.dumps(bp.get("test") or {}, ensure_ascii=False, indent=2), 3000, path))
        builds = []
        for tid in track["builds"]:
            item, d = st["items"][tid], board.descriptor(ws, tid) or {}
            check = item.get("check") or {}
            line = (f"- {tid} \"{d.get('title', '')}\": {item['state']}; landed commit: {item.get('landed') or 'none'}; "
                    f"check: " + (f"{check.get('name')} " + ("passed" if check.get("ok") else
                                  "failed" if check.get("ok") is False else "not run") if check else "none"))
            tail = check_tail(ws, tid)
            builds.append(line + (f"\n  last check output: {tail}" if tail else ""))
        parts.append("### The track's build tasks\n\n" + ("\n".join(builds) or "(the blueprint planned none)"))
    elif stage == "feedback":
        cap = max(300, 12000 // max(1, len(p["tracks"])) // 4)
        for key, tr in p["tracks"].items():
            bp = ws.read_json(ws.p("board", tr["blueprint"], "blueprint.json"), {}) or {} if tr["blueprint"] else {}
            lines = [f"### Track `{key}`: {tr['idea'].get('title', '')}",
                     f"Question: {capped(str(tr['idea'].get('question', '')), cap)}",
                     "Approach" + (f" (`{rel(tr['blueprint'], 'blueprint.json')}`)" if tr["blueprint"] else "") + ": "
                     + capped(str(bp.get("approach") or "(no blueprint)"), cap)]
            test = tr["test"] and st["items"][tr["test"]]
            if not test or test["state"] != "completed":
                lines.append(f"Test: {test['state'] if test else 'never posted'}; it has no results.")
            else:
                path = rel(tr["test"], "report.md")
                report = read_output(ws, tr["test"], "report.md")
                for name in ("Results", "Verdict", "What to change"):
                    lines.append(f"{name} (from `{path}`):\n" + capped(section(report, name) or "(none)", cap, path))
            builds = [st["items"][tid]["state"] for tid in tr["builds"]]
            lines.append(f"Builds: {len(builds)} planned, {builds.count('completed')} landed.")
            parts.append("\n\n".join(lines))
    return "\n\n".join(parts)[:board.MAX_TEXT]


def loops(ws, st, now):
    """Post only missing stages; tracks advance independently, and settled builds never block testing. A stage or a
    build that was split or replaced (an orchestrator's decision, a proposal) goes on as what stands for it now: the
    track waits for that, and the stages after it read that."""
    p = st.get("loop")
    if p is None or not live(st):
        return
    for key, value in {"n": 1, "phase": "brainstorm", "tracks": {}, "brainstorm": None,
                       "feedback": None, "history": []}.items():
        p.setdefault(key, value)
    if p["phase"] == "intake":
        intake = [x for i, x in st["items"].items() if (board.descriptor(ws, i) or {}).get("kind") == "intake"]
        if any(x["state"] not in board.SETTLED for x in intake) or not intake and board.intake_due(ws, st):
            return
        p["phase"] = "brainstorm"

    def settled(tid):
        return bool(tid) and st["items"][tid]["state"] in board.SETTLED

    def absorb(tid):
        st["items"][tid]["absorbed"] = True

    def data(tid, name):
        if st["items"][tid]["state"] != "completed":
            return {}
        return ws.read_json(ws.p("board", tid, name + ".json")) or {}

    def post(stage, key=None, compute=None):
        tr = p["tracks"].get(key)
        kind = stage if stage in ROLES else "research"
        tid = board.post(ws, st, f"Loop {p['n']} {key + ': ' if key else ''}{stage}"[:board.MAX_TITLE],
                         loop_body(ws, st, stage, tr), kind, by="hub", now=now, compute=compute)
        tag(tid, stage, key)
        return tid

    def tag(tid, stage, key):
        d = board.descriptor(ws, tid)
        d["loop"] = {"n": p["n"], "track": key, "stage": stage}
        ws.write_json(ws.p("board", f"{tid}.json"), d)
        st["items"][tid]["auto"] = True

    def finish(reason):
        p["phase"] = "done"
        ws.event("loop_done", n=p["n"], reason=reason, history=p["history"])

    if p["phase"] == "brainstorm":
        if not p["brainstorm"]:
            p["brainstorm"] = post("brainstorm")
        if not settled(p["brainstorm"]):
            return
        ideas = data(p["brainstorm"], "brainstorm").get("tracks", [])
        absorb(p["brainstorm"])
        if not ideas:
            finish("brainstorm did not produce tracks")
            return
        p["tracks"] = {idea["key"]: {"idea": idea, "stage": "research", "research": None, "blueprint": None,
                                     "builds": [], "test": None, "verdict": None} for idea in ideas}
        p["phase"] = "tracks"
    if p["phase"] == "tracks":
        for key, tr in p["tracks"].items():
            for stage in ("research", "test"):          # the last part writes the report
                if tr[stage]:
                    tr[stage] = board.current(st, tr[stage])
            if not tr["research"]:
                tr["research"] = post("research", key)
            if not settled(tr["research"]):
                continue
            absorb(tr["research"])
            if not tr["blueprint"]:
                tr["blueprint"], tr["stage"] = post("blueprint", key), "blueprint"
            if not settled(tr["blueprint"]):
                continue
            bp = data(tr["blueprint"], "blueprint")
            if not st["items"][tr["blueprint"]].get("absorbed"):
                for x in bp.get("tasks", [])[len(tr["builds"]):]:
                    deps = [tr["builds"][a] for a in x.get("after", []) if isinstance(a, int) and 0 <= a < len(tr["builds"])]
                    try:
                        tid = board.proposed(ws, st, x, "hub", True, now, deps)
                    except HamError as e:
                        messages.append(ws, tr["blueprint"], "hub", "refused",
                                        f"could not post blueprint task {x.get('title', '')!r}: {e}", now)
                        continue
                    tag(tid, "build", key)
                    tr["builds"].append(tid)
                absorb(tr["blueprint"])
                tr["stage"] = "builds"
            if not tr["builds"] and st["items"][tr["blueprint"]].get("superseded_by"):
                tr["builds"] = [tr["blueprint"]]        # tasks in place of the plan: they are the track's builds
            tr["builds"] = [i for tid in tr["builds"] for i in board.standing(st, tid)]
            checks = {} if tr.get("checks_tried") else {c["name"]: c["cmd"] for c in bp.get("checks", [])
                                                        if c["name"] not in ws.cfg["board"]["checks"]}
            # Commands the hub runs, which no hold covers: not while a newcomer is behind the plan they come from.
            kept = bool(checks) and newcomers.behind_any(ws, st, tr["builds"])
            if not kept and any(st["items"][i].get("landed") for i in tr["builds"]):
                if checks:
                    p.setdefault("pending_checks", {}).update(checks)
                tr["checks_tried"] = True
            if not all(settled(tid) for tid in tr["builds"]):
                continue
            for tid in tr["builds"]:
                absorb(tid)
            if not tr["test"]:
                compute = bp.get("test", {}).get("compute") or bp.get("compute")
                tr["test"], tr["stage"] = post("test", key, compute), "test"
            if settled(tr["test"]):
                absorb(tr["test"])
                tr["stage"] = "done"
                if kept:
                    tr["checks_tried"] = True
                    messages.append(ws, tr["blueprint"], "hub", "note", f"The hub did not try the checks this blueprint "
                                    f"proposes ({len(checks)}): the track ended while a newcomer was behind its builds. "
                                    "The commands are in blueprint.json; the run's owner can put one under "
                                    "[board.checks] in config.toml.", now)
                tr["verdict"] = st["items"][tr["test"]]["state"]
                if tr["verdict"] == "completed":
                    tr["verdict"] = section(read_output(ws, tr["test"], "report.md"), "Verdict") or "(no verdict text)"
        if not all(settled(tr["test"]) for tr in p["tracks"].values()):
            return
        p["phase"] = "feedback"
    if p["phase"] == "feedback":
        if not p["feedback"]:
            p["feedback"] = post("feedback")
        if not settled(p["feedback"]):
            return
        fb = data(p["feedback"], "feedback")
        for key, verdict in fb.get("tracks", {}).items():
            p["tracks"][key]["verdict"] = verdict["verdict"]
        absorb(p["feedback"])
        p["history"].append({"n": p["n"], "feedback": p["feedback"],
                             "feedback_entry": st["items"][p["feedback"]].get("finding"),
                             "continue": fb.get("continue", False)})
        if fb.get("continue") and p["n"] < limit(ws, st, "max_loops"):
            p.update(n=p["n"] + 1, phase="brainstorm", tracks={}, brainstorm=None, feedback=None)
        else:
            finish("max_loops" if fb.get("continue") else "feedback stopped")
