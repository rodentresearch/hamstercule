"""The round state machine.

`step()` is the whole control surface. It looks at the files the current phase's agents were asked to
write, re-issues the tasks whose output is missing or malformed, and once a phase is settled applies its
effects (gate, acceptance, record, ledger, standing instructions) and moves on. All state is on disk, so
a driver that crashes or loses its context resumes by calling `step()` again.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import functools
import hashlib
import inspect
import json
import os
import pickle
import random
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from . import audits, gate, gates, gitio, messages, render
from .islands import ImprovementBandit, IslandArchive, select_slot_plan
from .standing import ids_in, named_withheld     # `standing` is a run's standing instructions here
from .ws import WS, HamError, Workspace, fingerprint

ROUND_PHASES = ["survey", "plan", "literature", "prove", "verify", "ablate"]     # ablate: only with [ablation] enabled
FINAL_PHASES = ["rescore", "write", "final_audit"]
DRAFT_STATUSES = ("complete", "partial", "in_progress", "abandoned")
SEVERITIES = ("fatal", "major", "minor")
STANDING_ROLES = ("prover", "verifier")
OPEN_STATUSES = ("open", "parked")


def rid(n: int) -> str:
    return f"R{n:03d}"


key = render.key    # how an attempt is named everywhere: R002/P1
stands = render.stands      # its artifact and score, as reduced when it was


@dataclass
class Task:
    id: str
    role: str
    outputs: dict  # name -> Path the agent must write
    check: object  # (ws, st, task) -> list of problems; empty means the output is acceptable
    ctx: dict = field(default_factory=dict)

    def problems(self, ws, st) -> list:
        """What is wrong with this task's output. An agent can write anything, and a checker that trips over it
        (a list where a string was expected) has found a problem with the output, not a reason to stop."""
        try:
            return self.check(ws, st, self)
        except Exception as e:
            return [f"the output has the wrong shape ({type(e).__name__}: {e}); follow the format in the instructions"]


# --------------------------------------------------------------------------- validation helpers

def _load(path):
    try:
        return json.loads(Path(path).read_text()), []
    except OSError:
        return None, [f"missing file: {path}"]
    except ValueError as e:
        return None, [f"{path} is not valid JSON: {e}"]


def _req(obj, key, typ, errs, where="", choices=None, nonempty=True):
    v = obj.get(key) if isinstance(obj, dict) else None
    names = "/".join(t.__name__ for t in typ) if isinstance(typ, tuple) else typ.__name__
    if not isinstance(v, typ) or isinstance(v, bool) and typ is not bool:
        errs.append(f"{where}{key}: expected {names}")
        return None
    if choices and v not in choices:
        errs.append(f"{where}{key}: must be one of {', '.join(choices)}")
        return None
    if nonempty and isinstance(v, (str, list)) and not v:
        errs.append(f"{where}{key}: must not be empty")
    return v


def _list(obj, key, errs, where=""):
    v = obj.get(key, [])
    if not isinstance(v, list):
        errs.append(f"{where}{key}: expected a list")
        return []
    return v


def _objections(obj, errs, where=""):
    out = []
    for i, o in enumerate(_list(obj, "objections", errs, where)):
        w = f"{where}objections[{i}]."
        if not isinstance(o, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        _req(o, "severity", str, errs, w, SEVERITIES)
        _req(o, "text", str, errs, w)
        out.append(o)
    return out


def _verdict_consistency(verdict, objections, errs, where=""):
    serious = [o for o in objections if o.get("severity") in ("fatal", "major")]
    if verdict == "accept" and serious:
        errs.append(f"{where}verdict accept contradicts a fatal/major objection; reject, or downgrade the objection")
    if verdict == "reject" and not serious:
        errs.append(f"{where}verdict reject needs at least one fatal or major objection saying why")


def check_md(path, min_chars=200):
    try:
        text = Path(path).read_text()
    except OSError:
        return [f"missing file: {path}"]
    return [] if len(text.strip()) >= min_chars else [f"{path} is too short to be a real document"]


DRAFT_SECTIONS = ("Claim addressed", "Method", "Results", "Claims", "Candidate", "What did not work", "Open issues")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.M)


def sections(path, names) -> list:
    """The sections a report lacks, of those its template asks for: a Markdown heading that starts with the name,
    in any case. Missing headings are cheap to see and cheap to fix, and a reader looks for them by name."""
    try:
        heads = [h.strip().lower() for h in HEADING.findall(Path(path).read_text())]
    except OSError:
        return []                       # a missing file is reported by whoever checks that it exists
    gone = [n for n in names if not any(h.startswith(n.lower()) for h in heads)]
    return [f"{Path(path).name} has no section " + ", ".join(f'"## {n}"' for n in gone)
            + ": give it every section of the template in the instructions"] if gone else []


CITE = re.compile(r"\b(R\d{3,}/P\d+|[EKLT]\d{3,})\b")


def missing(ws, text, have=None) -> list:
    """The ids a text cites that this run does not have: attempts (R002/P1), ledger entries (E004), library
    entries (K007), literature reviews (L002) and board tasks (T007). Used only on fields whose format is an id,
    never on free prose, where E501 is as likely a lint code as a ledger entry. `have`: known_ids(ws), when the
    caller checks many texts and has read it once already."""
    found = list(dict.fromkeys(CITE.findall(str(text or ""))))
    if not found:
        return []
    have = known_ids(ws) if have is None else have
    return [x for x in found if x not in have]


def known_ids(ws) -> set:
    """Every id `missing` accepts: five files read, so read once per check, not once per field."""
    from . import board, library
    return ({key(e) for e in ws.record()} | {e["id"] for e in ws.ledger()} | {e["id"] for e in ws.literature()}
            | {e["id"] for e in library.entries(ws)} | set(board.load(ws)["items"]))


# --------------------------------------------------------------------------- per-role output checks

def check_report(ws, st, t):
    return check_md(t.outputs["report"])


def check_plan(ws, st, t):
    plan, errs = _load(t.outputs["plan"])
    if plan is None:
        return errs
    if not isinstance(plan, dict):
        return ["plan.json must be a JSON object"]
    dirs, have, waits = ws.directions(), known_ids(ws), named_withheld(ws)
    _req(plan, "rationale", str, errs)
    new_ids = set()
    for i, d in enumerate(_list(plan, "directions", errs)):
        w = f"directions[{i}]."
        if not isinstance(d, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        did = _req(d, "id", str, errs, w)
        _req(d, "title", str, errs, w)
        _req(d, "claim", str, errs, w)
        for k in ("source", "title", "claim"):      # a direction's code lands with the champion, which nothing holds
            for x in sorted(ids_in(d.get(k)) & waits):
                errs.append(f"{w}{k}: {x} is a newcomer's and waits for the run's owner to vouch for them; until then "
                            "make no direction of it")
        for x in missing(ws, _req(d, "source", str, errs, w), have | waits):
            errs.append(f"{w}source: {x} is not in this run; name a review, attempt, ledger or library entry it has")
        if did:
            if did in dirs or did in new_ids:
                errs.append(f"{w}id: {did} already exists; new directions need a fresh id")
            new_ids.add(did)
    for key, want in (("park", OPEN_STATUSES), ("reopen", ("parked",))):
        for i, x in enumerate(_list(plan, key, errs)):
            did = x.get("id") if isinstance(x, dict) else None
            if did not in dirs:
                errs.append(f"{key}[{i}].id: unknown direction {did!r}")
            elif dirs[did]["status"] not in want:
                errs.append(f"{key}[{i}].id: {did} is {dirs[did]['status']}; only the ledger can change that")
            if key == "park" and not (isinstance(x, dict) and isinstance(x.get("reason"), str) and x["reason"]):
                errs.append(f"park[{i}].reason: required")
    parked = {x.get("id") for x in plan.get("park", []) if isinstance(x, dict)} if isinstance(plan.get("park"), list) else set()
    reopened = {x.get("id") for x in plan.get("reopen", []) if isinstance(x, dict)} if isinstance(plan.get("reopen"), list) else set()
    for did in sorted(parked & reopened, key=str):
        errs.append(f"reopen: {did} is also under park in this plan; a direction is either parked or reopened")
    slots = _req(plan, "slots", list, errs) or []
    cap = ws.cfg["round"]["provers"]
    if len(slots) > cap:
        errs.append(f"slots: at most {cap} provers per round (round.provers)")
    for i, s in enumerate(slots):
        w = f"slots[{i}]."
        if not isinstance(s, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        did = _req(s, "direction", str, errs, w)
        if not did:
            continue
        if did in new_ids:
            continue
        if did not in dirs:
            errs.append(f"{w}direction: unknown direction {did!r}")
        elif did in parked:
            errs.append(f"{w}direction: {did} is parked by this same plan")
        elif dirs[did]["status"] == "excluded":
            errs.append(f"{w}direction: {did} is excluded by ledger entry {dirs[did].get('excluded_by')}; do not revisit it")
        elif dirs[did]["status"] == "parked" and did not in reopened:
            errs.append(f"{w}direction: {did} is parked; list it under reopen to assign it")
    done = ws.record()
    rec = {render.key(e): e for e in done}
    for i, s in enumerate(slots):
        src = s.get("from") if isinstance(s, dict) else None
        if src is not None and (src not in rec or rec[src]["status"] in ("accepted", "scored", "repeat")):
            errs.append(f"slots[{i}].from: names an unfinished or rejected attempt that this slot collects or repairs; "
                        "where the other slots start is the harness's to decide")
    named = [s.get("direction") for s in slots if isinstance(s, dict) and not s.get("from")]
    if islands_on(ws):          # `stage` has no say then: in one round some slots start afresh and others do not
        begin = starts(ws, st, [{}] * min(len(named), cap))
        fresh = [str(d) for d, b in zip(named, begin) if not b["base"]]
        for d in sorted({d for d in fresh if fresh.count(d) > 1}):
            errs.append(f"slots: {d} goes to more than one of the slots that start afresh this round, and each of those "
                        "takes a different direction; open another direction or assign fewer slots")
    elif stage(ws, st, done) == "spread" and len(set(named)) < len(named):
        errs.append("slots: the run is still spreading out, so every slot of this round takes a different direction; "
                    "open another direction or assign fewer slots")
    _standing(ws, plan.get("standing", {}), errs, have)
    build = _list(plan, "build", errs)
    if len(build) > 3:
        errs.append("build: at most 3 tasks for the board per round")
    for i, b in enumerate(build):
        w = f"build[{i}]."
        if not isinstance(b, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        _req(b, "title", str, errs, w)
        _req(b, "body", str, errs, w)
        if b.get("kind", "do") not in ("do", "research"):
            errs.append(f"{w}kind: do (a change to the project) or research (a written answer)")
        if b.get("direction") is not None and (not isinstance(b["direction"], str)
                                             or b["direction"] not in dirs and b["direction"] not in new_ids):
            errs.append(f"{w}direction: unknown direction {b['direction']!r}")
        if b.get("check") and (not isinstance(b["check"], str) or b["check"] not in ws.cfg["board"]["checks"]):
            errs.append(f"{w}check: not one of the project's checks ({', '.join(ws.cfg['board']['checks']) or 'none are set'})")
    lit = _list(plan, "literature", errs)
    for i, q in enumerate(lit):
        if not (isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"]):
            errs.append(f"literature[{i}].question: required")
    if len(lit) > 3:
        errs.append("literature: at most 3 requests per round")
    if st.get("lit_due") and not lit:
        errs.append(f"literature: the run has stalled for {st['stall']} round(s) without improving the champion; "
                    "this plan must dispatch at least one targeted literature request")
    return errs


def check_claim(ws, st, t):
    from . import library
    errs = check_md(t.outputs["draft"]) + sections(t.outputs["draft"], DRAFT_SECTIONS)
    errs += library.check_lessons(ws, Path(t.outputs["draft"]).with_name("lessons.json"))
    c, e = _load(t.outputs["claim"])
    errs += e
    if c is None:
        return errs
    if not isinstance(c, dict):
        return errs + ["claim.json must be a JSON object"]
    status = _req(c, "status", str, errs, choices=DRAFT_STATUSES)
    _req(c, "method", str, errs)
    label = _req(c, "approach", str, errs)
    if label and (":" not in label or len(label) > 200):
        errs.append('approach: write it as "<method family>: <what this attempt changes>", in at most 200 characters')
    if len([x for x in _list(c, "considered", errs) if isinstance(x, str) and x.strip()]) < 3:
        errs.append("considered: list the approaches you weighed before choosing, each with rough odds: at least "
                    "three, the chosen one included")
    slot = t.ctx.get("slot") or {}
    mine = {slot.get("base"), *(slot.get("also") or [])}        # building on these is the assignment
    blind = render.blind(slot)      # told of no other attempt, so not compared with any
    twin = None if blind else nearest(label, [e for e in ws.record() if e["round"] < st["round"] and key(e) not in mine])
    if twin and not (isinstance(c.get("differs"), str) and c["differs"].strip()):
        errs.append(f"approach: {key(twin)} already tried nearly this ({twin['approach']!r}; it ended {twin['status']}). "
                    "Choose another approach, or keep this one and say in `differs` what this attempt changes and "
                    "why the result that ended the earlier one does not apply to it")
    taken = sibling(ws, st, t.id, label) if label and not blind and not ws.cfg["round"]["control"] else None
    if taken:
        errs.append(f"approach: {taken[0].rsplit('.', 1)[1]} of this round took nearly this approach first ({taken[1]!r}). "
                    "Two provers of one round do not hand in the same approach: this draft has to take another")
    _req(c, "summary", str, errs)
    uses = c.get("uses", [])
    if not (isinstance(uses, list) and all(isinstance(x, str) for x in uses)):
        errs.append('uses: a list of the ledger ids the draft builds on, e.g. ["E004"], or []')
    else:
        led = ws.ledger()
        known, gone = {e["id"] for e in led}, superseded(led)
        lost = unsupported(led, gone) if gone else {}
        for x in uses:
            if x not in known:
                errs.append(f"uses: {x} is not in the ledger; ledger.md lists the entries there are")
            elif x in lost:
                errs.append(f"uses: {x} no longer stands: it depends on {', '.join(lost[x])}, overturned by {gone[x]}")
            elif x in gone:
                errs.append(f"uses: {x} was superseded by {gone[x]}, which replaces it: build on {gone[x]} instead")
    ids = set()
    claims = _list(c, "claims", errs)
    for i, cl in enumerate(claims):
        w = f"claims[{i}]."
        if not isinstance(cl, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        cid = _req(cl, "id", str, errs, w)
        _req(cl, "statement", str, errs, w)
        _req(cl, "evidence", str, errs, w)
        if cid in ids:
            errs.append(f"{w}id: duplicate {cid}")
        ids.add(cid)
    cand = c.get("candidate")
    if cand is not None:
        if not isinstance(cand, dict):
            errs.append("candidate: expected an object or null")
        else:
            a = _req(cand, "artifact", str, errs, "candidate.")
            rel, why = gate.artifact_path(ws, a) if a else (None, None)
            if a and Path(a).is_absolute():
                errs.append("candidate.artifact must be a path relative to the repository root"
                            + (f": write {rel!r}" if rel else ", inside the repository"))
            elif why:
                errs.append(f"candidate.artifact: {why}")
            elif a and not ws.abs(rel).exists():
                errs.append(f"candidate.artifact does not exist: {a}")
            if ws.cfg["problem"]["mode"] != "satisfy":
                _req(cand, "claimed_score", (int, float), errs, "candidate.")
    if status == "complete" and not claims and cand is None:
        errs.append("a complete draft needs at least one claim or a candidate")
    if status in ("partial", "in_progress", "abandoned") and cand is not None:
        errs.append(f"status {status} with a candidate: only complete drafts are scored and verified, so this "
                    "candidate would be lost. If the candidate and the claims you list are established, set status "
                    "to complete and describe what remains open in the draft; otherwise set candidate to null")
    if status == "in_progress":
        _req(c, "resume", str, errs)
    for i, d in enumerate(_list(c, "proposed_directions", errs)):
        if not (isinstance(d, dict) and d.get("title") and d.get("claim")):
            errs.append(f"proposed_directions[{i}]: needs title and claim")
    return errs


def check_verdict(ws, st, t):
    v, errs = _load(t.outputs["verdict"])
    if v is None:
        return errs
    if not isinstance(v, dict):
        return ["the verdict must be a JSON object"]
    verdict = _req(v, "verdict", str, errs, choices=("accept", "reject"))
    _req(v, "summary", str, errs)
    reading = (_req(v, "reading", str, errs) or "").strip().lower()
    if reading and not reading.startswith(("yes", "partly", "no")):
        errs.append("reading: start with yes, partly or no (does the draft establish the direction's claim as "
                    "it was meant?), then say why in a sentence")
    if reading.startswith("no") and verdict == "accept":
        errs.append("verdict accept contradicts reading no: a draft that establishes something other than the "
                    "claim it was given is rejected, with what it does establish under `confirmed`")
    checks = _req(v, "checks", list, errs) or []
    for i, c in enumerate(checks):
        w = f"checks[{i}]."
        if not isinstance(c, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        _req(c, "what", str, errs, w)
        _req(c, "result", str, errs, w, ("pass", "fail", "not_checked"))
    objections = _objections(v, errs)
    led = ws.ledger()
    ledger_ids = {e["id"] for e in led}
    for key in ("confirmed", "refuted"):      # what is confirmed enters the ledger as written: text, nothing else
        for i, f in enumerate(_list(v, key, errs)):
            w = f"{key}[{i}]."
            if not isinstance(f, dict):
                errs.append(f"{key}[{i}]: needs statement and evidence")
                continue
            _req(f, "statement", str, errs, w)
            _req(f, "evidence", str, errs, w)
            if f.get("conditions") is not None and not isinstance(f["conditions"], str):
                errs.append(f"{w}conditions: expected str")
            if not isinstance(f.get("supersedes", []), list) or not all(isinstance(x, str) for x in f.get("supersedes", [])):
                errs.append(f"{w}supersedes: a list of ledger ids, e.g. [\"E004\"]")
            elif key == "confirmed":
                for x in f.get("supersedes", []):
                    if x not in ledger_ids:
                        errs.append(f"{w}supersedes: {x} is not in the ledger; name an entry ledger.md lists")
    dirs, gone = ws.directions(), None
    for i, f in enumerate(v.get("confirmed") or []):
        w = f"confirmed[{i}]."
        if not isinstance(f, dict):
            continue
        deps = f.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(x, str) for x in deps):
            errs.append(f"{w}depends_on: a list of ledger ids, e.g. [\"E004\"]")
        elif deps:
            if gone is None:    # what falls once this verdict's own findings are in
                olds = [x for c in v["confirmed"] if isinstance(c, dict) and isinstance(c.get("supersedes"), list)
                        for x in c["supersedes"] if isinstance(x, str)]
                gone = superseded([*led, {"id": "this verdict", "supersedes": olds}])
            for x in deps:
                if x not in ledger_ids:
                    errs.append(f"{w}depends_on: {x} is not in the ledger; name an entry ledger.md lists")
                elif x in gone:
                    errs.append(f"{w}depends_on: {x} no longer stands (overturned by {gone[x]}); depend only on live entries")
        kind = f.get("kind", "fact")
        if kind not in ("result", "fact", "dead_end"):
            errs.append(f"{w}kind: result, fact or dead_end")
        if isinstance(f.get("statement"), str) and len(f["statement"]) < 40:
            errs.append(f"{w}statement: too short to stand on its own; it enters the ledger as you write it")
        if f.get("basis", "read") not in ("reran", "read"):
            errs.append(f"{w}basis: reran (you ran it and got it) or read (you judged it from the files)")
        for d in _list(f, "excludes", errs, w):
            if d not in dirs:
                errs.append(f"{w}excludes: unknown direction {d!r}")
            elif kind != "dead_end":
                errs.append(f"{w}excludes: only a dead_end can exclude a direction")
    tried = _list(v, "tried", errs)
    for i, x in enumerate(tried):
        w = f"tried[{i}]."
        if not isinstance(x, dict):
            errs.append(f"tried[{i}]: expected an object with input, expected and got")
            continue
        for k in ("input", "expected", "got"):
            _req(x, k, str, errs, w)
    if verdict:
        _verdict_consistency(verdict, objections, errs)
    if verdict == "accept" and not any(isinstance(c, dict) and c.get("result") == "pass" for c in checks):
        errs.append("verdict accept needs at least one check you actually ran and passed")
    return errs


def _standing(ws, standing, errs, have=None):
    """A plan's changes to the standing instructions: instructions are added and retired, never rewritten."""
    if not isinstance(standing, dict):
        errs.append("standing: expected an object with `add` and `retire`")
        return
    if set(standing) - {"add", "retire"}:
        errs.append("standing: give `add` and `retire` only. An instruction in force keeps its wording, so a "
                    "complete new list per role is not accepted")
    live = {x["id"]: x for x in standing_items(ws) if not x.get("retired")}
    count = {role: sum(1 for x in live.values() if x["role"] == role) for role in STANDING_ROLES}
    for i, x in enumerate(_list(standing, "retire", errs, "standing.")):
        w = f"standing.retire[{i}]."
        if not isinstance(x, dict) or x.get("id") not in live:
            errs.append(f"{w}id: not an instruction in force; the digest lists them with their ids")
            continue
        _req(x, "why", str, errs, w)
        count[live.pop(x["id"])["role"]] -= 1
    for i, x in enumerate(_list(standing, "add", errs, "standing.")):
        w = f"standing.add[{i}]."
        if not isinstance(x, dict):
            errs.append(f"{w[:-1]}: expected an object")
            continue
        role = _req(x, "role", str, errs, w, STANDING_ROLES)
        text = _req(x, "text", str, errs, w)
        if text and len(text) > 500:
            errs.append(f"{w}text: at most 500 characters")
        evidence = [e for e in _list(x, "evidence", errs, w) if isinstance(e, str) and e]
        if not evidence:
            errs.append(f"{w}evidence: name the attempts or tasks that call for it")
        for e in missing(ws, " ".join(evidence), have):
            errs.append(f"{w}evidence: {e} is not in this run")
        if role:
            count[role] += 1
    for role, n in count.items():
        if n > 25:
            errs.append(f"standing: {role} would have {n} instructions; at most 25 are in force at once, so retire "
                        "the weakest first")


def standing_items(ws) -> list:
    """Every standing instruction the run has had, in the order given, each with the round it was added in and,
    once retired, when and why. The wording of an instruction never changes after it is added."""
    return ws.read_json(ws.p("standing", "log.json"), [])


def check_final_audit(ws, st, t):
    v, errs = _load(t.outputs["audit"])
    if v is None:
        return errs
    if not isinstance(v, dict):
        return ["the audit must be a JSON object"]
    verdict = _req(v, "verdict", str, errs, choices=("accept", "reject"))
    problems = _list(v, "errors", errs)
    if verdict == "reject" and not problems:
        errs.append("errors: a reject must list the errors found")
    if verdict == "accept" and problems:
        errs.append("errors: verdict accept contradicts a non-empty error list")
    return errs


# --------------------------------------------------------------------------- task derivation

def rdir(ws, r) -> Path:
    return ws.p("rounds", rid(r))


def slots(ws, r) -> list:
    return ws.read_json(rdir(ws, r) / "slots.json", [])


def read_claim(ws, st, r, slot):
    """The slot's claim, or None when the prover produced nothing usable."""
    if f"{rid(r)}.prove.{slot}" in st["failed"]:
        return None
    c = ws.read_json(rdir(ws, r) / slot / "claim.json")
    return c if isinstance(c, dict) and c.get("status") in DRAFT_STATUSES else None


def complete_slots(ws, st, r) -> list:
    return [s["slot"] for s in slots(ws, r) if (read_claim(ws, st, r, s["slot"]) or {}).get("status") == "complete"]


def solo_tasks(ws, r, slot) -> list:
    out = []
    lenses = ws.cfg["round"]["lenses"] or ["correctness"]
    for i in range(max(1, int(ws.cfg["round"]["solo_verifiers"]))):
        sfx = "" if i == 0 else f".v{i + 1}"
        out.append((f"{rid(r)}.verify.{slot}{sfx}", rdir(ws, r) / slot / f"verdict.solo{'' if i == 0 else i + 1}.json",
                    lenses[i % len(lenses)]))
    return out


# --------------------------------------------------------------------------- the archive, and where a slot starts

def archive(ws, rec=None) -> list:
    """Attempts a later prover may start from, best first: every candidate the gate scored that no checker found
    fatally wrong. A champion-only memory would drop all of these but one. `rec`: the record, when the caller
    has just read it."""
    out = [e for e in (ws.record() if rec is None else rec) if e.get("gate_ok") and e.get("artifact")
           and not any(o.get("severity") == "fatal" for o in e["objections"])]
    return sorted(out, key=lambda e: stands(e)[1], reverse=ws.cfg["problem"]["mode"] != "min")


def words(label) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", str(label or "").lower()) if len(w) > 2}


def family(e) -> str:
    """The method family of an attempt: its approach label up to the colon."""
    return " ".join(re.findall(r"[a-z0-9]+", str(e.get("approach") or "").split(":")[0].lower()))


def nearest(label, attempts):
    """The attempt whose approach label says nearly the same as this one: at least half of the words the two
    labels use are shared. None when there is no such attempt."""
    mine, best, found = words(label), 0.5, None
    for e in attempts:
        theirs = words(e.get("approach"))
        if mine and theirs and len(mine & theirs) / len(mine | theirs) >= best:
            best, found = len(mine & theirs) / len(mine | theirs), e
    return found


def stage(ws, st, rec=None) -> str:
    """Where the run is. `spread` while it cannot yet be sure of a good result: nothing has been verified, or
    fewer than round.spread method families have been scored, or it has stalled and spreads again. `deepen`
    after that. `finish` in the last third of the round budget, once something is verified."""
    arch = archive(ws, rec)
    if not any(e["status"] == "accepted" for e in arch):
        return "spread"
    if st["round"] > budget(ws, st)["rounds"] * 2 / 3:
        return "finish"
    wide = len({family(e) for e in arch}) >= ws.cfg["round"]["spread"]
    return "deepen" if wide and not st.get("respread") else "spread"


def islands_on(ws) -> bool:
    """Do islands say where slots start (round.islands)? Never in a control run, whose slots all start alike."""
    return ws.cfg["round"]["islands"] > 0 and not ws.cfg["round"]["control"]


def island_state(ws, st, rec, gains=None) -> tuple:
    """The run's islands as its record leaves them: (the `IslandArchive`, the `ImprovementBandit`, {attempt: its
    island}). Made again from the record each time, so there is nothing else to keep and a restart changes nothing.
    `gains`, a dict, gets {attempt: what it gained}, for `prefer_families`: a run without round.islands is one island.

    An island is a line of attack: the harness gives it slots, and those build on what the island has. The method
    family is not what tells islands apart, since a prover picks that label: it could leave its island by renaming its
    method, and each fresh start would be one island more. An attempt whose slot no island placed is on the island of
    the attempt it continues, else on that of its method family, else it opens a line on the island tried least.

    A niche is a method family and a direction. So an island has results to send to others besides its best, which stays
    at home; and a child that takes over a migrant's method has a niche of its own, beside the line it came from."""
    cfg, names = ws.cfg, [str(n + 1) for n in range(ws.cfg["round"]["islands"] or 1)]
    home = IslandArchive(names, "min" if cfg["problem"]["mode"] == "min" else "max", max(0.0, cfg["eval"]["min_delta"]),
                         st.get("baseline"))
    bandit, at, lines, sound = ImprovementBandit(names), {}, {}, {key(e) for e in archive(ws, rec)}
    for e in rec:
        k, fam, gain = key(e), family(e), 0.0       # 0: it gave no score, or one that a checker found fatally wrong
        if e.get("island") in names:
            where = e["island"]
        elif e.get("parent") in at:
            where = at[e["parent"]]
        elif e["status"] == "no_draft":
            continue
        else:
            where = lines.get(fam) or min(names, key=lambda n: bandit.arms[n].attempts)
        at[k] = where
        lines.setdefault(fam, where)
        if k in sound:
            built_on = [p for p in (e.get("parent"), *(e.get("also") or [])) if p]
            gain = home.add(where, k, stands(e)[1], (fam, e["direction"]), built_on).gain
        bandit.update(where, gain)
        if gains is not None:
            gains[k] = gain
    return home, bandit, at


def starts(ws, st, asked) -> list:
    """Where each of a round's slots starts from and what it is for. This is decided here, in code, and not by
    an agent: nobody is asked which line of attack looks promising.

    spread: every slot starts from the problem statement and takes a method family nobody has taken, so that
    provers do not copy each other before the run knows what is good. deepen: the slots build on the best
    result of each of the best families, the champion's first, and the last slot (round.explore; one more
    after a round without improvement) still starts afresh. finish: all slots build on the best results.
    A slot the plan says continues an unfinished or rejected attempt starts from that attempt. A control round
    (round.control) gives every prover the same bare start.

    With round.islands set there are no such stages: `select_slot_plan` gives each slot an island (`island_state`) and
    one of its results, now and then with one of another island beside it (`also`). On an island with none to build on
    the slot starts afresh. The first slots of a round start alike however many there are, so `check_plan` and the
    planner's prompt can ask here before there is a plan."""
    n, mode, rec = len(asked), ws.cfg["problem"]["mode"], ws.record()
    arch, champ = archive(ws, rec), (st.get("champion") or {}).get("source")
    control = ws.cfg["round"]["control"]
    if control:
        rng = random.Random(f"{st.get('created')}/{st['round']}")
        accepted = [key(e) for e in arch if e["status"] == "accepted"]
        return [{"mode": "control", "base": None, "also": sorted(rng.sample(accepted, min(3, len(accepted))))
                 if control == "random" else []} for _ in range(n)]

    kids = {}
    for c in rec:
        if c["status"] != "repeat":     # never scored: it says nothing of what can be built on its parent
            kids.setdefault(c.get("parent"), []).append(c)

    def stuck(k, score):    # three attempts built on it and none scored better: no longer a place to start
        mine = kids.get(k, [])
        return len(mine) >= 3 and not any(gate.better(c.get("gate_score"), score, mode) for c in mine)

    if islands_on(ws):
        home, bandit, at = island_state(ws, st, rec)
        if champ and champ not in at and any(e["status"] == "accepted" for e in arch):
            # `ham baseline` during the run: no attempt made it, so the island that led goes on from it
            home.add(home.champion_island, champ, st["champion"]["score"], ("", champ))
        for i in home.islands.values():
            i.elites = {niche: c for niche, c in i.elites.items() if not stuck(c.candidate_id, c.score)}
        plans, out = [], []
        for s in asked:
            if s.get("from"):
                out.append({"mode": "refine", "base": s["from"], "also": []})
                continue
            plans.append(select_slot_plan(home, bandit, pending=plans))
            base, *also = plans[-1].parent_ids or [None]
            out.append({"mode": "refine" if base else "explore", "base": base, "also": also, "island": plans[-1].island})
        return out
    held = next((e for e in rec if key(e) == champ), None)
    lead = [champ] if champ and not stuck(champ, stands(held)[1] if held else (st.get("champion") or {}).get("score")) else []
    best = {family(held): champ} if held and lead else {}   # the champion stands for its own family
    for e in arch:                              # the best entry of each other method family, best family first
        if key(e) != champ and not stuck(key(e), stands(e)[1]):
            best.setdefault(family(e), key(e))
    top = (lead + [k for k in best.values() if k != champ])[:3]
    now, more = stage(ws, st, rec), ws.cfg["round"]["explore"]
    k = n if now == "spread" else 0 if now == "finish" or n < 2 or not more else min(n - 1, more + (1 if st["stall"] else 0))
    out, i = [], 0
    for j, s in enumerate(asked):
        if s.get("from"):
            out.append({"mode": "refine", "base": s["from"], "also": []})
        elif j >= n - k:
            out.append({"mode": "explore", "base": None, "also": []})
        else:
            out.append({"mode": "refine", "base": top[i % len(top)] if top else None, "also": []})
            i += 1
    return out


def independent(ws, st, asked, begin, dirs):
    """Turn slots the plan already has into blind ones, in place; none is added, and a slot with `from` is kept.

    round.blind_pair_percent: the chance that the last slot takes the direction of the one before it, both from the
    same bare start, to see what two provers who know of no other attempt make of one claim. Otherwise
    round.revisit_percent: the chance that one slot goes, from a bare start, to a still open direction off the plan
    where an earlier attempt was scored or rejected. Neither takes a plan's only slots on untried directions, nor
    uses a direction whose own words cite the run's results."""
    cfg = ws.cfg["round"]
    pair, again = cfg.get("blind_pair_percent", 0), cfg.get("revisit_percent", 0)
    if not (pair or again) or cfg["control"] or len(asked) < 2:
        return
    rng, rec = random.Random(f"{st.get('created')}/{st['round']}/blind"), ws.record()
    now, bare = [s["direction"] for s in asked], {"mode": "control", "base": None, "also": []}
    new = set(now) - {e["direction"] for e in rec}
    covers = lambda left: not new or bool(new & set(left))

    def plain(did):
        d = dirs.get(did) or {}
        return d.get("status") == "open" and d.get("kind") != "combine" \
            and not CITE.search(f"{d.get('title')} {d.get('claim')}")

    if rng.random() * 100 < pair and not any(s.get("from") for s in asked[-2:]) and plain(now[-2]) and covers(now[:-1]):
        for i in (-2, -1):      # the plan's note may say what others tried: a blind slot gets none
            asked[i], begin[i] = {"direction": now[-2], "note": ""}, {**bare, "blind_pair": True}
        return
    if rng.random() * 100 >= again:
        return
    spot = next((i for i in reversed(range(len(asked))) if not asked[i].get("from") and covers(now[:i] + now[i + 1:])), None)
    found = [e for e in rec if e["status"] in ("scored", "rejected") and e["direction"] not in now and plain(e["direction"])]
    if spot is not None and found:
        e = rng.choice(found)
        asked[spot], begin[spot] = {"direction": e["direction"], "note": ""}, {**bare, "revisit_of": key(e)}


LEFT_OUT = 3    # a model family that had none of the last slots, this many for each family, gets the next one


def prefer_families(ws, st, begin):
    """Say which model family the draft of each of a round's slots is meant for, in place (round.family_bandit): one of
    those that the qualified nodes with the `prove` role have. `Hub.on_want` leaves the draft to a free node of that
    family for a moment, and the record credits the family that wrote it, whichever it was meant for.

    Families whose drafts still improve the score get more slots. A gain is what islands count as one, and all is made
    again from the record. The draw is Thompson's, since islands go by ucb1 and two of those keep in step (see
    `select_slot_plan`). By itself it leaves a family out for most of a run, hence LEFT_OUT. A slot that was only meant
    for a family counts there as well: one whose nodes have left would otherwise come first in every round.

    Blind slots have a rule of their own (`policy`), a control run treats all alike, and one family leaves no choice.
    Where the slots start is decided before this and does not depend on it: the planner was told where, and a node of
    another family may have joined since."""
    from .board import family_name
    cfg, members = ws.cfg["round"], ((ws.team() or {}).get("members") or {}).values()
    names = sorted({family_name(m.get("family")) for m in members
                    if m.get("qualified") and "prove" in m.get("roles", [])} - {""})
    if not cfg["family_bandit"] or cfg["control"] or len(names) < 2:
        return
    rec, gains, bandit = ws.record(), {}, ImprovementBandit(names)
    island_state(ws, st, rec, gains)
    for e in rec:
        if family_name(e.get("family")) in names:
            bandit.update(family_name(e["family"]), gains.get(key(e), 0.0))
    rng = random.Random(f"{st.get('created')}/{st['round']}/family")
    had = [{e.get("prefer_family"), family_name(e.get("family"))} for e in rec]
    for b in begin:
        if not render.blind(b):
            left = [n for n in names if n not in set().union(*had[-LEFT_OUT * len(names):])]
            b["prefer_family"] = rng.choice(left) if left else bandit.select("thompson_beta", rng=rng)
            had.append({b["prefer_family"]})


def sibling(ws, st, tid, label):
    """Another prover of the same round who took nearly this approach first: (its task, its label), or None.
    A draft already accepted came first, whatever anyone reserved after it. Among the rest, first is whoever
    reserved it first with `ham approach`; a prover that never asked comes after all who did."""
    alike = lambda a, b: nearest(a, [{"approach": b}]) is not None
    order = lambda t, rec, lab: (-1 if rec.get("state") == "done" else rec.get("approach_t", float("inf"))
                                 if alike(lab, rec.get("approach")) else float("inf"), t)
    me = st["tasks"].get(tid) or {}
    for other, rec in sorted(st["tasks"].items()):
        if other == tid or "item" in rec or other.rsplit(".", 1)[0] != tid.rsplit(".", 1)[0]:
            continue
        if rec.get("state") == "failed" or other in st["failed"]:     # it handed in nothing: it took nothing
            continue
        if rec.get("blind"):        # a blind slot's approach is compared with nobody's
            continue
        theirs = rec.get("approach")
        if rec.get("state") in ("submitted", "done"):      # what it handed in is what it took
            claim = ws.read_json(rdir(ws, st["round"]) / other.rsplit(".", 1)[1] / "claim.json", {})
            theirs = claim.get("approach") if isinstance(claim, dict) and claim.get("approach") else theirs
        if theirs and alike(label, theirs) and order(other, rec, theirs) < order(tid, me, label):
            return other, theirs
    return None


def reserve(ws, st, tid, label, now) -> tuple:
    """A prover says which approach it is about to take, before it spends its time. Two provers of one round
    do not take the same one: the first to say so has it. Returns (free to take, what to tell the prover)."""
    t, rec = task(ws, st, tid), st["tasks"].get(tid)
    if t is None or t.role != "prover" or rec is None:
        return False, f"{tid} is not a draft being written now"
    if ":" not in label:
        return False, 'Write the label as "<method family>: <what this attempt changes>".'
    if ws.cfg["round"]["control"]:
        return True, "This round is a control: approaches are not compared."
    slot = t.ctx["slot"]
    if render.blind(slot):
        return True, "This slot is a control: its approach is not compared with any other."
    was = {k: rec[k] for k in ("approach", "approach_t") if k in rec}
    rec.update(approach=label, approach_t=rec.get("approach_t", now) if rec.get("approach") == label else now)
    taken = sibling(ws, st, tid, label)
    if taken:               # refused: whatever this prover had reserved before is still its own
        rec.pop("approach"), rec.pop("approach_t")
        rec.update(was)
        return False, (f"{taken[0].rsplit('.', 1)[1]} of this round has already taken nearly this approach "
                       f"(\"{messages.label(taken[1])}\"). Two provers of one round do not take the same approach: choose another.")
    earlier = [e for e in ws.record() if key(e) not in {slot.get("base"), *(slot.get("also") or [])}]
    twin, fam = nearest(label, earlier), family({"approach": label})
    named = messages.label(fam)
    if twin:
        return True, (f"{key(twin)} already tried nearly this: [{messages.label(twin['approach'])}], which ended {twin['status']}"
                      + (f" at gate score {stands(twin)[1]}" if stands(twin)[1] is not None else "")
                      + f".\nIts draft: {twin['draft']}\nChoose another approach. Or keep this one, and say in "
                      "claim.json under `differs` what you change and why that result does not apply to your attempt.")
    same = [key(e) for e in earlier if family(e) == fam]
    return True, ("It is yours: no earlier attempt and no other prover of this round is close to it. "
                  + (f"Its method family ({named}) was also used by {', '.join(same[:6])}." if same else
                     f"Its method family ({named}) is new to the run."))


def noise_gate(ws) -> bool:
    """Does a candidate replace the champion only when its gain is more than noise (`weigh`)?"""
    return ws.cfg["eval"]["noise_gate"] and ws.cfg["problem"]["mode"] in ("max", "min")


def named(champ) -> list:
    """Which champion a candidate was compared with, and whose the scores kept by `champion_scores` are."""
    return [champ.get(k) for k in ("source", "artifact", "score")]


def beats(ws, st, g) -> bool | None:
    """Would the candidate with this gate.json replace the champion? With eval.noise_gate on: by more than noise, and
    None until `weigh_in` has compared it with the champion as it is now."""
    champ, noise = st.get("champion") or {}, g.get("noise") or {}
    if not g.get("ok") or not gate.better(g["score"], champ.get("score"), ws.cfg["problem"]["mode"],
                                          ws.cfg["eval"]["min_delta"]):
        return False
    if not champ or not noise_gate(ws):
        return True
    return noise["passed"] if noise.get("champion") == named(champ) else None


def to_verify(ws, st, r) -> list:
    """The complete drafts an agent has to check: those whose candidate would replace the champion, and those
    that make claims without a candidate. A candidate that does not beat the champion keeps the gate's score
    and is left at that: nobody is asked to verify what changes nothing."""
    out = []
    for slot in complete_slots(ws, st, r):
        claim = read_claim(ws, st, r, slot) or {}
        g = ws.read_json(rdir(ws, r) / slot / "gate.json") or {}
        if not isinstance(claim.get("candidate"), dict) or beats(ws, st, g):
            out.append(slot)
    return out


def combination(ws):
    """The two results a stalled run is asked to combine: the best entries of two different method families."""
    best = {}
    for e in archive(ws):
        best.setdefault(family(e), e)
    pair = list(best.values())[:2]
    return pair if len(pair) == 2 else None


def finalists(ws, st) -> list:
    """The verified candidates the report may present: the champion and the best other accepted drafts that
    passed the gate and beat the baseline, three at most, each with the score of the fresh evaluation the
    run ends with (None until it has run). Best first by that score. With eval.noise_gate on, the champion first: one
    more score a side cannot show that another is better, so another takes its place only when it fails there.
    With eval.final_budget on, `fresh` says that eval.final_cmd scored it. The `lead`, the champion or else the best by
    eval.cmd, comes first while it has no such score: then nothing is chosen by that command. Once it has one, those
    without come last."""
    mode, base, champ = ws.cfg["problem"]["mode"], st.get("baseline"), (st.get("champion") or {}).get("source")
    acc = [e for e in archive(ws) if e["status"] == "accepted" and (base is None or gate.better(e["gate_score"], base, mode))]
    acc.sort(key=lambda e: key(e) != champ)     # stable: the champion first, then by score
    stays = noise_gate(ws)
    if stays and acc and key(acc[0]) != champ:      # a baseline set later is the champion: none of these beat it
        return []
    out = []
    for e in acc[:3]:
        g = ws.read_json(ws.p("final", f"rescore.{key(e).replace('/', '-')}.json"))
        if g is None or g.get("ok"):            # a candidate the last evaluation failed is not presented
            art, score = stands(e)
            out.append({"id": key(e), "artifact": art, "score": g["score"] if g else score,
                        "fresh": g is not None, "lead": e is acc[0], "approach": e.get("approach", "")})
    out.sort(key=lambda f: f["score"], reverse=mode != "min")
    if ws.cfg["eval"]["final_budget"]:
        out.sort(key=lambda f: (f["fresh"] or not f["lead"], not f["fresh"]))
    return sorted(out, key=lambda f: f["id"] != champ) if stays else out


def task(ws, st, tid):
    """One of the current phase's tasks, by its id."""
    return next((t for t in tasks_for(ws, st) if t.id == tid), None)


def tasks_for(ws, st) -> list[Task]:
    r, ph = st["round"], st["phase"]
    R, rd = rid(r), rdir(ws, r)
    out = []
    if ph in ("survey", "literature"):
        want = (lambda k: k != "targeted") if ph == "survey" else (lambda k: k == "targeted")
        for e in ws.literature():
            if e["round"] == r and want(e["kind"]):
                tid = f"{R}.{'survey' if ph == 'survey' else 'lit'}.{e['id']}"
                out.append(Task(tid, "reviewer", {"report": ws.p("literature", e["file"])}, check_report, {"lit": e}))
    elif ph == "plan":
        out.append(Task(f"{R}.plan", "planner", {"plan": rd / "plan.json"}, check_plan,
                        {"digest": rd / "digest.md"}))
    elif ph == "prove":
        for s in slots(ws, r):
            d = rd / s["slot"]
            out.append(Task(f"{R}.prove.{s['slot']}", "prover", {"draft": d / "draft.md", "claim": d / "claim.json"},
                            check_claim, {"slot": s}))
        if ws.team():       # a shared run does not make a finished draft wait for the slowest prover: its solo
            by = {s["slot"]: s for s in slots(ws, r)}       # verification opens as soon as it has been scored
            for slot in to_verify(ws, st, r):
                if task_field(st, f"{R}.prove.{slot}", "state") == "done":
                    for tid, path, lens in solo_tasks(ws, r, slot):
                        out.append(Task(tid, "verifier", {"verdict": path}, check_verdict,
                                        {"slot": by[slot], "lens": lens, "early": True}))
    elif ph == "verify":
        by = {s["slot"]: s for s in slots(ws, r)}
        for slot in to_verify(ws, st, r):
            for tid, path, lens in solo_tasks(ws, r, slot):
                out.append(Task(tid, "verifier", {"verdict": path}, check_verdict, {"slot": by[slot], "lens": lens}))
    elif ph in ("write", "final_audit"):
        n = st["final_try"]
        sfx = "" if n == 1 else f".{n}"
        report = ws.p("final", f"report.v{n}.md")
        if ph == "write":
            out.append(Task(f"F.write{sfx}", "writer", {"report": report}, check_report, {"n": n}))
        else:
            out.append(Task(f"F.audit{sfx}", "final_auditor", {"audit": ws.p("final", f"audit.v{n}.json")},
                            check_final_audit, {"report": report, "n": n}))
    return out


# --------------------------------------------------------------------------- phase effects

def next_id(prefix, existing) -> str:
    """The next id after the highest one already on disk (L007 -> L008)."""
    nums = [int(x[len(prefix):]) for x in existing if x.startswith(prefix) and x[len(prefix):].isdigit()]
    return f"{prefix}{max(nums, default=0) + 1:03d}"


def ensure_survey(ws, st):
    """Round 1 opens with one literature reviewer per configured survey kind."""
    if st["round"] != 1 or st["phase"] != "survey" or ws.literature():
        return
    for kind in ws.cfg["budget"]["survey"]:
        add_literature(ws, st, kind, f"Initial {kind} survey of the problem", "")


def add_literature(ws, st, kind, question, why, direction=None):
    index = ws.literature()
    lid = next_id("L", [e["id"] for e in index])
    index.append({"id": lid, "round": st["round"], "kind": kind, "question": question, "why": why,
                  "direction": direction, "file": f"{lid}.md", "status": "requested"})
    ws.write_json(ws.p("literature", "index.json"), index)
    return lid


def exit_reviews(ws, st):
    index = ws.literature()
    for e in index:
        if e["round"] == st["round"] and e["status"] == "requested":
            ok = not check_md(ws.p("literature", e["file"]))
            e["status"] = "done" if ok else "failed"
    ws.write_json(ws.p("literature", "index.json"), index)


def exit_plan(ws, st):
    r, rd = st["round"], rdir(ws, st["round"])
    if f"{rid(r)}.plan" in st["failed"]:
        if ws.autonomous():                 # nobody will write it by hand: the round closes with nothing done
            return close_unplanned(ws, st)
        halt(ws, st, f"no valid plan for round {r}; write {rd / 'plan.json'} by hand (see the prompt in "
                     f"{ws.p('prompts', rid(r) + '.plan.md')}), then run `ham resume`")
        return None
    plan = ws.read_json(rd / "plan.json")
    dirs = ws.directions()
    for d in plan.get("directions", []):
        dirs[d["id"]] = {"id": d["id"], "title": d["title"], "claim": d["claim"], "kind": d.get("kind", ""),
                         "source": d["source"], "status": "open", "round": r}
        if str(d["source"]).startswith("library:"):     # a shared idea or problem a round now works on
            from . import library
            try:
                library.mark(ws, d["source"][8:], "adopted", direction=d["id"])
            except HamError:
                pass
    for x in plan.get("park", []):
        dirs[x["id"]].update(status="parked", parked_reason=x["reason"])
    for x in plan.get("reopen", []):
        dirs[x["id"]]["status"] = "open"
    ws.write_json(ws.p("directions.json"), dirs)
    for q in plan.get("literature", []):
        add_literature(ws, st, "targeted", q["question"], q.get("why", ""), q.get("direction"))
    if plan.get("literature"):
        st["lit_due"] = False
    items, change = standing_items(ws), plan.get("standing") or {}
    for x in change.get("retire", []):          # an instruction keeps its wording: it is added, and later retired
        next(i for i in items if i["id"] == x["id"]).update(retired={"round": r, "why": x["why"]})
    for x in change.get("add", []):
        items.append({"id": next_id("S", [i["id"] for i in items]), "role": x["role"], "text": x["text"].strip(),
                      "evidence": x["evidence"], "round": r})
    if change:
        ws.write_json(ws.p("standing", "log.json"), items)
        for role in STANDING_ROLES:
            ws.write_text(ws.p("standing", f"{role}.md"), "".join(
                f"- [{i['id']}] {i['text']}\n" for i in items if i["role"] == role and not i.get("retired")))
    if plan.get("build"):       # what the round wants built or looked into: the board takes these up as tasks
        ws.write_json(rd / "build.json", [{"title": b["title"], "body": b["body"], "kind": b.get("kind", "do"),
                                           "check": b.get("check"), "direction": b.get("direction"),
                                           "by": task_field(st, f"{rid(r)}.plan", "node")} for b in plan["build"]])
    asked = [{"direction": s["direction"], "note": s.get("note", ""), **({"from": s["from"]} if s.get("from") else {})}
             for s in plan["slots"]]
    begin = starts(ws, st, asked)
    independent(ws, st, asked, begin, dirs)
    control = ws.cfg["round"]["control"]        # a control round stays plain: nothing is added to it
    pair = combination(ws) if st.pop("combine_due", False) and not control else None
    st.pop("respread", None)
    if pair:                # a stalled run: one more slot, to combine the best of two different lines
        a, b = pair
        did = render.free_direction(dirs)
        dirs[did] = {"id": did, "title": f"Combine {key(a)} and {key(b)}", "kind": "combine", "source": "stall",
                     "claim": f"One result built from {key(a)} ({a.get('approach')}) and {key(b)} ({b.get('approach')}) "
                              "scores better than both.", "status": "open", "round": r}
        ws.write_json(ws.p("directions.json"), dirs)
        asked.append({"direction": did, "note": ""})
        begin.append({"mode": "combine", "base": key(a), "also": [key(b)]})
    prefer_families(ws, st, begin)
    out = []
    for i, (s, b) in enumerate(zip(asked, begin), 1):
        d = rd / f"P{i}"
        (d / "evidence").mkdir(parents=True, exist_ok=True)
        (d / "work").mkdir(parents=True, exist_ok=True)
        out.append({"slot": f"P{i}", **s, "dir": ws.rel(d), "work": ws.rel(d / "work"), **b})
    ws.write_json(rd / "slots.json", out)
    return None


def pending_gates(ws, st, settled_only=False) -> list:
    """What the evaluator has not scored yet: [{path, artifact, source}]. Each result is written once and then
    read from its file. While drafts are written, those are the complete drafts with a candidate; with
    settled_only, only drafts whose prove task is finished for good, because a draft that may still be redone
    must not be scored: its score would outlive it. At the end of the run, the finalists, once more: with
    eval.final_budget on one at a time, the champion first, and only those a use is left for or that have their score.
    With eval.noise_gate on, once all have a score: those that beat the champion's and were not compared with the
    champion as it is now, each with its gate.json (`weigh`, for `weigh_in`)."""
    from . import replay
    r, todo, to_weigh = st["round"], [], []
    if st["phase"] == "rescore":
        champ = st.get("champion") or {}
        reduced = {key(e): e for e in ws.record() if (e.get("ablation") or {}).get("adopted")}
        for f in finalists(ws, st):
            path = ws.p("final", f"rescore.{f['id'].replace('/', '-')}.json")
            # the champion's own artifact path may have been written over by a later round: its stored copy was not
            art = champ["stored"] if f["id"] == champ.get("source") and champ.get("stored") else f["artifact"]
            if not path.exists():
                todo.append({"path": path, "artifact": art, "source": f["id"], "final": True,
                             "of": reduced.get(f["id"])})
        if not ws.cfg["eval"]["final_budget"]:
            return todo
        if todo and not final_running(ws):      # while one is scored the phase stays, whatever uses are left
            todo = [job for job in todo if final_open(ws, st, job["artifact"])]
        return todo[:1]
    for s in slots(ws, r):
        if settled_only and task_field(st, f"{rid(r)}.prove.{s['slot']}", "state") != "done":
            continue
        claim = read_claim(ws, st, r, s["slot"])
        gpath = rdir(ws, r) / s["slot"] / "gate.json"
        if claim and claim["status"] == "complete" and isinstance(claim.get("candidate"), dict):
            g = ws.read_json(gpath) or {}
            if gpath.exists() and beats(ws, st, g) is not None:
                continue
            job = {"path": gpath, "artifact": claim["candidate"]["artifact"], "source": f"{rid(r)}/{s['slot']}"}
            # its scores may be too few, or of another evaluator, when the settings changed since: then it is scored anew
            if len(g.get("runs") or []) >= ws.cfg["eval"]["noise_samples"] and \
                    g.get("evaluator_sha256") == replay.evaluator_digest(ws):
                to_weigh.append({**job, "weigh": g})
            else:
                todo.append(job)
    return todo or to_weigh


def holdout(ws, st) -> gates.HoldoutBudget:
    """The uses of eval.final_cmd the run has made, against eval.final_budget as it is now."""
    entries = (st.get("final_uses") or {}).get("entries", [])
    return gates.HoldoutBudget.from_dict({"max_uses": max(ws.cfg["eval"]["final_budget"], len(entries)), "entries": entries})


def final_result(ws, st, artifact) -> dict | None:
    """What eval.final_cmd, as it is set now, found of exactly this candidate, by its content; None if it never did."""
    got = (st.get("final_uses") or {}).get("results", {}).get(sealed(ws, artifact))
    return got if got and got["final_cmd"] == ws.cfg["eval"]["final_cmd"] else None


def final_open(ws, st, artifact) -> bool:
    """Can this candidate get a result of eval.final_cmd: is a use left, or does it have one from before?"""
    return holdout(ws, st).remaining > 0 or final_result(ws, st, artifact) is not None


def final_look(ws, source, artifact) -> dict | None:
    """Score a candidate with eval.final_cmd under eval.final_budget. The use is saved before the command starts, so one
    cut short has had its look; a NoVerdict gives it back. A candidate scored before keeps its result (`kept`) and costs
    nothing. None when no use is left. `run_final` sees to it that no other process is here."""
    cmd, what = ws.cfg["eval"]["final_cmd"], sealed(ws, artifact)
    with ws.lock():
        st = ws.state()
        known = final_result(ws, st, artifact)
        if known:
            return {**known, "kept": True}
        uses = holdout(ws, st)
        if uses.exhausted:
            return None
        uses.record(f"{source} {what}", cmd, None)
        st["final_uses"] = {"results": {}, **st.get("final_uses", {}), "entries": list(uses.entries)}
        ws.save_state(st)
    try:
        res = gate.run_eval(ws, artifact, cmd)
    except gate.NoVerdict:
        with ws.lock():
            st = ws.state()
            st["final_uses"]["entries"].pop()
            ws.save_state(st)
        raise
    with ws.lock():
        st = ws.state()
        st["final_uses"]["entries"][-1]["score"] = res["score"]
        if what and sealed(ws, artifact) == what:       # written to meanwhile: nobody knows what was scored
            st["final_uses"]["results"][what] = {"final_cmd": cmd, **{k: res[k] for k in (
                "cmd", "artifact", "ok", "score", "error") if k in res}}
        ws.save_state(st)
    return res


def final_lock(ws) -> Path:
    return ws.p("local", "final.lock")


def final_running(ws) -> bool:
    """Is a thread or process in `run_final` now? The lock of one that died is free."""
    if not final_lock(ws).exists():
        return False
    with open(final_lock(ws), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def run_final(ws, todo):
    """`run_gates` for the run's last evaluation with eval.final_budget on, by one process at a time: another that wants
    the same candidate scored waits here, and finds it done."""
    final_lock(ws).parent.mkdir(parents=True, exist_ok=True)
    with open(final_lock(ws), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        st, job = ws.state(), todo[0]
        if st["phase"] == "rescore" and not job["path"].exists() and final_open(ws, st, job["artifact"]):
            run_gates(ws, todo)


def evaluate(ws, job, incumbent) -> dict:
    """Score one candidate with the frozen evaluator. A candidate that would replace the champion is scored
    eval.confirm times in all and its score is the mean: one lucky run of a noisy evaluator promotes nothing.
    The last evaluation of a run uses eval.final_cmd when there is one. An attempt that ablation reduced (`of`) is then
    scored as it was handed in too, since that command may see what the evaluator did not; the better result counts."""
    cfg, mode = ws.cfg["eval"], ws.cfg["problem"]["mode"]
    if job.get("final"):
        look = (lambda art: final_look(ws, job["source"], art)) if cfg["final_budget"] else \
            (lambda art: gate.run_eval(ws, art, cfg["final_cmd"] or None))
        res, e = look(job["artifact"]), job.get("of")
        if res is None:         # the candidate changed since `final_open`: the next step looks again
            raise gate.NoVerdict("no use of eval.final_cmd is left (eval.final_budget)")
        if e and cfg["final_cmd"] and sealed(ws, e["artifact"]) == e["ablation"]["sealed"]:
            x = look(e["artifact"])
            if x and x["ok"] and (not res["ok"] or mode != "satisfy" and gate.better(x["score"], res["score"], mode)):
                return {**x, "whole": True}
        return res
    res = gate.run_eval(ws, job["artifact"])
    if res["ok"] and cfg["confirm"] > 1 and mode != "satisfy" and gate.better(res["score"], incumbent, mode, cfg["min_delta"]):
        runs = [res]
        for _ in range(cfg["confirm"] - 1):     # one failed repeat settles it: the rest would change nothing
            x = gate.run_eval(ws, job["artifact"])
            if not x["ok"]:
                return {**x, "error": f"a repeat evaluation failed: {x.get('error')}"}
            runs.append(x)
        res.update(runs=[x["score"] for x in runs], score=statistics.fmean(x["score"] for x in runs))
    return res


def heldout_file(ws, source) -> Path:
    """Where the held-out evaluator's result on one candidate is kept: under local/, which is never published. An
    agent that could see this score could tune against it, so it is in no prompt, digest, event or tool output."""
    return ws.p("local", "heldout", f"{source.replace('/', '-')}.json")


def score_heldout(ws, source, artifact) -> dict:
    res = gate.run_eval(ws, artifact, ws.cfg["eval"]["heldout_cmd"])
    ws.write_json(heldout_file(ws, source), {"source": source, **res})
    return res


def heldout_confirms(ws, st, res) -> bool:
    """Does this held-out result beat the champion's, less eval.heldout_margin? Any does while the champion has none."""
    champ = st.get("champion") or {}
    ref = ws.read_json(heldout_file(ws, champ["source"]), {}) if champ.get("source") else {}
    bar = ref.get("score") if ref.get("ok") else None
    return bool(res.get("ok")) and gate.better(res["score"], bar, ws.cfg["problem"]["mode"],
                                               -ws.cfg["eval"]["heldout_margin"])


def surprise(ws, st, score) -> dict | None:
    """Is this score's gain over the champion far larger than any gain the run has made before? Larger than
    eval.surprise times the largest earlier champion's gain, once there are two earlier gains to go by. A jump like
    that is more often a candidate that found a blind spot of the evaluator than one that is that much better."""
    factor, mode = ws.cfg["eval"]["surprise"], ws.cfg["problem"]["mode"]
    champ, gains = (st.get("champion") or {}).get("score"), st.get("gains") or []
    if not factor or mode not in ("max", "min") or champ is None or score is None or len(gains) < 2:
        return None
    gain = score - champ if mode == "max" else champ - score
    return {"gain": gain, "largest": max(gains), "factor": factor} if gain > factor * max(gains) else None


REPEAT_BYTES = 512 << 10    # a candidate above this is not compared: its profile takes too much time and space
REPEAT_SECONDS = 30         # nor one whose profile takes longer than this
PROFILE = """import hashlib, json, sys
sys.path.insert(0, sys.argv[1])
from hamstercule import novelty
p = novelty.profile(sys.stdin.buffer.read().decode())
short = lambda c: None if c is None else {hashlib.sha256(repr(k).encode()).hexdigest()[:20]: n for k, n in c.items()}
json.dump({"raw": short(p.raw), "normal": short(p.normal), "tree": short(p.tree), "fingerprint": p.fingerprint}, sys.stdout)
"""


def novelty_file(ws, source) -> Path:
    """What round.skip_repeats keeps of a candidate it had evaluated: {"v", "evaluate", "profile"}. `profile` is None for
    one that cannot be compared; `evaluate` says that this was decided, so that a restart does not decide it again."""
    return ws.p("local", "novelty", f"{source.replace('/', '-')}.json")


def profiled(ws, artifact) -> dict | None:
    """The `novelty.Profile` of a candidate as JSON, each piece as its digest. None for one that cannot be compared: a
    folder, a link, a file that is not text or too large. Made in a process of its own, since an agent wrote the text."""
    rel, why = gate.artifact_path(ws, artifact)
    if why or (ws.root / rel).is_symlink() or not (ws.root / rel).is_file():
        return None
    try:
        with open(ws.root / rel, "rb") as f:
            data = f.read(REPEAT_BYTES + 1)
        if not data or len(data) > REPEAT_BYTES or b"\0" in data:
            return None
        p = subprocess.run([sys.executable, "-I", "-c", PROFILE, str(Path(__file__).resolve().parents[1])],
                           input=data, capture_output=True, timeout=REPEAT_SECONDS)
        got = json.loads(p.stdout) if p.returncode == 0 else None
        return got if got and got["raw"] else None      # nothing but comments: nothing to compare
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def scored_before(ws, todo, v) -> dict:
    """The candidates of this run that have a score, {source: (its profile, its score)}, without those that cannot be
    compared. One scored while round.skip_repeats was off gets its profile now, if its file is still what was scored."""
    rec, st = ws.record(), ws.state()
    found = {key(e): (e["artifact"], e["gate_score"], e.get("t") or 0) for e in rec if e.get("gate_ok") and e.get("artifact")}
    for s in slots(ws, st["round"]):
        g = ws.read_json(rdir(ws, st["round"]) / s["slot"] / "gate.json") or {}
        if g.get("ok"):
            found.setdefault(f"{rid(st['round'])}/{s['slot']}", (g["artifact"], g["score"], None))
    uses = [str(ws.abs(a)) for a in [*(a for a, _, _ in found.values()), *(j["artifact"] for j in todo)]]
    out = {}
    for src, (artifact, score, t) in found.items():
        path = novelty_file(ws, src)
        kept = _kept(path)
        if kept.get("v") != v:
            at = ws.abs(artifact)
            try:                # written to since, or a path that several candidates share: not what was scored
                same = uses.count(str(at)) == 1 and (t is None or at.stat().st_mtime <= t + 1)
            except OSError:
                same = False
            kept = {"v": v, "evaluate": True, "profile": profiled(ws, artifact) if same else None}
            ws.write_json(path, kept)
        if kept.get("profile"):
            out[src] = kept["profile"], score
    return out


def _kept(path) -> dict:
    try:                        # not ws.read_json: these are large, and it would hold every one in memory
        got = json.loads(path.read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def without_repeats(ws, todo) -> list:
    """The candidates among `todo` to evaluate now (round.skip_repeats). A near copy of one that has a score gets a
    gate.json that names it, and no score. One that only resembles a candidate before it in `todo` is left for the
    next step, when that one has its score, or has failed and is nothing to repeat: so of two alike one is evaluated.
    What was decided stays: gate.json is written once, and `novelty_file` says which were to be evaluated."""
    from . import novelty
    v = hashlib.sha256(Path(novelty.__file__).read_bytes()).hexdigest()[:16]     # another version's profiles do not compare
    limit = ws.cfg["round"]["repeat_similarity"]
    as_profile = lambda p: novelty.Profile(p["raw"], p["normal"], p["tree"], p["fingerprint"])
    before = scored_before(ws, todo, v)
    known, now, go = {src: as_profile(p) for src, (p, _) in before.items()}, {}, []
    for job in todo:
        src, path = job["source"], novelty_file(ws, job["source"])
        kept = _kept(path)
        if not kept.get("evaluate"):
            kept = {"v": v, "evaluate": True, "profile": profiled(ws, job["artifact"])}
            mine = kept["profile"] and as_profile(kept["profile"])
            if mine:
                twin = novelty.check_novelty(mine, known, limit)
                if twin.nearest_id is not None and not twin.novel:
                    said = {"source": twin.nearest_id, "similarity": twin.similarity, "score": before[twin.nearest_id][1]}
                    with ws.lock():
                        if not job["path"].exists() and not _kept(path).get("evaluate"):
                            ws.write_json(job["path"], {"ok": None, "score": None, "artifact": job["artifact"], "repeats": said})
                            ws.event("repeat", source=src, repeats=said["source"], similarity=said["similarity"])
                    continue
                if now and not novelty.check_novelty(mine, now, limit).novel:
                    continue
            with ws.lock():
                if job["path"].exists():        # decided meanwhile by another process
                    continue
                ws.write_json(path, kept)
        go.append(job)
        if kept.get("profile") and kept.get("v") == v:
            now[src] = as_profile(kept["profile"])
    return go


def run_gates(ws, todo):
    """Score candidates with the frozen evaluator, and with the held-out one when there is one. Called without the
    workspace lock: this can take minutes. The results are written together, under the lock, once all are in. One
    evaluator that crashes does not lose the others' results: theirs are written, and its error is raised after. So is
    a NoVerdict (the machinery failed, not the candidate), unless there is a real crash to raise, which it would hide.
    A hub's workspace has `ready`, which raises NoVerdict before anything is scored when no candidate could be finished.
    With round.skip_repeats on, near copies of scored candidates are taken out first (`without_repeats`)."""
    if todo and not todo[0].get("final") and ws.cfg["round"]["skip_repeats"]:
        todo = without_repeats(ws, todo)
    if not todo:
        return
    ready = getattr(ws, "ready", None)
    if ready:
        ready()
    champ = ws.state().get("champion") or {}
    incumbent, held = champ.get("score"), ws.cfg["eval"]["heldout_cmd"]
    if held and champ.get("source") and not heldout_file(ws, champ["source"]).exists():
        # what a candidate's held-out score is compared with: the champion's, scored once (usually the baseline's)
        score_heldout(ws, champ["source"], champ.get("stored") or champ["artifact"])
    from . import replay
    judge = replay.evaluator_digest(ws) if noise_gate(ws) else None

    def one(job):
        try:
            capture = not job.get("final") and ws.cfg["round"].get("audit_runs_per_day")
            if capture:
                try:                # bookkeeping for a later replay: its errors never cost a candidate its score
                    digest = replay.artifact_digest(ws, job["artifact"])
                    evaluator = replay.evaluator_digest(ws)
                    capture = digest and not ws.tampered()
                except Exception:
                    capture = False
            res = evaluate(ws, job, incumbent)
            if judge and res.get("ok") and not job.get("final") and not ws.tampered():
                res["evaluator_sha256"] = judge         # `weigh` compares only scores of one evaluator
            if capture:
                try:                # kept only if what was scored, and what scored it, stood still the whole time
                    if (not ws.tampered() and evaluator == replay.evaluator_digest(ws)
                            and digest == replay.artifact_digest(ws, job["artifact"])):
                        res.update(artifact_sha256=digest, evaluator_sha256=evaluator)
                except Exception:
                    pass
            if held and res.get("ok") and not job.get("final"):
                score_heldout(ws, job["source"], job["artifact"])
            return res
        except Exception as e:      # not written: the next step scores this one again
            return e
    with ThreadPoolExecutor(max_workers=min(4, len(todo))) as ex:
        results = list(ex.map(one, todo))
    with ws.lock():
        for job, res in zip(todo, results):
            if isinstance(res, Exception):
                continue
            ws.write_json(job["path"], res)
            if res.get("kept"):         # by `final_look`: nothing ran
                continue
            ws.event("scored", source=job["source"], ok=bool(res.get("ok")), score=res.get("score"),
                     seconds=res.get("seconds"), **({"final": True} if job.get("final") else {}),
                     **({} if res.get("ok") else {"error": str(res.get("error", ""))[:300]}))
    raised = [x for x in results if isinstance(x, Exception)]
    if raised:
        raise next((x for x in raised if not isinstance(x, gate.NoVerdict)), raised[0])


def champion_scores(ws, champ, evaluator) -> tuple:
    """The champion's single scores by this evaluator (its digest), at least eval.noise_samples of them, and '' or why
    there are fewer. It is scored again for those it lacks. Each is kept as it comes in, so that neither a later
    candidate nor a restart pays for it again. Another champion or evaluator starts anew, from the scores in the
    champion's own gate.json (or baseline.json) if this evaluator gave them, and to the artifact as it was promoted:
    [ablation] may have reduced it."""
    from . import replay
    path, whose = ws.p("local", "champion-scores.json"), {"champion": named(champ), "evaluator": evaluator}
    kept = ws.read_json(path) or {}
    if {k: kept.get(k) for k in whose} != whose:
        src = str(champ["source"])
        g = ws.read_json(ws.p("baseline.json") if src == "baseline" else ws.p("rounds", src, "gate.json")) or {}
        same = g.get("evaluator_sha256") == evaluator and g["artifact"] == gate.artifact_path(ws, champ["artifact"])[0]
        kept = {**whose, "scores": (g.get("runs") or [g["score"]]) if same else []}
    while len(kept["scores"]) < ws.cfg["eval"]["noise_samples"]:
        res = gate.run_eval(ws, champ.get("stored") or champ["artifact"])
        if ws.tampered() or replay.evaluator_digest(ws) != evaluator:
            raise gate.NoVerdict("the evaluator changed while the champion was scored again")
        if not res["ok"]:
            return kept["scores"], f"the champion failed when it was scored again: {res.get('error')}"
        kept["scores"].append(res["score"])
        ws.write_json(path, kept)
    return kept["scores"], ""


def weigh(ws, champ, scores, evaluator) -> dict:
    """Is a candidate with these single scores better than the champion by more than noise (`gates.evaluate_gates`)?
    The runs of the two sides are not paired: the evaluator is given no seed."""
    cfg, mode = ws.cfg["eval"], ws.cfg["problem"]["mode"]
    known, why = champion_scores(ws, champ, evaluator)
    out = {"champion": named(champ), "scores": [len(scores), len(known)], "confidence": cfg["noise_confidence"],
           **({"why": why} if why else {})}
    how = {"paired": False, "confidence": cfg["noise_confidence"]}
    try:
        report = gates.evaluate_gates(scores, known, mode, min_delta=max(0.0, cfg["min_delta"]),
                                      min_samples=cfg["noise_samples"], **how)
        ci = gates.bootstrap_delta_ci(scores, known, mode, **how)       # the same interval, with its upper end
    except ValueError as e:         # the champion has no score at all, or the scores are too large to compare
        return {**out, "passed": False, "failed": ["bootstrap_ci" if known else "samples"], "why": why or str(e)}
    return {**out, "passed": report.passed, "failed": report.failed_gates, "improvement": ci.delta, "low": ci.low,
            "high": ci.high}


def weigh_in(ws, todo):
    """Compare candidates that beat the champion's score with the champion by the single scores of both (`weigh`), and
    keep what came of it in their gate.json. Called without the workspace lock, as `run_gates` is: the champion may have
    to be scored again first. A NoVerdict comes out, for the caller to try again later."""
    ready = getattr(ws, "ready", None)
    if ready:
        ready()
    champ = ws.state()["champion"]
    for job in todo:
        g = job["weigh"]
        noise = weigh(ws, champ, g["runs"], g["evaluator_sha256"])
        with ws.lock():
            ws.write_json(job["path"], {**g, "noise": noise})
            ws.event("weighed", source=job["source"],
                     **{k: noise.get(k) for k in ("passed", "failed", "improvement", "low", "high")})


def exit_verify(ws, st):
    """Decide what each draft is worth, then close the round. With [ablation] enabled the draft that would become the
    champion is taken apart first: what was decided is kept in the round's ablation.json, and the phase `ablate`
    closes the round. It is decided once, since `hold` tells people of what it holds back."""
    r, rd, R = st["round"], rdir(ws, st["round"]), rid(st["round"])
    mode = ws.cfg["problem"]["mode"]
    checked = set(to_verify(ws, st, r))
    entries, verdicts, before = [], [], {key(e): e for e in ws.record()}
    for s in slots(ws, r):
        slot, d = s["slot"], rd / s["slot"]
        claim = read_claim(ws, st, r, slot)
        e = {"round": r, "slot": slot, "direction": s["direction"], "status": "no_draft", "method": "",
             "summary": "", "claimed_score": None, "gate_ok": None, "gate_score": None, "champion": False,
             "objections": [], "confirmed": 0, "draft": ws.rel(d / "draft.md"), "work": s["work"],
             "resume": "", "t": int(time.time()), "mode": s.get("mode", "refine"), "parent": s.get("base"),
             "also": s.get("also") or [], "approach": "", "near": None,
             "node": task_field(st, f"{R}.prove.{slot}", "node"), "commit": task_field(st, f"{R}.prove.{slot}", "sub")}
        # Descriptive labels captured at submission. They never affect who can verify a result.
        for label in ("family", "model", "model_source"):
            value = task_field(st, f"{R}.prove.{slot}", label)
            if value:
                e[label] = value
        e.update({k: s[k] for k in ("blind_pair", "revisit_of", "island", "prefer_family") if s.get(k)})
        entries.append(e)
        if not claim:
            continue
        cand = claim.get("candidate") if isinstance(claim.get("candidate"), dict) else None
        twin = nearest(claim.get("approach"), [x for k, x in before.items() if k not in (e["parent"], *e["also"])])
        e.update(status=claim["status"], method=claim.get("method", ""), summary=claim.get("summary", ""),
                 resume=claim.get("resume", ""), claimed_score=(cand or {}).get("claimed_score"),
                 artifact=(cand or {}).get("artifact"), approach=str(claim.get("approach") or ""),
                 near=key(twin) if twin else None)
        if claim["status"] != "complete":
            continue
        if cand:
            g = ws.read_json(d / "gate.json", {"ok": False, "error": "the gate did not run"})
            if g.get("repeats"):        # never evaluated: neither a failure nor a score
                e.update(status="repeat", repeats=g["repeats"])
                continue
            e.update(gate_ok=bool(g.get("ok")), gate_score=g.get("score"))
            if g.get("artifact_sha256"):
                e.update(artifact_sha256=g["artifact_sha256"], evaluator_sha256=g["evaluator_sha256"])
            beat = combined(e, before)
            if not g.get("ok"):
                e["objections"].append({"by": "gate", "severity": "fatal", "text": g.get("error", "gate failed")})
            elif not all(gate.better(g["score"], stands(x)[1], mode) for x in beat):
                them = ", ".join(f"{key(x)} at {stands(x)[1]}" for x in beat)    # a combination earns its place
                e["objections"].append({"by": "gate", "severity": "major", "text": "a combination is kept only if it "
                                        f"scores better than both results it combines ({them}); this one scored {g['score']}"})
            if e["objections"]:
                e["status"] = "rejected"
                continue
        if slot not in checked:         # the gate's number stands; nobody was asked to verify what changes nothing
            e["status"] = "scored"
            continue
        ok, families = True, set()
        for tid, path, _ in solo_tasks(ws, r, slot):
            v = ws.read_json(path) if tid not in st["failed"] else None
            by = tid.split(".", 2)[2]
            if not isinstance(v, dict):
                ok = False
                e["objections"].append({"by": by, "severity": "fatal",
                                        "text": "the verifier produced no valid verdict, so the draft is unverified"})
                continue
            ok &= v.get("verdict") == "accept"
            if v.get("verdict") == "accept":
                families.add((who(ws, st, tid) or {}).get("family"))
            e["confirmed"] += len(v.get("confirmed", []))
            e["objections"] += [{"by": by, **o} for o in v.get("objections", [])]
            verdicts.append((slot, tid, v))
        e["status"] = "accepted" if ok else "rejected"
        if ok and cand:
            hold(ws, st, e, families - {None})

    return decide(ws, st, entries, verdicts)


def decide(ws, st, entries, verdicts):
    """Close the round with its best verified draft. With [ablation] enabled one that would become the champion is taken
    apart first: what was decided so far is kept in the round's ablation.json, and the phase `ablate` closes it."""
    from . import replay
    mode, champ, best = ws.cfg["problem"]["mode"], st.get("champion") or {}, None
    for e in entries:
        if e["status"] == "accepted" and e["gate_ok"]:
            if best is None or gate.better(e["gate_score"], best["gate_score"], mode):
                best = e
    if (best and ws.cfg["ablation"]["enabled"]
            and gate.better(best["gate_score"], champ.get("score"), mode, ws.cfg["eval"]["min_delta"])):
        surface = ablation_surface(ws, st, best)
        why = left_whole(ws, st, best, surface)
        if not why:
            try:        # its own code runs before it is promoted: what the verifiers saw is known by its digest
                if surface == "repo":
                    base_sha = repo_base(ws, st, best)
                    art_seal = sealed(ws, best["artifact"]) if best.get("artifact") else None
                    ws.write_json(rdir(ws, st["round"]) / "ablation.json", {
                        "source": key(best), "slot": best["slot"], "champion": champ,
                        "surface": "repo", "repo": {"base": base_sha, "winner": best["commit"]},
                        "evaluator": replay.evaluator_digest(ws),
                        "artifacts": [None, art_seal],
                        "others": {e["slot"]: sealed(ws, e["artifact"]) for e in entries
                                   if e is not best and e["status"] == "accepted" and e["gate_ok"] and e.get("artifact")},
                        "entries": entries, "verdicts": verdicts})
                else:
                    base, src = sides(ws, champ, best)
                    ws.write_json(rdir(ws, st["round"]) / "ablation.json", {
                        "source": key(best), "slot": best["slot"], "champion": champ,
                        "evaluator": replay.evaluator_digest(ws),
                        "artifacts": [seal(digests(base, src.name)), seal(digests(src))],
                        "others": {e["slot"]: sealed(ws, e["artifact"]) for e in entries
                                   if e is not best and e["status"] == "accepted" and e["gate_ok"]},
                        "entries": entries, "verdicts": verdicts})
                return "ablate"
            except Exception as x:
                why = f"it could not be taken apart: {_why(ws, x)}"
        ablated(ws, best, {"why": why})
    return close_round(ws, st, entries, verdicts, best)


def combined(e, before) -> list:
    """The attempts a combination has to score better than: both of those it combines. None for any other attempt."""
    return [before[k] for k in (e["parent"], *e["also"]) if k in before] if e["mode"] == "combine" else []


def close_round(ws, st, entries, verdicts, best):
    """Promote the best verified draft when it beats the champion, update the record and the ledger, close the round."""
    r, rd, R = st["round"], rdir(ws, st["round"]), rid(st["round"])
    mode, min_delta = ws.cfg["problem"]["mode"], ws.cfg["eval"]["min_delta"]
    champ = st.get("champion")
    artifact, score = stands(best) if best else (None, None)
    st["improved"] = False
    weighed = noise_gate(ws) and champ
    for e in entries if weighed else ():        # for the record: what came of comparing it with this very champion
        noise = (ws.read_json(rd / e["slot"] / "gate.json") or {}).get("noise") or {}
        if noise.get("champion") == named(champ):
            e["noise"] = noise
    if best and gate.better(score, (champ or {}).get("score"), mode, min_delta) and (
            not weighed or (best.get("noise") or {}).get("passed")):
        if (champ or {}).get("score") is not None and mode != "satisfy":    # what a later jump is measured against
            st.setdefault("gains", []).append(abs(score - champ["score"]))
        tag = f"{R}-{best['slot']}"
        stored = None
        if ws.cfg["eval"]["copy_champion"]:
            stored = gate.store_copy(ws, artifact, tag)
        ab = best.get("ablation") or {}
        commit = ab["commit"] if ab.get("adopted") and ab.get("commit") else best.get("commit")
        st["champion"] = {"score": score, "artifact": artifact, "stored": ws.rel(stored),
                          "source": f"{R}/{best['slot']}", "round": r,
                          "commit": commit, "node": best.get("node"),
                          "previous": (champ or {}).get("score")}
        if ab.get("adopted") and ab.get("unpruned_commit"):
            st["champion"]["unpruned_commit"] = ab["unpruned_commit"]
        if artifact != best["artifact"]:
            st["champion"]["reduced_from"] = {"artifact": best["artifact"], "score": best["gate_score"]}
        best["champion"] = True
        st["improved"] = True
        if mode == "satisfy":
            st["solved"] = True
        ws.event("champion", **st["champion"])
    audits.sample(entries, ws.cfg["round"]["audit_percent"])
    for e in entries:
        ws.append_jsonl(ws.p("record.jsonl"), e)
    ws.write_json(rd / "results.json", entries)
    added = enter_ledger(ws, st, verdicts, {e["slot"]: e for e in entries})
    if best and best.get("ablation"):
        added += ablation_facts(ws, st, best)
    learned(ws, st, entries)
    ws.write_text(ws.p("ledger.md"), render.ledger_md(ws))
    ws.write_text(ws.p("record.md"), render.record_md(ws))

    # A stall changes what the next round does, in steps: after one round without a better champion one more
    # slot starts afresh; every stall_rounds-th such round the next plan must ask the literature a question,
    # the run spreads out again, and one slot combines the best results of two different lines.
    st["stall"] = 0 if st["improved"] else st["stall"] + 1
    every = ws.cfg["budget"]["stall_rounds"]
    if st["stall"] and every and st["stall"] % every == 0:
        st["lit_due"] = st["combine_due"] = st["respread"] = True
    ws.write_text(rd / "summary.md", render.round_summary(ws, st, added))
    ws.event("round_closed", round=r, improved=st["improved"], stall=st["stall"])
    why = stop_reason(ws, st)
    if why:
        st["stop_reason"] = why
        return "rescore"
    forget(st)
    st["round"] += 1
    return "plan"


# --------------------------------------------------------------------------- the winner, taken apart ([ablation])

ABLATE_BYTES = 500 << 20    # an artifact above this is not copied for trials; `gate.store_copy` keeps none either
CUT_BYTES = 64 << 20        # of changed files that are compared by line: both versions of each are held in memory
CUT_SECONDS = 30            # and that takes no longer: difflib can take days over two files an agent wrote
CUT = ("import pickle, sys; sys.path.insert(0, sys.argv[1]); from hamstercule import ablation; "
       "pickle.dump(ablation.decompose_diff(*pickle.load(sys.stdin.buffer)), sys.stdout.buffer)")


def artifact_files(at, name) -> dict:
    """An artifact's files by their path in it, a single file under `name`; Python's bytecode is no part of it.
    ValueError for an artifact that cannot be copied file by file."""
    found = {name: at}
    if at.is_dir() and not at.is_symlink():
        found = {p.relative_to(at).as_posix(): p for p in sorted(at.rglob("*"))
                 if (p.is_symlink() or not p.is_dir()) and "__pycache__" not in p.relative_to(at).parts}
    if any(p.is_symlink() or not p.is_file() for p in found.values()):
        raise ValueError(f"{at.name} is gone, or it is or holds a link or a special file")
    if sum(p.stat().st_size for p in found.values()) > ABLATE_BYTES:
        raise ValueError(f"{at.name} is larger than {ABLATE_BYTES >> 20} MB")
    return found


def digests(at, name="") -> dict:
    """The digest of each of an artifact's files, by its path there."""
    return {n: fingerprint(p)["sha"] for n, p in artifact_files(at, name or at.name).items()}


def seal(x) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()


def sealed(ws, artifact) -> str | None:
    """What an artifact holds now, as one digest; None for one that is gone or cannot be copied file by file."""
    try:
        return seal(digests(ws.abs(artifact)))
    except (OSError, ValueError):
        return None


def sides(ws, champ, e) -> tuple:
    """What a winner's artifact is compared with, the old champion's, and that artifact."""
    return ws.abs(champ.get("stored") or champ["artifact"]), ws.abs(e["artifact"])


def _block_name(b, old) -> dict:
    """A block in words. `what`: where it is in the artifact or commit as handed in, as "`solver.py` lines 10-14,
    `step`", or "the removal of" a file or of lines, by their place in the base: it is without that removal when the
    file is there. A path and names in code, in plain letters, are all of the prover's that it holds, since the
    ledger, which every agent trusts, says it too. `text`, where there is no such name: the block's first line, for
    the record."""
    path = "`" + re.sub(r"[^\w./+-]+", "_", b.path, flags=re.ASCII)[-80:] + "`"
    if not b.edits:
        return {"what": f"the removal of {path}" if b.content is None else
                f"{path} ({'a new file' if b.base_sha is None else 'the whole file'})"}
    new = [e for e in b.edits if e.new_hi > e.new_lo]
    spans = [(e.new_lo + 1, e.new_hi) for e in new] or [(e.old_lo + 1, e.old_hi) for e in b.edits]
    (lo, hi), many = spans[0], len(spans) > 1
    rows = [f"{x}-{y}" if y > x else f"{x}" for x, y in spans]
    where = (f"{'' if new else 'the removal of '}{path} line{'s' if many or hi > lo else ''} {', '.join(rows[:3])}"
             + (f" and {len(rows) - 3} more" if len(rows) > 3 else ""))
    if re.fullmatch(r"[\w.]+(, [\w.]+)*", b.symbol, re.ASCII):
        return {"what": f"{where}, `{messages.label(b.symbol, 60)}`"}
    text = b"".join(e.new for e in new) or b"\n".join(old[b.path].splitlines()[lo - 1:hi])
    first = next((ln for ln in text.decode(errors="replace").splitlines() if ln.strip()), "")
    return {"what": where, "text": messages.label(first, 60, code=True)}


@dataclass
class Cut:
    """What a winner changed in the old champion's artifact, as blocks, and how to write it with only some of them."""
    base: Path          # the old champion's artifact
    src: Path           # the winner's
    was: dict           # `digests` of the first
    now: dict           # and of the second
    whole: set          # the files among those that differ of which `old` and `new` hold only the digest
    old: dict           # {path: bytes} of the files that differ, as the old champion has them
    new: dict           # and as the winner has them
    blocks: list

    def write(self, files, dst):
        """The winner's artifact at `dst`, where nothing is yet, with the files that differ as `files` has them.

        The winner's own code ran since it was verified, and can have left a link to a file outside the run: none is
        followed, and a copy that is not what was verified is an error before anything is done with it."""
        if self.src.resolve() != self.src or dst.is_relative_to(self.src):
            raise ValueError("its path leads through a link, or it holds the place its parts are written to")
        artifact_files(self.src, self.src.name)         # before one is opened: plain files, not too many bytes
        dst.parent.mkdir(parents=True, exist_ok=True)
        single = self.src.is_file()
        if single:
            shutil.copy2(self.src, dst, follow_symlinks=False)
        else:
            shutil.copytree(self.src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        if digests(dst) != self.now:
            raise ValueError("the winner's artifact changed while its parts were scored")
        for d in [] if single else [dst, *(p for p in dst.rglob("*") if p.is_dir())]:
            d.chmod(d.stat().st_mode | 0o700)           # nothing can be changed in a read-only folder, or removed
        for name in sorted({*self.old, *self.new}, key=lambda n: (n in files, n)):      # what goes makes room first
            at, was = (dst, self.base) if single else (dst / name, self.base / name)
            data = files.get(name)
            if data == self.new.get(name):
                continue
            if at.parent.resolve() != at.parent:
                raise ValueError("a folder of the copy was swapped for a link")
            mode = None if data is None else (was if data == self.old.get(name) else at).stat().st_mode
            at.unlink(missing_ok=True)
            if data is None:
                for d in at.parents:
                    if d == dst or any(d.iterdir()):
                        break
                    d.rmdir()
                continue
            at.parent.mkdir(parents=True, exist_ok=True)
            if name in self.whole:
                shutil.copyfile(was, at, follow_symlinks=False)
                if fingerprint(at)["sha"] != self.was[name]:
                    raise ValueError("the old champion's artifact changed while the winner's parts were scored")
            else:
                at.write_bytes(data)
            at.chmod(mode)          # but not its old time: a build in the folder would go on using what it made before

    def name(self, b) -> dict:
        return _block_name(b, self.old)


@dataclass
class RepoCut:
    """What a winner changed in repository commits (base..winner, excluding WS/ and protected paths), as blocks,
    and how to lay out or commit a subset of them without touching the hub's working tree or index."""
    base_sha: str
    winner_sha: str
    old_entries: dict   # {path: (mode, blob_sha)}
    new_entries: dict   # {path: (mode, blob_sha)}
    mode_changes: dict  # {path: new_mode} for files whose content did not change
    whole: set          # files not compared by line: `old` and `new` hold only a placeholder with the blob sha
    old: dict           # {path: bytes}
    new: dict           # {path: bytes}
    blocks: list
    artifact: str | None
    artifact_seal: str | None

    def name(self, b) -> dict:
        return _block_name(b, self.old)

    def _copy_artifact(self, ws, dst):
        if not self.artifact:
            return
        rel, why = gate.artifact_path(ws, self.artifact)
        if why or not rel.startswith(WS + "/"):
            return
        src = ws.abs(rel)
        if src.resolve() != src or dst.resolve().is_relative_to(src.resolve()):
            raise ValueError("the winner's artifact path leads through a link, or holds the trial worktree")
        artifact_files(src, src.name)
        if self.artifact_seal is not None and seal(digests(src)) != self.artifact_seal:
            raise ValueError("the winner's artifact changed while its parts were scored")
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(dst.resolve()):
            raise ValueError("a folder of the trial worktree was swapped for a link")
        if src.is_file():
            shutil.copy2(src, target, follow_symlinks=False)
        else:
            shutil.copytree(src, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        if self.artifact_seal is not None and seal(digests(target)) != self.artifact_seal:
            raise ValueError("the winner's artifact changed while its parts were scored")

    def write(self, ws, files, dst):
        """Overlay `files` onto a freshly checked-out scratch worktree at `dst` (at `base_sha`)."""
        ws_dir = dst / WS
        if ws_dir.exists() or ws_dir.is_symlink():
            shutil.rmtree(ws_dir, ignore_errors=True) if ws_dir.is_dir() and not ws_dir.is_symlink() else ws_dir.unlink()
        root_real = dst.resolve()
        for name, mode in self.mode_changes.items():
            at = dst / name
            if at.exists() and not at.is_symlink() and at.parent.resolve().is_relative_to(root_real):
                at.chmod(0o755 if mode == "100755" else 0o644)
        for name in sorted({*self.old, *self.new}, key=lambda n: (n in files, n)):
            data = files.get(name)
            if data == self.old.get(name):
                continue
            at = dst / name
            if not at.parent.resolve().is_relative_to(root_real):
                raise ValueError("a folder of the trial worktree was swapped for a link")
            at.unlink(missing_ok=True)
            if data is None:
                for d in at.parents:
                    if d == dst or any(d.iterdir()):
                        break
                    d.rmdir()
                continue
            at.parent.mkdir(parents=True, exist_ok=True)
            if name in self.whole:
                mode, blob = self.new_entries[name]
                raw = gitio.git(ws.root, "cat-file", "blob", blob, binary=True)
                at.write_bytes(raw)
            else:
                mode = (self.new_entries.get(name) or self.old_entries[name])[0]
                at.write_bytes(data)
            at.chmod(0o755 if mode == "100755" else 0o644)
        self._copy_artifact(ws, dst)

    def commit(self, ws, files, message, index) -> str:
        """Materialize a workspace-stripped commit with `files` on top of `base_sha`, using a scratch index."""
        env = {"GIT_INDEX_FILE": str(index), **gitio.IDENT}
        Path(index).unlink(missing_ok=True)
        try:
            gitio.git(ws.root, "read-tree", self.base_sha, env=env)
            gitio.git(ws.root, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", WS, env=env)
            entries, removals = [], []
            for name, mode in sorted(self.mode_changes.items()):
                line = gitio.git(ws.root, "ls-tree", "-z", self.base_sha, "--", name, raw=True)
                if line:
                    head = line.partition("\t")[0].split()
                    if len(head) == 3:
                        entries.append((mode, head[2], name))
            for name in sorted({*self.old, *self.new}):
                data = files.get(name)
                if data == self.old.get(name):
                    continue
                if data is None:
                    removals.append(name)
                    continue
                if name in self.whole:
                    mode, blob = self.new_entries[name]
                else:
                    mode = (self.new_entries.get(name) or self.old_entries[name])[0]
                    p = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=ws.root,
                                       input=data, capture_output=True, env={**os.environ, **env}, timeout=600)
                    if p.returncode:
                        raise HamError(f"git hash-object failed: {p.stderr.decode(errors='replace').strip()[-400:]}")
                    blob = p.stdout.decode().strip()
                entries.append((mode, blob, name))
            for i in range(0, len(removals), 200):
                gitio.git(ws.root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--",
                          *removals[i:i + 200], env=env)
            for i in range(0, len(entries), 200):
                args = [x for m, b, n in entries[i:i + 200] for x in ("--cacheinfo", f"{m},{b},{n}")]
                gitio.git(ws.root, "update-index", "--add", *args, env=env)
            tree = gitio.git(ws.root, "write-tree", env=env)
        finally:
            Path(index).unlink(missing_ok=True)
        if gitio.git(ws.root, "rev-parse", f"{self.base_sha}^{{tree}}") == tree:
            return self.base_sha
        raw = gitio.git(ws.root, "commit-tree", tree, "-p", self.base_sha, "-m", message, env=env)
        return gitio.strip_workspace(ws.root, raw, self.base_sha, message, index)


def decompose(*args):
    """`ablation.decompose_diff`, in a process of its own that can be ended. None when it takes too long, or breaks."""
    try:
        p = subprocess.run([sys.executable, "-I", "-c", CUT, str(Path(__file__).resolve().parents[1])],
                           input=pickle.dumps(args), capture_output=True, timeout=CUT_SECONDS)
    except subprocess.TimeoutExpired:
        return None
    return None if p.returncode else pickle.loads(p.stdout)


def cut_up(ws, saved, e) -> Cut:
    """What a winner changed in the old champion's artifact, cut into blocks; ValueError when the two cannot be
    compared. It is always the champion's, which was verified, and never the attempt the winner was built on: a block
    left out of that comparison could bring back what a verifier rejected."""
    from . import ablation
    cfg, (base, src) = ws.cfg["ablation"], sides(ws, saved["champion"], e)
    single = src.is_file()
    if base.is_file() != single:
        raise ValueError("one of the two artifacts is a folder and the other is not")
    was, now = digests(base, src.name), digests(src)
    if [seal(was), seal(now)] != saved["artifacts"]:
        raise ValueError("one of the two artifacts changed after the winner was verified")
    differ, both = sorted(n for n in {*was, *now} if was.get(n) != now.get(n)), ((base, was), (src, now))
    at = lambda top, n: top if single else top / n                                         # noqa: E731
    size = {n: max(at(top, n).stat().st_size for top, its in both if n in its) for n in differ}
    large = {n for n in differ if size[n] > ablation.LARGE}
    part = lambda files, big: {n: v for n, v in files.items() if (n in large) == big}      # noqa: E731
    every = set(differ)     # `whole`: files not compared by line: each is one block, and only its digest is held
    for whole in [every] if saved.get("by_file") else [large, every]:
        if sum(size[n] for n in differ if n not in whole) > CUT_BYTES:
            continue
        old, new = ({n: b"\0" + its[n].encode() if n in whole else at(top, n).read_bytes() for n in differ if n in its}
                    for top, its in both)
        blocks = decompose(part(old, False), part(new, False), cfg["granularity"], cfg["max_blocks"])
        if blocks is not None:
            saved["by_file"] = whole is every       # for a retry: trials of other blocks would say nothing about its own
            break
    else:
        raise ValueError("no way was found to cut its change into blocks")
    for x in ablation.decompose_diff(part(old, True), part(new, True), "file", 1):          # and those are never tried
        blocks.append(replace(x, id=f"B{len(blocks) + 1:02d}", status="unablated_kept"))
    return Cut(base, src, was, now, whole, old, new, blocks)


def _repo_diff(ws, base_sha, winner_sha) -> tuple[dict, dict, dict]:
    """Changed regular files between `base_sha` and `winner_sha`, excluding WS/ and protected paths:
    (old_entries, new_entries, mode_changes) where entries map path -> (mode, blob_sha)."""
    out = gitio.git(ws.root, "diff", "--raw", "--no-abbrev", "-z", "--no-renames", base_sha, winner_sha, raw=True)
    parts = out.split("\0")
    old_entries, new_entries, mode_changes = {}, {}, {}
    i = 0
    while i + 1 < len(parts):
        meta, path = parts[i], parts[i + 1]
        i += 2
        if not meta.startswith(":") or not path:
            continue
        if path == WS or path.startswith(WS + "/") or ws.protected(path):
            continue
        old_mode, new_mode, old_sha, new_sha, _status = meta[1:].split()
        if old_mode not in ("000000", "100644", "100755") or new_mode not in ("000000", "100644", "100755"):
            raise ValueError(f"it changes a link or submodule ({path})")
        if old_sha == new_sha:
            if old_mode != new_mode and new_mode != "000000":
                mode_changes[path] = new_mode
            continue
        if old_mode != "000000":
            old_entries[path] = (old_mode, old_sha)
        if new_mode != "000000":
            new_entries[path] = (new_mode, new_sha)
    return old_entries, new_entries, mode_changes


def repo_base(ws, st, e) -> str | None:
    """The commit a winner's repository changes are measured against (and materialized on top of), or None."""
    winner = e.get("commit")
    if not winner or not gitio.rev(ws.root, winner):
        return None
    winner_sha = gitio.rev(ws.root, winner)
    champ = st.get("champion") or {}
    prove_tid = f"{rid(e['round'])}.prove.{e['slot']}"
    for cand in (task_field(st, prove_tid, "base"), champ.get("commit"),
                 gitio.rev(ws.root, gitio.CHAMPION), gitio.rev(ws.root, f"{winner_sha}^")):
        if not cand:
            continue
        sha = gitio.rev(ws.root, cand)
        if sha and sha != winner_sha and gitio.git_rc(ws.root, "merge-base", "--is-ancestor", sha, winner_sha)[0] == 0:
            return sha
    return None


def repo_has_changes(ws, base_sha, winner_sha) -> bool:
    """True when `base_sha..winner_sha` changes at least one path outside WS/ and eval.protected."""
    try:
        old_e, new_e, modes = _repo_diff(ws, base_sha, winner_sha)
        return bool(old_e or new_e or modes)
    except (HamError, ValueError):
        return False


def ablation_surface(ws, st, e) -> str:
    """Which surface (`"repo"` or `"artifact"`) a winner is ablated on."""
    surface = ws.cfg["ablation"]["surface"]
    if surface in ("repo", "artifact"):
        return surface
    base_sha = repo_base(ws, st, e)
    if base_sha and repo_has_changes(ws, base_sha, e["commit"]):
        return "repo"
    return "artifact"


def repo_cut_up(ws, saved, e) -> RepoCut:
    """What a winner changed in repository commits (base..winner), cut into blocks; ValueError when invalid."""
    from . import ablation
    cfg, repo = ws.cfg["ablation"], saved["repo"]
    base_sha, winner_sha = repo["base"], repo["winner"]
    if not (gitio.rev(ws.root, base_sha) and gitio.rev(ws.root, winner_sha)):
        raise ValueError("the winner's or base commit is gone")
    art = e.get("artifact")
    art_seal = saved["artifacts"][1] if art else None
    if art and art_seal is not None and sealed(ws, art) != art_seal:
        raise ValueError("the winner's artifact changed after it was verified")
    old_e, new_e, mode_changes = _repo_diff(ws, base_sha, winner_sha)
    differ = sorted({*old_e, *new_e})
    shas = [sha for _, sha in (*old_e.values(), *new_e.values())]
    sizes = gitio.blob_sizes(ws.root, shas) if shas else {}
    size = {n: max((sizes[its[n][1]] for its in (old_e, new_e) if n in its), default=0) for n in differ}
    large = {n for n in differ if size[n] > ablation.LARGE}
    part = lambda files, big: {n: v for n, v in files.items() if (n in large) == big}      # noqa: E731
    every = set(differ)
    for whole in [every] if saved.get("by_file") else [large, every]:
        if sum(size[n] for n in differ if n not in whole) > CUT_BYTES:
            continue
        need = [sha for its in (old_e, new_e) for n, (_, sha) in its.items() if n not in whole]
        blobs = gitio.read_blobs(ws.root, need) if need else {}
        old = {n: b"\0" + old_e[n][1].encode() if n in whole else blobs[old_e[n][1]] for n in differ if n in old_e}
        new = {n: b"\0" + new_e[n][1].encode() if n in whole else blobs[new_e[n][1]] for n in differ if n in new_e}
        blocks = decompose(part(old, False), part(new, False), cfg["granularity"], cfg["max_blocks"])
        if blocks is not None:
            saved["by_file"] = whole is every
            break
    else:
        raise ValueError("no way was found to cut its change into blocks")
    for x in ablation.decompose_diff(part(old, True), part(new, True), "file", 1):
        blocks.append(replace(x, id=f"B{len(blocks) + 1:02d}", status="unablated_kept"))
    return RepoCut(base_sha, winner_sha, old_e, new_e, mode_changes, whole, old, new, blocks, art, art_seal)


def left_whole(ws, st, e, surface=None) -> str:
    """Why this winner is promoted with no look at its change, or ''."""
    cfg = ws.cfg["ablation"]
    if ws.cfg["problem"]["mode"] == "satisfy" and not cfg["allow_satisfy"]:
        return "in mode satisfy a winner is taken apart only with ablation.allow_satisfy"
    if not st.get("champion"):
        return "there was no champion before it to compare it with"
    if surface is None:
        surface = ablation_surface(ws, st, e)
    if surface == "repo":
        base_sha = repo_base(ws, st, e)
        if not base_sha:
            return "ablation.surface is repo, and this winner has no repository commit to compare with a base commit"
        if not repo_has_changes(ws, base_sha, e["commit"]):
            return "its repository commit makes no change outside .hamstercule/ and protected paths"
    elif ws.abs(e["draft"]).resolve().is_relative_to(ws.abs(e["artifact"]).resolve()):
        return "its artifact is a folder that the run itself writes to, so whether it changes cannot be seen"
    rec, line = {key(x): x for x in ws.record()}, [e["parent"], *e["also"]]
    while line:         # what it was built on, back to the champion: a former one's repairs need not be in this one
        x = rec.pop(line.pop(), None)
        if x and key(x) != st["champion"]["source"]:
            if x["status"] == "rejected" and any(o.get("by") != "gate" for o in x["objections"]):
                return (f"it goes back to {key(x)}, which was rejected: the part that puts right what was wrong there "
                        "need not move the score")
            line += [x.get("parent"), *(x.get("also") or [])]
    return ""


def stale(ws, st, saved) -> str:
    """Why trials of a winner would be compared with something else than it was, or ''."""
    from . import replay
    if st.get("champion") != saved["champion"]:
        return "the champion changed after it was compared with it"
    if saved.get("surface") == "repo":
        repo = saved.get("repo") or {}
        if not (gitio.rev(ws.root, repo.get("base")) and gitio.rev(ws.root, repo.get("winner"))):
            return "the winner's or base commit is gone"
    return "" if replay.evaluator_digest(ws) == saved["evaluator"] else "the evaluator changed after it was scored"


def pending_ablation(ws, st) -> list:
    """The round's winner while its change is being taken apart, as `run_ablation` takes it; [] once ablation.json has
    the outcome, or when [ablation] was switched off meanwhile."""
    path = rdir(ws, st["round"]) / "ablation.json"
    saved = ws.read_json(path) or {}
    e = next((x for x in saved.get("entries") or [] if x["slot"] == saved.get("slot")), None)
    return [{"ablate": e, "path": path}] if e and ws.cfg["ablation"]["enabled"] and not saved.get("outcome") else []


def run_ablation(ws, todo):
    """Take the round's winner apart. Called without the workspace lock, as `run_gates` is: it takes up to
    ablation.max_seconds. Each trial is saved as it ends, so a restart goes on after it. A NoVerdict comes out, for
    the caller to try again later; whatever else goes wrong ends the ablation, and the winner is promoted whole."""
    ready = getattr(ws, "ready", None)
    if ready:
        ready()
    e, path = todo[0]["ablate"], todo[0]["path"]
    try:
        out = take_apart(ws, e, path)
    except gate.NoVerdict:
        raise
    except Exception as x:
        out = {"why": f"it could not be taken apart: {_why(ws, x)}"}
    with ws.lock():
        saved = ws.read_json(path) or {}
        if not saved.get("outcome"):        # what another process closed the round with stays
            ws.write_json(path, {**saved, "outcome": out})


def times(at) -> dict:
    """When each file in a folder was last written; nothing for a single file."""
    return {p.relative_to(at).as_posix(): p.lstat().st_mtime_ns
            for p in (at.rglob("*") if at.is_dir() else ()) if not p.is_dir()}


def _why(ws, x) -> str:
    """What an exception says, for the record: without this machine's paths, on one line."""
    return messages.label(_portable(ws, str(x) if type(x) is ValueError else f"{type(x).__name__}: {x}"), 300)


def _repo_times(at) -> dict:
    """When each file in a scratch worktree was last written, ignoring .git and Python bytecode caches."""
    out = {}
    for p in at.rglob("*"):
        if p.is_dir():
            continue
        rel = p.relative_to(at)
        if ".git" in rel.parts or "__pycache__" in rel.parts:
            continue
        out[rel.as_posix()] = p.lstat().st_mtime_ns
    return out


def _offload_with_root(offload, wt):
    """Wrap an offload callable so it tars the scratch worktree `wt` when it accepts `root`."""
    try:
        sig = inspect.signature(offload)
        has_root = "root" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    except (TypeError, ValueError):
        has_root = False
    if not has_root:
        return offload
    return lambda cmd, art, private=False: offload(cmd, art, private=True, root=wt) if private \
        else offload(cmd, art, root=wt)


def whole(out, why) -> dict:
    """What came of an ablation, when the winner is promoted with every block after all."""
    rest = {k: v for k, v in out.items() if k not in ("commit", "unpruned_commit")}
    return {**rest, "adopted": False, "why": why, "after": out["before"], "left": out["alone"],
            "blocks": [{**b, "kept": True} for b in out["blocks"]]}


def take_apart(ws, e, path) -> dict:
    """Score a winner without each block of its change in turn, then without all that made no difference (`ablation`),
    and say what may be promoted: {adopted, why, blocks, before, after, ...}, or only {why} when nothing was tried.

    First the whole winner is scored once more, as its parts will be: in a copy, with nothing beside it. When it falls
    short of its score there, what its parts score says nothing. When it does better there, as a speed can, so would the
    old champion: its parts are compared with that score (`alone`; `left` is what is left of it scores there), and
    `after` is by as much lower, since later candidates are compared with it as the gate scores them.

    `adopted` only when what is left still beats the champion and gives up at most ablation.drop_tolerance, also as
    the mean of eval.confirm runs (confirm_pruned), by more than noise (eval.noise_gate, which needs those runs) and on
    the held-out evaluator (heldout_pruned); `artifact` is then a fresh copy of it, beside the winner's own. Every run
    of an evaluator counts towards ablation.max_evals. A held-out score is written to local/ only (`heldout_file`)."""
    from . import ablation
    cfg, ev, mode = ws.cfg["ablation"], ws.cfg["eval"], ws.cfg["problem"]["mode"]
    saved, src, sat = ws.read_json(path), key(e), mode == "satisfy"
    champ, why = saved["champion"], stale(ws, ws.state(), saved)
    if why:
        return {"why": why}
    is_repo = saved.get("surface") == "repo"
    cut = repo_cut_up(ws, saved, e) if is_repo else cut_up(ws, saved, e)
    if not cut.blocks:
        return {"why": "its repository commit makes no change outside .hamstercule/ and protected paths"
                if is_repo else
                "its artifact holds what the old champion's does: a change that is only in repository commits is "
                "not taken apart yet (nor are file modes and compiled Python)"}
    before = 1.0 if sat else e["gate_score"]        # in mode satisfy a pass scores 1, and there is no score to beat
    slack = 1e-9 * abs(before)                      # closer is equal: the mean of equal scores is off by a rounding
    plan = ablation.AblationPlan(
        cut.blocks, before, None if sat else champ.get("score"), "max" if sat else mode,
        0.0 if sat else ev["min_delta"], max(cfg["keep_margin"], slack), max(cfg["drop_tolerance"], slack),
        cfg["prune_harmful"], max_seconds=cfg["max_seconds"], min_blocks=cfg["min_blocks"])
    if len(plan.ablatable) < cfg["min_blocks"]:
        return {"why": f"its change has {len(plan.ablatable)} block(s) to try, fewer than ablation.min_blocks "
                       f"({cfg['min_blocks']})"}
    repeats = ev["confirm"] - 1 if (cfg["confirm_pruned"] or noise_gate(ws)) and not sat else 0
    held = bool(cfg["heldout_pruned"] and ev["heldout_cmd"])
    how = seal([[b.id, b.path, b.kind, b.status, [[x.old_lo, x.old_hi, x.new_lo, x.new_hi] for x in b.edits]]
                for b in cut.blocks])
    if saved.get("cut") != how:         # trials of other blocks say nothing about these
        saved.update(cut=how, trials=[], again={})
    for t in saved["trials"]:           # those of a pass that was cut short
        plan.trials[() if t["without"] == "all" else plan.subset(set(plan.ids) - set(t["without"]))] = \
            ablation.Trial(**{k: v for k, v in t.items() if k != "without"})
    there = ws
    if cfg["eval_timeout"]:
        there = copy.copy(ws)
        there.cfg = {**ws.cfg, "eval": {**ev, "timeout": cfg["eval_timeout"]}}

    def spot() -> Path:
        """A place for a copy of the winner's artifact or scratch worktree, in a folder that is never published."""
        return ws.p("wt", f"ablate-{src.replace('/', '-')}-{secrets.token_hex(4)}",
                    "repo" if is_repo else cut.src.name)

    def eval_ws(wt_dir, timeout_override):
        sub = copy.copy(ws)
        sub.root = wt_dir
        if timeout_override:
            sub.cfg = {**ws.cfg, "eval": {**ev, "timeout": timeout_override}}
        if hasattr(ws, "offload") and ws.offload is not None:
            sub.offload = _offload_with_root(ws.offload, wt_dir)
        return sub

    @contextlib.contextmanager
    def laid_out(files):
        at = spot()
        if is_repo:
            at.parent.mkdir(parents=True, exist_ok=True)
            try:
                gitio.git(ws.root, "worktree", "add", "--detach", str(at), cut.base_sha)
                cut.write(ws, files, at)
                yield at, cut.artifact or "repo"
            finally:
                gitio.git_rc(ws.root, "worktree", "remove", "--force", str(at))
                shutil.rmtree(at.parent, ignore_errors=True)
                gitio.git_rc(ws.root, "worktree", "prune")
        else:
            try:
                cut.write(files, at)
                yield ws.rel(at)
            finally:
                shutil.rmtree(at.parent, ignore_errors=True)
        if ws.tampered():               # the next step halts the run; this part would do it again after every `ham resume`
            raise ValueError("protected files changed while its parts were scored")

    def without(keep):
        out = set(plan.ids).difference(keep)
        return [i for i in plan.ids if i in out] if keep else "all"

    def save(**more):
        if (ws.read_json(path) or {}).get("outcome"):
            raise gate.NoVerdict("another process has taken this winner apart meanwhile")
        saved.update(more, trials=[{"without": without(k), **asdict(t)} for k, t in plan.trials.items()])
        ws.write_json(path, saved)

    def told() -> bool:
        """Has the evaluator shown that it scores what it is given, by scoring the winner worse without some block? One
        that reads a fixed path would find every block useless. In mode satisfy that is not enough: the old champion
        can pass as well, and only a run of it tells."""
        return () in plan.trials or not sat and (is_repo or "{artifact}" in ev["cmd"]) and any(
            ablation.classify_block(t, plan.win_score, None, plan.mode, plan.keep_margin, plan.min_delta)
            not in ("neutral_cargo_cult", "harmful") for t in plan.trials.values() if t.status != "syntax")

    def void() -> bool:                 # the old champion does as well, so something else than the artifact is scored
        return () in plan.trials and plan.accepts(plan.trials[()])

    def score(files, bare=()):
        if is_repo:
            with laid_out(files) as (wt_dir, art):
                for n in bare:
                    p = wt_dir / n
                    if p.resolve().is_relative_to(wt_dir.resolve()) and p.name != ".git":
                        p.unlink(missing_ok=True)
                was = _repo_times(wt_dir) if files is cut.new else {}
                t = ablation.Trial.of(gate.run_eval(eval_ws(wt_dir, cfg["eval_timeout"]), art))
                if was:
                    saved["made"] = [n for n, x in _repo_times(wt_dir).items() if was.get(n, x) != x]
                return t
        with laid_out(files) as art:
            for n in bare:
                (ws.abs(art) / n).unlink(missing_ok=True)
            was = times(ws.abs(art)) if files is cut.new else {}
            t = ablation.Trial.of(gate.run_eval(there, art))
            if was:                     # which of the winner's own files the evaluator writes: an output, a log
                saved["made"] = [n for n, x in times(ws.abs(art)).items() if was.get(n, x) != x]
            return t

    def evaluate(files, keep):
        t = plan.record(keep, score(files))
        with ws.lock():
            save()
            ws.event("ablation_trial", source=src, without=without(keep), ok=t.status == "scored", score=t.score,
                     seconds=t.seconds)
        allow()
        return t

    def allow():                        # until `told`, one run is kept back to find out
        plan.max_evals = cfg["max_evals"] - repeats - held - (not told())

    allow()
    if plan.max_evals < 2 and not plan.trials:
        return {"why": f"ablation.max_evals ({cfg['max_evals']}) leaves no run for a trial, beside those that check "
                       "the whole winner and what is left"}
    if plan.ids not in plan.trials:
        evaluate(cut.new, plan.ids)
    t = plan.trials[plan.ids]
    short = ablation.oriented_delta(before, t.score, plan.mode) if t.status == "scored" else float("inf")
    if short > max(plan.keep_margin, plan.min_delta):
        return {"why": "scored once more, in a copy as its parts would be, the winner itself "
                       + (f"gets {t.score}, not {before}" if t.status == "scored" else f"fails: {t.reason}")
                       + "; so what its parts score would say nothing"}
    lift = t.score - before if short < -slack else 0.0
    if lift:
        plan.win_score = t.score
        if plan.incumbent_score is not None:
            plan.incumbent_score += lift
    made = saved.get("made") or []      # where a program crashes, the evaluator may read what an earlier run left there:
    repeats = max(repeats, len(made) > 0)       # what is left of the change has to score without these files too
    allow()
    chosen = ablation.select_pruned_subset(plan, cut.old, evaluate)
    again, extra = {"scores": [], "seconds": 0.0}, 0

    def end(why, left=None, sound=True) -> dict:
        idle = {b.id for b in [b for b in cut.blocks if chosen.classes[b.id] == "unablated_kept"][5:]}
        rows = []
        for b in [b for b in cut.blocks if b.id not in idle]:
            t, cls = plan.trials.get(plan.subset(set(plan.ids) - {b.id})), chosen.classes[b.id]
            if cls == "coupled_kept" and not plan.accepts(t):       # nor without it alone: no other block has to do with it
                cls = "neutral_cargo_cult"
            rows.append({"id": b.id, **cut.name(b), "class": cls, "without": t.score if t else None,
                         "kept": b.id in chosen.keep})
        out = {"adopted": True, "why": why, "base": champ.get("source"), "before": before, "alone": plan.win_score,
               "after": before if left in (None, plan.win_score) else left - lift, "left": left,
               "evals": plan.evals_used + len(again["scores"]) + extra,
               "sound": sound and told() and not void(), "blocks": rows,
               "more": len(idle)}       # blocks never tried and not named: a folder can gain thousands of files
        return whole(out, why) if left is None else out

    def late() -> bool:
        spent = sum(t.seconds for t in plan.trials.values()) + again["seconds"]
        return bool(plan.max_seconds) and spent >= plan.max_seconds

    if not chosen.adopted:
        return end(chosen.reason)
    if not told():
        plan.max_evals += 1
        if not plan.evals_left:
            return end("the limits left no run to check that the evaluator tells the old champion from the winner")
        evaluate(cut.old, ())
    if void():
        return end("the old champion passes for the winner when it is scored the same way, so the trials say nothing")
    files, keep = ablation.reconstruct(cut.old, cut.blocks, chosen.keep), list(chosen.keep)
    again = saved["again"] if saved["again"].get("of") == keep else {"of": keep, **again}
    while len(again["scores"]) < repeats:
        if late():
            return end("the time ran out before the reduced change was confirmed")
        t = score(files, made)
        if t.status != "scored":
            extra = 1
            return end("the reduced change failed when it was scored again"
                       + (", without the files the evaluator writes into it" if made else "") + f": {t.reason}", sound=False)
        again = {"of": keep, "scores": [*again["scores"], t.score], "seconds": again["seconds"] + t.seconds}
        with ws.lock():
            save(again=again)
    left = statistics.fmean([chosen.score, *again["scores"]])
    if not plan.accepts(ablation.Trial("scored", left)):
        return end(f"scored {repeats + 1} times, the reduced change averages {left}, which does not keep the win",
                   sound=False)
    if noise_gate(ws):
        noise = weigh(ws, champ, [x - lift for x in (chosen.score, *again["scores"])], saved["evaluator"])
        if not noise["passed"]:
            return end(f"the reduced change is not better by more than noise: {render.gain(noise)}", sound=False)
    if held:
        if late():
            return end("the time ran out before the held-out evaluator scored the reduced change")
        extra = 1
        if is_repo:
            with laid_out(files) as (wt_dir, art):
                res = score_heldout(eval_ws(wt_dir, 0), f"{src}/reduced", art)
        else:
            with laid_out(files) as art:
                res = score_heldout(ws, f"{src}/reduced", art)
        its = ws.read_json(heldout_file(ws, src)) or {}     # nor may it do worse there than the winner it came from
        if not heldout_confirms(ws, {"champion": champ}, res) or its.get("ok") and not sat and \
                gate.better(its["score"], res["score"], mode, ev["heldout_margin"]):
            return end("the held-out evaluator, which no agent sees, does not confirm the reduced change")
    if is_repo:
        index = ws.p("local", f"index.ablate-{secrets.token_hex(4)}")
        index.parent.mkdir(parents=True, exist_ok=True)
        final_left = plan.win_score if abs(left - plan.win_score) <= slack else left
        pruned = cut.commit(ws, files, f"ablate {src} ({before} -> {final_left - lift})", index)
        if pruned == cut.base_sha:
            return end("no repository change remained after pruning")
        out = {**end(chosen.reason, final_left), "surface": "repo", "commit": pruned,
               "unpruned_commit": cut.winner_sha}
        if e.get("artifact"):
            out["artifact"] = e["artifact"]
        return out
    at, home, n = spot(), ws.abs(e["draft"]).with_name("reduced"), 1
    cut.write(files, at)                # afresh: an evaluator may have written into the copy it was given
    while home.exists():                # a prover may have named a folder so
        home, n = home.with_name(f"reduced{n + 1}"), n + 1
    shutil.move(at.parent, home)        # in one step: nothing half written is ever published
    return {**end(chosen.reason, plan.win_score if abs(left - plan.win_score) <= slack else left),
            "artifact": ws.rel(home / at.name)}


def exit_ablate(ws, st):
    """Promote the round's winner as its ablation left it, and close the round. When the reduced artifact cannot take
    its place after all, the winner that was verified is promoted whole. A draft whose artifact is not what was verified
    any more is held back for a person to look at; when that is the winner, the round's next best takes its turn."""
    path = rdir(ws, st["round"]) / "ablation.json"
    saved = ws.read_json(path) or {}
    best = next((e for e in saved.get("entries") or [] if e["slot"] == saved.get("slot")), None)
    if best is None:
        return "verify"             # the file was lost: the round is decided again
    pruned_wt = False
    for left in ws.p("wt").glob(f"ablate-{key(best).replace('/', '-')}-*"):     # by a pass that was killed
        if (left / "repo").exists():
            gitio.git_rc(ws.root, "worktree", "remove", "--force", str(left / "repo"))
            pruned_wt = True
        shutil.rmtree(left, ignore_errors=True)
    if pruned_wt:
        gitio.git_rc(ws.root, "worktree", "prune")
    entries, verdicts = saved["entries"], saved["verdicts"]
    seals = {**saved["others"], **({best["slot"]: saved["artifacts"][1]} if best.get("artifact") else {})}
    for e in entries:
        if e["slot"] not in seals or sealed(ws, e["artifact"]) == seals[e["slot"]]:
            continue
        why = (f"Not promoted: its artifact is not what was verified any more. It changed while {key(best)} was taken "
               "apart, which runs that attempt's code again. A person should look at it (`ham status`).")
        e.update(status="rejected", held_back=why)
        e["objections"].append({"by": "ablation", "severity": "fatal", "text": why})
        ws.event("held_back", source=key(e), why="changed", score=e["gate_score"],
                 champion=(st.get("champion") or {}).get("score"))
        look_into(ws, st, e, key(e), why)
    if best["status"] == "rejected":
        return decide(ws, st, entries, verdicts)
    why = stale(ws, st, saved)
    out = {"why": why} if why else saved.get("outcome") or {"why": "[ablation] was switched off before it was done"}
    if out.get("adopted"):
        why = unfit(ws, st, best, out, entries)
        if why:
            out = whole(out, why)
        else:
            swap_heldout(ws, key(best), "/reduced", "/unreduced")
    ablated(ws, best, {**out, "report": ws.rel(path), "sealed": saved["artifacts"][1]})
    return close_round(ws, st, entries, verdicts, best)


def unfit(ws, st, e, out, entries) -> str:
    """Why a reduced artifact may not take its winner's place, or ''. No verifier saw it, so what `hold` and a
    combination ask of a candidate is asked of it again; nor may the run be worse off with it than with the winner."""
    mode, target, score, rec = ws.cfg["problem"]["mode"], ws.cfg["eval"].get("target"), out["after"], ws.record()
    if out.get("surface") == "repo":
        if not (out.get("commit") and gitio.rev(ws.root, out["commit"])):
            return "the reduced commit is gone"
    elif not ws.abs(out["artifact"]).exists():
        return "the reduced artifact is gone"
    if not gate.better(score, (st.get("champion") or {}).get("score"), mode, ws.cfg["eval"]["min_delta"]):
        return "the reduced change does not beat the champion it would replace"
    if surprise(ws, st, score) and not surprise(ws, st, e["gate_score"]):
        return "the reduced change gains far more than any champion before it, and no verifier has seen it"
    if not all(gate.better(score, stands(x)[1], mode) for x in combined(e, {key(x): x for x in rec})):
        return "the reduced change does not beat both results it combines"
    if gate.reached(e["gate_score"], target, mode) and not gate.reached(score, target, mode):
        return "the reduced change does not reach eval.target, which the winner does"
    for x in (x for x in [*rec, *entries] if x is not e and x["status"] == "accepted" and x["gate_ok"]):
        if gate.better(stands(x)[1], score, mode) and not gate.better(stands(x)[1], e["gate_score"], mode):
            return f"the reduced change scores worse than {key(x)}, which the winner does not"
    return ""


def swap_heldout(ws, src, its, was):
    """Let the held-out score kept as `its` be the one an attempt is known by, which later candidates have to beat, and
    keep the one it had as `was`. With none as `its`, the champion is scored there again before they are."""
    now, its, was = (heldout_file(ws, src + x) for x in ("", its, was))
    if now.exists() and (its.exists() or not was.exists()):     # not twice, should this step be cut short
        now.replace(was)
    if its.exists():
        its.replace(now)


def put_back(ws, st, e, why):
    """Make a winner whole again that was promoted reduced. Each part can be done twice, should this be cut short."""
    src, champ = key(e), st.get("champion") or {}
    swap_heldout(ws, src, "/unreduced", "/reduced")
    if (e.get("ablation") or {}).get("adopted"):
        e = {**e, "ablation": whole(e["ablation"], why)}
        ws.append_jsonl(ws.p("record.jsonl"), e)
        ws.event("ablation_undone", source=src, why=why)
    if champ.get("source") == src and (champ["artifact"] != e["artifact"] or champ.get("unpruned_commit")):
        champ.pop("reduced_from", None)
        unpruned = champ.pop("unpruned_commit", None)
        if unpruned:
            champ["commit"] = unpruned
        stored = gate.store_copy(ws, e["artifact"], src.replace("/", "-")) if ws.cfg["eval"]["copy_champion"] else None
        champ.update(score=e["gate_score"], artifact=e["artifact"], stored=ws.rel(stored))
    ws.write_text(ws.p("record.md"), render.record_md(ws))


def ablated(ws, e, out):
    """Note what became of a winner's ablation in its record and in the events."""
    e["ablation"] = out = {"adopted": False, **out}
    rows = out.get("blocks")
    if not rows:
        ws.event("ablation_skipped", source=key(e), why=out["why"])
        return
    gone = [b["id"] for b in rows if not b["kept"]]
    ws.event("ablated", source=key(e), adopted=out["adopted"], kept=len(rows) + out["more"] - len(gone), dropped=gone,
             before=out["before"], after=out["after"], evals=out["evals"], why=out["why"],
             **({"surface": "repo", "commit": out["commit"], "unpruned_commit": out["unpruned_commit"]}
                if out.get("adopted") and out.get("surface") == "repo" else {}))


def ablation_facts(ws, st, e) -> list:
    """What the trials of a winner showed, as ledger facts: `checked`, since the evaluator said it and no agent. First
    what carries the gain, then what works against it, then what could go; at most ablation.max_ledger_entries of them.
    None from trials that turned out to say nothing, and none against a block that had to stay after all. None says what
    was promoted: the run's last evaluation can change that, and what was measured stays true."""
    a, src, facts, cfg = e["ablation"], key(e), [], ws.cfg["ablation"]
    rows = (a.get("blocks") or []) if a.get("sound") else []
    for cls, does in (("essential", "carries at least half of the gain"), ("harmful", "makes the score worse"),
                      ("beneficial", "makes the score better")):
        for b in sorted((b for b in rows if b["class"] == cls), key=lambda b: -abs(b["without"] - a["alone"])):
            if cls == "harmful" and b["kept"] and cfg["prune_harmful"]:
                continue
            facts.append(f"In {src}, {b['what']} {does}: {b['without']} without it, {a['alone']} with it.")
    gone = [b["what"] for b in rows if not b["kept"]]
    if any(not b["kept"] and b["class"] != "harmful" for b in rows):
        more = f"; and {len(gone) - 4} more" if len(gone) > 4 else ""
        facts.append(f"The score of {src} does not need {'; '.join(gone[:4])}{more}: {a['left']} without "
                     f"{'them' if len(gone) > 1 else 'it'}, {a['alone']} with everything.")
    out, led = [], ws.ledger()
    where = ("a scratch worktree of the repository" if a.get("surface") == "repo" else "a copy of the artifact")
    what_of = (f"commit `{str(e.get('commit') or '')[:10]}`" if a.get("surface") == "repo" else f"`{e['artifact']}`")
    for text in facts[:cfg["max_ledger_entries"]]:
        new = {"id": next_id("E", [x["id"] for x in led]), "kind": "fact", "statement": text,
               "conditions": f"What {src} changed from {a['base']}, with only what is named here left out, scored by the "
                             f"run's evaluator in {where} (a single part only once"
                             + (f"; with everything {a['alone']} there, {a['before']} at the gate"
                                if a["alone"] != a["before"] else "")
                             + f"). Lines are those of {what_of}, and removed ones those of {a['base']}",
               "evidence": [a["report"]], "sources": [src], "excludes": [], "origin": src, "round": st["round"],
               "verified_by": "hub:ablation", "t": int(time.time()), "claim_type": "checked", "supersedes": []}
        new["wording"] = wording(new)
        if any(x.get("wording") == new["wording"] for x in led):
            continue
        ws.append_jsonl(ws.p("ledger.jsonl"), new)
        led.append(new)
        out.append(new)
        ws.event("ledger_added", id=new["id"], what="fact", how="checked", statement=text[:300])
    return out


def close_unplanned(ws, st):
    """Close a round whose planner wrote no valid plan in `autonomy.plan_tries` tries, in a run with no person to
    write one: it counts as a round without improvement, and the next starts (or the run ends, its budget spent)."""
    r = st["round"]
    st["improved"], st["stall"] = False, st["stall"] + 1
    ws.event("round_closed", round=r, improved=False, stall=st["stall"], unplanned=True)
    why = stop_reason(ws, st)
    if why:
        st["stop_reason"] = why
        return "rescore"
    forget(st)
    st["round"] += 1
    return "plan"


def learned(ws, st, entries):
    """What a closed round's verified drafts teach the run. A draft that passed verification counts as help for
    the lessons its prover was given and leaves the lessons its prover wrote down; a rejected one counts against
    them and leaves a pitfall, written by the hub from the objection that sank it. A draft nobody verified (it did
    not beat the champion) or that never was complete says nothing either way."""
    from . import library
    R, cfg, now, dirs = rid(st["round"]), ws.cfg["lessons"], int(time.time()), ws.directions()
    for e in entries:
        if e["status"] not in ("accepted", "rejected"):
            continue
        tid, ok = f"{R}.prove.{e['slot']}", e["status"] == "accepted"
        library.tally(ws, task_field(st, tid, "lessons"), ok, now, int(cfg["retire_margin"]))
        if ok:
            made = who(ws, st, tid) or {}       # nobody, in a run driven without a hub
            by = made.get("node") or "local agent"
            library.learn(ws, library.read_lessons(ws, ws.abs(e["draft"]).with_name("lessons.json")), tid,
                          library.origin(ws, ws.team(), by, tid) if made else None, by, made.get("owner") or by, now)
            continue
        # The held-out evaluator and a surprising jump judge the evaluator's blind spots, not how the work was done.
        worst = next((o for o in e["objections"] if o.get("severity") in ("fatal", "major")
                      and o.get("by") not in ("heldout", "surprise", "ablation")), None)
        if worst:
            what = "its candidate failed the gate" if worst.get("by") == "gate" else "rejected by its verifier"
            subject = (dirs.get(e["direction"]) or {}).get("title") or e["direction"]
            library.learn(ws, [library.pitfall(subject, what, worst.get("text"))], tid, library.hub_origin(ws, tid),
                          "hub", "hub", now)


def hold(ws, st, e, families):
    """A verified candidate that beats the champion on the gate's score, and two reasons to still not promote it.

    The held-out evaluator (eval.heldout_cmd) does not confirm the gain: its score does not beat the champion's
    held-out score, less eval.heldout_margin. A candidate that learned the visible evaluator rather than the problem
    scores well on it and nowhere else. It is not promoted, nor built on, and a person is told.

    Its gain is far larger than any before (`surprise`) and no verifier of another model family than its prover's
    accepted it, while the roster has one: a verifier from the prover's own family tends to miss the same tricks.
    It is not promoted. With no other family on the roster it is promoted, and the record says nobody else looked.
    `families`: the model families of the verifiers who accepted it."""
    champ, mode, cfg = st.get("champion") or {}, ws.cfg["problem"]["mode"], ws.cfg["eval"]
    if not gate.better(e["gate_score"], champ.get("score"), mode, cfg["min_delta"]):
        return
    src = key(e)
    mine = ws.read_json(heldout_file(ws, src)) if cfg["heldout_cmd"] else None
    if mine is not None:        # none: it was scored before eval.heldout_cmd was set, and has nothing to answer to
        if not heldout_confirms(ws, st, mine):
            why = ("Not promoted: it beats the champion on the evaluator agents can see, but the held-out evaluator, "
                   "which no agent sees, does not confirm the gain. A person should look at it (`ham status`).")
            e.update(status="rejected", held_back=why)
            e["objections"].append({"by": "heldout", "severity": "fatal", "text": why})
            ws.event("held_back", source=src, why="heldout", score=e["gate_score"], champion=champ.get("score"))
            look_into(ws, st, e, src, why)
            return
    jump = surprise(ws, st, e["gate_score"])
    if not jump:
        return
    from .board import family_name
    same = lambda f: family_name(f) or f                                    # noqa: E731
    made = (who(ws, st, f"{rid(e['round'])}.prove.{e['slot']}") or {}).get("family")
    canon = same(made)
    members = ((ws.team() or {}).get("members") or {}).values()
    others = {same(m.get("family")) for m in members
              if "verify" in m.get("roles", []) and m.get("qualified")} - {None, "", canon}
    other = sorted(f for f in families if f and same(f) != canon)
    said = (f"Its gain over the champion ({jump['gain']:g}) is more than {jump['factor']:g} times the largest gain "
            f"an earlier champion made ({jump['largest']:g}).")
    if made and other:
        e["surprise"] = said + f" A verifier of another model family ({', '.join(other)}) accepted it."
    elif made and others:
        why = (said + f" Only verifiers of its prover's own model family ({made}) accepted it, and a jump like this "
               "needs one of another family: not promoted. A person should look at it (`ham status`).")
        e.update(status="rejected", held_back=why)
        e["objections"].append({"by": "surprise", "severity": "major", "text": why})
    else:
        e["surprise"] = said + " No verifier of another model family was on the run to check it."
    ws.event("surprise", source=src, gain=jump["gain"], largest=jump["largest"], held=e["status"] == "rejected")
    if e["status"] == "rejected":
        ws.event("held_back", source=src, why="surprise", score=e["gate_score"], champion=champ.get("score"))
        look_into(ws, st, e, src, e["held_back"], made)


def look_into(ws, st, e, src, why, family=None):
    """With no person in the loop, a held-back candidate is not left for one: a research task on the board asks
    an agent, of another model family than its prover's where one is around, whether the gain is real. The board
    posts it on its next step (board.held_research); the round goes on meanwhile."""
    if not ws.autonomous():
        return
    family = family or (who(ws, st, f"{rid(e['round'])}.prove.{e['slot']}") or {}).get("family")
    st.setdefault("held_research", []).append({"source": src, "why": why, "family": family,
                                              "artifact": e.get("artifact"), "score": e.get("gate_score")})


def enter_ledger(ws, st, verdicts, results) -> list:
    """What a verifier confirmed enters the ledger as the verifier wrote it: results, facts, and dead ends, which
    exclude a direction. Each entry says how it is known and whether its verifier answers to someone other
    than its producer. At most round.max_ledger_entries per round; a statement the ledger already has is
    not entered twice.

    Nothing enters from a draft held back for a person to look at (the held-out evaluator or a surprising jump),
    nor what a verifier who accepted a draft confirmed when another verifier of it rejected it, nor a statement
    one of the draft's verifiers refuted, nor one that depends on an entry that no longer stands (the event
    `finding_unsupported` says so). With round.independent_dead_ends, a dead end enters only from an accepted
    draft, with a rerun reported by a different verified owner. Deferred findings are available in ham audits."""
    r, R, dirs, added = st["round"], rid(st["round"]), ws.directions(), []
    strict = ws.cfg["round"].get("independent_dead_ends", False)
    members = ((ws.team() or {}).get("members") or {}) if strict else {}
    deferred = []
    led = ws.ledger()
    known = {x["id"] for x in led}
    refuted = {}                # slot -> (claim ids, statements) that one of its verifiers found false
    for slot, _, v in verdicts:
        ids, said = refuted.setdefault(slot, (set(), []))
        for f in v.get("refuted") or []:
            if isinstance(f, dict):
                ids.update([str(f["claim"])] if f.get("claim") else [])
                said += [{"id": "refuted", "statement": str(f["statement"])}] if f.get("statement") else []
    for slot, tid, v in verdicts:
        e, made, ver = results[slot], who(ws, st, f"{R}.prove.{slot}"), who(ws, st, tid)
        if e.get("held_back") or e["status"] == "rejected" and v.get("verdict") == "accept":
            continue
        ids, said = refuted[slot]
        for f in v.get("confirmed", []):
            if len(added) >= ws.cfg["round"]["max_ledger_entries"] or near(f["statement"], led):
                continue
            if f.get("claim") and str(f["claim"]) in ids or near(f["statement"], said):
                continue
            kind, deps = f.get("kind", "fact"), list(dict.fromkeys(f.get("depends_on", [])))
            if deps:            # the ledger may have moved since the verdict was checked
                gone = superseded([*led, {"id": "this finding", "supersedes": f.get("supersedes", [])}])
                lost = [x for x in deps if x not in known or x in gone]
                if lost:
                    ws.event("finding_unsupported", source=f"{R}/{slot}", verifier=tid,
                             statement=f["statement"][:300], depends_on=lost)
                    continue
            if strict and kind == "dead_end":
                why = audits.dead_end_hold(members, made, ver, e, v, f)
                if why:
                    deferred.append((slot, tid, f["statement"], why))
                    continue
            how = ("checked" if kind == "result" and e["status"] == "accepted" and e.get("gate_ok") else
                   "reproduced" if f.get("basis") == "reran" else "interpretive")
            apart = bool(ver and not ver.get("self_check") and ver["owner"] != (made or {}).get("owner"))
            new = {"id": next_id("E", list(known)), "kind": kind, "statement": f["statement"],
                   "conditions": str(f.get("conditions") or ""), "evidence": [str(f.get("evidence"))],
                   "sources": [f"{R}/{slot}" + (f":{f['claim']}" if f.get("claim") else "")],
                   "excludes": list(f.get("excludes", [])) if kind == "dead_end" else [], "origin": f"{R}/{slot}",
                   "round": r, "verified_by": tid, "t": int(time.time()), "claim_type": how,
                   "wording": wording({"kind": kind, "statement": f["statement"], "conditions": str(f.get("conditions") or "")}),
                   "supersedes": [x for x in f.get("supersedes", []) if x in known],
                   **({"depends_on": deps} if deps else {}),
                   "produced_by": [made] if made else [], "verifier": ver, "independent": int(apart),
                   "families": [ver["family"]] if apart and ver.get("family") else []}
            ws.append_jsonl(ws.p("ledger.jsonl"), new)
            led.append(new)
            known.add(new["id"])
            ws.event("ledger_added", id=new["id"], what=kind, how=how, statement=new["statement"][:300])
            supersede(dirs, new, led)
            for d in new["excludes"]:
                if d in dirs:
                    dirs[d].update(status="excluded", excluded_by=new["id"])
            added.append(new)
    for slot, tid, statement, why in deferred:
        if not any(a["origin"] == f"{R}/{slot}" and a["kind"] == "dead_end" and a["statement"] == statement
                   for a in added):  # another verifier may have independently confirmed it
            ws.event("dead_end_deferred", source=f"{R}/{slot}", verifier=tid,
                     statement=statement[:300], reason=why)
    ws.write_json(ws.p("directions.json"), dirs)
    return added


def forget(st):
    """A closed round's tasks are history: take them out of the lease table. The board's own tasks stay."""
    for tid in [t for t, rec in st["tasks"].items() if "item" not in rec]:
        del st["tasks"][tid]


def budget(ws, st) -> dict:
    """The live budget: config.toml plus whatever `ham extend` added."""
    b, x = ws.cfg["budget"], st.get("extra", {})
    return {"rounds": b["rounds"] + x.get("rounds", 0), "calls": b["calls"] + x.get("calls", 0)}


def stop_reason(ws, st):
    b, e = budget(ws, st), ws.cfg["eval"]
    champ = st.get("champion") or {}
    if st.get("stop"):
        return "stop requested"
    if st.get("solved"):
        return "a candidate cleared verification and the gate"
    if gate.reached(champ.get("score"), e.get("target"), ws.cfg["problem"]["mode"]):
        return f"target {e['target']} reached"
    if st["round"] >= b["rounds"]:
        return f"round budget ({b['rounds']}) used"
    if st["calls"] >= b["calls"]:
        return f"agent-call budget ({b['calls']}) used"
    return None


def exit_rescore(ws, st):
    """The result the report presents is the one the run's last evaluation puts first; on a tie, the champion."""
    for e in ws.record():
        if (ws.read_json(ws.p("final", f"rescore.{key(e).replace('/', '-')}.json")) or {}).get("whole"):
            put_back(ws, st, e, "eval.final_cmd scores it better, or only passes it, as it was handed in")
    top, limited = finalists(ws, st), ws.cfg["eval"]["final_budget"]
    if limited:                 # the lead failed eval.final_cmd: one that it never scored does not take its place
        top = [f for f in top if f["fresh"] or f["lead"]]
    st["selected"] = top[0]["id"] if top else None
    adopt_selected(ws, st)
    champ = st.get("champion") or {}
    g = ws.read_json(ws.p("final", f"rescore.{str(champ.get('source')).replace('/', '-')}.json")) if champ else None
    if not top and isinstance(g, dict) and not g.get("ok"):
        # every finalist failed the run's last evaluation, the champion too: it stays, and says so
        champ["failed_last_evaluation"] = str(g.get("error") or "failed")[:300]
        ws.event("champion_failed_rescore", source=champ.get("source"), error=champ["failed_last_evaluation"])
    if limited:                 # for `render.final_score`
        st["presented"] = {"source": top[0]["id"], "score": top[0]["score"], "final": top[0]["fresh"]} if top else \
            {"source": champ.get("source"), "score": champ.get("score"), "final": False, "failed": g is not None}


def adopt_selected(ws, st):
    """One result stands for the run: the one the last evaluation put first. When that is not the champion, it
    becomes the champion, so the report, the champion's artifact and the code later work starts from all name
    the same thing."""
    champ, sel = st.get("champion") or {}, st.get("selected")
    e = next((x for x in ws.record() if key(x) == sel), None)
    if e is None or champ.get("source") == sel:
        return
    scores, was = {f["id"]: f["score"] for f in finalists(ws, st)}, champ.get("source")
    why = "" if was not in scores else ", which scores the same" if scores[was] == scores[sel] else \
        ", which the run's last evaluation put behind it"
    art, score = stands(e)
    stored = gate.store_copy(ws, art, sel.replace("/", "-")) if ws.cfg["eval"]["copy_champion"] else None
    ab = e.get("ablation") or {}
    commit = ab["commit"] if ab.get("adopted") and ab.get("commit") else e.get("commit")
    st["champion"] = {"score": score, "artifact": art, "stored": ws.rel(stored),
                      "source": sel, "round": e["round"], "commit": commit,
                      "node": e.get("node"), "previous": champ.get("score"),
                      "reason": f"selected for the report over {was}{why}"}
    if ab.get("adopted") and ab.get("unpruned_commit"):
        st["champion"]["unpruned_commit"] = ab["unpruned_commit"]
    ws.append_jsonl(ws.p("record.jsonl"), {**e, "champion": True})
    ws.write_text(ws.p("record.md"), render.record_md(ws))
    ws.event("champion", **st["champion"])


def exit_final_audit(ws, st):
    n = st["final_try"]
    sfx = "" if n == 1 else f".{n}"
    v = ws.read_json(ws.p("final", f"audit.v{n}.json")) if f"F.audit{sfx}" not in st["failed"] else None
    passed = isinstance(v, dict) and v.get("verdict") == "accept"
    report = ws.p("final", f"report.v{n}.md")
    if not passed and n < 2 and report.exists():
        st["final_try"] = n + 1
        return "write"
    if report.exists():         # written whole or not at all: a reader never sees half a report
        said = render.final_score(ws, st)
        ws.write_text(ws.p("final", "report.md"), report.read_text(errors="replace")
                      + (f"\n\n---\n\nAdded by the harness: {said}\n" if said else ""))
    st["report_audited"] = passed
    st["status"] = "done"
    forget(st)
    ws.event("done", reason=st.get("stop_reason"), audited=passed)
    return None


EXIT = {"survey": exit_reviews, "plan": exit_plan, "literature": exit_reviews, "verify": exit_verify,   # a phase not
        "ablate": exit_ablate, "rescore": exit_rescore, "final_audit": exit_final_audit}    # here (write) just ends


# --------------------------------------------------------------------------- the control surface

def halt(ws, st, reason):
    st["status"], st["halt_reason"] = "halted", reason
    ws.event("halted", reason=reason)


def view(ws, st, tasks=(), note="", waiting=()):
    return {"done": st["status"] in ("done", "halted", "off"), "status": st["status"], "round": st["round"],
            "phase": st["phase"], "tasks": list(tasks), "note": note or st.get("halt_reason", ""),
            "champion": (st.get("champion") or {}).get("score"), "calls": st["calls"], "waiting": list(waiting)}


def task_field(st, tid, key):
    return (st.get("tasks", {}).get(tid) or {}).get(key)


CAP = {"planner": "plan", "prover": "prove", "verifier": "verify"}


def policy(ws, st, t: Task) -> dict:
    """What a hub needs to lease this task and to accept its result, fixed when the task is issued: the
    capability it takes, the tasks whose authors it judges, what it may write, how long it should take."""
    R = rid(st["round"])
    lim, slot = ws.cfg["limits"], t.ctx.get("slot") or {}
    prefixes, judges, code, minutes, deny, other = [], [], False, 0, [], False
    if t.role == "prover":      # its directory also holds what the hub and its verifiers write: not the prover's
        prefixes, code, minutes = [slot["dir"] + "/"], True, lim["prover_minutes"]
        deny = [f"{slot['dir']}/{x}" for x in ("gate.json", "verdict", "verify.")]
    elif t.role == "verifier":
        prefixes, judges, minutes = [f"{slot['dir']}/verify.{t.id}/"], [f"{R}.prove.{slot['slot']}"], lim["verifier_minutes"]
        g = ws.read_json(ws.abs(slot["dir"]) / "gate.json") or {}
        other = bool(g.get("ok") and surprise(ws, st, g.get("score")))     # the hub waits for another model family
    elif t.role == "final_auditor":         # audits the report: not by whoever wrote it
        n = t.ctx.get("n", 1)
        judges = ["F.write" if n == 1 else f"F.write.{n}"]
    out = {"cap": CAP.get(t.role, "review"), "judges": judges, "files": sorted(ws.rel(p) for p in t.outputs.values()),
           "prefixes": prefixes, "code": code, "minutes": minutes}
    if deny:
        out["deny"] = deny
    if other:
        out["other_family"] = True
    if t.role == "prover" and slot.get("prefer_family"):
        out["prefer_family"] = slot["prefer_family"]
    if t.role == "prover" and render.blind(slot):       # better done by another model family than its pair's, or
        out["blind"] = True                             # than the attempt it revisits (see `Hub.on_want`)
        if slot.get("blind_pair"):
            out["pair"] = next((f"{R}.prove.{s['slot']}" for s in slots(ws, st["round"])
                                if s.get("blind_pair") and s["slot"] != slot["slot"]), None)
        else:
            old = next((e for e in ws.record() if key(e) == slot["revisit_of"]), {})
            member = ((ws.team() or {}).get("members") or {}).get(old.get("node")) or {}
            out["avoid_family"] = old.get("family") or member.get("family")
    return out


def wording(entry) -> str:
    """A fingerprint of exactly what a ledger entry asserts and under which conditions."""
    text = json.dumps([entry.get("kind"), entry.get("statement"), entry.get("conditions")], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def who(ws, st, tid) -> dict | None:
    """Who did a task, for the record: node, owner, agent, and whether it was a check of their own work."""
    rec = (st.get("tasks") or {}).get(tid) or {}
    if not rec.get("node"):
        return None
    m = ((ws.team() or {}).get("members") or {}).get(rec["node"]) or {}
    family = rec.get("family") or m.get("family")
    return {"node": rec["node"], "owner": m.get("owner") or rec["node"], "agent": m.get("agent"),
            **({"family": family} if family else {}),
            **({"self_check": True} if rec.get("self_check") else {})}


def supersede(dirs, entry, ledger):
    """A new entry replaces older ones, and what depended on those falls with them. Nothing is deleted: the old
    entries stay in the ledger, marked by what overturned them. A direction that only fallen dead ends excluded is
    open again; one that a standing dead end also excludes stays excluded, by that one. `ledger` has the new entry."""
    if not entry.get("supersedes"):
        return
    gone = superseded(ledger)
    standing = {d: e["id"] for e in ledger if e.get("kind") == "dead_end" and e["id"] not in gone
                for d in e.get("excludes") or []}
    for d in dirs.values():
        if gone.get(d.get("excluded_by")) != entry["id"] or d["id"] in entry.get("excludes", []):
            continue
        if d["id"] in standing:
            d["excluded_by"] = standing[d["id"]]
        else:
            d.update(status="open", reopened_by=entry["id"])
            d.pop("excluded_by")


def issue(ws, st, t: Task, errors, now=0):
    """Open a task (or reopen it after output that failed validation) and write its prompt and descriptor."""
    n = st["issued"].get(t.id, 0) + 1
    st["issued"][t.id] = n
    st["calls"] += 1
    old = st["tasks"].get(t.id) or {}
    st["tasks"][t.id] = {"state": "open", "attempt": n, "role": t.role, "node": None, "lease": None, "until": 0,
                         "expiries": old.get("expiries", 0), "base": None, "sub": None, "opened": now,
                         "errors": list(errors[:12]) if n > 1 else [], "last_node": old.get("node"),
                         **{k: old[k] for k in ("approach", "approach_t") if k in old},  # a retry keeps its reservation
                         **policy(ws, st, t)}
    slot = t.ctx.get("slot") or {}
    # The lessons a prover is given are chosen once, here, and kept with its lease, so that the prompt a node
    # writes shows the same ones and the hub knows which to credit or blame for how the draft ends. A control
    # round measures what a prover does without the run's shared memory, and lessons are part of it.
    if t.role == "prover" and slot.get("mode") != "control" and not ws.cfg["round"]["control"]:
        from . import library
        d = ws.directions().get(slot.get("direction"), {})
        st["tasks"][t.id]["lessons"] = library.pick(ws, f"{d.get('title', '')} {d.get('claim', '')} {slot.get('note', '')}",
                                                    int(ws.cfg["lessons"]["per_task"]))
    ws.event("task_open", task=t.id, cap=st["tasks"][t.id]["cap"])
    if t.role == "planner":
        ws.write_text(t.ctx["digest"], render.digest(ws, st))
    path = ws.p("prompts", f"{t.id}.md")
    ws.write_text(path, render.prompt(ws, st, t, errors if n > 1 else []))
    ws.write_json(ws.p("prompts", f"{t.id}.json"),
                  {"id": t.id, "role": t.role, "attempt": n, "outputs": {k: ws.rel(v) for k, v in t.outputs.items()},
                   "ctx": _portable(ws, t.ctx)})
    hint = ws.cfg["models"].get(t.role) or ws.cfg["models"].get("default") or {}
    return {"id": t.id, "role": t.role, "attempt": n, "prompt_file": str(path),
            "prompt": f"Read {path} and follow it exactly.", "model": hint.get("model"), "effort": hint.get("effort"),
            **{k: v for k, v in hint.items() if k.endswith("_model")}}


def _portable(ws, x):
    """A task's context as JSON with this machine's repository root taken out of its paths and texts."""
    root = str(ws.root) + "/" if str(ws.root) != "/" else None
    if isinstance(x, dict):
        return {str(k): _portable(ws, v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_portable(ws, v) for v in x]
    if x is None or isinstance(x, (bool, int, float)):
        return x
    s = ws.rel(x) if isinstance(x, Path) else str(x)
    return s.replace(root, "") if root else s


def step(ws: Workspace, now=None, gates=True) -> dict:
    """Advance the rounds as far as they go; return the tasks just issued.

    Tasks are leased to nodes and come back one by one, so a task is looked at only once it has been handed in,
    and the call is safe at any time. With gates=False it stops where candidates need scoring instead of running
    the evaluator itself, and leaves `gates_due` in the state for whoever does that work.
    """
    now = int(time.time()) if now is None else now
    for _ in range(64):
        with ws.lock():
            out = _step_locked(ws, now)
        if isinstance(out, dict):
            return out
        if not gates:
            return view(ws, ws.state(), note="candidates are waiting to be scored")
        run = run_ablation if "ablate" in out[0] else weigh_in if "weigh" in out[0] else \
            run_final if out[0].get("final") and ws.cfg["eval"]["final_budget"] else run_gates
        run(ws, out)            # outside the lock; the next pass finds what was written and moves on
    raise HamError("step() did not settle; state.json is inconsistent")


def _step_locked(ws, now):
    st = ws.state()
    if st["status"] in ("done", "halted", "off"):
        return view(ws, st)
    if not ws.p("frozen.json").exists():
        raise HamError("the evaluator is not frozen yet: review config.toml and problem.md, then run `ham freeze`")
    retries = int(ws.cfg["round"]["retries"])
    limit = (ws.cfg["round"]["prove_deadline_minutes"] or 3 * ws.cfg["limits"]["prover_minutes"]) * 60
    bad = ws.tampered()         # once per step: nothing an agent writes lands while this call holds the lock
    if bad:
        halt(ws, st, "protected files changed since `ham freeze`: " + "; ".join(bad[:8]) +
             ". If the change is yours, run `ham freeze` then `ham resume`; otherwise restore the files.")
        ws.save_state(st)
        return view(ws, st)
    for _ in range(64):
        ensure_survey(ws, st)
        st.setdefault("phase_since", now)
        pending, waiting, blocking, settled = [], [], 0, []
        for t in tasks_for(ws, st):
            if t.id in st["failed"]:
                continue
            rec = st["tasks"].get(t.id)
            if rec is None:
                pending.append((t, ["not issued yet"]))
            elif rec["state"] in ("open", "leased"):
                if t.role == "prover" and now - st["phase_since"] > limit:
                    st["failed"].append(t.id)       # the round goes on with the drafts it has; this slot is
                    rec["state"] = "failed"         # recorded as having produced none
                    ws.event("task_failed", task=t.id, problems=["no draft within the round's time for drafts"])
                    continue
                waiting.append({"id": t.id, "role": t.role, "state": rec["state"], "node": rec["node"]})
                blocking += not t.ctx.get("early")  # a verification opened early does not hold the phase
            elif rec["state"] != "done":            # accepted once is accepted: what a sibling reserves later,
                errs = t.problems(ws, st)           # or anything else that changed since, does not reopen it
                if errs:
                    pending.append((t, errs))
                else:
                    settled.append(rec)
        for rec in settled:     # after the loop: two drafts handed in together are compared as they were handed in
            rec["state"] = "done"
        issued = []
        for t, errs in pending:
            # A planner is given what was wrong with its plan.json (the prompt of a retry lists it) and
            # autonomy.plan_tries in all: without a plan the round has nothing to do.
            tries = max(retries, int(ws.cfg["autonomy"]["plan_tries"]) - 1) if t.role == "planner" else retries
            if st["issued"].get(t.id, 0) <= tries:
                issued.append(issue(ws, st, t, errs, now))
            else:
                st["failed"].append(t.id)
                st["tasks"].setdefault(t.id, {})["state"] = "failed"
                ws.event("task_failed", task=t.id, problems=errs[:5])
        # Finished drafts are scored while others are being written. With eval.noise_gate on they are looked at again until
        # the round closes: `ham baseline` can set another champion, which they were not compared with.
        noisy = noise_gate(ws)
        if st["phase"] in ("prove", "rescore", "ablate") or noisy and st["phase"] == "verify":
            todo = pending_ablation(ws, st) if st["phase"] == "ablate" else []
            if not todo and (noisy or st["phase"] != "ablate"):
                todo = pending_gates(ws, st, settled_only=bool(blocking or issued))
            st["gates_due"] = bool(todo)            # true also when tasks were just issued: whoever scores sees it
            if todo and not issued:
                ws.save_state(st)
                return todo
        if issued or blocking:
            ws.save_state(st)
            return view(ws, st, issued, f"waiting on {len(waiting)} task(s)" if waiting else "", waiting)
        phase = st["phase"]
        nxt = EXIT[phase](ws, st) if phase in EXIT else None
        if st["status"] == "running":
            if nxt is None:
                order = ROUND_PHASES if phase in ROUND_PHASES else FINAL_PHASES
                nxt = order[order.index(phase) + 1]
            st["phase"], st["phase_since"] = nxt, now
            ws.event("phase", round=st["round"], phase=nxt)
        ws.save_state(st)
        if st["status"] != "running":
            return view(ws, st)
    raise HamError("step() did not settle; state.json is inconsistent")


# --------------------------------------------------------------------------- setup and human controls

def toml_str(s) -> str:
    """Text to go between the quotes of a TOML basic string: quotes, backslashes and control characters escaped,
    so a name or a command cannot end the string and add settings of its own."""
    s = str(s).replace("\\", "\\\\").replace('"', '\\"')
    return re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\u{ord(m.group()):04x}", s)


def locked(fn):
    """A human control runs under the workspace lock: a hub may be changing the same state at the same moment."""
    @functools.wraps(fn)
    def run(ws, *a, **kw):
        with ws.lock():
            return fn(ws, *a, **kw)
    return run


def init(root, name, mode, eval_cmd) -> Workspace:
    root = Path(root).resolve()
    d = root / WS
    if (d / "config.toml").exists():
        raise HamError(f"{d} already exists")
    for sub in ("rounds", "literature", "standing", "prompts", "final"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    tpl = render.HERE / "templates"
    fill = {"name": toml_str(name), "mode": toml_str(mode), "eval_cmd": toml_str(eval_cmd)}
    cfg = re.sub(r"\{\{(name|mode|eval_cmd)\}\}", lambda m: fill[m.group(1)], (tpl / "config.toml").read_text())
    (d / "config.toml").write_text(cfg)
    (d / "problem.md").write_text((tpl / "problem.md").read_text().replace("{{name}}", " ".join(name.split())))
    (d / ".gitignore").write_text("wt/\nlogs/\nlocal/\nsub/\nchampion/\nrounds/*/*/work/\n*.tmp\n.lock\n")
    for role in STANDING_ROLES:
        (d / "standing" / f"{role}.md").write_text("")
    ws = Workspace(root)
    ws.write_json(ws.p("directions.json"), {})
    ws.write_json(ws.p("literature", "index.json"), [])
    ws.write_text(ws.p("record.md"), render.record_md(ws))
    ws.write_text(ws.p("ledger.md"), render.ledger_md(ws))
    b = ws.cfg["budget"]
    ws.save_state({"version": 1, "status": "off" if mode == "none" else "running", "round": 1, "phase": "survey" if b["survey"] else "plan",
                   "calls": 0, "issued": {}, "failed": [], "stall": 0, "lit_due": False, "improved": False,
                   "champion": None, "solved": False, "stop": False, "final_try": 1,
                   "extra": {"rounds": 0, "calls": 0}, "tasks": {},
                   "created": int(time.time())})
    ws.event("init", name=name, mode=mode)
    return ws


def set_baseline(ws, artifact) -> dict:
    """Score a starting point and make it the champion. The evaluator runs without the workspace lock (it can take
    eval.timeout); the state is read again under the lock afterwards, so a hub's changes meanwhile are kept."""
    from . import replay
    ws.state()                  # no run here: say so before the evaluator runs
    judge = replay.evaluator_digest(ws) if noise_gate(ws) else None
    res = gate.run_eval(ws, artifact)
    if not res["ok"]:
        raise HamError(f"baseline failed the gate: {res.get('error')}\n{res.get('stdout_tail', '')}{res.get('stderr_tail', '')}")
    if judge and not ws.tampered():
        res["evaluator_sha256"] = judge         # then it is the first of the scores `champion_scores` keeps
    with ws.lock():
        st = ws.state()
        champ = st.get("champion")
        if champ and not gate.better(res["score"], champ["score"], ws.cfg["problem"]["mode"]):
            raise HamError(f"baseline scores {res['score']}, which does not beat the current champion {champ['score']}")
        stored = gate.store_copy(ws, res["artifact"], "baseline") if ws.cfg["eval"]["copy_champion"] else None
        st["champion"] = {"score": res["score"], "artifact": res["artifact"], "stored": ws.rel(stored),
                          "source": "baseline", "round": 0, "previous": (champ or {}).get("score")}
        st.setdefault("baseline", res["score"])
        ws.write_json(ws.p("baseline.json"), res)
        heldout_file(ws, "baseline").unlink(missing_ok=True)
        ws.save_state(st)
        ws.event("baseline", score=res["score"], artifact=res["artifact"])
    return res


@locked
def ledger_add(ws, kind, statement, conditions, evidence, excludes=(), supersedes=()) -> str:
    """A human-vouched ledger entry: how facts known before the run (closed experiments, rules) get in, and how
    a person overturns an entry that turned out wrong (it stays in the ledger, marked as superseded)."""
    st = ws.state()
    dirs = ws.directions()
    for d in excludes:
        if d not in dirs:
            raise HamError(f"unknown direction {d}")
    known = {e["id"] for e in ws.ledger()}
    for old in supersedes:
        if old not in known:
            raise HamError(f"no ledger entry {old} to supersede")
    eid = next_id("E", list(known))
    entry = {"id": eid, "kind": kind, "statement": statement, "conditions": conditions, "evidence": list(evidence),
             "sources": ["human"], "excludes": list(excludes), "origin": f"human/{eid}", "round": st["round"],
             "verified_by": "human", "t": int(time.time()), "claim_type": "vouched", "supersedes": list(supersedes),
             "wording": wording({"kind": kind, "statement": statement, "conditions": conditions})}
    ws.append_jsonl(ws.p("ledger.jsonl"), entry)
    ws.event("ledger_added", id=eid, what=kind, how="vouched", statement=statement[:300])
    supersede(dirs, entry, ws.ledger() if supersedes else [])
    if kind == "dead_end":
        for d in excludes:
            dirs[d].update(status="excluded", excluded_by=eid)
    ws.write_json(ws.p("directions.json"), dirs)
    ws.save_state(st)
    ws.write_text(ws.p("ledger.md"), render.ledger_md(ws))
    return eid


def superseded(ledger) -> dict:
    """{id that no longer stands: the id that overturned it}. An entry falls when another supersedes it, or when one
    it depends on, at any remove, falls. One pass is enough: an entry only ever depends on earlier ones."""
    gone = {old: e["id"] for e in ledger for old in e.get("supersedes", [])}
    if gone:
        for e in ledger:
            if e.get("depends_on") and e["id"] not in gone:
                lost = next((x for x in e["depends_on"] if x in gone), None)
                if lost:
                    gone[e["id"]] = gone[lost]
    return gone


def unsupported(ledger, gone) -> dict:
    """{id: the dependencies it lost}, for the entries of `gone` (superseded(ledger)) that nothing replaced."""
    replaced = {old for e in ledger for old in e.get("supersedes", [])}
    return {e["id"]: [x for x in e.get("depends_on") or [] if x in gone] for e in ledger
            if e["id"] in gone and e["id"] not in replaced}


def near(statement, ledger) -> list:
    """Ids of live entries that say nearly the same thing."""
    import difflib
    gone = superseded(ledger)
    return [e["id"] for e in ledger if e["id"] not in gone and
            difflib.SequenceMatcher(None, str(statement).lower(), str(e.get("statement")).lower()).ratio() > 0.85]


@locked
def direction_add(ws, title, claim, source="human") -> str:
    st = ws.state()
    dirs = ws.directions()
    did = render.free_direction(dirs)
    dirs[did] = {"id": did, "title": title, "claim": claim, "kind": "", "source": source,
                 "status": "open", "round": st["round"]}
    ws.write_json(ws.p("directions.json"), dirs)
    return did


@locked
def extend(ws, rounds=0, calls=0):
    """Add budget; a finished run goes back to planning the next round."""
    st = ws.state()
    st["extra"]["rounds"] += rounds
    st["extra"]["calls"] += calls
    if st["status"] == "done" or st["phase"] in FINAL_PHASES:
        if stop_reason(ws, {**st, "stop": False, "solved": False}):
            raise HamError("still over budget or at target after extending; add more rounds/calls")
        st.update(status="running", phase="plan", round=st["round"] + 1, stop=False, solved=False, final_try=1,
                  phase_since=int(time.time()))
        for k in ("stop_reason", "selected", "presented", "report_audited"):    # the last finish's, not the next one's
            st.pop(k, None)
        archive = ws.p("final", f"upto-{rid(st['round'] - 1)}")
        if ws.p("final").exists() and not archive.exists():
            files = [f for f in ws.p("final").iterdir() if f.is_file()]
            archive.mkdir()
            for f in files:
                f.rename(archive / f.name)
        for k in [k for k in st["issued"] if k.startswith("F.")]:
            del st["issued"][k]
        st["failed"] = [k for k in st["failed"] if not k.startswith("F.")]
        forget(st)          # the final phase's tasks, and any of the last round's: a new F.write is written afresh
    ws.save_state(st)
    ws.event("extend", rounds=rounds, calls=calls)
    return st


@locked
def resume(ws):
    st = ws.state()
    if st["status"] != "halted":
        raise HamError(f"the run is {st['status']}, not halted")
    r = st["round"]
    tid = f"{rid(r)}.plan"
    if st["phase"] == "plan" and tid in st["failed"]:
        t = tasks_for(ws, st)[0]
        errs = t.problems(ws, st)
        if errs:
            raise HamError("plan.json is still not valid:\n  " + "\n  ".join(errs))
        st["failed"].remove(tid)
    st["status"] = "running"
    st.pop("halt_reason", None)
    now = int(time.time())
    st["phase_since"] = now                 # a halt is not time the provers had: the phase's deadline starts again
    for rec in st["tasks"].values():        # nodes are back, the person says: open tasks wait afresh
        if rec["state"] == "open":
            rec["opened"] = now
    ws.save_state(st)
    ws.event("resumed")
    return st
