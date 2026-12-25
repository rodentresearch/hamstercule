"""The hub: the single authority of a shared run.

One hub process owns the workspace. Nodes (people's agents) ask it for tasks, do the work in their own git
worktrees, and push commits. The hub leases tasks, validates what comes back against a per-task path allow-list,
copies the outputs into the workspace, runs the gate, and publishes the state. It never runs a model.

Refs on the shared remote, all under refs/heads/ham/ so branch rules can protect them:
  ham/state                 hub only: the workspace (.hamstercule/), one commit per change
  ham/champion              hub only: the champion's code, without workspace files
  ham/draft/<R>-<P>         hub only: the validated submission of a prover, for verifiers to start from and,
                            while the gate's score of it stands, for later provers to build on
  ham/sub/<name>/<task>.<n> that node: a submission, commits on top of the lease's base

On a mirror (GitHub) the hub also publishes every hand-in it accepted, one branch for each task:
  ham/tasks/<task>-<title>  the agent's own commit for that task (`.2`, `.3` for later attempts at it)
With `ham hub mirror code-only` a mirror gets ham/main and nothing else of the above: notes, reports and the board stay
on the hub. In place of ham/state, one small ref there says that a run publishes to it:
  refs/ham/run              hub only: the run's mark, empty commits, one more with each push that sends code
"""
from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
import types
import traceback
import uuid

from pathlib import Path

from . import board, dispatch, engine, feed, gate, githubapp, library, messages, render, selfupdate, standing
from .gitio import (CHAMPION, IDENT, NET, STATE, blob_sizes, git, git_rc, read_blobs, rev,  # noqa: F401
                    scrub_url, strip_workspace)  # (re-exported)
from .ws import WS, HamError, Workspace, fingerprint

PROTO = 2    # 2: refs under ham/, workspace published as .hamstercule/
MALFORMED = "\0malformed"
SCORE_WAIT = (60, 900)      # seconds before scoring is tried again when it gave no verdict: the first wait, the longest


def well_formed(env):
    """An envelope the handlers can read, or a stand-in that `apply_safe` refuses: a JSON object whose seq is an
    integer and whose body is an object. Checked before the lock, so a bad request costs nothing inside it."""
    if not isinstance(env, dict) or not isinstance(env.get("body") or {}, dict):
        return {"type": MALFORMED}
    try:
        int(env.get("seq") or 0)
    except (TypeError, ValueError):
        return {"type": MALFORMED, "node": env.get("node")}
    return env
UNPUBLISHED = ("local", "wt", "logs", "sub", ".lock", "library/blobs")     # attachments travel over HTTP
MEMBER_ROLES = ("plan", "prove", "verify", "review", "build", "research", "post")
WORK_ROLES = "plan,prove,verify,review,build,research"      # what an invitation gives unless told otherwise
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


EVERYONE = {"ledger_added", "champion", "halted", "done", "round_closed", "shared", "unclaimed", "loop_done",
            "check_registered"}
ABOUT_A_TASK = {"task_approved", "task_asked", "task_answered", "task_canceled", "task_reopened",
                "task_completed", "task_sent_back", "task_failed", "submitted", "task_nearby",
                "task_clash", "task_overlap", "task_outside_scope", "task_flagged", "task_superseded",
                "task_duplicate", "task_deferred", "task_woke", "lease_released",
                "task_reverted", "task_quarantined", "task_unquarantined",
                "review_asked", "task_reviewed", "review_skipped", "agent_activity"}


RUN_ID = re.compile(r"[0-9a-f]{8,32}")
REFOCUS_TRIGGERS = ("off_task", "output", "calls")     # drive.REFOCUS_TRIGGERS: why a node refocused its agent
REFOCUS_EVENTS = 20                                    # `refocus` events logged for one lease at most
USED_ID = re.compile(r"K\d{3,}|T\d+(?:#\d+)?|[\w.-]{1,60}#\d+")     # what a node says its agent used (T206)
PROGRAMS = ("claude", "codex", "agy")
MEASURE_KINDS = ("read", "search", "edit", "run", "other", "unknown", "mixed")     # an exclusive split of calls
MEASURE_CONTAINS = ("read", "search", "edit", "run")                             # overlapping, never summed


def measure(m) -> dict | None:
    """The cumulative measurement of one agent process run (stream.Activity's `measure`), as the event log keeps it:
    each field of a known type and size, counts as plain ints within 0..10**9. Without a run id or a program it
    cannot be attributed, and is dropped."""
    if not isinstance(m, dict) or not isinstance(m.get("run"), str) or not RUN_ID.fullmatch(m["run"]) \
            or not isinstance(m.get("program"), str) or not m["program"]:
        return None
    num = lambda x: isinstance(x, int) and not isinstance(x, bool)
    count = lambda d, k: max(0, min(d[k], 10 ** 9)) if isinstance(d, dict) and num(d.get(k)) else 0
    maybe = lambda k: count(m, k) if num(m.get(k)) else None
    split = lambda k, keys: {x: count(m.get(k), x) for x in keys}
    before = m.get("before_edit")
    return {"v": m["v"] if num(m.get("v")) else 0, "run": m["run"], "seq": count(m, "seq"),
            "program": m["program"] if m["program"] in PROGRAMS else "other",
            "elapsed_ms": count(m, "elapsed_ms"), "ended": m.get("ended") is True,
            "status": str(m["status"])[:20] if isinstance(m.get("status"), str) else "",
            "calls": count(m, "calls"), "child": count(m, "child"), "failed": count(m, "failed"),
            "kinds": split("kinds", MEASURE_KINDS), "contains": split("contains", MEASURE_CONTAINS),
            "first_edit_attempt_ms": maybe("first_edit_attempt_ms"), "first_edit_ms": maybe("first_edit_ms"),
            "before_edit": {x: count(before, x) for x in ("calls", "read", "search", "run")}
            if isinstance(before, dict) else None}


def check_passed(c) -> dict | None:
    """When a run's check first passed after its last edit, as a node says it (drive.CheckWatch.result): only these
    fields, each of a known type and size; None when it is not whole."""
    num = lambda x: isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 10 ** 9     # noqa: E731
    if not isinstance(c, dict) or not isinstance(c.get("run"), str) or not RUN_ID.fullmatch(c["run"]) \
            or not num(c.get("call")) or not num(c.get("calls_total_at_end")) or c["call"] > c["calls_total_at_end"] \
            or not isinstance(c.get("seconds_after"), (int, float)) or isinstance(c.get("seconds_after"), bool):
        return None
    prog = c.get("program") if isinstance(c.get("program"), str) else ""
    return {"run": c["run"], "program": prog if prog in PROGRAMS else "other" if prog else "",
            "call": c["call"], "calls_total_at_end": c["calls_total_at_end"],
            "seconds_after": round(max(0.0, min(float(c["seconds_after"]), 10.0 ** 7)), 1),
            "notes": max(0, min(c["notes"], 9)) if num(c.get("notes")) else 0, "note_on": c.get("note_on") is True,
            "commit": c["commit"].lower() if isinstance(c.get("commit"), str) and HEX40.fullmatch(c["commit"].lower())
            else ""}


def activity(act) -> dict | None:
    """A node's summary of what its agent did since its last beat (stream.Activity), as the event log keeps it:
    only these fields, each of a known type and size. Whatever a node sends, the log stays small. A `measure` (the
    run's cumulative counts so far) is kept when it validates; on its own it is still something to say."""
    if not isinstance(act, dict):
        return None
    lines = lambda k, n, size: [str(x)[:size] for x in act.get(k) or [] if isinstance(x, str)][:n] \
        if isinstance(act.get(k), list) else []
    count = lambda k: max(0, min(act[k], 10 ** 6)) \
        if isinstance(act.get(k), int) and not isinstance(act.get(k), bool) else 0
    out = {"calls": count("calls"), "failed": count("failed"), "recent": lines("recent", 6, 120),
           "files": lines("files", 20, 200), "retries": count("retries"),
           "retry_error": str(act.get("retry_error") or "")[:40], "denied": lines("denied", 5, 200)}
    out = {k: v for k, v in out.items() if v}
    if m := measure(act.get("measure")):
        out["measure"] = m
    return out or None


class Events:
    """The run's event log as something to follow. An event's number is its line in events.jsonl; the file is
    read from where the last read stopped, so other processes that append to it are heard too."""

    def __init__(self, path):
        self.path, self.items, self.offset, self.guard = path, [], 0, threading.Lock()

    def _catch_up(self):
        """Parse what was appended since the last read. The caller holds the guard."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size > self.offset:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(size - self.offset)
            end = data.rfind(b"\n") + 1
            for line in data[:end].splitlines():
                try:
                    self.items.append(json.loads(line))
                except ValueError:
                    self.items.append({"event": "unreadable", "t": 0})
            self.offset += end

    def tail(self, since) -> tuple[list, int]:
        """(the events numbered after `since`, the number to ask from next), taken at one moment: an event
        appended meanwhile is in the next tail, never lost between the two. The list is the caller's own."""
        with self.guard:
            self._catch_up()
            n = len(self.items)
            return (self.items[since:n] if 0 <= since < n else []), n

    def count(self) -> int:
        with self.guard:
            self._catch_up()
            return len(self.items)

    def read(self) -> list:
        """Every event so far, as a copy the caller may keep while others append."""
        with self.guard:
            self._catch_up()
            return list(self.items)


HEX40 = re.compile(r"[0-9a-f]{40}")
IGNORED = re.compile("[\u200c-\u200f\u202a-\u202e\u206a-\u206f\ufeff]")


def hardware(x) -> dict:
    """What a node says its machine has, kept to plain numbers and short names."""
    x = x if isinstance(x, dict) else {}
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e6 else None
    gpus = [{"name": str(g.get("name") or "")[:60], "vram_gb": num(g.get("vram_gb")),
             "arch": str(g.get("arch") or "")[:20]} for g in (x.get("gpus") or [])[:16] if isinstance(g, dict)]
    return {"cpus": int(num(x.get("cpus")) or 0), "gpus": gpus}


def _is_dirty(rec) -> bool:
    """Does a node's code record say it runs uncommitted edits? `dirty` from a node that reports it; else the
    text of `unmovable` (older nodes and records), which a clean joined-project clone never matches."""
    unmovable = rec.get("unmovable")
    return rec.get("dirty") is True or (isinstance(unmovable, str) and "uncommitted changes" in unmovable)


def register_check(ws, name, cmd) -> bool:
    """Add one check to [board.checks] in config.toml, and to its frozen fingerprint: config.toml is a protected
    file, and this is the hub's own change to it. Not when the protected files differ already (that stays for a
    person to look at), nor over a check of that name."""
    if ws.tampered() or name in ws.cfg["board"]["checks"]:
        return False
    path = ws.p("config.toml")
    text = path.read_text()
    line = f"{json.dumps(name)} = {json.dumps(cmd)}\n"
    if "\n[board.checks]\n" in "\n" + text:
        text = text.replace("[board.checks]\n", "[board.checks]\n" + line, 1)
    elif "# [board.checks]\n" in text:
        text = text.replace("# [board.checks]\n", "[board.checks]\n" + line, 1)
    else:
        text += "\n[board.checks]\n" + line
    path.write_text(text)
    frozen = ws.read_json(ws.p("frozen.json"), {})
    frozen[ws.rel(path)] = fingerprint(path)
    ws.write_json(ws.p("frozen.json"), frozen)
    ws.cfg["board"]["checks"][name] = cmd
    return True


def folded(name) -> str:
    """A path part as a filesystem that ignores case may take it: macOS also skips some invisible characters and
    Windows trailing dots and spaces. `.GIT`, `.git.` and `.Hamstercule` are then `.git` and the workspace."""
    return IGNORED.sub("", name).lower().rstrip(". ")
LOGIN_TRIES, LOGIN_WINDOW = 20, 600     # wrong logins one caller may make in ten minutes
BLOCKED_WAIT = 1800                     # seconds a node whose agent could run no command waits to take that task again
GIVE_BACKS = 3                          # unexplained give-backs of a task in a row by one node: then each counts
QUICK_RELEASES = 5                      # distinct tasks returned in under ten seconds: pause the node
QUIT_RELEASES = 3                       # give-backs in a row whose agent quit at once (T218): pause the node
CODE_SHA = HEX40                        # a node's reported commit (`code.commit` on register/want/beat/ping)
CODE_FLUSH = 60                         # seconds: local/node_code.json is rewritten for a record's time no oftener
RAN_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")     # a program or an effort in a node's `ran` (model_run)
MAX_AGENTS = 16                         # cap on ordered agent program names a node may report
CODE_ONLINE = 600                       # a node heard from this recently is online (httpd.ONLINE_MINUTES)
SEEN_FLUSH = 10                         # seconds between writes of seen.json: a request only notes the time
ASKED = 120                             # seconds a node that asked for work is taken to wait for it
RENEW_GRACE = 86400                     # seconds an old key still works after an agent got a new one
WIP_REFS = 20                           # bounded kept unfinished commits per namespace on the hub
WIP_PREFIX = "refs/heads/ham/wip/"      # trusted unfinished work, pushed to the run's remote (never to a mirror)
WIP_HELD_PREFIX = "refs/ham/wip-held/"  # newcomer/withheld unfinished work, kept only on the hub


def model_run(said) -> dict | None:
    """What a node says ran a role (`ran`, or a record of local/node_models.json), checked field by field: {model,
    program, effort}. None when it names no model that can be shown."""
    said = said if isinstance(said, dict) else {}
    model, program, effort = said.get("model"), said.get("program"), said.get("effort")
    word = lambda x: x if isinstance(x, str) and RAN_WORD.fullmatch(x) else None        # noqa: E731
    model = model.strip() if isinstance(model, str) and model.isprintable() else ""
    if not 0 < len(model) <= 100 or not word(program):
        return None
    return {"model": model, "program": program, "effort": word(effort)}


def submitted_family(x) -> str:
    """The model family a node says ran a finished task (`family` on submit), checked like `model_run`'s words and
    canonicalized (`codex` -> `gpt`), or "" when absent or invalid."""
    return board.family_name(x) if isinstance(x, str) and RAN_WORD.fullmatch(x) else ""


def known_agents(x) -> list[str]:
    """The ordered list of known agent programs a node says it runs (`agents` on register/want/beat/ping):
    only names in drive.HARNESSES (aliases canonicalized), deduplicated in order, capped at MAX_AGENTS."""
    if not isinstance(x, list):
        return []
    from . import drive
    out = []
    for raw in x[:MAX_AGENTS * 4]:
        if not isinstance(raw, str) or not 0 < len(raw) <= 40:
            continue
        name = drive.harness_name(raw)
        if name in drive.HARNESSES and name not in out:
            out.append(name)
            if len(out) >= MAX_AGENTS:
                break
    return out


def private_dir(path):
    """Make `local/` (passwords, keys, people, the webhook) a directory only the hub's user can open, whether new
    or made before this was looked after."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.stat(path).st_mode & 0o077:
        os.chmod(path, 0o700)


def _ids(blocks) -> str:
    """Blocks of a change by id, the first few: a folder can have thousands."""
    blocks = blocks or []
    return ", ".join(map(str, blocks[:8])) + (f" and {len(blocks) - 8} more" if len(blocks) > 8 else "")


def _variant(without) -> str:
    """What an ablation trial scored, by the blocks it left out: "all" is the champion before the change."""
    return "the old champion" if without == "all" else f"without {_ids(without)} it" if without else "the whole change"


def log_line(e) -> str | None:
    """One event as a line of the hub's own log, for whoever runs it. None for what would only be noise there."""
    k, task, who = e.get("event"), e.get("task", ""), e.get("node") or e.get("by") or ""
    said = {
        "leased": f"{task} taken by {who}", "submitted": f"{task} handed in by {who}",
        "lease_released": f"{task} handed back by {who}" + (f": {str(e['why'])[:200]}" if e.get("why") else "")
                          + (f" ({e['given_back']} times in a row without a hand-in: counted as a stalled lease)"
                             if e.get("given_back") else ""),
        "lease_expired": f"{task} is open again: {who} " + ("went silent" if e.get("lapsed") else
                                                            "changed nothing for too long" if e.get("stalled") else
                                                            "let the lease run out"),
        "task_failed": f"{task} FAILED: " + "; ".join(map(str, e.get("problems", [])))[:300],
        "task_sent_back": f"{task} sent back: " + "; ".join(map(str, e.get("why", [])))[:300],
        "task_posted": f"{task} posted by {who}" + ("" if e.get("approved") else ", waiting for `ham task approve`"),
        "task_completed": f"{task} completed" + (f", landed as {str(e.get('commit'))[:8]}" if e.get("commit") else
                                                 f" with {e['outcome']}" if e.get("outcome") else ""),
        "task_asked": f"{task} waits for a person: {who} asked a question (`ham task show {task}`)",
        "task_flagged": f"{task} waits for a person: {who} says its check `{e.get('check')}` is wrong "
                        f"(`ham task show {task}`)",
        "task_superseded": f"{task} was replaced by {e.get('replacement')}, proposed by {who}",
        "task_duplicate": f"{who} proposed {task} again; noted on it, not added",
        "task_deferred": f"{task} deferred" + (f" until {time.strftime('%Y-%m-%d %H:%M', time.localtime(e['until']))}"
                                               if e.get("until") else ": woken"),
        "task_reverted": f"{task} was reverted on ham/main ({str(e.get('commit'))[:8]}): {len(e.get('quarantine') or [])} "
                         f"task(s) built on it on hold, {len(e.get('recheck') or [])} finished to check again "
                         f"(`ham task show {task}`)",
        "task_quarantined": f"{task} is on hold: {', '.join(e.get('reverted') or [])} was reverted (`ham task show {task}`)",
        "task_unquarantined": f"{task} is no longer on hold",
        "checked": f"{task} check `{e.get('name')}` " + ("passed" if e.get("ok") else "FAILED") + f" in {e.get('seconds', 0)}s",
        "review_asked": f"{task} passed, and waits for a review by another model family than {e.get('family')}",
        "task_reviewed": f"{task} reviewed by {who}: {e.get('verdict')}",
        "review_skipped": f"{task} goes on without a review: {str(e.get('why', ''))[:200]}",
        "scored": (f"{e.get('source')} scored {e.get('score')}" if e.get("ok") else
                   f"{e.get('source')} did not pass the gate: {e.get('error', '')}"[:300])
                  + (" in the run's last evaluation" if e.get("final") else ""),
        "repeat": f"{e.get('source')} was not evaluated: its candidate is nearly the same as that of {e.get('repeats')} "
                  f"(similarity {e.get('similarity') or 0:.3f})",
        "ablation_trial": f"{e.get('source')} taken apart: " + _variant(e.get("without"))
                          + (f" scored {e.get('score')}" if e.get("ok") else " did not pass the gate")
                          + f" in {e.get('seconds', 0)}s",
        "ablated": f"{e.get('source')} " + (
            f"was reduced: {e.get('kept')} block(s) of its change kept, {len(e.get('dropped') or [])} dropped "
            f"({_ids(e.get('dropped'))}); score {e.get('before')} before, {e.get('after')} after" if e.get("adopted") else
            f"keeps all {e.get('kept')} block(s) of its change") + f": {str(e.get('why', ''))[:300]}",
        "ablation_skipped": f"{e.get('source')} was not taken apart, its change stays whole: {str(e.get('why', ''))[:300]}",
        "ablation_undone": f"{e.get('source')} has its whole change back, no longer reduced: {str(e.get('why', ''))[:300]}",
        "score_infra": f"could not score: {str(e.get('why', ''))[:900]} (nothing is held against the candidate; tried "
                       f"again in {e.get('wait')}s, then less often)",
        "phase": f"round {e.get('round')}: {e.get('phase')}",
        "champion": f"new champion: {e.get('source')} at {e.get('score')}" + (f" ({e.get('reason')})" if e.get("reason") else ""),
        "champion_landed": f"the code of {e.get('source')} is on the integration branch ({str(e.get('commit'))[:8]})",
        "champion_unmerged": f"the code of {e.get('source')} conflicts with the integration branch in "
                             f"{', '.join(e.get('files', []))}: {task} is on the board for someone to merge it",
        "ledger_added": f"ledger {e.get('id')} ({e.get('what')}, {e.get('how')})",
        "round_closed": f"round {e.get('round')} closed, " + ("improved" if e.get("improved") else f"no improvement ({e.get('stall')} in a row)"),
        "halted": f"HALTED: {e.get('reason')}", "done": f"rounds finished: {e.get('reason')}",
        "loop_done": f"the R&D loops are over after loop {e.get('n')}: {e.get('reason')}",
        "check_registered": f"the check `{e.get('check')}` passed on the hub and now runs on every change",
        "task_split": f"the orchestrator split {e.get('task')} into {', '.join(e.get('into') or [])}",
        "unclaimed": f"nobody has taken {e.get('task')} for {e.get('hours')} hours: it waits for an agent with the "
                     f"role {e.get('cap')}",
        "step_failed": f"ERROR in {e.get('flow')}: {e.get('error')} (the hub goes on; this needs a person)",
        "push_failed": f"cannot push to the shared remote: {e.get('error', '')}"[:300],
        "mirror_refused": f"not publishing to {e.get('mirror')}: {e.get('error', '')}"[:600],
        "mirror_recovered": f"publishing to {e.get('mirror')} again",
        "shared": f"{who} shared {e.get('what')} {e.get('id')}: {e.get('title')}",
        "library_confirmed": f"{e.get('by')} confirmed library entry {e.get('id')} on the hub machine",
        "library_unconfirmed": f"{e.get('by')} took back the confirmation of library entry {e.get('id')}",
        "skill_proposed": f"{who} proposed the skill {e.get('name')}, waiting for `ham skills approve` on the hub machine",
        "skill_approved": f"{e.get('by')} approved the skill {e.get('name')} (`ham skills install` installs it)",
        "lesson": f"lesson {e.get('id')} kept: {e.get('title')}",
        "lesson_retired": f"lesson {e.get('id')} retired: it was sent back with tasks more often than it helped them",
        "progress": f"{task} {who}: {str(e.get('text', ''))[:300]}",
        "joined": f"{who} joined, for {e.get('owner')}",
        "invited": f"invited {e.get('who')}",
        "removed": f"removed {e.get('who')} from the run" + (f", and shut out {', '.join(e['agents'])}" if e.get("agents") else ""),
        "vouched": f"vouched for {e.get('who')}: their changes are no longer held",
        "unvouched": f"{e.get('who')} is a newcomer again: their changes wait for you",
        "change_held": f"{task} waits for you: {e.get('poster') or who} is a newcomer (ham task show {task})",
        "note_held": f"a note by {who}, a newcomer, to {e.get('thread')} waits for you as {e.get('id')} "
                     "(.hamstercule/local/held_notes.jsonl)",
        "entry_held": f"library entry {e.get('id')} waits for you: a newcomer's words are in it (ham read {e.get('id')})",
        "task_held": f"{task} waits for you: {who}, a newcomer, posted it (ham task show {task})",
        "change_released": f"{task} was released: {str(e.get('sub'))[:12]} goes to its check",
        "change_unheld": f"{task} no longer waits for you, after {e.get('seconds', 0)}s",
        "change_dropped": f"{task}: the change by {who} waited too long for you and is dropped (ham task show {task})"
                          if e.get("why") == "expired" else
                          f"{task} is open again: the change by {who}, who was removed from the run, is dropped",
        "intaken": f"{task}: {who} read the project and put {len(e.get('made', []))} task(s) on the board",
        "upstream_landed": f"{e.get('branch')} brought onto the integration branch ({str(e.get('commit'))[:8]})",
        "checkout_dirty": f"uncommitted changes in the hub's checkout ({', '.join(e.get('files', []))}) reach no agent: "
                          "every task starts from ham/main. Commit them and push them to the project's branch",
        "task_steered": f"{task} waits for a decision: {e.get('by')} puts it to an orchestrator agent",
        "steered": f"{e.get('target')}: {who} decided ({e.get('action')})",
        "self_update_failed": f"the hub keeps its code: {str(e.get('commit'))[:10]} from ham/main cannot be taken: "
                              f"{e.get('error', '')}"[:500],
        "node_stale": f"{who} runs stale code: {e.get('why', '')}"[:300],
        "upstream_unmerged": f"{e.get('branch')} conflicts with the integration branch in {', '.join(e.get('files', []))}: "
                             f"{task} is on the board for someone to merge it",
    }.get(k)
    return f"{time.strftime('%H:%M:%S', time.localtime(e.get('t', 0)))} {said}" if said else None


class Turn:
    """One locked pass over the hub's state, loaded once and saved once: the roster, the one lease table, and
    what a round and the board each keep besides (a round's progress, the board's items). Both states hold the
    same table object. A task of the board belongs to an item; any other task in the table is a round's."""

    def __init__(self, hub):
        self.hub, self.team = hub, hub.team()
        self.board = board.load(hub.ws)
        self.rounds = hub.ws.state()
        self.rounds["tasks"] = self.tasks = self.board["tasks"]

    @functools.cached_property
    def people(self) -> dict:
        """The run's people, read once for the whole pass."""
        return self.hub.people()

    def state(self, rec) -> dict:
        return self.board if "item" in rec else self.rounds

    def open(self, rec) -> bool:
        """Is the side this task belongs to handing out work: the board unless blocked, a round while it runs."""
        return not self.board.get("blocked") if "item" in rec else self.rounds["status"] == "running"

    def status(self) -> str:
        """`running` while there is anything that can still hand out work; otherwise why the rounds cannot."""
        return "running" if not self.board.get("blocked") or self.rounds["status"] == "running" else self.rounds["status"]

    def labels(self) -> dict:
        live = sum(1 for x in self.board["items"].values() if x["state"] in board.LIVE)
        return {"rounds": f"round {self.rounds['round']} {self.rounds['phase']} ({self.rounds['status']})",
                "board": f"board {live} live of {len(self.board['items'])}"}

    def save(self):
        self.hub.ws.save_state(self.rounds)
        board.save(self.hub.ws, self.board)
        self.hub.save_team(self.team)


class Hub:
    trust_identity = False      # set by the server: a Tailscale-User-Login header is believed only behind serve

    def __init__(self, root):
        self.ws = Workspace(root)
        self.ws.offload = self.offload_eval     # scored on the cluster, or in GitHub Actions
        self.ws.ready = self.ready_to_score
        self.root = self.ws.root
        from . import compute
        machines, path = compute.published(self.ws), self.ws.p("cluster.json")
        if machines and self.ws.read_json(path, None) != machines:     # every prompt names the run's machines
            self.ws.write_json(path, machines)
        elif not machines and path.exists():
            path.unlink()
        self.version = 0
        self.changed = threading.Condition()
        self.step_error = ""
        self.serving = None
        self.clock = lambda: int(time.time())   # the only clock that decides lease expiry; tests replace it
        self.pushed, self.push_error, self.mirror_error = None, "", ""
        self.events = Events(self.ws.p("events.jsonl"))
        self.deferred = False                   # `serve` sets this: requests then never commit or push; a
        self.dirty = threading.Event()          # publisher thread does, a moment after a change
        self.stale = threading.Event()          # a request changed the files: the stepper's next pass is due
        self.published_gen = 0                  # the newest generation members can fetch, and a condition that
        self.published = threading.Condition()  # wakes whoever waits for it
        self.sig = None
        try:
            self.gen = int(self.ws.p("gen").read_text())
        except (OSError, ValueError):
            self.gen = 0
        self.check_runner = board.run_check     # tests replace it
        self.inline = True                      # do the slow work (merge, check, land) inside handle(); `serve`
        self.busy = threading.Lock()            # turns this off and gives it a thread of its own
        self.score_at, self.score_wait, self.score_told = 0, SCORE_WAIT[0], set()   # after a NoVerdict: see score()
        self.stop = threading.Event()           # set by shutdown(): the hub's own threads end their loops
        self.threads = []                       # those threads, for shutdown() to wait for
        self.publishing = threading.RLock()     # one commit of ham/state, and one push, at a time
        self.stepping = threading.Lock()        # one pass of advance-and-settle at a time
        self._snap = None
        self._snap_guard = threading.Lock()
        self._seen, self._seen_at, self._seen_guard = {}, 0.0, threading.Lock()
        self.asking = {}                        # node -> (when it last asked for work or waited for it, how much)
        self.heard, self.heard_guard = {}, threading.Lock()     # MCP members' places in the log (see mcp.news)
        self.prechecked, self._pre_guard = {}, threading.Lock()     # submissions inspected before the lock
        self._code, self._code_flushed, self._code_guard = None, {}, threading.Lock()   # what each node runs
        self._models, self._models_flushed, self._models_guard = None, {}, threading.Lock()     # with which models
        self._presence, self._presence_guard, self._polled = None, threading.Lock(), {}     # programs, stops, polls
        self._stale_told, self._tell_stale, self._ahead = set(), True, {}   # node_stale events logged; (offer, commit) -> ahead of it
        self._upstream_deferred, self._board_working = None, 0  # no-file-change upstream waiting for board.work
        if self.ws.team() is None:
            raise HamError("this workspace has no team: run `ham hub init` first")
        private_dir(self.ws.p("local"))

    def spawn(self, target, *args):
        """Start one of the hub's own threads: a daemon, so a hung one never keeps the process alive, and known to
        shutdown(), which asks it to stop (`self.stop`) and waits for it."""
        t = threading.Thread(target=target, args=args, daemon=True)
        self.threads.append(t)
        t.start()
        return t

    def shutdown(self, timeout=30):
        """Stop the hub's threads (publisher, stepper, and whatever else was started with spawn()), wait up to
        `timeout` seconds for them, then publish what is left. The final publish holds the publish lock, so it
        never overlaps a commit or push the publisher had under way."""
        self.stop.set()
        self.dirty.set()                        # wake whoever waits on these, to see `stop`
        self.stale.set()
        with self.changed:
            self.changed.notify_all()
        deadline = time.monotonic() + timeout
        for t in list(self.threads):
            if t is not threading.current_thread():
                t.join(max(0.0, deadline - time.monotonic()))
        self.flush()
        board.forget_checks(self.ws)            # one still running ends with this process: no verdict
        try:
            return self.publish()
        finally:
            if self.serving is not None:
                with contextlib.suppress(OSError):
                    self.serving.close()
                self.serving = None

    # ---- roster and secrets ------------------------------------------------
    def team(self) -> dict:
        return self.ws.team()

    def save_team(self, team):
        self.ws.write_json(self.ws.p("team.json"), team)

    def cfg(self, key):
        return self.ws.cfg["team"][key]

    def invite(self, name, roles, maintainer=False, remote=None, owner=None, days=None) -> str:
        """Add or update a member and issue their token. `owner` is the person behind the node: two nodes of one
        owner are not independent of each other. Inviting a name again replaces its token."""
        if not name.replace("-", "").isalnum():
            raise HamError("a node name is letters, digits and dashes")
        bad = [r for r in roles if r not in MEMBER_ROLES]
        if bad:
            raise HamError(f"unknown role(s) {', '.join(bad)}; roles are {', '.join(MEMBER_ROLES)}")
        days = self.cfg("token_days") if days is None else days
        with self.ws.lock():
            team = self.team()
            old = team["members"].get(name, {})
            team["members"][name] = {**old, "roles": sorted(roles), "maintainer": maintainer, "remote": remote,
                                     "owner": owner or old.get("owner") or name,
                                     "qualified": old.get("qualified", False)}
            self.save_team(team)
            token = secrets.token_urlsafe(24)
            while token.startswith("-"):        # it is pasted after `--token`, where a leading dash reads as an option
                token = secrets.token_urlsafe(24)
            tokens = {h: r for h, r in self.tokens().items() if r["member"] != name}
            tokens[hashlib.sha256(token.encode()).hexdigest()] = {
                "member": name, "created": self.clock(), "expires": self.clock() + days * 86400 if days else None}
            self.save_tokens(tokens)
        return token

    # ---- the project password ------------------------------------------------
    def password(self, new=False) -> str:
        """The run's one password, which its creator hands to every agent that should take part. Kept only on the
        hub machine. A new one stops new agents joining with the old; agents already in keep their own keys."""
        path = self.ws.p("local", "password.json")
        with self.ws.lock():
            cur = self.ws.read_json(path, {})
            if new or not cur.get("password"):
                pw = secrets.token_urlsafe(18)
                while pw.startswith("-"):           # it is pasted after `--password`
                    pw = secrets.token_urlsafe(18)
                cur = {"password": pw, "sha256": hashlib.sha256(pw.encode()).hexdigest(), "created": self.clock()}
                private_dir(self.ws.p("local"))     # kept in plain text: `ham hub password` prints it again
                self.ws.write_json(path, cur, mode=0o600)
        return cur["password"]

    # ---- people: who may take part ---------------------------------------------
    def people(self) -> dict:
        """Everyone this run lets in, by a short id: whom the owner invited (`ham hub invite`), and who joined some
        other way (the run's password, or before there were invites). Kept only on the hub machine. An entry's
        `login` is the Tailscale login it is bound to: the first one that used its invite code."""
        people = self.ws.read_json(self.ws.p("local", "people.json"), {})
        known = {(p.get("login") or p.get("name")) for p in people.values()}
        for agent, m in sorted((self.team() or {}).get("members", {}).items(), key=lambda kv: kv[1].get("joined") or 0):
            if m.get("person") or m.get("issued") or agent == "local":
                continue
            who = m.get("login") or m.get("owner") or agent
            if who not in known:            # joined before this run kept a list: on it, so nobody is locked out
                people[self._person_id(people, who)] = {"name": who, "login": m.get("login"), "via": "joined before invites",
                                                        "invited": None, "joined": m.get("joined")}
                known.add(who)
        return people

    def save_people(self, people):
        private_dir(self.ws.p("local"))
        self.ws.write_json(self.ws.p("local", "people.json"), people, mode=0o600)

    @staticmethod
    def _person_id(people, who) -> str:
        base = re.sub(r"[^a-z0-9]+", "-", str(who).split("@")[0].lower()).strip("-")[:24] or "person"
        pid, n = base, 2
        while pid in people:
            pid, n = f"{base}-{n}", n + 1
        return pid

    def person(self, ref, people=None) -> tuple:
        """(id, entry) for an id, an email, a Tailscale login or a name; (None, None) if nobody matches."""
        people = self.people() if people is None else people
        ref = str(ref or "").strip().lower()
        if ref in people:
            return ref, people[ref]
        for pid, p in people.items():
            if ref in {str(p.get(k) or "").lower() for k in ("email", "login", "name")} - {""}:
                return pid, p
        return None, None

    def add_person(self, who, days=7, now=None) -> tuple:
        """Invite one person: a code of their own, good for `days` until it is first used. The first Tailscale login
        that uses it is bound to it: from then on the code, and this run, admit that login and no other, and that
        login can add more agents without any code. Inviting someone again makes a new code (and lets them back in
        if they were removed). Returns (id, code, entry)."""
        now = self.clock() if now is None else now
        who = " ".join(str(who or "").split())[:120]
        if not who:
            raise HamError("usage: ham hub invite <email, or a name>")
        code = secrets.token_urlsafe(18)
        while code.startswith("-"):                 # it is pasted after `--invite`
            code = secrets.token_urlsafe(18)
        with self.ws.lock():
            people = self.people()
            pid, entry = self.person(who, people)
            pid = pid or self._person_id(people, who)
            # Naming a newcomer by the very login or email on their entry vouches for them. An id or a name does not:
            # ids are made from what stands before the `@`, so `bob` may find a stranger's bob@elsewhere.
            vouched = bool(entry and entry.get("hold") and not entry.get("vouched") and who.lower() in
                           {str(entry.get(k) or "").lower() for k in ("login", "email")})
            entry = {**(entry or {"name": who, "login": None}),
                     "email": who if EMAIL.fullmatch(who) else (entry or {}).get("email"),
                     "invited": now, "expires": now + days * 86400 if days else None, "removed": None,
                     "code_sha256": hashlib.sha256(code.encode()).hexdigest()}
            if vouched:
                entry["vouched"] = now
            people[pid] = entry
            self.save_people(people)
        self.ws.event("invited", who=pid)
        if vouched:
            self.ws.event("vouched", who=pid)
        return pid, code, entry

    def remove_person(self, ref, freed=None) -> tuple:
        """Take someone off the run: their code stops working, their login is refused, and every agent of theirs is
        shut out. Returns (id, entry, agents revoked). All of it under one hold of the workspace lock: an agent
        logging in at the same moment is either in before this, and shut out with the rest, or refused after."""
        with self.ws.lock():
            people = self.people()
            pid, p = self.person(ref, people)
            if pid is None:
                raise HamError(f"nobody called {ref!r} in this run: `ham hub people` lists them")
            p.update(removed=self.clock(), code_sha256=None)
            p.pop("vouched", None)
            people[pid] = p
            self.save_people(people)
            team, login = self.team(), (p.get("login") or "").lower()
            agents = [a for a, m in team["members"].items()
                      if m.get("person") == pid or (login and (m.get("login") or "").lower() == login)
                      or (not m.get("login") and (m.get("owner") or a).lower() == str(p.get("name") or "").lower())]
            for a in agents:
                self.revoke(a, freed)
        self.ws.event("removed", who=pid, agents=agents)
        return pid, p, agents

    def admits(self, login, people=None) -> tuple:
        """(id, entry) of the person a Tailscale login belongs to, if this run lets them in. Logins are compared
        without regard to case, as Tailscale treats them."""
        if not login:
            return None, None
        login = str(login).lower()
        for pid, p in (self.people() if people is None else people).items():
            if (p.get("login") or "").lower() == login and not p.get("removed"):
                return pid, p
        return None, None

    def login_failures(self, now) -> dict:
        """{caller: [times of its wrong logins in the last ten minutes]}. The caller holds the workspace lock."""
        table = self.ws.read_json(self.ws.p("local", "login_failures.json"), {})
        if not isinstance(table, dict):         # a hub before this kept one list for everyone: start afresh
            table = {}
        table = {k: [t for t in v if isinstance(t, (int, float)) and t > now - LOGIN_WINDOW]
                 for k, v in table.items() if isinstance(v, list)}
        return {k: v for k, v in table.items() if v}

    def enroll(self, password, name, owner=None, roles=None, now=None, login=None, invite=None, caller=None) -> dict:
        """An agent logs in and gets an identity of its own: an id (its name and the start of a fresh UUID), the
        full UUID that marks all its work, and a key it uses from then on. It is let in by one of: its person's
        invite code; a Tailscale login this run already admits (that person adding another agent); or the run's
        password, if the run has one. The person it belongs to is `login`, the caller's Tailscale login, when the hub
        sits behind `tailscale serve` and was told to believe it (`trust_identity`): that is proven, and the agent
        cannot change it. Otherwise a login that came with the request is ignored, and the owner is the invited
        name, or what the agent says, recorded as unverified.
        Wrong guesses are counted per caller: its login when there is one, else its address (`caller`). One
        caller's guesses lock out that caller for ten minutes, not everyone. The decision, the key and the roster
        entry are made under one hold of the workspace lock, so remove_person() never falls between them."""
        now = self.clock() if now is None else now
        login = " ".join(str(login or "").split())[:120] if self.trust_identity else ""
        same = lambda a, b: (a or "").lower() == (b or "").lower()
        who = f"login:{login.lower()}" if login else f"address:{caller or ''}"
        name = re.sub(r"[^A-Za-z0-9-]+", "-", str(name or "agent")).strip("-")[:24] or "agent"   # what invite() takes
        allowed = WORK_ROLES.split(",")
        roles = [r for r in (roles or allowed) if r]
        bad = [r for r in roles if r not in allowed]
        if bad:
            raise HamError(f"an agent may take {', '.join(allowed)}; not {', '.join(bad)}")
        with self.ws.lock():
            failures = self.login_failures(now)
            if len(failures.get(who, [])) >= LOGIN_TRIES:
                raise HamError("too many wrong passwords or invite codes in the last ten minutes: try again later")

            def refuse(why):
                failures[who] = failures.get(who, []) + [now]
                self.ws.write_json(self.ws.p("local", "login_failures.json"), failures)
                raise HamError(why)
            people = self.people()
            pid, person = self.admits(login, people)
            if login and person is None and any(same(p.get("login"), login) and p.get("removed") for p in people.values()):
                refuse("the run's owner removed you from this run")
            if invite:
                given = hashlib.sha256(str(invite).encode()).hexdigest()
                pid, person = next(((k, p) for k, p in people.items() if p.get("code_sha256")
                                    and hmac.compare_digest(p["code_sha256"], given)), (None, None))
                if person is None:
                    refuse("this invite code is not one of this run's (or its person was removed): ask the run's "
                           "owner for a new invite")
                if person.get("login") and not same(person["login"], login):
                    refuse(f"this invite was used by another Tailscale account ({person['login']}). Sign this machine "
                           "in to Tailscale as that account, or ask the run's owner for an invite of your own" if login
                           else "this invite belongs to the Tailscale account that first used it: log in through the "
                           "hub's Tailscale address, signed in as that account, or ask the run's owner for an invite "
                           "of your own")
                if person.get("expires") and person["expires"] < now and not person.get("login"):
                    refuse("this invite has expired: ask the run's owner for a new one (`ham hub invite`)")
                if person.get("redeemed") and not person.get("login"):     # nothing ties a second use to the first
                    refuse("this invite was used already, by an agent with no Tailscale login: such an invite lets in "
                           "one agent. Ask the run's owner for a new one (`ham hub invite`) for each other machine")
                person.update(login=person.get("login") or login or None, redeemed=person.get("redeemed") or now)
                people[pid] = person
                self.save_people(people)
                owner = login or person.get("name")
            elif password:
                cur = self.ws.read_json(self.ws.p("local", "password.json"), {})
                if not cur.get("sha256"):
                    refuse("this run takes no password: ask its owner for an invite (`ham hub invite <you>`)")
                if not hmac.compare_digest(hashlib.sha256(str(password).encode()).hexdigest(), cur["sha256"]):
                    refuse("wrong project password")
                owner = login or " ".join(str(owner or name or "agent").split())[:40]
                if person is None:              # the password let a new person in: on the list, for the owner to see
                    pid, person = self.person(owner, people)
                    if person is None:
                        pid = self._person_id(people, owner)
                        person = {"name": owner, "login": login or None, "via": "the run's password",
                                  "invited": None, "joined": now}
                        people[pid] = person
                        self.save_people(people)
            elif person is not None:
                owner = login
            else:
                refuse("this run lets in only the people its owner invited: ask the run's owner for an invite "
                       "(`ham hub invite <you>`)" if login else
                       "log in with your invite code (`--invite`), or the run's password")
            if person is not None and person.get("removed"):
                refuse("the run's owner removed you from this run")
            ident = uuid.uuid4()
            agent = f"{name}-{ident.hex[:8]}"
            key = self.invite(agent, roles, owner=owner)
            team = self.team()
            team["members"][agent].update(uuid=str(ident), label=name, joined=now, login=login or None,
                                          verified=bool(login), **({"person": pid} if pid else {}))
            self.save_team(team)
            if pid and pid in people and not people[pid].get("joined"):
                people[pid]["joined"] = now
                self.save_people(people)
            serves_code = bool(team.get("serves_code"))
        self.ws.event("joined", node=agent, owner=owner, uuid=str(ident), verified=bool(login))
        roots = git(self.root, "rev-list", "--max-parents=0", board.MAIN, check=False).split()[:8]
        return {"agent": agent, "uuid": str(ident), "key": key, "owner": owner, "roles": sorted(roles),
                "verified": bool(login), "code": serves_code,
                "project": self.ws.cfg["problem"]["name"] or self.root.name,
                "roots": roots}         # the first commits of the project's history: a copy of it has them

    def issue(self, owner, name=None, roles=None) -> dict:
        """A key for one agent, made by hand on the hub machine: for a machine with no Tailscale user (a tagged
        server) or a hub reached without Tailscale. The owner is what the hub's owner says it is."""
        name = re.sub(r"[^A-Za-z0-9-]+", "-", str(name or owner)).strip("-")[:24] or "agent"
        ident = uuid.uuid4()
        agent = f"{name}-{ident.hex[:8]}"
        roles = WORK_ROLES.split(",") if roles is None else roles     # [] for a machine that takes no task
        with self.ws.lock():
            key = self.invite(agent, roles, owner=owner)
            team = self.team()
            team["members"][agent].update(uuid=str(ident), label=name, joined=self.clock(), issued=True)
            self.save_team(team)
        return {"agent": agent, "uuid": str(ident), "key": key, "owner": owner, "roles": sorted(roles)}

    def revoke_owner(self, owner, freed=None) -> list:
        """Shut out every agent of one person."""
        team = self.team()
        names = [n for n, m in team["members"].items() if (m.get("owner") or n) == owner]
        for n in names:
            self.revoke(n, freed)
        return names

    def login_of(self, member) -> str | None:
        """The Tailscale login an agent's key is bound to, if it was given one when it logged in."""
        return ((self.team().get("members") or {}).get(member) or {}).get("login")

    def revoke(self, name, freed=None) -> int:
        """Cancel a member's tokens and reopen every task it holds at once: a node shut out cannot hand them in,
        and its leases would otherwise keep them from everyone until they ran out. The tasks reopened are added
        to `freed`, if given. Its roster entry stays for the record."""
        with self.ws.lock():
            tokens = self.tokens()
            keep = {h: r for h, r in tokens.items() if r["member"] != name}
            self.save_tokens(keep)
            got = self.free(name)
        if freed is not None:
            freed.extend(got)
        return len(tokens) - len(keep)

    def free(self, name, now=None, why="its agent's key was revoked", revoked=True) -> list:
        """Reopen every task `name` holds, as a give-back that counts against nobody. Returns the tasks."""
        now = self.clock() if now is None else now
        with self.ws.lock():
            turn = Turn(self)
            held = sorted(t for t, r in turn.tasks.items() if r["state"] == "leased" and r["node"] == name)
            for tid in held:
                rec = turn.tasks[tid]
                lease = rec["lease"]
                rec.update(state="open", last_node=name, node=None, opened=now, lease=None)
                self.unbeat(tid, lease)
                self.ws.event("lease_released", task=tid, node=name, why=why,
                              **({"revoked": True} if revoked else {}))
            if held:
                turn.save()
        if held:
            self.stale.set()
            with self.changed:
                self.version += 1
                self.changed.notify_all()
        return held

    def tokens(self) -> dict:
        return self.ws.read_json(self.ws.p("local", "tokens.json"), {})

    def renew(self, token, now=None) -> dict:
        """A new key for an agent whose key has less than half of `team.token_days` left (or, made before keys ran
        out, none): {"key": the new key or None, "expires": when the key it should use runs out}. The old key keeps
        working for RENEW_GRACE more seconds, so that requests already on their way with it are not refused."""
        now = self.clock() if now is None else now
        days = self.cfg("token_days")
        h = hashlib.sha256((token or "").encode()).hexdigest()
        with self.ws.lock():
            tokens = self.tokens()
            rec = tokens.get(h)
            if rec is None or rec.get("expires") and rec["expires"] < now:
                raise HamError("missing or expired key")
            if rec.get("renewed"):
                raise HamError("this key has already been renewed; use the new key")
            if not days or rec.get("expires") and rec["expires"] - now > days * 86400 / 2:
                return {"key": None, "expires": rec.get("expires")}
            key = secrets.token_urlsafe(24)
            while key.startswith("-"):
                key = secrets.token_urlsafe(24)
            new = {"member": rec["member"], "created": now, "expires": now + days * 86400}
            rec["expires"] = min(rec.get("expires") or now + RENEW_GRACE, now + RENEW_GRACE)
            rec["renewed"] = True
            tokens = {k: v for k, v in tokens.items() if not v.get("expires") or v["expires"] >= now}
            tokens[hashlib.sha256(key.encode()).hexdigest()] = new
            self.save_tokens(tokens)
        self.ws.event("renewed", node=rec["member"])
        return {"key": key, "expires": new["expires"]}

    def reachable(self, now) -> set:
        """Members who still hold a token that works: only they can turn up for a task."""
        return {r["member"] for r in self.tokens().values() if not r.get("expires") or r["expires"] >= now}

    def save_tokens(self, tokens):
        private_dir(self.ws.p("local"))
        self.ws.write_json(self.ws.p("local", "tokens.json"), tokens, mode=0o600)

    def token_member(self, token) -> tuple:
        """(member, None) for a live token, (None, why) otherwise. Only hashes are stored."""
        rec = self.tokens().get(hashlib.sha256((token or "").encode()).hexdigest())
        if rec is None:                 # an executor of the cluster: known by cluster.toml, to every run that reads it
            from . import compute
            agent = compute.key_agent(self.ws, token)
            return (agent, None) if agent else (None, "missing or unknown bearer token")
        if rec.get("expires") and rec["expires"] < self.clock():
            return None, f"the token of {rec['member']} has expired: ask the hub's owner to invite you again"
        return rec["member"], None

    def seen(self, node=None, now=None) -> dict:
        """When each node was last heard from. Kept out of the published state: it changes with every request. A
        request only notes the time in memory; the file is written at most every SEEN_FLUSH seconds (and by
        shutdown()), for `ham hub people` and a hub started again later."""
        with self._seen_guard:
            if node:
                self._seen[node] = now
            seen = {**self.ws.read_json(self.ws.p("local", "seen.json"), {}), **self._seen}
            if node and time.monotonic() - self._seen_at >= SEEN_FLUSH:
                self._write_seen(seen)
            return seen

    def _write_seen(self, seen):
        self.ws.write_json(self.ws.p("local", "seen.json"), seen)
        self._seen, self._seen_at = {}, time.monotonic()

    def flush(self):
        """Write what is kept in memory between writes: when each node was last heard from, and each MCP member's
        place in the event log (see mcp.news)."""
        with self._seen_guard:
            if self._seen:
                self._write_seen({**self.ws.read_json(self.ws.p("local", "seen.json"), {}), **self._seen})
        with self.heard_guard:
            heard = dict(self.heard)
        if heard:
            with self.ws.lock():
                path = self.ws.p("local", "mcp_heard.json")
                cursors = self.ws.read_json(path, {})
                cursors.update({m: n for m, n in heard.items() if n > int(cursors.get(m, -1))})
                self.ws.write_json(path, cursors)

    # ---- policy ------------------------------------------------------------
    @staticmethod
    def owner(team, node):
        return (team["members"].get(node) or {}).get("owner") or node

    def hourly(self, kind, owner, now) -> list:
        """When, in the last hour, `owner`'s agents did something of `kind` that has an hourly limit: `msg` (shared,
        proposed a skill, sent a note) or `progress` (posted an update)."""
        rate = self.ws.read_json(self.ws.p("local", f"{kind}_rate.json"), {})
        return [t for t in rate.get(owner, []) if t > now - 3600]

    def spend(self, kind, owner, now):
        """Count one more against `owner`'s hourly limit of `kind`."""
        path = self.ws.p("local", f"{kind}_rate.json")
        rate = self.ws.read_json(path, {})
        rate[owner] = [t for t in rate.get(owner, []) if t > now - 3600] + [now]
        self.ws.write_json(path, rate)

    def judged(self, st, team, rec) -> set:
        """The owners whose own work this task would be judging: whoever holds what it judges."""
        nodes = {(st["tasks"].get(j) or {}).get("node") for j in rec.get("judges", [])}
        return {self.owner(team, n) for n in nodes - {None}}

    @staticmethod
    def twin(tid, rec):
        """What a round's parallel tasks have in common (`R003.prove` for R003.prove.P1 and .P2); None for a task
        that has no twin."""
        return tid.rsplit(".", 1)[0] if "item" not in rec and tid.count(".") == 2 else None

    @staticmethod
    def text_only(rec) -> bool:
        """A task whose whole output is text the hub can take in a call: no clone, evaluator or data needed."""
        return not rec.get("code") and "item" in rec and rec.get("role") not in (
            "steward", "scout", "intake", "orchestrator", "brainstormer", "architect", "analyst", "board_reviewer")

    def barred(self, st, team, node, rec, people=None) -> bool:
        """Is this task not for this node because its person is a newcomer (standing.py)? They are given changes and
        questions only: the answers to the rest (triage, blueprint, steer, scout, intake, a round's drafts) are
        obeyed, scored or run as commands on the hub, and an R&D loop's research and test, though questions, are what
        its next stage is planned from (standing.plans). Nor are they given a task whose last change by a newcomer
        waited in vain, or any while they have `standing.MOST_WAITING` changes and tasks under way."""
        if standing.stage(self, node, team, people) == "trusted":
            return False
        if not (rec.get("role") == "worker" and rec.get("item")):
            return True
        if standing.plans(rec, board.descriptor(self.ws, rec["item"])):
            return True
        st = st if "items" in st else board.load(self.ws)       # a round's state has no items
        return bool((st["items"].get(rec["item"]) or {}).get("not_newcomers")) \
            or sum(standing.under_way(self, st, node, team, people)) >= standing.MOST_WAITING

    def eligible(self, st, team, node, tid, rec, now, inline=False, people=None) -> bool:
        """May this node be given this task now? A member without a clone has no evaluator to qualify with: it
        asks `inline`, and is offered only text-only tasks."""
        snap = self._snap                       # a waiting node's poll passes the shared snapshot's rounds: the board
        if snap and snap[1].rounds is st:       # and the people of that same moment are at hand
            st, people = snap[1].board, snap[1].people
            self.asking[node] = (now, (self.asking.get(node) or (0, 0))[1])      # it asked once, and waits
        m = team["members"].get(node) or {}
        if m.get("release_until", 0) > now:
            return False
        if rec.get("item") and board.airlocked(self.ws, st, rec["item"]):
            return False                        # on hold: what it was built on was reverted (board.contain)
        cap = rec.get("cap")
        if rec.get("not_before", 0) > now and rec.get("not_before_node") in (None, node):
            return False                        # its last lease ran out a moment ago (see `expire`), or this node
        if (rec.get("node_not_before") or {}).get(node, 0) > now:
            return False                        # keeps giving it back (see `on_release`)
        if cap not in m.get("roles", []) or inline and not self.text_only(rec) or not (m.get("qualified") or inline):
            return False
        if self.barred(st, team, node, rec, people):
            return False
        # A review is by another model family than its author's, or by nobody. The author's own node is not given it,
        # whatever that runs now, nor is one that had it and handed in no verdict. `before` is board.review's.
        if rec.get("role") == "board_reviewer" and (
                node in (rec.get("author"), rec.get("last_node"), *rec.get("had", ()))
                or board.family_name(m.get("family")) in ("", rec.get("avoid_family"), *rec.get("before", ()))):
            return False
        authors = self.judged(st, team, rec)
        if self.owner(team, node) not in authors:
            return True
        # This owner would be judging their own work, and a second node of the same owner is no more independent
        # than the first. If nobody on the roster is independent, waiting helps no one: a fresh context is the
        # only independence available. Otherwise give the others time to turn up. Whoever could take the task
        # counts, with or without a clone.
        others = [n for n in self.judges_around(st, team, rec, now)
                  if team["members"][n].get("qualified") or self.text_only(rec)]
        if others:
            return now - rec.get("opened", now) > self.cfg("solo_fallback_minutes") * 60
        return True

    def judges_around(self, st, team, rec, now, online=True) -> list:
        """The members of other owners than the authors of what this task judges who could take it. In a run with
        no person in the loop (`autonomy.mode = "full"`) only those heard from in the last
        `autonomy.review_online_window_seconds` count: a key that has not run out is not someone at work."""
        authors, live = self.judged(st, team, rec), self.reachable(now)
        if online and self.ws.autonomous():
            seen, window = self.seen(), self.ws.cfg["autonomy"]["review_online_window_seconds"]
            live = {n for n in live if now - (seen.get(n) or 0) <= window}
        people = self.people()
        return [n for n, x in team["members"].items() if self.owner(team, n) not in authors and n in live
                and rec.get("cap") in x.get("roles", []) and not self.barred(st, team, n, rec, people)]

    def clashes(self, turn, rec) -> bool:
        """Would this change touch what another change still in flight touches? Then it waits for that one to land,
        instead of being made on top of something about to move under it. Only tasks that say their scope count, and
        a folder in another's scope only through the files that one has changed under it (board.blocking)."""
        if rec.get("role") != "worker" or not rec.get("item"):
            return False
        mine = (board.descriptor(self.ws, rec["item"]) or {}).get("scope")
        return bool(mine) and board.overlaps(mine, [p for s in board.busy_scopes(self.ws, turn.board, rec["item"]) for p in s])

    # ---- which task a node is offered first --------------------------------
    def offers(self, turn, node, now, inline):
        """The open tasks in the order this node is offered them, as (task, why, takes): a review first, since a
        finished change waits for it (board.reviews), then the oldest; of a round's drafts, those meant for another
        model family (engine.prefer_families) last. With `[board.dispatch] enabled`, the places that board tasks have in
        that order go to `picks`."""
        tasks, on = turn.tasks, board.opted(self.ws, "dispatch")
        review = lambda t: tasks[t].get("role") == "board_reviewer"
        mine = board.family_name((turn.team["members"].get(node) or {}).get("family"))
        other = lambda t: tasks[t].get("prefer_family", mine) != mine
        order = sorted((t for t, r in tasks.items() if r["state"] == "open"),
                       key=lambda t: (not review(t), tasks[t].get("opened", 0), other(t), t))
        places = dict.fromkeys(t for t in order if on and "item" in tasks[t] and not review(t))
        picks = self.picks(turn, node, places, now, inline) if places else None
        for t in order:
            got = next(picks, None) if t in places else (t, "", None)
            if got:
                yield got

    def picks(self, turn, node, tids, now, inline):
        """These board tasks as dispatch.py gives them to this node, one after the other, as (task, why, takes): what
        suits its model family first, and nothing that is kept, for `soft_reserve_seconds`, for another family with a
        node free to take it (nor, if it runs older code than the hub, for its own). When there are such tasks, it ends
        with (None, "", None). `takes(n)` says whether node n would be given the task by these rules: `on_want` leaves
        it to no node that would leave it in its turn."""
        conf = self.ws.cfg["board"]["dispatch"]
        policy = dispatch.DispatchPolicy(conf["soft_reserve_seconds"], conf["affinity"])
        hot = self.ws.cfg["board"].get("hot") or [] if any(k.endswith("/hot") for k in policy.affinity) else []
        bandit, rows = board.bandit(self.ws) if conf["bandit"] else None, {}
        for t in tids:
            rec, d = turn.tasks[t], board.descriptor(self.ws, turn.tasks[t]["item"]) or {}
            rows[t] = {"id": t, "kind": d.get("kind"), "difficulty": d.get("difficulty"),
                       "opened": rec.get("opened", 0), "avoid_family": rec.get("avoid_family"),
                       "hot": board.overlaps(d.get("scope") or [], hot)}
        who = lambda n: {"node": n, "family": (turn.team["members"].get(n) or {}).get("family")}
        free, me, kept = self.free_nodes(turn, rows, policy, now), who(node), False
        leaves = lambda row, n: dispatch.held_for(row, who(n), free, now, policy)
        takes = lambda row, n: not (leaves(row, n) or self.node_stale(n, now=now)[0] and leaves(row, ""))
        may = [t for t in rows if turn.open(turn.tasks[t])
               and self.eligible(turn.board, turn.team, node, t, turn.tasks[t], now, inline, turn.people)]
        # Ranked once, then picked one by one: `on_want` may refuse any of them, and to look for the best of those that
        # are left each time would take long on a full board.
        for t in sorted(may, key=lambda t: -dispatch.score(rows[t], me, now, policy, bandit)):
            tid, why = dispatch.pick_task_for_node([rows[t]], me, free, now, policy, bandit)
            if tid and takes(rows[t], node):
                yield tid, why, lambda n, row=rows[t]: takes(row, n)
            else:
                kept = True
        if kept:
            yield None, "", None

    def free_nodes(self, turn, rows, policy, now) -> list:
        """The members with places to fill, each with those of the open tasks `rows` that are kept for it: the oldest
        that suit its model family, no more than it has places for. Nothing is kept for a node that is off, paused or
        full, since it does not ask for work or is given none, nor for one that would leave the task to another in its
        turn (`on_want`): one behind the hub's code, or with a machine less fit for it than another free one has. A task
        that came back from a lease is kept for nobody: each time, it is as new, and it might come back for ever. One
        found to clash with a change in flight is taken out of `rows`: nobody is given it now."""
        members, live, free = turn.team["members"], self.reachable(now), []
        leased = [r["node"] for r in turn.tasks.values() if r["state"] == "leased"]
        owners = [self.owner(turn.team, n) for n in leased]
        for n, m in members.items():
            asked, want = self.asking.get(n) or (0, 0)
            places = min(want - leased.count(n), self.cfg("max_leases") - owners.count(self.owner(turn.team, n)))
            if places > 0 and abs(now - asked) < ASKED and n in live and not self.node_stale(n, now=now)[0]:
                free.append({"node": n, "family": board.family_name(m.get("family")), "places": places, "tasks": set()})
        has = lambda n: members[n["node"]].get("hardware") or {}
        power = {"gpu": lambda n: bool(has(n).get("gpus")), "cpu-heavy": lambda n: has(n).get("cpus") or 0}
        for t, row in list(rows.items()):
            rec, suits, avoided = turn.tasks[t], policy.preferred(row), policy.avoided(row)
            if "leased_at" in rec:
                continue
            suited = lambda n: n["family"] in suits or avoided and n["family"] not in ("", *avoided)
            fit = power.get(rec.get("compute"))         # then a better machine counts, of whatever family
            can = [n for n in free if len(n["tasks"]) < n["places"] and (fit or suited(n))
                   and self.eligible(turn.board, turn.team, n["node"], t, rec, now, people=turn.people)]
            if fit:
                best = max(map(fit, can), default=0)
                can = [n for n in can if fit(n) == best and suited(n)]
            if can and self.clashes(turn, rec):
                del rows[t]
            elif can:
                min(can, key=lambda n: [*suits, n["family"]].index(n["family"]))["tasks"].add(t)
        return free

    def ttl(self, rec) -> int:
        return int(max(self.cfg("lease_floor_minutes"), rec.get("minutes", 0) * self.cfg("lease_slack")) * 60)

    def live(self) -> dict:
        """Heartbeats: {task: {lease, until, note, t, files, progress, changed_at}}. `progress` is the node's digest
        of the agent's work and `changed_at` when it last changed. Unpublished, so a beat costs no commit."""
        return self.ws.read_json(self.ws.p("local", "live.json"), {})

    def unbeat(self, tid, lease) -> dict | None:
        """Forget the heartbeat of a lease that ended (handed in, given back, waiting for a person): live.json keeps
        only leases at work. Returns the last beat, if it was this lease's."""
        live = self.live()
        beat = live.get(tid)
        if beat is None:
            return None
        del live[tid]
        self.ws.write_json(self.ws.p("local", "live.json"), live)
        return beat if beat.get("lease") == lease else None

    def expire(self, turn, now):
        """Reopen leases that ran out. A lease runs to its ceiling (`hard`) unless its holder has sent a
        heartbeat; from then on it lapses `team.beat_minutes` after the last one. A lapse says the node went
        silent, not that the task was abandoned, so it does not count toward max_expiries.
        A node alive and beating can still hold a task its agent has stopped working on (stuck, or repeating
        itself). Its beats carry a digest of the work, and a lease whose digest has not changed for
        `team.stall_minutes` lapses too. That one counts toward max_expiries: the agent was there and its work
        went nowhere, which is what the limit is for. A node that sends no digest is never judged on it.
        A task whose lease ran out, in any of these ways, is not handed out again at once: 10 seconds after the
        first time in a row, doubling each time up to 5 minutes, so a task that kills or stalls every agent does
        not cycle through the nodes as fast as they can take it.
        A lease whose own compute job is queued or running is not ended by its ceiling or judged stalled while it
        waits: the ceiling moves with the wait, by at most one more lease (`ttl`). Agents waited out a busy cluster's
        queue, handed in with nothing measured, and their jobs were canceled before they ran. A job already running
        moves the ceiling further, to its own end: its start, its timeout and two beats for the agent to read it.
        Ending the lease then threw away the run time spent (T177: 56 minutes of the only heavy host) and held the
        host again for the retry."""
        live, touched, stale = self.live(), False, []
        stall = self.cfg("stall_minutes") * 60
        from .compute import LIVE as JOB_LIVE
        waiting = {}        # {(task, lease): the latest end of its running jobs, 0 if none runs yet}
        for j in self.compute.load()["jobs"].values():
            if j.get("state") in JOB_LIVE and j.get("lease"):
                end = 0
                if j["state"] == "running":     # `started` is new; an older record has only when it was placed
                    end = int(j.get("started") or j.get("placed") or now) + int(j.get("timeout") or 3600) \
                        + 2 * self.cfg("beat_minutes") * 60
                key = (j.get("task"), j.get("lease"))
                waiting[key] = max(waiting.get(key, 0), end)
        for tid, rec in list(turn.tasks.items()):
            if rec["state"] == "open" and "item" not in rec \
                    and now - rec.get("opened", now) > self.cfg("unclaimed_halt_hours") * 3600:
                if not self.ws.autonomous():
                    stale.append(tid)           # a round's task nobody takes; a board task waits as long as it takes
                elif rec.get("announced") != rec.get("opened"):     # with nobody to resume it, it is said, once
                    rec["announced"] = rec.get("opened")
                    self.ws.event("unclaimed", task=tid, cap=rec.get("cap"), hours=self.cfg("unclaimed_halt_hours"))
            if rec["state"] != "leased":
                continue
            beat = live.get(tid) if (live.get(tid) or {}).get("lease") == rec["lease"] else None
            if (tid, rec["lease"]) in waiting:  # its own job on the cluster: time in the queue is not the agent's
                ceiling = max(rec.setdefault("ceiling", rec["until"]) + self.ttl(rec),  # at most one lease more,
                              waiting[(tid, rec["lease"])])                           # or to its running job's end
                if rec["until"] < min(ceiling, now + 2 * self.cfg("beat_minutes") * 60):
                    rec["until"] = min(ceiling, now + 4 * self.cfg("beat_minutes") * 60)
                if beat and beat.get("progress"):
                    beat["changed_at"] = now    # waiting on its job is not being stuck
                    touched = True
            # a beat's own deadline was cut at the ceiling then; the ceiling may have moved since
            deadline = min(beat["t"] + self.cfg("beat_minutes") * 60, rec["until"]) if beat else rec["until"]
            stalled = bool(stall and beat and beat.get("progress")) and now - beat.get("changed_at", now) > stall
            if deadline >= now and not stalled:
                continue
            lapsed = bool(beat) and now <= rec["until"] and not stalled
            row = rec.get("expired_in_a_row", 0) + 1
            rec.update(state="open", last_node=rec["node"], node=None, expiries=rec["expiries"] + (0 if lapsed else 1),
                       expired_in_a_row=row, not_before=now + min(10 * 2 ** (row - 1), 300), not_before_node=None)
            self.ws.event("lease_expired", task=tid, node=rec["last_node"], lapsed=lapsed,
                          **({"stalled": True, "minutes": (now - beat["changed_at"]) // 60} if stalled else {}))
            self.takeover(turn, tid, rec, beat, now,
                          f"its lease lapsed: its work had not changed for {(now - beat['changed_at']) // 60} minutes, "
                          "by the digests its heartbeats carried" if stalled else
                          f"its lease lapsed: no heartbeat came for {self.cfg('beat_minutes')} minutes" if lapsed else
                          "its lease ran to its end without a hand-in")
            if tid in live:
                del live[tid]
                touched = True
            if not lapsed and rec["expiries"] > self.cfg("max_expiries"):      # a lapse never fails a task
                rec["state"] = "failed"         # the board's step marks the item; a round counts the task as failed
                if "item" not in rec:
                    turn.rounds["failed"].append(tid)
                self.ws.event("task_failed", task=tid, problems=["leased and abandoned too many times"])
        if touched:
            self.ws.write_json(self.ws.p("local", "live.json"), live)
        if stale and turn.rounds["status"] == "running":    # a round stops for a human; it never fails unseen work
            engine.halt(self.ws, turn.rounds, f"no node has claimed {', '.join(stale[:5])} for "
                        f"{self.cfg('unclaimed_halt_hours')} hours; `ham resume` once nodes are back")

    def takeover(self, turn, tid, rec, beat, now, why, lease=None, wip=None):
        """The note for whoever takes a task whose lease ended unfinished, on the task's thread (a round's task has
        a thread of its own, by its id). Written from the hub's records each time a lease ends, never by editing an
        earlier note: what the holder had changed by its last heartbeat, why the lease ended, the compute jobs of
        that lease (`lease`, else the record's) that ended with exit 0 and whose outputs the hub keeps, what is
        still open, the holder's own last line as a pointer, and the rules that bind the task, copied with their
        sources. The jobs are named because the next holder ran them again, not knowing the hub had their outputs
        (swc-next T466: a 2-hour evaluator job). `wip`: `{sha, base, ref}` of unfinished work the hub kept."""
        st, item = turn.state(rec), rec.get("item")
        try:
            t = board.task(self.ws, st, tid) if item else engine.task(self.ws, st, tid)
            rules = ((board.rules if item else render.rules)(self.ws, st, t)) if t else []
        except Exception:       # noqa: BLE001  the note helps the next holder; the task reopens without it
            rules = []
        x = (turn.board["items"].get(item) or {}) if item else {}
        open_ = [f"the reasons the last attempt was sent back: {'; '.join(map(str, x['why'][:4]))}"] if x.get("why") else []
        point = [f"`ham task show {item}` and the notes above" if item else "`record.md` and `ledger.md` in the workspace"]
        point = [] if rec.get("blind") else point       # a blind slot is pointed at no other attempt
        lease = lease or rec.get("lease")
        if rec.get("last_node") in standing.strangers(self.ws):     # its note line and its file names are its words
            beat, wip = {**(beat or {}), "note": "", "files": []}, None
        try:
            jobs = self.compute.kept(tid, lease) if lease else []
        except Exception:       # noqa: BLE001  as above: the note goes out without them
            jobs = []
        text = render.takeover(tid, rec.get("last_node") or "a node", why, beat, (beat or {}).get("files") or [],
                               rules, open_, point, jobs, kept=wip)
        messages.append(self.ws, item or tid, "hub", "takeover", text, now, cap=16000)

    # ---- the event stream --------------------------------------------------
    def stream(self, member, since, kinds=None, everything=False) -> dict:
        """Events after number `since` that concern this member: notes on their threads, what happened to tasks
        they have a part in, work that opened for their roles, and what everyone should hear. `next` is the
        number to ask from next time. Everything in a run is visible to its members; this is about relevance. Only a library
        entry that waits for the owner is never told of, also when it was logged before it did (standing.withheld)."""
        log, nxt = self.events.tail(since)
        hid = None                          # worked out only when an entry was shared: every waiting agent asks this
        if since < 0 or not log:            # nothing new: the common answer to a waiting agent, and the cheap one
            return {"events": [], "next": nxt}
        team = self.team()
        me = team["members"].get(member) or {}
        mine = me.get("owner") or member
        kin = {n for n, m in team["members"].items() if (m.get("owner") or n) == mine} | {member}
        st = board.load(self.ws)
        threads = set(messages.mine(self.ws, st, team, member))
        out = []
        for n, e in enumerate(log, since + 1):
            k, actor = e.get("event"), e.get("node") or e.get("by")
            if kinds and k not in kinds:
                continue
            if k in ("shared", "lesson"):
                hid = standing.withheld(self.ws) if hid is None else hid
                if e.get("id") in hid:
                    continue
            item = str(e.get("task", "")).split(".")[0]
            keep = (everything
                    or k == "message" and e.get("thread") in threads and actor != member    # an owner's agents are
                    # teammates: one must hear the other's notes, if not every step of its tasks
                    or k == "task_open" and e.get("cap") in me.get("roles", [])
                    or k in ABOUT_A_TASK and item in threads and actor not in kin
                    or k == "lease_expired" and actor in kin
                    or k == "task_posted" and not e.get("approved") and me.get("maintainer") and actor not in kin
                    or k in EVERYONE and actor not in kin)
            if keep:
                out.append({"seq": n, **e})
        return {"events": out, "next": nxt}

    def notes(self, member, tid, since) -> dict:
        """Notes on the thread of a board task, after the first `since`, leaving out what that task's own agent
        wrote. Everybody else's are there: another agent of the same owner is a teammate, one at work on another
        task of the same node too, and a note this node sent from no task is its person's."""
        item = str(tid).split(".")[0]
        st = board.load(self.ws)
        if item not in st["items"]:
            return {"notes": [], "next": 0}
        thread = messages.read(self.ws, item)
        rec = st["tasks"].get(str(tid)) or {}
        wait = feed.waiting(self.ws, str(tid), rec) if rec.get("node") == member and rec.get("state") == "leased" else None
        return {"notes": [m for m in thread[since:] if m["from"] != member or m.get("task") != item],
                "next": len(thread), **({"feed": wait} if wait else {})}

    def feed(self, member, tid) -> dict:
        """What waits in the feed of a task this member holds (feed.show). Reading it changes nothing: `on_feed` does."""
        rec = board.load(self.ws)["tasks"].get(str(tid)) or {}
        if rec.get("node") != member or rec.get("state") != "leased":
            return {"text": "", "posts": [], "left": 0, "why": f"{str(tid)[:40]} is not a task this member holds"}
        return feed.show(self.ws, str(tid), rec)

    # ---- envelopes ---------------------------------------------------------
    def apply_safe(self, turn, env, now) -> dict:
        """`apply`, but an envelope that breaks a handler answers with an error instead of losing the turn:
        `expire` has already logged and cleared what ran out, and those must be saved with the rest."""
        if env.get("type") == MALFORMED:
            return {"ok": False, "error": "an envelope is a JSON object with an integer seq and an object body"}
        try:
            return self.apply(turn, env, now)
        except Exception as e:               # noqa: BLE001  one bad envelope must not undo the others
            traceback.print_exc()           # the details go to the hub's own log, not to the caller
            return {"ok": False, "error": f"the hub could not apply this {str(env.get('type'))[:40]!r}: it failed on "
                                          f"the hub ({type(e).__name__}); the hub's log has the details"}

    def apply(self, turn, env, now) -> dict:
        """Apply one envelope from a node. Idempotent: a sequence number is applied once. The reply is kept, so a
        node that lost it and asks again gets the same answer."""
        node, seq = env.get("node"), int(env.get("seq") or 0)
        m = turn.team["members"].get(node)
        if m is None:
            return {"ok": False, "error": "unknown agent: log in again with `ham join --hub … --password …`"}
        if env.get("proto") != PROTO:
            return {"ok": False, "error": f"protocol {env.get('proto')} is not {PROTO}: update hamstercule"}
        path = self.ws.p("local", "outbox", f"{node}.json")
        box = self.ws.read_json(path, {"acked": 0, "replies": {}})
        acked = box["acked"]
        fresh = env.get("type") == "register"       # a node that joins again starts counting from nothing: its
        if seq and not fresh:                       # registration is never a repeat, and the answer tells it
            if str(seq) in box["replies"]:          # where its numbering stands
                return box["replies"][str(seq)]
            if seq <= acked:
                return {"ok": True, "duplicate": True}
        env_type = str(env.get("type"))
        if not self.heard_presence(node, env_type, env.get("body"), now):
            self.seen(node, now)                    # not one that stops: no task waits for it
        handler = None if env_type == "compute" else getattr(self, "on_" + env_type, None)
        reply = handler(turn, node, env.get("body") or {}, now) if handler else \
            {"ok": False, "error": f"unknown envelope type {env.get('type')!r}"}
        if fresh:
            reply = {**reply, "acked": max(acked, seq)}
        if seq:
            box["acked"] = max(acked, seq)
            box["replies"][str(seq)] = reply
            box["replies"] = dict(list(box["replies"].items())[-30:])
            self.ws.write_json(path, box)
        return reply

    def on_register(self, turn, node, body, now):
        self.heard_code(node, body, now)
        frozen = self.ws.read_json(self.ws.p("frozen.json"), {})
        want = {p: f.get("sha") for p, f in frozen.items() if not p.startswith(WS + "/")}
        got = body.get("hashes") or {}
        wrong = sorted(p for p, sha in want.items() if got.get(p) != sha)
        member = turn.team["members"][node]
        member.update(qualified=not wrong, agent=body.get("agent"), family=body.get("family"),
                      hardware=hardware(body.get("hardware")))
        return {"ok": True, "qualified": not wrong, "mismatched": wrong[:20], "roles": member["roles"],
                "uuid": member.get("uuid"), "owner": member.get("owner"), "verified": member.get("verified", False),
                **self.code_reply()}

    def on_want(self, turn, node, body, now):
        self.heard_code(node, body, now)
        want, inline = max(1, min(int(body.get("n") or 1), 8)), bool(body.get("inline"))
        mine = self.owner(turn.team, node)
        leased = [(t, r) for t, r in turn.tasks.items() if r["state"] == "leased"]
        held = [t for t, r in leased if r["node"] == node]
        owned = sum(1 for _, r in leased if self.owner(turn.team, r["node"]) == mine)   # one person may not corner
                                                                                        # the board
        twins = {self.twin(t, r) for t, r in leased if self.owner(turn.team, r["node"]) == mine} - {None}
        around, members = None, turn.team["members"]
        family = lambda n: (members.get(n) or {}).get("family")
        gate = self.code_gate(node, body, now)          # old code: it keeps what it holds, and takes nothing new
        if members[node].get("release_until", 0) > now:
            gate = f"this node is paused after quick or quit-at-once give-backs until {members[node]['release_until']}"
        stale = lambda n: self.node_stale(n, around, now)[0]
        lagging = not gate and stale(node)
        self.asking[node] = (now, 0 if gate or inline else want)
        full = lambda: bool(gate) or len(held) >= want or owned >= self.cfg("max_leases")
        kept = False                                    # does dispatch leave the open tasks to other nodes for now?
        if not full():
            board.contain(self.ws, turn.board, now)     # what was reverted since the last step holds tasks from here on
        for tid, why, takes in () if full() else self.offers(turn, node, now, inline):
            if full():
                break
            if tid is None:
                kept = True
                continue
            rec, st = turn.tasks[tid], turn.board       # both states hold the one lease table
            if turn.open(rec) and self.eligible(st, turn.team, node, tid, rec, now, inline, turn.people) and not self.clashes(turn, rec):
                # Two drafts of a round, two drafts to verify: better done by two owners than
                # by whoever asked first. So a task whose twin this owner already holds is left, for a moment,
                # to another owner who is around and could take it. The same goes for a check of work that a
                # model of this node's own family wrote, when a node of another family is around.
                group = self.twin(tid, rec)
                # So does the second of a blind pair (engine.independent), after the family that has the first.
                wrote = ({board.family_name(turn.tasks[j].get("family") or family(turn.tasks[j].get("node")))
                          for j in [*rec.get("judges", []), rec.get("pair")] if j in turn.tasks}
                         | {board.family_name(rec.get("avoid_family"))}) - {""}
                # A draft meant for one model family (engine.prefer_families) is left to its free nodes, `kin`. A node of
                # that family leaves it to those alone, as a twin or for an idle node: any other would wait for it in turn.
                meant = rec.get("prefer_family")
                kin = {x["node"] for x in self.free_nodes(turn, {}, None, now) if x["family"] == meant} if meant else ()
                own = bool(meant) and board.family_name(family(node)) == meant
                fits = lambda n, own=own, kin=kin: not own or n in kin
                better = [lambda n: self.owner(turn.team, n) != mine and fits(n)] if group in twins else []
                if meant and not own:
                    better.append(lambda n, kin=kin: n in kin
                                  and self.eligible(st, turn.team, n, tid, rec, now, people=turn.people))
                # A node on stale code (behind the hub, dirty even on the hub's own commit, failed to update, or
                # from before code reports) leaves a task for spread_seconds to an idle, clean node on the hub's
                # code that could take it. With no such node around it takes the task itself.
                if lagging:
                    around = self.seen() if around is None else around
                    busy = {r["node"] for r in turn.tasks.values() if r["state"] == "leased"}
                    better.append(lambda n, busy=busy: n not in busy and not stale(n)
                                  and self.eligible(st, turn.team, n, tid, rec, now, people=turn.people))
                other_fam = None
                if board.family_name(family(node)) in wrote:
                    other_fam = lambda n, w=wrote: board.family_name(family(n)) not in ("", *w)
                    better.append(other_fam)
                # A task that needs a GPU goes first to a node that has one, a heavy CPU task to one with more cores:
                # for a moment, then to anyone, whose agent runs the heavy part on the cluster (`ham compute run`).
                hw = lambda n: (members.get(n) or {}).get("hardware") or {}
                if rec.get("compute") == "gpu" and not hw(node).get("gpus"):
                    better.append(lambda n: bool(hw(n).get("gpus")))
                if rec.get("compute") == "cpu-heavy":
                    better.append(lambda n, c=hw(node).get("cpus") or 0: (hw(n).get("cpus") or 0) > c)
                # Leave one task per idle node, but use spare slots when there is work enough for everyone.
                if held:
                    busy = {r["node"] for r in turn.tasks.values() if r["state"] == "leased"}
                    around = self.seen() if around is None else around
                    idle = [n for n, x in members.items() if n != node and n not in busy
                            and x.get("qualified") and now - (around.get(n) or 0) <= 120
                            and self.eligible(st, turn.team, n, tid, rec, now, people=turn.people)
                            and sum(self.owner(turn.team, r["node"]) == self.owner(turn.team, n)
                                    for r in turn.tasks.values() if r["state"] == "leased") < self.cfg("max_leases")]
                    # Count only alternatives every waiting node can take. Mixed capabilities must not leave
                    # a specialist idle while a generalist takes the only task it can do.
                    spare = 0
                    for other, r in turn.tasks.items():
                        if rec.get("role") != "worker" or not idle or spare > len(idle):
                            break
                        if r.get("role") == "worker" and r["state"] == "open" and turn.open(r) and not self.clashes(turn, r) and all(
                                self.eligible(st, turn.team, n, other, r, now, people=turn.people) for n in idle):
                            spare += 1
                    if spare <= len(idle):
                        better.append(lambda n, idle=idle: n in idle and fits(n))
                # A score that jumped far past every earlier gain waits for another family for as long as one is
                # around, not only for a moment: without its acceptance the candidate is not promoted.
                wait = better if now - rec.get("opened", now) < self.cfg("spread_seconds") else \
                    [other_fam] if other_fam and rec.get("other_family") else []
                if wait:
                    around = self.seen() if around is None else around
                    if any(any(ok(n) for ok in wait) and rec.get("cap") in x.get("roles", [])
                           and x.get("qualified") and now - (around.get(n) or 0) <= 120
                           and self.owner(turn.team, n) not in self.judged(st, turn.team, rec)
                           and not self.barred(st, turn.team, n, rec, turn.people)
                           and (takes is None or takes(n))
                           for n, x in members.items()):
                        kept = kept or bool(kin) and not own
                        continue
                if group:
                    twins.add(group)
                rec.update(state="leased", node=node, lease=secrets.token_hex(4), until=now + self.ttl(rec),
                           leased_at=now,
                           base=self.base(turn, rec),
                           self_check=self.owner(turn.team, node) in self.judged(st, turn.team, rec))
                rec.pop("ceiling", None)        # an earlier lease's first ceiling never caps this one (expire)
                self.ws.event("leased", task=tid, node=node, **({"dispatch": why} if why else {}))
                held.append(tid)
                owned += 1
        leases = [{"task": t, **{k: turn.tasks[t][k] for k in ("lease", "until", "base", "role", "attempt")}}
                  for t in held]
        member, status, reason = turn.team["members"][node], turn.status(), ""
        if gate:
            reason = gate
        elif not leases:
            reason = ("this node is not qualified: run `ham join` again" if not (member.get("qualified") or inline) else
                      f"the run is {status}" if status != "running" else
                      self.waits_for_owner(turn, node) or
                      ("the open tasks are kept, for a moment, for a node of another model family" if kept else
                       "no open task matches this node's roles right now"))
        return {"ok": True, "leases": leases, "reason": reason, "status": status,
                "qualified": bool(member.get("qualified")), **self.code_reply(),
                "hub_paths": {"root": str(self.ws.root), "ham": str(render.HAM)}}   # what render.portable writes

    def waits_for_owner(self, turn, node) -> str:
        """What a newcomer with `standing.MOST_WAITING` changes and tasks under way is told, or ""."""
        if standing.stage(self, node, turn.team, turn.people) == "trusted":
            return ""
        waits, held = standing.under_way(self, turn.board, node, turn.team, turn.people)
        if waits + held < standing.MOST_WAITING:
            return ""
        return (f"{waits} of your changes wait for the run's owner; you are given more once they are looked at"
                if waits >= standing.MOST_WAITING else
                f"{waits} of your changes wait for the run's owner and your agents hold {held} task(s): a newcomer has at "
                f"most {standing.MOST_WAITING} under way")

    def on_release(self, turn, node, body, now):
        """A node hands a task back, and the event log says so. With `why`, it says why, there and on a board
        task's thread. With `stuck` (its agent was stopped for repeating itself) or `refused` (its agent was refused
        calls it needed), the release counts as a stalled lease does: toward `max_expiries`, and with the same wait
        before the task is handed out again.
        Quick bare give-backs never spend a task's failure budget. Five distinct tasks pause the node instead.
        Nor does one flagged `quit` (the node's agent quit at once, T218): QUIT_RELEASES of those in a row, of one task
        or several, pause the node, each pause twice the last (to 1800 s) until it hands something in.
        A slower give-back with no `why` is one the node did not explain: its agent ended without handing anything in,
        or it failed on the node. A node that does that `GIVE_BACKS` times in a row with one task is in a loop
        (take it, start an agent that quits at once, give it back, take it again): from then on each such give-back
        counts as a stalled lease too, but the wait holds back only that node. Other nodes may take the task at
        once. A node that is stopping or out of usage says so, and is not counted. One whose agent could run no
        command (`blocked`) counts too, and that node waits BLOCKED_WAIT before it may take the task again: it goes
        to another node, never back to a written answer that nothing was checked against."""
        tid = body.get("task")
        rec = turn.tasks.get(tid)
        if not (rec and rec["state"] == "leased" and rec["node"] == node and rec["lease"] == body.get("lease")):
            return {"ok": False, "error": "no such lease"}
        lease = rec["lease"]                # given back: no late hand-in under it, unlike a lease that ran out
        was = dict(rec)
        base, attempt = was.get("base"), was.get("attempt", 1)
        rec.update(state="open", last_node=node, node=None, opened=now, lease=None)
        wip = None
        if body.get("kept"):
            try:
                wip = self.keep_wip(turn, tid, was, node, body["kept"], base, attempt, now)
            except Exception as e:          # noqa: BLE001  keeping failing never stops the give-back
                self.ws.event("wip_refused", task=tid, node=node, problems=[f"{type(e).__name__}: {e}"[:300]])
        beat = self.unbeat(tid, lease)
        why = " ".join(str(body.get("why") or "").split())[:400]
        stuck, refused, blocked = body.get("stuck") is True, body.get("refused") is True, body.get("blocked") is True
        # a `why` the node marks `unexplained` (its agent's output was not valid, or the task failed on the node) is
        # logged and told, but counted as a give-back with no `why` (T213)
        unexplained = bool(why) and body.get("unexplained") is True
        said = (why and not unexplained) or stuck or refused or blocked
        if why and standing.holds(self, node):     # counted as said, and told once they are trusted
            standing.hold(self, node, rec.get("item") or tid, "released", why, now)
            why = standing.GAVE_BACK
        bare = 0
        member = turn.team["members"][node]
        # the node says its agent quit at once (T218): the node's fault, not the task's. It never counts toward
        # the task; QUIT_RELEASES of them in a row (one task or several) pause the node, as quick releases do
        quit = body.get("quit") is True and not (stuck or refused or blocked)
        quick = not said and not quit and 0 <= now - rec.get("leased_at", -10) < 10
        if quit:
            member["quick_releases"] = []
            member["quit_releases"] = member.get("quit_releases", 0) + 1
            if member["quit_releases"] >= QUIT_RELEASES:
                level = min(member.get("release_backoffs", 0) + 1, 6)
                wait = min(60 * 2 ** (level - 1), 1800)
                member.update(release_until=now + wait, release_backoffs=level, quit_releases=0)
                note = (f"Node {node}'s agent quit at once (no tool calls) {QUIT_RELEASES} times in a row; paused "
                        f"for {wait} seconds. Check its agent program (usage, login, CLI). "
                        f"Last: {why or 'nothing said'}")
                self.ws.event("node_backoff", node=node, until=now + wait, why=note)
                for thread in (messages.to_owner(self.owner(turn.team, node)), "to-maintainers"):
                    messages.append(self.ws, thread, "hub", "node-backoff", note, now)
        elif quick:
            tasks = member.setdefault("quick_releases", [])
            if tid not in tasks:
                tasks.append(tid)
            if len(tasks) >= QUICK_RELEASES:
                level = min(member.get("release_backoffs", 0) + 1, 6)
                wait = min(60 * 2 ** (level - 1), 1800)
                member.update(release_until=now + wait, release_backoffs=level, quick_releases=[])
                note = f"Node {node} returned {QUICK_RELEASES} distinct tasks in under ten seconds each without an explanation; paused for {wait} seconds. Check its agent's last output."
                self.ws.event("node_backoff", node=node, until=now + wait, why=note)
                for thread in (messages.to_owner(self.owner(turn.team, node)), "to-maintainers"):
                    messages.append(self.ws, thread, "hub", "node-backoff", note, now)
        else:
            member["quick_releases"] = []
        if not quit:
            member["quit_releases"] = 0
        if not said:
            given = rec.setdefault("given_back", {})
            bare = given[node] = given.get(node, 0) + 1
        looping = bare >= GIVE_BACKS and not quit
        if quick and looping:
            rec.setdefault("node_not_before", {})[node] = now + 60
        counted = stuck or refused or blocked or looping and not quick
        if counted:
            row = rec.get("expired_in_a_row", 0) + 1
            until = now + min(10 * 2 ** (row - 1), 300)
            rec.update(expiries=rec.get("expiries", 0) + 1, expired_in_a_row=row,
                       not_before=until, not_before_node=node if looping or blocked else None)
            if looping or blocked:          # other nodes may take it at once; a blocked node's agent, not soon
                rec.setdefault("node_not_before", {})[node] = max(until, now + BLOCKED_WAIT) if blocked else until
        self.context_used(tid, rec.get("attempt"), rec, body, now)
        self.ws.event("lease_released", task=tid, node=node, **({"why": why} if why else {}),
                      **({"unexplained": True} if unexplained else {}),
                      **({"stuck": True} if stuck else {}), **({"refused": True} if refused else {}),
                      **({"blocked": True} if blocked else {}), **({"given_back": bare} if looping else {}),
                      **({"quit": True, **{k: body[k] for k in ("elapsed_ms", "calls")
                                           if isinstance(body.get(k), int)}} if quit else {}))
        if stuck or wip:                    # the next holder starts where this one stopped, with any kept commit
            reason = f"its agent was stopped for repeating itself: {why}" if stuck else (
                why or "its attempt ended before handing in")
            self.takeover(turn, tid, rec, beat, now, reason, lease, wip=wip)
        elif why and "item" in rec:
            messages.append(self.ws, rec["item"], node, "released", why, now)
        if counted and rec["expiries"] > self.cfg("max_expiries"):
            rec["state"] = "failed"         # as `expire` does: the board's step marks the item
            if "item" not in rec:
                turn.rounds["failed"].append(tid)
            self.ws.event("task_failed", task=tid, problems=[
                "its agents were stopped as stuck too many times" if stuck else
                "its agents were refused calls they needed too many times" if refused else
                "its agents could run no command too many times" if blocked else
                "its agents gave it back without handing anything in too many times"])
        return {"ok": True, **({"kept": wip["ref"]} if wip else {})}

    def _wip_held(self, turn, node, item_id) -> bool:
        """Should unfinished work from `node` on `item_id` (or None) be withheld from other members?"""
        if not standing.on(self):
            return False
        item = turn.board["items"].get(item_id) if item_id else None
        d = (board.descriptor(self.ws, item_id) or {}) if item_id else {}
        askers = standing.askers(item or {}, d) if item is not None else ()
        who = (node, *askers) if node else askers
        return any(standing.stage(self, n, turn.team, turn.people) != "trusted" for n in who)

    def _wip_settled(self, turn, tid, item_id) -> bool:
        """Has the task owning a kept unfinished commit reached a terminal state?"""
        if item_id and item_id in turn.board["items"]:
            return turn.board["items"][item_id].get("state") in board.SETTLED
        rec = turn.tasks.get(tid)
        if rec and rec.get("state") in ("done", "failed"):
            return True
        if not item_id and (m := re.match(r"^R(\d+)\.", str(tid))):
            return turn.rounds.get("status") == "done" or int(m.group(1)) < turn.rounds.get("round", 0)
        return False

    def keep_wip(self, turn, tid, rec, node, sha, base, attempt, now) -> dict | None:
        """Validate and store unfinished work pushed with a release, using the same checks as `on_submit` (without
        landing, writing into the workspace, or running checks). Trusted commits go under `refs/heads/ham/wip/`;
        a newcomer's (or one for a task a newcomer asked for) stays hub-local under `refs/ham/wip-held/` and is
        withheld from other nodes and the takeover note."""
        refuse = lambda probs: (self.ws.event("wip_refused", task=tid, node=node, problems=probs[:20]), None)[1]
        if not (isinstance(sha, str) and HEX40.fullmatch(sha)):
            return refuse(["kept work is named by its full commit id"])
        if not (isinstance(base, str) and HEX40.fullmatch(base)):
            return refuse(["the lease has no base commit"])
        if not (isinstance(attempt, int) and not isinstance(attempt, bool) and 0 < attempt < 10 ** 6):
            return refuse(["attempt is the lease's attempt number, a whole number"])
        if rev(self.root, sha) is None:
            return refuse([f"commit {sha} is not on the remote"])
        st = turn.state(rec)
        task = board.task(self.ws, st, tid) if "item" in rec else engine.task(self.ws, st, tid)
        if task is None:
            return refuse([f"{tid} is no longer a current task"])
        said = re.search(r"^Ham-Agent:\s*(\S+)", git(self.root, "log", "-1", "--format=%B", sha), re.M)
        mine = (turn.team["members"].get(node) or {}).get("uuid")
        if said and mine and said.group(1) != mine:
            return refuse([f"the commit names agent {said.group(1)}, and this key is agent {mine}"])
        errors = self.inspect(task, {**rec, "base": base}, sha)[0]
        if errors:
            return refuse(errors)
        if git(self.root, "rev-parse", f"{sha}^{{tree}}") == git(self.root, "rev-parse", f"{base}^{{tree}}"):
            return None
        name = f"{tid}.{attempt}"
        if git_rc(self.root, "check-ref-format", WIP_PREFIX + name)[0] != 0:
            return refuse(["kept ref name is not valid"])
        item_id = rec.get("item")
        held = self._wip_held(turn, node, item_id)
        ref = (WIP_HELD_PREFIX if held else WIP_PREFIX) + name
        other = (WIP_PREFIX if held else WIP_HELD_PREFIX) + name
        git(self.root, "update-ref", ref, sha)
        git(self.root, "update-ref", "-d", other, check=False)
        path = self.ws.p("local", "wip.json")
        data = self.ws.read_json(path, {})
        data = data if isinstance(data, dict) else {}
        refs = data.get("refs") if isinstance(data.get("refs"), dict) else {}
        seq = int(data.get("seq") or 0) + 1
        refs.pop(other, None)
        refs[ref] = {"task": tid, "item": item_id, "node": node, "sha": sha, "base": base,
                     "t": now, "seq": seq, "held": held}
        self.ws.write_json(path, {"seq": seq, "refs": refs})
        self.prune_wip(turn)
        if held:
            self.ws.event("wip_held", task=tid, node=node)
            return None
        self.ws.event("wip_kept", task=tid, node=node, sha=sha, base=base, ref=ref)
        return {"sha": sha, "base": base, "ref": ref}

    def prune_wip(self, turn):
        """Drop kept unfinished commits of settled tasks, move any whose author or asker is no longer trusted to
        `refs/ham/wip-held/`, and bound each namespace to `WIP_REFS` newest commits. The caller holds the lock."""
        raw = git(self.root, "for-each-ref", "--format=%(refname) %(objectname) %(creatordate:unix)",
                  WIP_PREFIX, WIP_HELD_PREFIX, check=False)
        found = {}
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                try:
                    cdate = int(parts[2])
                except ValueError:
                    cdate = 0
                found[parts[0]] = (parts[1], cdate)
        path = self.ws.p("local", "wip.json")
        if not found and not path.exists():
            return
        old = self.ws.read_json(path, {})
        old = old if isinstance(old, dict) else {}
        seq = int(old.get("seq") or 0)
        old_refs = old.get("refs") if isinstance(old.get("refs"), dict) else {}
        refs = dict(old_refs)
        live = {}
        for ref, (sha, cdate) in found.items():
            meta = dict(refs.get(ref)) if isinstance(refs.get(ref), dict) else {}
            name = ref.removeprefix(WIP_PREFIX).removeprefix(WIP_HELD_PREFIX)
            tid = meta.get("task") or name.rsplit(".", 1)[0]
            item_id = meta.get("item") or (turn.tasks.get(tid) or {}).get("item")
            if not item_id and re.match(r"^T\d+\.", str(tid)):
                item_id = tid.split(".", 1)[0]
            if self._wip_settled(turn, tid, item_id):
                git(self.root, "update-ref", "-d", ref, check=False)
                refs.pop(ref, None)
                continue
            if ref.startswith(WIP_PREFIX) and self._wip_held(turn, meta.get("node"), item_id):
                dest = WIP_HELD_PREFIX + name
                git(self.root, "update-ref", dest, sha)
                git(self.root, "update-ref", "-d", ref, check=False)
                refs.pop(ref, None)
                meta["held"] = True
                ref = dest
            meta.setdefault("task", tid)
            meta.setdefault("item", item_id)
            meta.setdefault("sha", sha)
            refs[ref] = meta
            live[ref] = (meta, cdate)
        for prefix in (WIP_PREFIX, WIP_HELD_PREFIX):
            group = [r for r in live if r.startswith(prefix)]
            group.sort(key=lambda r: (int(live[r][0].get("seq") or 0), float(live[r][0].get("t") or 0),
                                      live[r][1], r), reverse=True)
            for stale in group[WIP_REFS:]:
                git(self.root, "update-ref", "-d", stale, check=False)
                refs.pop(stale, None)
                live.pop(stale, None)
        refs = {r: m for r, m in refs.items() if r in live}
        if refs != old_refs or (path.exists() and not found and old_refs):
            self.ws.write_json(path, {"seq": seq, "refs": refs})

    def context_used(self, tid, attempt, rec, body, now):
        """What a node says this attempt's agent used of what it was shown (node.context_used): None when it says
        nothing. Logged as `context_used`, and each library entry used is a citation of it by the task
        (library.cite). A list that is not one of ids is taken as nothing said."""
        def ids(x):
            return list(dict.fromkeys(i for i in x if isinstance(i, str) and USED_ID.fullmatch(i)))[:400] \
                if isinstance(x, list) else None
        used = ids(body.get("used"))
        if used is None:
            return None
        shown = ids(body.get("shown"))
        shown = shown if shown is not None else list(rec.get("lessons") or [])
        self.ws.event("context_used", task=tid, attempt=attempt, shown=shown, used=used)
        try:
            library.cite(self.ws, used, rec.get("item") or tid.split(".")[0], now)
        except Exception:       # a citation that cannot be kept never stops a hand-in
            pass
        return used

    SCORED = ("handed", "used", "chars", "used_chars", "longest_off")

    def context_scored(self, tid, attempt, rec, body):
        """A do task's attempt scored at hand-in by its node (node.context_scored): logged as `context_scored` with
        the task's A/B arms (board.issue), or nothing when the node says nothing or what it says is not whole
        counts and an off-task share in [0, 1] (or null). Never refuses a hand-in."""
        s = body.get("scored")
        if not isinstance(s, dict):
            return None
        count = lambda x: isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 10 ** 9      # noqa: E731
        off = s.get("off_task")
        if not all(count(s.get(k)) for k in self.SCORED) or not (
                off is None or isinstance(off, (int, float)) and not isinstance(off, bool) and 0 <= off <= 1):
            return None
        arms = rec.get("arms") if isinstance(rec.get("arms"), dict) else None
        row = {"task": tid, "attempt": attempt, "arms": arms, "handed": s["handed"], "used": s["used"],
               "chars": s["chars"], "used_chars": s["used_chars"], "off_task": off, "longest_off": s["longest_off"]}
        self.ws.event("context_scored", **row)
        return row

    def on_submit(self, turn, node, body, now):
        tid, sha = body.get("task"), body.get("sha")
        rec = turn.tasks.get(tid)
        if not rec or not rec.get("lease") or rec.get("lease") != body.get("lease") \
                or rec["state"] not in ("leased", "open") or (rec["node"] or rec.get("last_node")) != node:
            return {"ok": False, "error": f"{tid} is not leased to {node} under that lease any more; discard the work"}
        if not (isinstance(sha, str) and HEX40.fullmatch(sha)):         # never a ref name: a ref can be moved later
            return {"ok": False, "error": "a submission is named by its full commit id"}
        attempt = body.get("attempt") or rec.get("attempt", 1)          # names a ref: checked before anything is
        if not (isinstance(attempt, int) and not isinstance(attempt, bool) and 0 < attempt < 10 ** 6):   # written
            return {"ok": False, "error": "attempt is the lease's attempt number, a whole number"}
        if rev(self.root, sha) is None:                 # handle() fetched it before taking the lock, if it exists
            return {"ok": False, "error": f"commit {sha} is not on the remote: push it, then submit again"}
        st = turn.state(rec)
        task = board.task(self.ws, st, tid) if "item" in rec else engine.task(self.ws, st, tid)
        if task is None:
            return {"ok": False, "error": f"{tid} is no longer a current task"}
        said = re.search(r"^Ham-Agent:\s*(\S+)", git(self.root, "log", "-1", "--format=%B", sha), re.M)
        mine = (turn.team["members"].get(node) or {}).get("uuid")
        if said and mine and said.group(1) != mine:
            return {"ok": False, "error": f"the commit names agent {said.group(1)}, and this key is agent {mine}"}
        waiting = self.compute.pending(tid, rec.get("lease"))
        if waiting:     # handed in now, the lease would end and its job be canceled unrun (T174): the lease stands
            names = ", ".join(f"{j['id']} ({j['state']})" for j in waiting)
            self.ws.event("submit_waits", task=tid, node=node, jobs=[j["id"] for j in waiting])
            return {"ok": False, "error": f"its own compute job has not run yet: {names}",
                    "jobs": [j["id"] for j in waiting], "problems": [
                        f"your compute job {j['id']} has not run yet ({j['state']}): an answer handed in now would "
                        "end the lease and cancel it unrun. Wait for it (`ham compute wait " + j["id"] + "` brings "
                        f"its output and files back into compute-out/{j['id']}/), then answer from what it measured; "
                        f"cancel it (`ham compute cancel {j['id']}`) only if the answer does not need it"
                        for j in waiting]}
        with self._pre_guard:           # inspected before the lock, if nothing it depends on has moved since
            pre = self.prechecked.pop(self.inspection_key(task, rec, sha), None)
        errors = self.ingest(task, rec, sha, pre, turn.board)
        if errors:
            return {"ok": False, "error": "the submission was refused", "problems": errors[:20]}
        git(self.root, "update-ref", f"refs/ham/kept/{task_branch(self.ws, rec, tid, attempt)}", sha)
        fam = submitted_family(body.get("family"))
        if "item" in rec and rec.get("role") != "board_reviewer":   # whose files the task's folder holds from now on
            item = turn.board["items"][rec["item"]]
            last, came = item.get("brought") or {}, {"by": node, "sub": sha}                    # (standing.private)
            if fam or board.opted(self.ws, "dispatch") or board.opted(self.ws, "review_gate"):  # the node may run another
                came["family"] = fam or board.family_name(turn.team["members"][node].get("family"))    # program tomorrow
                came["before"] = sorted({*last.get("before", ()), last.get("family", "")} - {""})   # earlier attempts'
            item["brought"] = came
        self.unbeat(tid, rec.get("lease"))
        turn.team["members"][node].update(quick_releases=[], quit_releases=0, release_backoffs=0)
        rec.update(state="submitted", node=node, sub=sha, until=0, expired_in_a_row=0, given_back={},
                   node_not_before={}, not_before_node=None)
        if fam:
            rec["family"] = fam
        else:
            rec.pop("family", None)
        used = self.context_used(tid, attempt, rec, body, now)
        if used is None:                # a node that does not say (older code): its lessons are tallied as before
            rec.pop("used", None)
        else:
            rec["used"] = used
        self.context_scored(tid, attempt, rec, body)
        if task.role == "prover":       # published so that a verifier on another machine can start from it
            for label, value in (("family", fam or turn.team["members"][node].get("family")), ("model", body.get("model"))):
                if isinstance(value, str) and value.isprintable() and 0 < len(value) <= 100:
                    rec[label] = value
            if rec.get("model"):
                rec["model_source"] = "reported" if body.get("model_source") == "reported" else "label"
            git(self.root, "update-ref", f"refs/heads/ham/draft/{tid[:4]}-{task.ctx['slot']['slot']}", sha)
        if isinstance(body.get("ran"), dict):
            self.record_model(node, rec.get("role"), body["ran"], now, handed_in=True)
        self.ws.event("submitted", task=tid, node=node, sha=sha)
        return {"ok": True}

    def on_post(self, turn, node, body, now):
        """A member puts a task on the board. It goes straight on, unless the run turned `board.approval` on: then,
        without the `post` role and past its owner's quota, it waits for a person to approve it. A newcomer's waits in
        any run (standing.hold_tasks), and they have a few unfinished ones at most (standing.no_post)."""
        st = turn.board
        no = standing.no_post(self, st, node, body)
        if no:
            return {"ok": False, "error": no}
        owner = self.owner(turn.team, node)
        new = standing.stage(self, node, turn.team, turn.people) != "trusted"
        approved = not new and "post" in turn.team["members"][node].get("roles", [])
        auto = not new and not approved and board.within_quota(self.ws, st, lambda n: self.owner(turn.team, n), owner, now)
        try:
            near = board.similar(self.ws, st, str(body.get("title", "")))
            tid = board.post(self.ws, st, body.get("title", ""), body.get("body", ""), body.get("kind") or "do",
                             body.get("check"), body.get("deps") or [], node, approved or auto, now,
                             body.get("scope") if isinstance(body.get("scope"), list) else (),
                             body.get("difficulty") or None, body.get("behaviours") or (),
                             body.get("supersedes") or None, body.get("duplicates") or None,
                             compute=body.get("compute") or None)
        except board.Duplicate as e:            # not added: the task it duplicates is told
            return {"ok": True, "id": e.of, "state": "duplicate", "note": str(e)}
        except HamError as e:
            return {"ok": False, "error": str(e)}
        st["items"][tid]["auto"] = auto
        if new:
            standing.hold_task(self, st, tid, node, now, turn.team)
        return {"ok": True, "id": tid, "state": st["items"][tid]["state"], "similar": near}

    def on_share(self, turn, node, body, now):
        """A member adds an idea, a paper, an open problem or a finding to the library, for everyone at once. Where
        it came from is stamped here, from the key that sent it and the hub's own tables; whatever the body says
        about origin or trust is not read. A task the body names must be one this member holds or handed in."""
        owner = self.owner(turn.team, node)
        named = body.get("task")
        if named:
            rec = turn.tasks.get(str(named))
            if not rec or rec.get("node") != node or rec["state"] not in ("leased", "submitted"):
                return {"ok": False, "error": f"{str(named)[:40]} is not a task this member holds: leave the task out"}
            task = str(named)
        else:
            held = [t for t, r in turn.tasks.items() if r["state"] == "leased" and r.get("node") == node]
            task = held[0] if len(held) == 1 else None
        recent = self.hourly("msg", owner, now)
        if len(recent) >= self.cfg("messages_per_hour"):
            return {"ok": False, "error": f"{owner} has shared or sent {len(recent)} things in the last hour, the "
                                          "limit of this run"}
        replaces = body.get("supersedes") or []
        no = standing.no_supersede(self, node, replaces if isinstance(replaces, list) else [replaces])
        if no:
            return {"ok": False, "error": no}
        try:
            near = library.similar(self.ws, str(body.get("title", "")))
            e = library.share(self.ws, body.get("kind") or "note", body.get("title", ""), body.get("text", ""),
                              body.get("summary", ""), body.get("tags") or [], body.get("links") or [], node, owner,
                              now, body.get("supersedes") or [], body.get("attachments") or [],
                              origin=library.origin(self.ws, turn.team, node, task))
        except (HamError, KeyError, TypeError) as err:
            return {"ok": False, "error": str(err)}
        self.spend("msg", owner, now)
        return {"ok": True, "id": e["id"], "similar": [x for x in near if x != e["id"]], "trust": e["trust"]}

    def on_skill(self, turn, node, body, now):
        """A member proposes a skill its agent wrote. It is kept as a proposal, with its origin stamped here as a
        library entry's is, and nobody's agent loads it until a person approves it on the hub machine. It counts
        against the same hourly limit as sharing."""
        from . import skills
        owner = self.owner(turn.team, node)
        held = [t for t, r in turn.tasks.items() if r["state"] == "leased" and r.get("node") == node]
        recent = self.hourly("msg", owner, now)
        if len(recent) >= self.cfg("messages_per_hour"):
            return {"ok": False, "error": f"{owner} has shared or sent {len(recent)} things in the last hour, the "
                                          "limit of this run"}
        try:
            e = skills.propose(self.ws, body.get("files"), node, owner, now,
                               library.origin(self.ws, turn.team, node, held[0] if len(held) == 1 else None))
        except (HamError, AttributeError, TypeError) as err:
            return {"ok": False, "error": str(err)}
        self.spend("msg", owner, now)
        return {"ok": True, "name": e["name"], "state": "proposed", "scripts": e["scripts"]}

    def asked_for(self, turn, item_id, node):
        """What this agent just said about a task is read by whoever answers it and does it next: from now on its
        words are behind the task's changes (standing.py)."""
        standing.record(self, turn.board["items"][item_id], board.descriptor(self.ws, item_id) or {}, [node])

    def on_ask(self, turn, node, body, now):
        """The agent doing a board task needs a person's decision: the task waits for an answer."""
        rec = turn.tasks.get(body.get("task"))
        if not rec or "item" not in rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease") \
                or rec["role"] != "worker":
            return {"ok": False, "error": "no such lease on a board task"}
        if not str(body.get("question", "")).strip():
            return {"ok": False, "error": "a question needs text"}
        board.ask(self.ws, turn.board, rec["item"], node, body["question"], now)
        self.asked_for(turn, rec["item"], node)
        self.unbeat(body["task"], body.get("lease"))
        return {"ok": True}

    def on_flag(self, turn, node, body, now):
        """The agent doing a board task says its check looks wrong: the task waits for a person, marked as that
        and not as an ordinary question."""
        rec = turn.tasks.get(body.get("task"))
        if not rec or "item" not in rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease") \
                or not str(body.get("task")).endswith(".do"):   # whatever does the task (a worker, an intake, a
            return {"ok": False, "error": "no such lease on a board task"}  # steward, a scout), not its reviewer
        if not str(body.get("reason", "")).strip():
            return {"ok": False, "error": "say what is wrong with the check"}
        board.flag(self.ws, turn.board, rec["item"], node, str(body["reason"])[:messages.MAX_CHARS], now)
        self.asked_for(turn, rec["item"], node)
        self.unbeat(body["task"], body.get("lease"))
        return {"ok": True}

    def on_message(self, turn, node, body, now):
        """A note to a task's thread, an owner, the maintainers or the team. It is recorded and shown; it changes
        no task's state, answers no question and approves nothing, whatever it says. A newcomer's waits on the hub
        until the owner has vouched for them (standing.hold), and is then no longer urgent."""
        text = str(body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "a message needs text"}
        if len(text) > messages.MAX_CHARS:
            return {"ok": False, "error": f"a message is at most {messages.MAX_CHARS} characters; put long material "
                                          "in the repository or a task and name it"}
        items = turn.board["items"]
        thread, why = messages.address(body.get("to"), items, turn.team)
        if thread is None:
            return {"ok": False, "error": why}
        owner = self.owner(turn.team, node)
        recent = self.hourly("msg", owner, now)
        if len(recent) >= self.cfg("messages_per_hour"):
            return {"ok": False, "error": f"{owner} has sent {len(recent)} messages in the last hour, the limit of "
                                          "this run: say more in fewer, or wait"}
        self.spend("msg", owner, now)
        urgent = body.get("urgent") is True
        rec = turn.tasks.get(str(body.get("task"))) or {}       # the task it is sent from: one this member holds
        item = rec.get("item") if rec.get("node") == node and rec.get("state") == "leased" else None
        if standing.holds(self, node):
            return {"ok": True, "id": standing.hold(self, node, thread, "note", text, now, task=item),
                    "thread": thread, "held": True}
        msg = messages.append(self.ws, thread, node, "note", text, now, owner, urgent=urgent, task=item)
        self.ws.event("message", id=msg["id"], node=node, owner=owner, thread=thread, text=text,
                      **({"urgent": True} if urgent else {}), **({"task": item} if item else {}))
        return {"ok": True, "id": msg["id"], "thread": thread}

    def on_beat(self, turn, node, body, now):
        """A holder says it is still at work, optionally with a line on where it is, the files its agent has
        changed so far (the latest list is kept for the lease, and narrows what its scope blocks) and a digest of
        that work (`progress`), whose last change `expire` goes by. A beat without a digest, from a node older
        than that, leaves the lease to the clock alone. Unpublished, so a beat costs no commit, unless it finds two agents changing one file or carries a summary of what the agent did since
        the last one (`activity`), which goes on the event log, at most `drive.activity_events` times a lease. The
        final measure of an agent run (`activity.measure` with `ended`) goes on it as `agent_measure` whatever the
        cap, once for each run id of the lease."""
        self.heard_code(node, body, now)
        rec = turn.tasks.get(body.get("task"))
        if not rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease"):
            return {"ok": False, "error": "no such lease any more", **self.code_reply()}
        live = self.live()
        old = live.get(body["task"]) if (live.get(body["task"]) or {}).get("lease") == rec["lease"] else {}
        until = min(rec["until"], now + self.cfg("beat_minutes") * 60)
        files = body.get("files") if isinstance(body.get("files"), list) else old.get("files", [])
        digest = body.get("progress")
        digest = digest[:128] if isinstance(digest, str) and digest else old.get("progress")
        live[body["task"]] = {"lease": rec["lease"], "until": until, "t": now, "node": node,
                              "note": str(body.get("note") or old.get("note") or "")[:500],
                              "files": board.norm_scope([f for f in files if isinstance(f, str)][:200], cap=200),
                              # the node has looked at the worktree: from now on its list narrows the task's
                              # folder scopes (board.blocking); until then they block as declared
                              "reported": isinstance(body.get("files"), list) or bool(old.get("reported")),
                              "told": old.get("told", {}), "activity": old.get("activity", 0),
                              "measured": old.get("measured", []), "refocused": old.get("refocused", 0),
                              "passed": old.get("passed", []), "model": old.get("model")}
        ran = model_run(body.get("ran"))
        if ran:
            live[body["task"]]["model"] = ran["model"]
            self.record_model(node, rec.get("role"), ran, now)
        if digest:
            same = digest == old.get("progress") and old.get("changed_at")
            live[body["task"]].update(progress=digest, changed_at=old["changed_at"] if same else now)
        act = activity(body.get("activity"))
        if act and live[body["task"]]["activity"] < self.ws.cfg["drive"]["activity_events"]:
            live[body["task"]]["activity"] += 1
            self.ws.event("agent_activity", task=body["task"], node=node, **act)
        m = (act or {}).get("measure")
        if m and m["ended"] and m["run"] not in live[body["task"]]["measured"]:    # a run's final count, once, uncapped
            live[body["task"]]["measured"] = (live[body["task"]]["measured"] + [m["run"]])[-10:]
            self.ws.event("agent_measure", task=body["task"], node=node, **m)
        # The refocus notes its agent was given since (T212, drive.Refocus): one `refocus` event each, at most
        # REFOCUS_EVENTS a lease whatever a node sends.
        for r in body.get("refocus") if isinstance(body.get("refocus"), list) else ():
            r = r if isinstance(r, dict) else {}
            call, why = r.get("call"), r.get("trigger")
            if live[body["task"]]["refocused"] >= REFOCUS_EVENTS or not isinstance(why, str) \
                    or why not in REFOCUS_TRIGGERS or not isinstance(call, int) or isinstance(call, bool):
                continue
            live[body["task"]]["refocused"] += 1
            self.ws.event("refocus", task=body["task"], node=node, trigger=why, call=max(0, min(call, 10 ** 9)))
        # Its agent run ended after the task's check passed after its last edit (T214, drive.CheckWatch): one
        # `check_passed_in_run` event a run.
        cp = check_passed(body.get("check_passed"))
        if cp and cp["run"] not in live[body["task"]]["passed"]:
            live[body["task"]]["passed"] = (live[body["task"]]["passed"] + [cp["run"]])[-10:]
            self.ws.event("check_passed_in_run", task=body["task"], node=node, attempt=rec.get("attempt"), **cp)
        if rec.get("role") == "worker" and rec.get("item"):
            self.overlap(turn, body["task"], rec, live, now)
        self.ws.write_json(self.ws.p("local", "live.json"), live)
        return {"ok": True, "until": until, "every": min(60, self.cfg("beat_minutes") * 20),   # the status page is live
                **self.code_reply()}

    def overlap(self, turn, tid, rec, live, now):
        """Two agents at work on board tasks have changed the same files: each hears of the other, once for each
        file, so they can leave each other a note. Neither is held back."""
        mine = live[tid]
        for other, beat in sorted(live.items()):
            orec = turn.tasks.get(other)
            if other == tid or not orec or orec.get("state") != "leased" or orec.get("lease") != beat.get("lease") \
                    or orec.get("role") != "worker" or not orec.get("item") or orec["item"] == rec["item"]:
                continue
            both = sorted(set(mine["files"]) & set(beat.get("files") or []))
            new = [f for f in both if f not in mine["told"].get(other, [])]
            if not new:
                continue
            for a, b, held in ((rec["item"], orec["item"], orec["node"]), (orec["item"], rec["item"], rec["node"])):
                messages.append(self.ws, a, "hub", "overlap",
                                f"{b}, which {held} is working on now, has also changed {', '.join(new[:12])}. Neither "
                                f"of you is held back: whichever lands second is merged onto the other and comes back "
                                f"if that fails. `ham msg --to {b} --text …` leaves its agent a note.", now)
            mine["told"][other] = both
            beat.setdefault("told", {})[tid] = both
            self.ws.event("task_overlap", task=rec["item"], other=orec["item"], files=new[:20])

    def on_progress(self, turn, node, body, now):
        """A working agent says where its task stands: what it did, what it found, what is next. Recorded as an
        event (the team's Discord channel gets it, when the hub has a webhook) and kept as the task's latest note
        for whoever takes it next. It also counts as progress for the lease's stall clock; it changes nothing else."""
        tid = body.get("task")
        rec = turn.tasks.get(tid)
        if not rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease"):
            return {"ok": False, "error": "you do not hold that task any more"}
        text = " ".join(str(body.get("text") or "").split()) if not body.get("keep_lines") else str(body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "say what you did, what you found or what is next"}
        from .discord import PROGRESS_MAX
        if len(text) > PROGRESS_MAX:
            return {"ok": False, "error": f"a progress update is at most {PROGRESS_MAX} characters: the headline, not the report"}
        owner = self.owner(turn.team, node)
        recent = self.hourly("progress", owner, now)
        if len(recent) >= self.cfg("progress_per_hour"):
            return {"ok": False, "error": f"{owner}'s agents have posted {len(recent)} updates in the last hour, the "
                                          "limit of this run: post at milestones, not at every step"}
        self.spend("progress", owner, now)
        item = rec.get("item")
        title = (board.descriptor(self.ws, item) or {}).get("title") if item else None
        self.ws.event("progress", node=node, owner=owner, task=tid, role=rec.get("role"), title=title, text=text,
                      milestone=bool(body.get("milestone")))
        live = self.live()
        if (live.get(tid) or {}).get("lease") == rec["lease"]:
            live[tid]["note"] = text[:500]
            if live[tid].get("progress"):       # saying where the work stands is work: the stall clock starts again
                live[tid]["changed_at"] = now
            self.ws.write_json(self.ws.p("local", "live.json"), live)
        return {"ok": True}

    def on_peer(self, turn, node, body, now):
        """An agent at work on a board task asks the run for a specific missing fact: the answer is quoted evidence
        from the one other task whose records match the need best (askpeer.answer), never its own task's, never a
        person's thread. Retrieval only. At most [board] ask_peer_max asks an attempt (a lease); each is logged as
        `peer_ask`. It changes no task's state."""
        from . import askpeer
        tid = body.get("task")
        rec = turn.tasks.get(tid)
        if not rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease") \
                or not rec.get("item"):
            return {"ok": False, "error": "you do not hold that board task any more"}
        need = " ".join(str(body.get("need") or "").split())[:messages.MAX_CHARS]
        decision = " ".join(str(body.get("decision") or "").split())[:messages.MAX_CHARS]
        if not need:
            return {"ok": False, "error": "say what you need: the specific fact your task is missing"}
        cap = int(self.ws.cfg["board"].get("ask_peer_max", askpeer.MAX_ASKS))
        path = self.ws.p("local", "peer_ask.json")
        asked = self.ws.read_json(path, {})
        key = f"{tid} {rec['lease']}"
        if asked.get(key, 0) >= cap:
            return {"ok": False, "error": f"this attempt has asked other tasks {asked[key]} times, the limit of this "
                                          f"run ([board] ask_peer_max = {cap}): go on with what you have"}
        got = askpeer.answer(self.ws, turn.board["items"], rec["item"], need, decision)
        n = asked.pop(key, 0) + 1                   # moved to the end, so the newest attempts are the ones kept
        asked[key] = n
        self.ws.write_json(path, dict(list(asked.items())[-500:]))
        self.ws.event("peer_ask", task=tid, need=need, decision=decision, peer=got["peer"], ids=got["ids"],
                      chars=got["chars"])
        return {"ok": True, "peer": got["peer"], "ids": got["ids"], "text": got["text"]}

    def on_feed(self, turn, node, body, now):
        """An agent has read posts in its task's feed (`posts`: their numbers, as `feed` gave them)."""
        tid = body.get("task")
        rec = turn.tasks.get(tid)
        if not rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease"):
            return {"ok": False, "error": "you do not hold that task any more"}
        ids = feed.read(self.ws, tid, rec, body.get("posts"))
        if ids:
            self.ws.event("feed_read", task=tid, node=node, ids=ids)
        return {"ok": True, "read": ids}

    def on_approach(self, turn, node, body, now):
        """A prover says which approach it is about to take. The first prover of a round to name one has it."""
        rec = turn.tasks.get(body.get("task"))
        if not rec or rec["state"] != "leased" or rec["node"] != node or rec["lease"] != body.get("lease"):
            return {"ok": False, "error": "no such lease any more"}
        free, text = engine.reserve(self.ws, turn.rounds, body["task"], str(body.get("label") or "")[:200], now)
        return {"ok": True, "free": free, "text": text}

    def on_ping(self, turn, node, body, now):
        self.heard_code(node, body, now)
        return {"ok": True, "status": turn.status(), **turn.labels(), **self.code_reply()}

    # ---- what a node says of itself, only to be shown ----------------------
    def heard_presence(self, node, kind, body, now) -> bool:
        """Keep the agent programs a node says it runs, and whether it stops on purpose (a ping with `stopping`: True is
        returned). One that asks for work, beats or pings otherwise is not stopped; what a stopping process still sends
        (a task given back) leaves the mark."""
        if kind not in ("register", "want", "beat", "ping"):
            return False
        body = body if isinstance(body, dict) else {}
        said, stops = body.get("agents"), kind == "ping" and body.get("stopping") is True
        programs = known_agents(said) if isinstance(said, list) or kind == "register" else None
        self.record_presence(node, programs=programs, stopped_at=now if stops else None)
        return stops

    def polled(self, node):
        """A node read the task list, as one that takes no task for now (out of usage) does. Kept beside `seen`, which
        says who can be waited for with a task and so must not count it."""
        self._polled[node] = self.clock()

    def _presences(self) -> dict:
        """{node: {programs, stopped_at}} as kept in local/node_presence.json (never published), read once and checked.
        The caller holds `_presence_guard`."""
        if self._presence is None:
            got, self._presence = self.ws.read_json(self.ws.p("local", "node_presence.json"), {}), {}
            for node, r in got.items() if isinstance(got, dict) else ():
                if isinstance(r, dict):
                    at = r.get("stopped_at")
                    self._presence[node] = {"programs": known_agents(r.get("programs")),
                                            "stopped_at": at if type(at) in (int, float) else None}
        return self._presence

    def record_presence(self, node, programs=None, stopped_at=None):
        """Keep a node's programs (None: as they were) and when it stopped (None: it has not). Written on a change."""
        with self._presence_guard:
            known = self._presences()
            old = known.get(node) or {"programs": [], "stopped_at": None}
            new = {"programs": old["programs"] if programs is None else programs, "stopped_at": stopped_at}
            if new != old:
                known[node] = new
                self.ws.write_json(self.ws.p("local", "node_presence.json"), known)

    def presence_view(self, node, seen=None) -> dict:
        """What to show of a node: its programs in order of preference, whether it stopped on purpose, and when it was
        last heard from (`heard`), given what `seen` has for it. A poll a minute after the stop is of a new process:
        one sent before it may arrive a little later."""
        polled = self._polled.get(node)
        with self._presence_guard:
            r = self._presences().get(node) or {"programs": [], "stopped_at": None}
            at = r["stopped_at"]
            return {"programs": list(r["programs"]), "stopped": at is not None and not (polled and polled > at + 60),
                    "heard": max((t for t in (seen, polled, at) if t), default=None)}

    # ---- the code each node runs -------------------------------------------
    def code_offer(self) -> str | None:
        """The commit this hub runs and offers its members (`hub.follow`, on the run that develops Hamstercule)."""
        follow = getattr(self, "follow", None)
        return (getattr(follow, "offer", None) or None) if follow is not None else None

    def code_reply(self) -> dict:
        """What a reply to a node says of the hub's code: `{"code": {"commit": offer}}`, or nothing without an offer."""
        offer = self.code_offer()
        return {"code": {"commit": offer}} if offer else {}

    def code_floor(self) -> str | None:
        """The oldest commit a node may run and still take new work (`ham hub require-code`): None when off,
        the hub's own offer for "hub"."""
        got = code_policy(self.ws).get("min_code_commit")
        return self.code_offer() if got == "hub" else got if isinstance(got, str) and CODE_SHA.fullmatch(got) else None

    def code_floor_view(self) -> dict | None:
        """The floor for the status page: what was set, and the commit it stands for now."""
        got = code_policy(self.ws).get("min_code_commit")
        return {"set": got, "commit": self.code_floor()} if got else None

    def code_gate(self, node, body, now) -> str:
        """Why a node asking for work gets no new lease for the code it runs, or ''. A clean node behind the hub's
        offer that can move is told to update first; with a floor set, a node below it (or that does not say what
        it runs) is refused until it runs the floor or later. Leases it holds are not touched."""
        offer, rec, code = self.code_offer(), self.node_codes().get(node) or {}, body.get("code")
        failed = rec.get("failed") or {}
        # Only a node that follows the hub's code (selfupdate.Keep.report says whether it can move: `unmovable`)
        # is told to update; one that never moves (`ham work`, `ham agent` with self-update off) would wait forever.
        if (offer and isinstance(code, dict) and "unmovable" in code and rec.get("commit") and not rec.get("unmovable")
                and not _is_dirty(rec) and failed.get("commit") != offer and self.node_stale(node, now=now)[0]):
            return f"updating to the hub's code {offer[:10]}"
        floor = self.code_floor()
        if floor and not (rec.get("commit") and self.ahead_of(floor, rec["commit"])):
            return (f"this node runs code older than the run requires ({floor[:10]}): pull {floor[:10]} into its "
                    "Hamstercule clone and restart ham agent")
        return ""

    def heard_code(self, node, body, now):
        """A register, want, beat or ping: keep what its `code` says, and note a node that runs stale code."""
        if isinstance(body.get("code"), dict):
            self.record_code(node, body["code"], body.get("draining"), now)
        self.node_stale(node, now=now)

    def node_codes(self) -> dict:
        """{node: {commit, draining, unmovable, failed, t}} for the nodes that reported their code. Unpublished."""
        with self._code_guard:
            if self._code is None:
                got = self.ws.read_json(self.ws.p("local", "node_code.json"), {})
                self._code = {n: r for n, r in got.items() if isinstance(r, dict)} if isinstance(got, dict) else {}
            return dict(self._code)

    def record_code(self, node, code, draining=None, now=None) -> dict | None:
        """Keep what a node says of the code it runs, checked field by field: an old or odd node never breaks the
        hub. In memory, and in local/node_code.json (never published), which is written when what the node runs
        changes, and for the record's time at most once every CODE_FLUSH seconds."""
        if not isinstance(code, dict):
            return None
        now = self.clock() if now is None else now
        sha = lambda x: x.lower() if isinstance(x, str) and CODE_SHA.fullmatch(x.lower()) else None
        failed = code.get("failed")
        if isinstance(failed, dict):
            at = failed.get("at")
            failed = {"commit": sha(failed.get("commit")), "why": str(failed.get("why") or "")[:600],
                      "at": at if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
                      **({"rollback_failed": failed["rollback_failed"] is True} if "rollback_failed" in failed else {})}
        else:
            failed = None
        unmovable = code.get("unmovable")
        unmovable = unmovable[:300] if isinstance(unmovable, str) and unmovable else None
        rec = {"commit": sha(code.get("commit")), "draining": draining is True, "unmovable": unmovable,
               "dirty": _is_dirty({"dirty": code.get("dirty"), "unmovable": unmovable}), "failed": failed, "t": now}
        key = lambda r: (r.get("commit"), r.get("draining"), r.get("unmovable"), r.get("dirty"), r.get("failed"))
        self.node_codes()                           # loaded once
        with self._code_guard:
            old = self._code.get(node)
            self._code[node] = rec
            if old is None or key(old) != key(rec) or now - self._code_flushed.get(node, float("-inf")) >= CODE_FLUSH:
                self._code_flushed[node] = now
                self.ws.write_json(self.ws.p("local", "node_code.json"), self._code)
        return rec

    # ---- the model that ran each role --------------------------------------
    def node_models(self) -> dict:
        """{node: {role: {model, program, effort, t}}}: the exact model the latest run of each role on each node
        reported, for the nodes that said one. Unpublished."""
        with self._models_guard:
            if self._models is None:
                got, self._models = self.ws.read_json(self.ws.p("local", "node_models.json"), {}), {}
                for node, roles in got.items() if isinstance(got, dict) else ():
                    for role, r in roles.items() if isinstance(roles, dict) else ():
                        ran, t = model_run(r), r.get("t") if isinstance(r, dict) else None
                        if ran and type(t) in (int, float) and abs(t) < 1e12:
                            self._models.setdefault(node, {})[role] = {**ran, "t": int(t)}
            return {n: dict(roles) for n, roles in self._models.items()}

    def record_model(self, node, role, said, now, handed_in=False):
        """Keep what a node says ran `role` (the hub's own word for the task's role). In memory, and in
        local/node_models.json (never published), which is written at a hand-in and when what ran changes, and for
        the record's time alone at most once every CODE_FLUSH seconds. A run handed in without a model that can be
        shown ends the record: the one before it is not what ran last."""
        if not isinstance(role, str) or not role:
            return
        ran = model_run(said)
        self.node_models()                          # loaded once
        with self._models_guard:
            roles = self._models.setdefault(node, {})
            old = roles.get(role)
            if ran:
                roles[role] = {**ran, "t": int(now)}
            elif handed_in:
                roles.pop(role, None)
            if not roles:
                del self._models[node]
            changed = {k: v for k, v in (old or {}).items() if k != "t"} != (ran or {})
            if handed_in or changed or now - self._models_flushed.get((node, role), float("-inf")) >= CODE_FLUSH:
                self._models_flushed[(node, role)] = now
                self.ws.write_json(self.ws.p("local", "node_models.json"), self._models)

    def ahead_of(self, offer, commit) -> bool:
        """Is `commit` the offer or after it, as far as this hub's own clone knows (a developer ahead of the hub)."""
        if commit == offer:
            return True
        if (offer, commit) not in self._ahead:          # the hub's own clone, then the run's (a floor set there)
            self._ahead[(offer, commit)] = any(git_rc(d, "cat-file", "-e", f"{commit}^{{commit}}")[0] == 0
                                               and selfupdate.follows(d, offer, commit)
                                               for d in dict.fromkeys(map(str, (selfupdate.HERE, self.root))))
        return self._ahead[(offer, commit)]

    def node_stale(self, node, seen=None, now=None, tell=None) -> tuple:
        """(stale, why) for the code a node runs against the hub's offer (or `code_floor`, when one is set). The
        first time an online node is found stale with a commit, against an offer, it goes on the event log."""
        want = self.code_offer() or self.code_floor()
        if not want:
            return False, ""
        rec = self.node_codes().get(node) or {}
        commit = rec.get("commit")
        if not commit:
            why = "no code commit reported (pre-update node)"
        elif not self.ahead_of(want, commit):
            why = f"running {commit[:10]}, hub runs {want[:10]}"
        elif _is_dirty(rec):                # its own edits on top: what it runs is not the commit it names
            why = f"uncommitted changes on {commit[:10]}"
        else:
            return False, ""
        if self._tell_stale if tell is None else tell:
            now = self.clock() if now is None else now
            heard = (self.seen() if seen is None else seen).get(node)
            told = (node, commit, want)
            if isinstance(heard, (int, float)) and now - heard <= CODE_ONLINE and told not in self._stale_told:
                self._stale_told.add(told)
                self.ws.event("node_stale", node=node, commit=commit, offer=want, why=why)
        return True, why

    def code_view(self, node, seen=None, now=None, tell=None) -> dict:
        """A member's code for the status page and `ham status`."""
        r = self.node_codes().get(node) or {}
        stale, why = self.node_stale(node, seen, now, tell=tell)
        return {"commit": r.get("commit"), "short": (r.get("commit") or "")[:10] or None,
                "draining": bool(r.get("draining")), "unmovable": r.get("unmovable"), "failed": r.get("failed"),
                "dirty": _is_dirty(r), "stale": stale, "stale_why": why}

    # ---- submissions -------------------------------------------------------
    def scan(self, base, sha, files, prefixes, code, who, deny=()) -> tuple[list, list]:
        """What is wrong with the change from base to sha, and which workspace files it carries."""
        cap = self.cfg("max_file_mb") * 1024 * 1024
        errors, take = [], []
        team = self.team() or {}
        if code and team.get("github_app"):
            errors += [f"{p}: agents may not change workflows, which GitHub runs with the repository's secrets; say in "
                       "your report what should change, for a person to do" for p in
                       githubapp.workflow_edits(self.root, base, sha, self.upstream_rev(team))]
        raw = git(self.root, "diff-tree", "-r", "--no-renames", "-z", base, sha, raw=True)
        fields = raw.split("\0")
        entries = list(zip(fields[0::2], fields[1::2]))
        sizes = blob_sizes(self.root, [m.split()[3] for m, _ in entries if not m.endswith("D")])   # one process
        for meta, path in entries:
            _, mode, _, blob, status = meta.lstrip(":").split()
            inside = path.startswith(WS + "/")
            parts = path.split("/")
            if ".." in parts or "." in parts or "" in parts or path.startswith("/") or any(
                    folded(p) in (".git", "git~1") for p in parts) or not inside and (
                    folded(parts[0]) == WS or folded(parts[0]).startswith("hamste~")):
                errors.append(f"{path!r}: not a path a submission may carry")      # git itself never makes one
            elif mode in ("120000", "160000"):
                errors.append(f"{path}: symlinks and submodules are not accepted")
            elif inside and (not (path in files or any(path.startswith(p) for p in prefixes))
                             or any(path.startswith(p) for p in deny)):     # the hub's own files in a task's directory
                errors.append(f"{path}: outside what {who} may write")
            elif inside and status == "D":
                errors.append(f"{path}: a task may not delete workspace files")
            elif not inside and not code:
                errors.append(f"{path}: this task may not change the project's files")
            elif not inside and self.ws.protected(path):
                errors.append(f"{path}: protected file")
            elif status != "D" and blob not in sizes:
                errors.append(f"{path}: its content ({blob[:12]}) is not in the hub's copy of the repository")
            elif status != "D" and sizes[blob] > cap:
                errors.append(f"{path}: larger than team.max_file_mb ({self.cfg('max_file_mb')} MB); keep it in "
                              "your work/ directory and give the command that regenerates it instead")
            elif inside:
                take.append((path, blob))
        return errors, take

    def inspect(self, task, rec, sha) -> tuple[list, list, dict]:
        """The read-only half of taking in a submission: (what is wrong with it, the workspace files it carries as
        [(path, blob)], {blob: bytes}). Git reads only, so it can run before the workspace lock is taken."""
        base = rec.get("base")
        if not base or git_rc(self.root, "merge-base", "--is-ancestor", base, sha)[0]:
            return ["the submission is not built on the lease's base commit"], [], {}
        errors, take = self.scan(base, sha, set(rec.get("files", [])), rec.get("prefixes", []),
                                 rec.get("code", False), task.id, rec.get("deny", []))
        content = read_blobs(self.root, [blob for _, blob in take]) if not errors else {}  # each read once
        if not errors:
            blobs = dict(take)
            errors = self.vet(task, lambda path: content.get(blobs[path]) if path in blobs else None)
        return errors, take, content

    @staticmethod
    def inspection_key(task, rec, sha) -> str:
        """Everything inspect() depends on. Under the lock, an inspection made before it is used only if this is
        unchanged: the same commit, lease, base and allow-list, and for a prover the same slot."""
        prover = task.role == "prover"
        return json.dumps([sha, task.id, task.role, rec.get("lease"), rec.get("base"), sorted(rec.get("files", [])),
                           rec.get("prefixes", []), rec.get("code", False), rec.get("deny", []),
                           str(task.outputs.get("claim")) if prover else None,
                           (task.ctx.get("slot") or {}).get("dir") if prover else None], default=str)

    def preinspect(self, envelopes):
        """Before the lock: fetch the commits submissions name, and inspect each against the lease as it stands
        now. The locked pass then only checks that the lease has not moved (inspection_key) and copies files in,
        instead of holding every other request back while git reads a large change."""
        team = None
        for env in envelopes:
            body = env.get("body") or {}
            env_type = env.get("type")
            sha = body.get("sha") if env_type == "submit" else body.get("kept") if env_type == "release" else None
            node = env.get("node")
            if not (isinstance(sha, str) and HEX40.fullmatch(sha)):
                continue                    # what is not a commit id never reaches git; handlers say why
            team = team or self.team()
            if node not in team["members"]:
                continue
            if rev(self.root, sha) is None:
                self.fetch_from(team, node)
            if env_type != "submit":
                continue
            try:
                turn = Turn(self)           # read without the lock: on_submit checks it again under the lock
                rec = turn.tasks.get(body.get("task"))
                if not rec or not rec.get("lease") or rec.get("lease") != body.get("lease") or rev(self.root, sha) is None:
                    continue
                st = turn.state(rec)
                task = board.task(self.ws, st, body["task"]) if "item" in rec else engine.task(self.ws, st, body["task"])
                if task is None:
                    continue
                key, pre = self.inspection_key(task, rec, sha), self.inspect(task, rec, sha)
            except (HamError, OSError, ValueError, KeyError, TypeError):
                continue                    # on_submit does it again under the lock, and answers
            with self._pre_guard:
                self.prechecked[key] = pre
                while len(self.prechecked) > 16:
                    self.prechecked.pop(next(iter(self.prechecked)))

    def clear_private(self, st, item_id):
        """Before a hand-in's files are written: remove what an earlier one that was never let through left in the
        task's folder, which would go public with the new one. A report an earlier attempt left was set aside as
        report.N.md (board.issue): it goes too, unless ham/state has it already."""
        if f"board/{item_id}" not in standing.private(self, st):
            return
        folder = self.ws.p("board", item_id)
        public = git(self.root, "ls-tree", "--name-only", STATE, f"{self.ws.rel(folder)}/", check=False).splitlines()
        aside = [p for p in folder.glob("report.*.md") if self.ws.rel(p) not in public]
        for p in (folder / "report.md", folder / "lessons.json", *aside):
            p.unlink(missing_ok=True)
        if (folder / "files").is_dir():
            shutil.rmtree(folder / "files")

    def ingest(self, task, rec, sha, pre=None, st=None) -> list:
        """Check a submission's diff against the task's allow-list, then copy its outputs into the workspace.
        `pre` is inspect()'s answer when it was made before the lock for this very lease; `st` the board, for a task
        of it."""
        errors, take, content = pre or self.inspect(task, rec, sha)
        if errors:
            return errors
        if st is not None and "item" in rec and rec.get("role") != "board_reviewer":    # whose files stay the author's
            self.clear_private(st, rec["item"])
        home = self.ws.dir.resolve()
        for path, blob in take:
            dst = self.root / path
            dst.parent.mkdir(parents=True, exist_ok=True)
            if home not in dst.parent.resolve().parents and dst.parent.resolve() != home:
                return [f"{path}: resolves outside the workspace"]      # a directory there is a symlink
            tmp = dst.with_name(dst.name + ".tmp")
            tmp.write_bytes(content[blob] if blob in content else git(self.root, "cat-file", "blob", blob, binary=True))
            os.replace(tmp, dst)
        return []

    # ---- where a round's task and the board's differ ----------------------
    def base(self, turn, rec):
        """The commit a task's worktree starts from, decided when the lease is granted."""
        if "item" not in rec and rec["role"] == "verifier" and rec.get("judges"):   # a verifier starts from the draft it checks
            sub = (turn.tasks.get(rec["judges"][0]) or {}).get("sub")
            if sub:
                return sub
        if rec["role"] == "board_reviewer":     # from the change as it would land, which the hub's check passed
            return turn.board["items"][rec["item"]]["cand"]
        mate = turn.tasks.get(rec["pair"]) if rec.get("pair") else None
        if mate and mate.get("base"):       # a blind pair starts from the same code, whatever landed in between
            return mate["base"]
        # Everything else starts from the one line of code, the integration branch: it has every change the
        # board landed and the champion's code. While the champion's code is not on it yet (it conflicted, and
        # someone is merging it by hand), a round's tasks start from the champion: a round builds on its best
        # result first.
        main = rev(self.root, board.MAIN)
        return rev(self.root, CHAMPION) if "item" not in rec and (turn.rounds.get("champion_unmerged") or not main) \
            else main

    def vet(self, task, read) -> list:
        """Rules for a submission beyond its paths. `read(path)` returns a submitted file's bytes, or None."""
        if task.role != "prover":
            return []
        try:
            claim = json.loads(read(self.ws.rel(task.outputs["claim"])) or b"{}")
            art = (claim.get("candidate") or {}).get("artifact")
        except (ValueError, AttributeError):
            art = None
        if art and not posixpath.normpath(str(art)).startswith(task.ctx["slot"]["dir"] + "/"):
            return [f"candidate.artifact must be under {task.ctx['slot']['dir']}/ in a shared run, "
                    "so that the hub can score exactly what was submitted"]
        return []


    def land(self, turn):
        """Bring the champion's code onto the integration branch, so that the board's work and the round's start
        from the same code. A clean merge lands at once. A conflict becomes a board task for a member to merge
        by hand, and until that is done round tasks keep starting from the champion."""
        st = turn.rounds
        champ = st.get("champion") or {}
        commit, root = champ.get("commit"), self.root
        if not commit or st.get("main_has") == commit:      # nearly every pass ends here, without a git process
            return
        waiting = st.get("champion_unmerged") or {}
        if waiting.get("commit") == commit:
            state = (turn.board["items"].get(waiting["item"]) or {}).get("state")
            if state == "completed":
                st.update(main_has=commit, main_from=rev(root, CHAMPION))
                del st["champion_unmerged"]
                return
            if state in (*board.LIVE, "proposed"):
                return
            del st["champion_unmerged"]
        main = rev(root, board.MAIN)
        if main is None:
            return
        # Everything the champions changed since the last one that reached the branch: a champion built on one
        # that is still waiting to be merged carries that one's changes too.
        code, start = rev(root, CHAMPION), st.get("main_from") or rev(root, f"{commit}^")
        rc, out, _ = git_rc(root, "merge-tree", "--write-tree", "--name-only", "--merge-base", start, main, code)
        lines = out.splitlines()
        if rc == 0 and lines:
            if lines[0] != git(root, "rev-parse", f"{main}^{{tree}}"):
                new = git(root, "commit-tree", lines[0], "-p", main, "-m",
                          f"champion {champ['source']} ({champ['score']})", env=IDENT)
                if git_rc(root, "update-ref", board.MAIN, new, main)[0]:
                    return                              # the branch moved under us: the next pass merges again
                self.ws.event("champion_landed", source=champ["source"], commit=new)
            st.update(main_has=commit, main_from=code)
            st.pop("champion_unmerged", None)
        elif rc == 1:
            names = [ln for ln in lines[1:lines.index("")] if ln] if "" in lines else lines[1:]
            item = board.post(
                self.ws, turn.board, f"Bring the champion's code ({champ['source']}) onto the integration branch",
                f"The round's champion {champ['source']} (score {champ['score']}) changed the project's code, and that "
                f"change conflicts with what has landed on the integration branch since: {', '.join(names[:12])}.\n\n"
                f"The champion's code is commit {code} (`git show {code}:<path>` prints a file; "
                f"`git diff {start} {code}` shows what the champion changed). Your worktree starts from the "
                "integration branch. Bring the champion's change onto it: keep what the branch has gained, and where "
                "the two disagree keep the behaviour the champion's result depends on. Done when the champion's own "
                "commands run from the merged tree.", kind="do", by="hub", now=self.clock())
            st["champion_unmerged"] = {"commit": commit, "item": item, "files": names[:12]}
            self.ws.event("champion_unmerged", source=champ["source"], task=item, files=names[:12])


    def move_refs(self, turn, index):
        """Move ham/champion when the champion changed, bring its code onto the integration branch, and drop the
        drafts of a closed round that no later prover may start from."""
        st = turn.rounds
        champ = st.get("champion") or {}
        if champ.get("commit") and champ["commit"] != st.get("champion_code"):
            new = strip_workspace(self.root, champ["commit"], rev(self.root, CHAMPION),
                                  f"champion {champ['source']} ({champ['score']})", index)
            git(self.root, "update-ref", CHAMPION, new)
            st["champion_code"] = champ["commit"]
        self.land(turn)
        closed = st["round"] if st["status"] == "done" else st["round"] - 1
        if closed > st.get("drafts_pruned", 0):     # once per closed round. What stays: the accepted drafts, which
            rec = self.ws.record()                  # are evidence, and the archive, which later provers build on
            kept = {engine.key(e).replace("/", "-") for e in engine.archive(self.ws) + [e for e in rec if e["status"] == "accepted"]}
            for ref in git(self.root, "for-each-ref", "--format=%(refname)", "refs/heads/ham/draft/").split():
                name = ref.rsplit("/", 1)[1]
                drafted = re.match(r"[A-Za-z](\d+)-", name)        # R003-P1; any other name is not the hub's
                if drafted and name not in kept and int(drafted.group(1)) <= closed:
                    git(self.root, "update-ref", "-d", ref, check=False)
            st["drafts_pruned"] = closed
        self.prune_wip(turn)

    # ---- git plumbing ------------------------------------------------------
    def fetch_from(self, team, node):
        """Bring in a member's submissions, from the shared remote or from the fork they push to."""
        remote = team["members"][node].get("remote") or team.get("remote") or "origin"
        git(self.root, "fetch", "-q", "--no-tags", "--prune", remote,      # a node removes a branch once the hub
            f"+refs/heads/ham/sub/{node}/*:refs/ham/in/{node}/*", check=False, timeout=NET)     # has taken it in

    def publish(self, turn=None, push=True):
        """Save the turn, commit the workspace to ham/state, let each workflow move its own refs, push. Under the
        publish lock, so it never overlaps the publisher thread's own commit and push."""
        with self.publishing:
            with self.ws.lock():
                turn = turn or Turn(self)
                self.settle(turn)
            self.commit_state(turn)
            if push:
                self.push()
            return rev(self.root, STATE)

    def settle(self, turn) -> bool:
        """Save a turn to disk and say whether anything a member could see changed. Each such change gets the
        next generation number, written into the workspace, so a node can tell when what it was told about has
        been published."""
        index = self.ws.p("local", "index")
        index.parent.mkdir(parents=True, exist_ok=True)
        self.move_refs(turn, index)
        turn.save()
        try:
            feed.turn(self.ws, self.events, turn.tasks)
        except Exception:                       # noqa: BLE001  the feed is a help, never a reason to stop a run
            traceback.print_exc()
        seen = [{k: v for k, v in turn.rounds.items() if k != "tasks"}, turn.board, turn.team]
        h = hashlib.sha1(json.dumps(seen, sort_keys=True, default=str).encode())
        try:
            sig = (self.ws.p("events.jsonl").stat().st_size, h.hexdigest())
        except OSError:
            sig = (0, h.hexdigest())
        if sig == self.sig:
            return False
        self.sig, self.gen = sig, self.gen + 1
        self.ws.write_text(self.ws.p("gen"), str(self.gen))
        return True

    def commit_state(self, turn):
        """Commit the workspace to ham/state. The index is kept between calls, so only what changed is hashed.
        One commit at a time (the publish lock), and the ref moves only from the parent the commit was made on:
        anything else that moved it meanwhile is never overwritten, and the commit is made again on top of it.
        What came with a change that waits for the run's owner is left out until it is let through, and a library entry
        that waits too, also one that was out before (standing.private)."""
        index = self.ws.p("local", "index.state")
        index.parent.mkdir(parents=True, exist_ok=True)
        env = {"GIT_INDEX_FILE": str(index), **IDENT}
        with self.publishing:
            with self.ws.lock():        # git adds files one by one: without the lock, a step between two of them
                private = standing.private(self, board.load(self.ws))                           # as the files are now
                unpublished = (*UNPUBLISHED, *private)
                git(self.root, "add", "-f", "-A", "--", WS,     # publishes a new `gen` beside the board it replaced
                    *[f":(exclude){WS}/{x}" for x in unpublished], ":(exclude)*.tmp", env=env)
                if back := [f"{WS}/{x}" for x in private if x.startswith("library/")]:
                    git(self.root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", *back, env=env)
                tree = git(self.root, "write-tree", env=env)
                label = f"gen {self.gen}: " + "; ".join(turn.labels().values())
            for _ in range(3):
                parent = rev(self.root, STATE)
                if parent and git(self.root, "rev-parse", f"{parent}^{{tree}}") == tree:
                    return
                commit = git(self.root, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", label, env=env)
                if git_rc(self.root, "update-ref", STATE, commit, parent or "")[0] == 0:
                    return
            raise HamError("ham/state kept moving while the hub committed to it: is another hub serving this run?")

    def start_publisher(self, out=None):
        """From now on requests only write files. This thread commits and pushes the state shortly after a
        change: git, and the network, are off the request path."""
        self.deferred = True

        def loop():                     # ends when shutdown() sets `stop`, which publishes what is left itself
            while not self.stop.is_set():
                self.dirty.wait()
                if self.stop.wait(self.cfg("publish_seconds")):
                    return
                self.dirty.clear()
                try:                            # commit_state reads the files under the lock, so `gen` and
                    with self.publishing:       # what it numbers are always taken from one moment
                        self.commit_state(Turn(self))
                        self.push()
                except Exception as e:
                    if out:
                        out(f"publishing failed: {type(e).__name__}: {e}")
                if self.push_error or self.mirror_error:
                    if self.stop.wait(10):
                        return
                    self.dirty.set()
        self.spawn(loop)

        def stepper():                  # requests only apply themselves: this advances the run, once per moment
            while not self.stop.is_set():
                self.stale.wait(1)
                self.stale.clear()
                if self.stop.is_set():
                    return
                try:
                    self.step()
                except Exception as e:
                    if out:
                        out(f"step failed: {type(e).__name__}: {e}")
                self.stop.wait(0.05)    # what arrives meanwhile is taken together in the next pass
        self.spawn(stepper)

    def push(self):
        """Send the hub's refs to the shared remote, if they moved. A failure is recorded, not raised: the run
        goes on locally and the next pass tries again, but nodes see nothing new until it succeeds. Everything
        is the hub's to overwrite except ham/main, which only ever moves forward."""
        if git(self.root, "for-each-ref", "--format=%(refname)", WIP_PREFIX, check=False).strip() \
                and standing.on(self) and any(p.get("hold") for p in self.people().values()):
            with self.ws.lock():
                self.prune_wip(Turn(self))
        refs = git(self.root, "for-each-ref", "--format=%(refname) %(objectname)", STATE, CHAMPION, board.MAIN,
                   "refs/ham/upstream", "refs/heads/ham/draft/", "refs/heads/ham/try/", WIP_PREFIX)
        if refs == self.pushed and not self.mirror_error:
            self.announce()                     # nothing new to push: what is out is what there is
            return
        specs = [f"+{STATE}:{STATE}", f"+{CHAMPION}:{CHAMPION}", "+refs/heads/ham/draft/*:refs/heads/ham/draft/*",
                 "+refs/heads/ham/try/*:refs/heads/ham/try/*"]
        if rev(self.root, board.MAIN):
            specs.append(f"{board.MAIN}:{board.MAIN}")
        push_specs = [*specs, f"+{WIP_PREFIX}*:{WIP_PREFIX}*"]
        team = self.team()
        try:
            git(self.root, "push", "-q", "--prune", team.get("remote") or "origin", *push_specs, timeout=NET)
            self.pushed, error = refs, ""
            self.announce()
        except HamError as e:
            error = str(e)
        team = self.team()                          # that push may have been slow: what a mirror gets is as set now
        if team.get("mirror") and not error:        # GitHub: the run, and every task's work on its own branch
            self.push_mirror(team, specs)
        if error != self.push_error:
            self.ws.event("push_failed" if error else "push_recovered", error=error)
        self.push_error = error

    def push_mirror(self, team, specs):
        """Publish to GitHub, but only where no other run does: ham/state and the mark there are each absent, or one
        this hub published (each commit follows the one before it, so this hub's history holds every one it ever
        pushed). The push carries what was seen there and is refused whole if that moved meanwhile, so of two hubs that
        push to one repository at the same moment, one is refused, and on its next push it finds the other's."""
        mirror, why, app = team["mirror"], "", bool(team.get("github_app"))
        rc, out, err = mirror_state(self.root, mirror, app)
        there = refs_in(out) if rc == 0 else {}
        seen, others = there.get(STATE, ""), foreign(self.root, there)
        if rc:
            why = f"could not read ham/state and {MARK} there: {err[-200:]}"
        elif others:
            names = " and ".join(short(r) for r in others)
            why = (f"another run is mirrored there: its {names} ({there[others[0]][:10]}) is not one this hub published, "
                   "so this hub stopped publishing there and leaves that run's branches alone. Nodes and this hub's "
                   f"own remote are not affected. It goes on publishing there once that {names} is gone (`git push "
                   f"{mirror} --delete {' '.join(short(r) for r in others)}`, if that run is over), or share this run "
                   'without it: remove "mirror" from .hamstercule/team.json')
        if not why and team.get("mirror_code_only"):
            why = self.push_code(mirror, app, there)
        elif not why:                   # ham/state without "+", which would override the lease: the lease forces it
            specs = [f"{STATE}:{STATE}" if s == f"+{STATE}:{STATE}" else s for s in specs]
            try:
                if app:         # only what passed: GitHub runs the project's workflows, with its secrets, on a branch
                    ours = rev(self.root, board.MAIN) or rev(self.root, STATE)
                    specs = [s for s in specs if s.lstrip("+").partition(":")[0] in (STATE, board.MAIN) or
                             s.startswith(f"+{CHAMPION}:") and
                             not githubapp.workflow_edits(self.root, ours, CHAMPION, self.upstream_rev(team))]
                else:
                    self.mirror_tasks()
                    specs = ["+refs/ham/mirror-tries/*:refs/heads/ham/try/*"
                             if s == "+refs/heads/ham/try/*:refs/heads/ham/try/*" else s for s in specs]
                    specs.append("+refs/ham/mirror-tasks/*:refs/heads/ham/tasks/*")
                target, env = githubapp.reach(self.root, mirror, app)
                rc, _, err = git_rc(self.root, "push", "-q", "--atomic", "--prune",
                                    f"--force-with-lease={STATE}:{seen}", target, *specs, env=env, timeout=NET)
                if rc:
                    # Classify the full diagnostic: long remote paths and git's hints can push the lease
                    # rejection outside git()'s last 400 characters.
                    why = ("ham/state there moved while this hub was pushing: another hub publishes there too"
                           if "stale info" in err else f"git push -q --atomic failed: {err[-400:]}")
            except HamError as e:
                why = str(e)
        if why != self.mirror_error:
            self.ws.event("mirror_refused" if why else "mirror_recovered", mirror=mirror, error=why[:600])
        self.mirror_error = why
        if not why:
            try:
                self.pull_request(team)
            except HamError as e:
                self.ws.event("mirror_failed", error=str(e)[:300])

    def push_code(self, mirror, app, there) -> str:
        """The landed code alone: ham/main and the run's mark, in one atomic push; gives what went wrong, if anything.
        No pattern and no --prune, which would delete what is public there already. The mark moves with every push
        that sends code: git leaves out a ref that is up to date, and the server then never checks its lease."""
        try:
            main, own, marked = rev(self.root, board.MAIN), rev(self.root, MARK), there.get(MARK, "")
            if marked and there.get(board.MAIN) == main:
                return ""
            if not own or own == marked:        # else the last one never got there, and goes now
                empty = git(self.root, "hash-object", "-t", "tree", "-w", os.devnull)
                new = git(self.root, "commit-tree", empty, *(["-p", own] if own else []), "-m",
                          f"Hamstercule: a run publishes here ({secrets.token_hex(16)})", env=IDENT)
                git(self.root, "update-ref", MARK, new, own or "0" * len(new))      # only if nobody else moved it
            target, env = githubapp.reach(self.root, mirror, app)
            rc, _, err = git_rc(self.root, "push", "-q", "--atomic", f"--force-with-lease={MARK}:{marked}", target,
                                f"{MARK}:{MARK}", f"{board.MAIN}:{board.MAIN}", env=env, timeout=NET)
        except HamError as e:
            return str(e)
        if not rc:
            return ""
        return (f"{MARK} there moved while this hub was pushing: another hub publishes there too"
                if "stale info" in err else f"git push -q --atomic failed: {err[-400:]}")

    def upstream_rev(self, team):
        """The project's own branch, as last fetched: none for a run that follows none."""
        up = team.get("upstream")
        return (rev(self.root, "refs/ham/upstream") or rev(self.root, f"refs/heads/{up}")) if up else None

    def mirror_tasks(self):
        """Keep submissions locally, but retire a board task's public branches once its landing is upstream.
        Submission commits include reports and are rewritten when they land, so ancestry of the submission
        itself cannot prove completion. Completed answers live on ham/state and need no code merge.
        Open tasks, unknown tasks and rounds keep their branches, as do code tasks not yet upstream.
        A newcomer's change is kept back until the owner lets it through (standing.held_back). A hand-in writes its
        ref before its event, both under the lock: they are read under one hold of it."""
        listed = lambda under: {ref.removeprefix(under): sha for ref, sha in (line.split() for line in git(
            self.root, "for-each-ref", "--format=%(refname) %(objectname)", under).splitlines())}
        upstream = rev(self.root, "refs/ham/upstream")
        with self.ws.lock():
            st = board.load(self.ws)
            items, retired = st["items"], set()
            kept = listed("refs/ham/kept/")
            back = standing.held_back(self, st, kept, self.events.read)
            for tid, item in items.items():
                if item.get("state") != "completed":
                    continue
                if item.get("landed"):
                    if upstream and git_rc(self.root, "merge-base", "--is-ancestor", item["landed"], upstream)[0] == 0:
                        retired.add(tid)
                elif (board.descriptor(self.ws, tid) or {}).get("kind") in board.KINDS.keys() - {"do"}:
                    retired.add(tid)
        for refs, prefix in (({k: v for k, v in kept.items() if k not in back}, "refs/ham/mirror-tasks/"),
                             (listed("refs/heads/ham/try/"), "refs/ham/mirror-tries/")):
            wanted = {}
            for name, sha in refs.items():
                match = re.match(r"^(T[0-9]+)(?:[-.]|$)", name)
                if not match or match[1] not in retired:
                    wanted[prefix + name] = sha
            for ref in git(self.root, "for-each-ref", "--format=%(refname)", prefix).splitlines():
                if ref not in wanted:
                    git(self.root, "update-ref", "-d", ref)
            for ref, sha in wanted.items():
                git(self.root, "update-ref", ref, sha)

    def pull_request(self, team):
        """One pull request on GitHub from ham/main into the project's branch, open for as long as the run is: it
        follows ham/main by itself, so the owner reviews and merges the agents' work where they always do."""
        up, app = team.get("upstream"), bool(team.get("github_app"))
        if not (up and team.get("pull_request", True) and (app or shutil.which("gh"))) or team.get("pr_url"):
            return
        repo = github_repo(git(self.root, "remote", "get-url", team["mirror"], check=False))
        theirs = self.upstream_rev(team)
        if not repo or not theirs or git(self.root, "rev-list", "--count", f"{theirs}..{board.MAIN}", check=False) in ("", "0"):
            return                                  # nothing landed yet: GitHub refuses a pull request with no changes
        title = f"Hamstercule: work the agents of {self.ws.cfg['problem']['name'] or self.root.name} landed"
        body = ("Everything on `ham/main`: the changes Hamstercule's agents made, each checked before it landed. "
                + ("" if app or team.get("mirror_code_only") else
                   "Each task's work is on a branch of its own under `ham/tasks/`. ")
                + "Each commit names its task, or where it came from. This pull request follows `ham/main` by itself. "
                "Merging it is yours to do.")
        if app:
            url = githubapp.pull_request(repo, "ham/main", up, title, body)
        else:
            listed = subprocess.run(["gh", "pr", "list", "--repo", repo, "--head", "ham/main", "--base", up, "--json",
                                     "url", "--jq", ".[0].url"], cwd=self.root, capture_output=True, text=True, timeout=60)
            url = listed.stdout.strip()
            if not url and listed.returncode == 0:
                made = subprocess.run(["gh", "pr", "create", "--repo", repo, "--head", "ham/main", "--base", up, "--title",
                                       title, "--body", body], cwd=self.root, capture_output=True, text=True, timeout=60)
                url = made.stdout.strip().splitlines()[-1] if made.returncode == 0 and made.stdout.strip() else ""
                if not url:
                    self.ws.event("mirror_failed", error=f"could not open the pull request: {(made.stderr or '')[-200:]}")
                    return
        if url:
            with self.ws.lock():
                t = self.team()
                t["pr_url"] = url
                self.save_team(t)

    def _checking_now(self, st) -> bool:
        """Whether board.work (here) or a check (here or in another process) is currently running."""
        return bool(getattr(self, "_board_working", 0)) or bool(st.get("checks"))

    def _upstream_moved(self):
        with self.publishing:
            self.pushed = None
        self.dirty.set()

    def _take_upstream_locked(self, now) -> bool:
        """Apply a deferred upstream commit while the caller holds `self.ws.lock()`. Returns whether ham/main moved."""
        team = self.team() or {}
        up, mirror = team.get("upstream"), team.get("mirror")
        theirs = rev(self.root, "refs/ham/upstream") if up and mirror else None
        if not (up and mirror and theirs):
            self._upstream_deferred = None
            return False
        return self._merge_upstream_locked(up, theirs, now, defer=False)

    def _merge_upstream_locked(self, up, theirs, now, defer) -> bool:
        """Merge fetched commit `theirs` from `up` onto ham/main; caller holds `self.ws.lock()`. When `defer` is True
        and bringing `theirs` in would leave ham/main's tree unchanged while checks run, record it in
        `_upstream_deferred` and leave ham/main where it is. Returns whether ham/main moved."""
        main = rev(self.root, board.MAIN)
        if not main or git_rc(self.root, "merge-base", "--is-ancestor", theirs, main)[0] == 0:
            self._upstream_deferred = None
            return False
        main_tree = git(self.root, "rev-parse", f"{main}^{{tree}}")
        turn = Turn(self)
        st = turn.board
        busy = defer and self._checking_now(st)
        waiting = st.get("upstream_unmerged") or {}
        if waiting.get("commit") == theirs:
            state = (st["items"].get(waiting["item"]) or {}).get("state")
            if state == "completed":
                if busy:
                    self._upstream_deferred = theirs
                    return False
                new = git(self.root, "commit-tree", main_tree, "-p", main, "-p", theirs, "-m",
                          f"{up} brought onto the integration branch (resolved in {waiting['item']})", env=IDENT)
                if git_rc(self.root, "update-ref", board.MAIN, new, main)[0] == 0:
                    st.pop("upstream_unmerged", None)
                    self._upstream_deferred = None
                    self.ws.event("upstream_landed", branch=up, commit=new)
                    turn.save()
                    return True
                self._upstream_deferred = None if defer else theirs
                turn.save()
                return False
            if state in (*board.LIVE, "proposed"):
                self._upstream_deferred = None
                return False
            st.pop("upstream_unmerged", None)
        if git_rc(self.root, "merge-base", "--is-ancestor", main, theirs)[0] == 0 and not \
                git(self.root, "ls-tree", "--name-only", theirs, WS, check=False):    # nothing of its own yet:
            if busy and git(self.root, "rev-parse", f"{theirs}^{{tree}}") == main_tree:
                self._upstream_deferred = theirs
                turn.save()
                return False
            if git_rc(self.root, "update-ref", board.MAIN, theirs, main)[0] == 0:     # just move along
                self._upstream_deferred = None
                self.ws.event("upstream_landed", branch=up, commit=theirs)
                turn.save()
                return True
            self._upstream_deferred = None if defer else theirs
            turn.save()
            return False
        rc, out, _ = git_rc(self.root, "merge-tree", "--write-tree", "--name-only", main, theirs)
        lines = out.splitlines()
        if rc == 0 and lines:
            tree = lines[0]
            if git(self.root, "ls-tree", "--name-only", tree, WS, check=False):      # never the workspace
                idx = self.ws.p("local", "index.upstream")
                env = {"GIT_INDEX_FILE": str(idx), **IDENT}
                git(self.root, "read-tree", tree, env=env)
                git(self.root, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", WS, env=env)
                tree = git(self.root, "write-tree", env=env)
                idx.unlink(missing_ok=True)
            if busy and tree == main_tree:
                self._upstream_deferred = theirs
                turn.save()
                return False
            new = git(self.root, "commit-tree", tree, "-p", main, "-p", theirs, "-m",
                      f"{up} brought onto the integration branch", env=IDENT)
            if git_rc(self.root, "update-ref", board.MAIN, new, main)[0] == 0:
                self._upstream_deferred = None
                self.ws.event("upstream_landed", branch=up, commit=new)
                turn.save()
                return True
            self._upstream_deferred = None if defer else theirs
            turn.save()
            return False
        elif rc == 1:
            names = [ln for ln in lines[1:lines.index("")] if ln] if "" in lines else lines[1:]
            item = board.post(
                self.ws, st, f"Bring {up} onto the integration branch",
                f"Someone pushed to the project's branch `{up}` on GitHub, and it conflicts with what has landed on "
                f"the integration branch since, in {', '.join(names[:12])}.\n\nTheir branch is commit {theirs} "
                f"(`git show {theirs}:<path>` prints a file; `git log {main}..{theirs}` lists what they did). "
                "Your worktree starts from the integration branch. Bring their changes onto it: keep what both "
                "sides meant, and where they disagree say in your report what you chose and why.",
                kind="do", by="hub", now=now)
            st["upstream_unmerged"] = {"commit": theirs, "item": item, "files": names[:12]}
            self._upstream_deferred = None
            self.ws.event("upstream_unmerged", branch=up, task=item, files=names[:12])
        else:
            self._upstream_deferred = None
        turn.save()
        return False

    def track_upstream(self, now=None):
        """Bring the project's own branch onto ham/main when someone pushes to it on GitHub, so every new task starts
        from it. A clean merge lands at once; a conflict becomes a board task, and once that has landed the branch
        is recorded as merged. A commit that brings no file change waits while checks run, so a passed check is not
        thrown away for it, and is taken in as soon as a check finishes or none is running."""
        team, now = self.team() or {}, self.clock() if now is None else now
        up, mirror = team.get("upstream"), team.get("mirror")
        if not (up and mirror) or now - getattr(self, "_upstream_at", 0) < 60:
            return
        self._upstream_at = now
        before = rev(self.root, "refs/ham/upstream")
        try:
            target, env = githubapp.reach(self.root, mirror, team.get("github_app"))
        except HamError:                    # GitHub is away: the next pass asks again
            return
        if git_rc(self.root, "fetch", "-q", "--no-tags", target,
                  f"+refs/heads/{up}:refs/ham/upstream", env=env, timeout=NET)[0]:
            return
        theirs = rev(self.root, "refs/ham/upstream")
        if theirs != before:
            self._upstream_moved()          # prune retired task branches even when ham/main did not move
        if not theirs:
            self._upstream_deferred = None
            return
        with self.ws.lock():
            moved = self._merge_upstream_locked(up, theirs, now, defer=True)
        if moved:
            self._upstream_moved()

    def announce(self):
        """Tell whoever waits which generation is now out: read from what was pushed, not from memory, so nobody
        is told of one before it can be fetched."""
        try:
            g = int(git(self.root, "show", f"{STATE}:{WS}/gen", check=False) or 0)
        except ValueError:
            return
        with self.published:
            if g > self.published_gen:
                self.published_gen = g
                self.published.notify_all()

    def advance(self, now):
        """Let the round and the board each go as far as they can without running anything slow."""
        def round_step():
            if self.ws.state()["status"] == "running":
                engine.step(self.ws, now=now, gates=False)    # never the evaluator: that is work()

        def board_step():
            with self.ws.lock():
                st = board.load(self.ws)
                standing.hold_tasks(self, st, now)
                board.follow_jobs(self, st)
                board.reviews(self, st, now)
                board.step(self.ws, st, now)
                try:        # before anything a triage made is saved, and so could be handed out
                    standing.trace(self, st)
                finally:    # an error there is told below, and costs the board nothing of its step
                    board.save(self.ws, st)

        def notes_step():       # a sweep: a newcomer is trusted by a vouch, an invite by login, or the rule turned off
            standing.let_in(self, now)
            standing.announce(self, now)
        # The notes first: a task the board opens in this pass picks its context from them.
        for name, step in (("rounds", round_step), ("notes", notes_step), ("board", board_step)):
            try:
                step()
            except Exception as e:              # recorded, and the hub goes on answering: a person can see it
                if str(e) != self.step_error:
                    self.ws.event("step_failed", flow=name, error=f"{type(e).__name__}: {e}"[:400])
                self.step_error = str(e)

    def work(self, now=None) -> bool:
        """The hub's own slow work: merging, checking and landing board tasks. One caller at a time; a second
        one returns at once, so a check is never run twice."""
        if not self.busy.acquire(blocking=False):
            return False
        try:
            now = self.clock() if now is None else now
            scored = self.score(now)
            return board.work(self, now) or self.plan_checks() or scored
        finally:
            self.busy.release()

    def score(self, now) -> bool:
        """Score the candidates of finished drafts, which can take minutes. Returns whether scoring was tried. When
        the machinery gave no verdict, the candidates stay unscored and are tried again after a wait that doubles;
        until then the board's work goes on without them."""
        due = bool(self.ws.state().get("gates_due"))
        if due and now < self.score_at:
            return False
        try:
            if due:
                engine.step(self.ws, now=now)
        except gate.NoVerdict as e:
            wait, why = self.score_wait, str(e)
            self.score_at, self.score_wait = now + wait, min(2 * wait, SCORE_WAIT[1])
            reason = re.sub(r"\b\d+\b", "#", why)     # the same reason with another count of minutes is not new
            if reason not in self.score_told:
                self.score_told.add(reason)
                self.ws.event("score_infra", why=why[:900], wait=wait)
        else:
            self.score_at, self.score_wait, self.score_told = 0, SCORE_WAIT[0], set()
        return due

    # ---- compute -----------------------------------------------------------
    @property
    def compute(self):
        if getattr(self, "_compute", None) is None:
            from . import compute
            self._compute = compute.Broker(self.ws, clock=lambda: self.clock(),
                                           refuse=lambda by: standing.no_compute(self, by))
        return self._compute

    def on_compute(self, node, api, raw) -> tuple:
        """The compute API (compute.py): executors beat and send logs; members submit jobs with an optional
        task lease, and cancel their own jobs. Answers (HTTP status, body)."""
        from . import compute
        tasks = board.load(self.ws)["tasks"]
        leases = {t: r.get("lease") for t, r in tasks.items() if r.get("state") == "leased"}
        m = re.fullmatch(r"/v1/compute/jobs/(J[0-9a-f]{12})/(log|cancel|fetch)", api)
        if api == "/v1/compute/beat" or m and m.group(2) == "log":
            name = self.compute.executor_of(node)
            if name is None:
                return 403, {"error": f"{node} is not an executor in this hub's cluster.toml"}
            if m:
                return (200, {"ok": True}) if self.compute.append_log(name, m.group(1), raw) else                     (404, {"error": "not a job of this executor"})
            body = json.loads(raw or b"{}")
            reply = self.compute.beat(name, body if isinstance(body, dict) else {},
                                      body.get("finished") if isinstance(body, dict) else (), leases)
            data = compute.inventory(self.ws)["executors"][name].get("data")
            reply["start"] = [{**j, "data": data} for j in reply["start"]]
            follow = getattr(self, "follow", None)  # the run that develops Hamstercule: executors run our code
            if follow is not None and follow.offer:
                reply["code"] = {"commit": follow.offer}
            return 200, reply
        if api == "/v1/compute/code":           # that code, as a git bundle, for an executor to move to
            follow = getattr(self, "follow", None)
            if self.compute.executor_of(node) is None:
                return 403, {"error": f"{node} is not an executor in this hub's cluster.toml"}
            if follow is None or not follow.offer:
                return 404, {"error": "this hub gives no code to executors"}
            return 200, follow.bundle(), "application/octet-stream"
        if m and m.group(2) == "fetch":
            return self.fetch_job(tasks, node, m.group(1), json.loads(raw or b"{}"))
        if m:
            return 200, {"ok": self.compute.cancel(m.group(1), node, f"canceled by {node}")}
        if api != "/v1/compute/jobs":
            return 404, {"error": "not found"}
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            return 400, {"error": "a job is a JSON object"}
        tid, lease = str(body.get("task") or ""), str(body.get("lease") or "")
        rec = tasks.get(tid) or {}
        if (tid or lease) and (rec.get("state") != "leased" or rec.get("node") != node or rec.get("lease") != lease):
            return 403, {"error": f"{node} holds no lease {lease or '?'} on {tid or '?'}: a job runs for a task it "
                                  "holds"}
        if not library.blob_path(self.ws, str(body.get("tar"))).is_file():
            return 400, {"error": "tar: upload the job's files first (POST /v1/blob)"}
        role = rec.get("role")
        priority = ("verify" if role in ("verifier", "board_reviewer") else
                    "train" if role in ("worker", "prover") else "speculative")
        try:
            job = self.compute.submit(node, body, priority, tid or None, lease or None)
        except compute.HostDown as e:   # recorded on the task, so whoever reads its answer knows why it has no numbers
            if tid:
                self.refused_compute(tid, node, str(e))
            raise
        return 200, {"ok": True, "job": job["id"]}

    def fetch_job(self, tasks, node, jid, body) -> tuple:
        """A finished job's outputs, for a node that holds a lease on the job's task now (`ham compute fetch JOB`):
        the holder that sent it, or any later one, as the takeover note says. A job of another task is refused.
        Answers the outputs the hub still has, {path: blob}; the node fetches the blobs."""
        body = body if isinstance(body, dict) else {}
        tid, lease = str(body.get("task") or ""), str(body.get("lease") or "")
        rec = tasks.get(tid) or {}
        if not tid or rec.get("state") != "leased" or rec.get("node") != node or rec.get("lease") != lease:
            return 403, {"error": f"{node} holds no lease {lease or '?'} on {tid or '?'}: a job's outputs are "
                                  "fetched for a task the node holds"}
        job = self.compute.get(jid)
        if job is None:
            return 404, {"error": f"no such job {jid}: the hub keeps only its latest finished jobs"}
        if job.get("task") != tid:
            return 403, {"error": f"{jid} is not a job of {tid}: only a holder of the task a job ran for fetches "
                                  "its outputs"}
        if job["state"] != "done" or job.get("exit") != 0:
            return 409, {"error": f"{jid} is {job['state']}" + (f" (exit {job.get('exit')})" if job.get("exit")
                                                               is not None else "") + ": only a job that ended with "
                                  "exit 0 is reused this way; `ham compute wait` follows one that runs"}
        kept = next((j for j in self.compute.kept(tid) if j["id"] == jid), None)
        if kept is None:
            return 410, {"error": f"{jid} ended with exit 0, but the hub no longer has its outputs"
                                  + ("" if job.get("outputs") else " (it brought none back)")}
        self.ws.event("compute_fetched", job=jid, task=tid, node=node, by=job.get("by"),
                      reused=job.get("lease") != lease)
        return 200, {"ok": True, "job": jid, "cmd": job.get("cmd"), "ended": job.get("ended"),
                     "outputs": kept["outputs"], "missing": sorted(set(job["outputs"]) - set(kept["outputs"]))}

    def refused_compute(self, tid, node, why):
        """A task's compute job refused because the executor it names is down: said on the task's thread (once
        per executor and hour) and in the events, so an answer handed in without the numbers is seen as such."""
        item = tid.split(".")[0]
        host = why.split(" ", 1)[0]
        now = self.clock()
        self.ws.event("compute_refused", task=tid, node=node, host=host, error=why[:300])
        try:
            thread = messages.read(self.ws, item)
        except ValueError:
            return
        text = f"{node} could not run a compute job for {tid}: {why}"
        if any(m.get("from") == "hub" and m.get("kind") == "compute_refused"
               and str(m.get("text", "")).startswith(f"{node} could not run a compute job for {tid}: {host} ")
               and now - (m.get("t") or 0) < 3600 for m in thread[-20:]):
            return
        messages.append(self.ws, item, "hub", "compute_refused", text, now)

    def ready_to_score(self):
        """Before a round's candidates are scored in GitHub Actions: NoVerdict when one of the run's evaluators cannot
        go there, or when the champion does not score there as it did."""
        from . import actions
        if (self.team() or {}).get("check_on") == "github":
            why = actions.unmovable(self.ws) or actions.champion_differs(self)
            if why:
                raise gate.NoVerdict(why)

    def offload_eval(self, cmd, artifact, private=False, root=None) -> dict | None:
        """Score a candidate on the cluster when [eval] compute asks for it and there are executors: the
        project's tracked files and the artifact go as the job's files. Else in GitHub Actions when the checks run
        there (actions.score). None: score it here, as always. A job the machinery lost raises NoVerdict, and so does
        a folder that cannot be sent whole; one its executor timed out is a result, as a candidate can hang. A
        `private` command, which reads what only the hub may hold, goes nowhere: None, or NoVerdict when the checks
        run on GitHub and the owner has not let it run here (`private_on_hub`). `root`: score that scratch checkout
        instead of the hub's working tree (repo-commit ablation)."""
        from . import actions, compute
        if private:
            if (self.team() or {}).get("check_on") == "github" and self.ws.cfg["eval"].get("private_on_hub") is not True:
                raise gate.NoVerdict(actions.unmovable(self.ws) or actions.private_refused([("", cmd)]))
            return None
        e = self.ws.cfg["eval"]
        spec = {"compute": e.get("compute") or "", "vram_gb": float(e.get("vram_gb") or 0), "timeout": int(e["timeout"])}
        where = board.place(self, spec)
        src = self.root if root is None else Path(root)
        other_root = root is not None and src.resolve() != self.root.resolve()
        if where == "github":
            if other_root:
                raise gate.NoVerdict("repo-commit ablation cannot run in GitHub Actions: it evaluates a scratch worktree")
            return actions.score_eval(self, cmd, artifact)
        if where != "cluster":
            return None
        ls_args = ("ls-files", "-z", "--cached", "--others") if other_root else ("ls-files", "-z")
        files = list(dict.fromkeys(f for f in git(src, *ls_args).split("\0") if f and not f.startswith(WS + "/")))
        t0, at = time.time(), src / artifact
        folder = at.is_dir() or at.is_symlink()         # a link is refused below, whatever it leads to
        try:
            if folder:
                src_ws = types.SimpleNamespace(root=src) if other_root else self.ws
                whole = actions._artifact_files(src_ws, artifact)
                whole += [d.relative_to(src).as_posix() for d in (at, *at.rglob("*")) if d.is_dir()]
                tar = compute.tar_files(src, [f for f in files if not f.startswith(artifact + "/")], whole)
            else:
                extra = [artifact] if artifact and artifact not in files and (at.is_file() or at.is_symlink()) else []
                tar = compute.tar_files(src, [*files, *extra])
            # the variable is set in the command, as in GitHub Actions: a job carries no environment of its own
            got = board.run_remote(self, spec, tar, f"export HAM_ARTIFACT={shlex.quote(artifact)}; {cmd}", "eval")
        except OSError as e:
            if not folder:
                raise
            raise gate.NoVerdict(f"the artifact {artifact} could not be sent whole to the cluster: {e}") from e
        # no exit code and no time-out: the job ended before the evaluator did (its files did not fit there, say)
        if not got.get("timed_out") and (board.infra(got) or folder and got.get("exit") is None):
            raise gate.NoVerdict(str(got.get("error") or "") or str(got.get("tail") or "").rstrip().rsplit("\n", 1)[-1])
        return {**got, "seconds": round(time.time() - t0, 1)}

    def plan_checks(self) -> bool:
        """Try the checks an R&D loop's blueprint proposed (`checks[]`), once the track's first build has landed,
        on ham/main, and register those that pass in [board.checks]. One that fails is left out, and said."""
        st = board.load(self.ws)
        want = (st.get("loop") or {}).get("pending_checks")
        if not want:
            return False
        main, got = rev(self.root, board.MAIN), {}
        for name, cmd in want.items():
            cfg = {k: dict(v) for k, v in self.ws.cfg.items()}
            cfg["board"]["checks"] = {name: cmd}
            with board.under_way(self, name):   # nothing else is checked meanwhile: the board says why
                got[name] = board.run_check(types.SimpleNamespace(root=self.root, ws=types.SimpleNamespace(cfg=cfg),
                                                                  team=self.team, stop=self.stop), name, main)
            if board.infra(got[name]):          # GitHub could not run it: no answer yet, asked again next time
                got.pop(name)
        if not got:
            return False
        with self.ws.lock():
            st = board.load(self.ws)
            for name, res in got.items():
                if res.get("ok") and register_check(self.ws, name, want[name]):
                    self.ws.event("check_registered", check=name, cmd=want[name])
                else:
                    self.ws.event("check_not_registered", check=name, cmd=want[name],
                                  tail=str(res.get("tail") or "")[-400:])
            pending = st.get("loop", {}).get("pending_checks", {})
            for name in got:
                if pending.get(name) == want[name]:
                    pending.pop(name)
            if not pending:
                st.get("loop", {}).pop("pending_checks", None)
            board.save(self.ws, st)
        return True

    def serve_alone(self):
        """Claim this workspace for one serving process. Checks, landings and generation numbers are counted
        in the process that serves: two of them would run a check twice and publish two states under one number."""
        self.serving = open(self.ws.p("local", "serving.lock"), "w")
        try:
            fcntl.flock(self.serving, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.serving.close()
            self.serving = None
            raise HamError("this workspace is already being served by another `ham hub serve`")
        board.forget_checks(self.ws)            # the hub before this one may have been killed in the middle of one
        window = self.ws.cfg["autonomy"]["review_online_window_seconds"]
        if board.opted(self.ws, "review_gate") and self.clock() - max(self.seen().values(), default=0) > window:
            with self.ws.lock():                # it was off so long that no node is online
                st = board.load(self.ws)
                if board.wait_anew(st):
                    board.save(self.ws, st)

    def served_elsewhere(self) -> bool:
        if self.serving:
            return False
        try:
            with open(self.ws.p("local", "serving.lock"), "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True

    # ---- the cycle ---------------------------------------------------------
    def handle(self, envelopes=(), now=None, push=True) -> list:
        """Apply envelopes, advance every workflow, grant leases, publish. The one way anything changes. The
        network is never touched while the workspace lock is held."""
        now = self.clock() if now is None else now
        envelopes = [well_formed(e) for e in envelopes]
        if not envelopes and self.served_elsewhere():   # a command beside a serving hub has changed the files;
            return []                                   # the hub that serves steps, checks and publishes, once
        if envelopes and self.deferred:                 # a serving hub: answer, and let the stepper do the rest
            return self.answer(envelopes, now)
        if self.deferred:                               # the clock's pass on a serving hub: through step(), the
            return self.tick(now)                       # stepper's own path, never beside it
        replies = {}
        self.preinspect(envelopes)              # bring in submitted commits first, outside the lock
        with self.ws.lock():
            turn = Turn(self)
            self.expire(turn, now)
            for i, env in enumerate(envelopes):
                if env.get("type") != "want":
                    replies[i] = self.apply_safe(turn, env, now)
            turn.save()
        self.advance(now)
        for _ in range(8):                      # what work() settles can open the next task at once
            if not (self.inline and self.work(now)):
                break
            self.advance(now)
        with self.ws.lock():
            turn = Turn(self)
            for i, env in enumerate(envelopes):
                if env.get("type") == "want":
                    replies[i] = self.apply_safe(turn, env, now)
            changed = self.settle(turn)
        with self.publishing:                   # after the lock: commit_state takes the publish lock first, as the
            self.commit_state(turn)             # publisher does, and then the workspace lock for its reads
            if push:
                self.push()
        for i, env in enumerate(envelopes):     # a node given a task waits until this generation is published
            if env.get("type") == "want" and replies[i].get("ok") and replies[i].get("leases"):
                replies[i]["gen"] = self.gen
        if changed:                             # wake waiters only when something they can see changed: a request
            with self.changed:                  # that granted nothing must not set every idle node asking again
                self.version += 1
                self.changed.notify_all()
        return [replies[i] for i in range(len(envelopes))]

    def answer(self, envelopes, now) -> list:
        """A request to a serving hub: apply it, grant what is open, save, and leave advancing the run (the
        board's and the round's steps, the next generation, publishing) to the stepper thread, which does it once
        for every request that arrived since its last pass. With many agents this is the difference between one
        state pass per request and one per moment."""
        self.preinspect(envelopes)                      # bring in submitted commits first, outside the lock
        with self.ws.lock():
            turn = Turn(self)
            self.expire(turn, now)
            replies = [self.apply_safe(turn, env, now) for env in envelopes]
            turn.save()
            pending = self.gen + 1                      # the next generation the stepper publishes has these in it
        for env, reply in zip(envelopes, replies):      # only a lease is waited for: a reply with none would hold
            if env.get("type") == "want" and reply.get("ok") and reply.get("leases"):   # a node up for a generation
                reply["gen"] = pending                  # that, with nothing changed, may never come
        self.stale.set()
        return replies

    def tick(self, now) -> list:
        """handle([]) on a serving hub: let leases run out, then advance through step(), which the stepper thread
        uses too, so the two never advance and settle the run side by side."""
        with self.ws.lock():
            turn = Turn(self)
            self.expire(turn, now)
            turn.save()
        self.step(now)
        for _ in range(8):                      # what work() settles can open the next task at once
            if not (self.inline and self.work(now)):
                break
            self.step(now)
        return []

    def step(self, now=None) -> bool:
        """The stepper's pass: advance the run, settle it into a generation, and tell the publisher and anyone
        waiting. Returns whether anything visible changed. One pass at a time, whoever calls it."""
        now = self.clock() if now is None else now
        with self.stepping:
            self.advance(now)
            with self.ws.lock():
                turn = Turn(self)
                changed = self.settle(turn)
        if changed:
            self.dirty.set()
            with self.changed:
                self.version += 1
                self.changed.notify_all()
        return changed

    def snapshot(self):
        """The run as waiting agents see it, built once per change and shared by all of them: a read, never
        saved."""
        with self.changed:
            version = self.version
        hit = self._snap
        if hit and hit[0] == version:
            return hit[1]
        turn = Turn(self)                   # without the lock: each file is replaced whole, and what a waiter is
        with self._snap_guard:              # told here is checked again when it asks for the task
            if self._snap is None or self._snap[0] < version:      # a slow reader never puts back an older one
                self._snap = (version, turn)
        return turn

    def cycle(self, now=None, push=True) -> dict:
        """One pass with nothing to apply: expire leases, advance, publish. What the clock does to a run."""
        try:
            self.track_upstream(now)
        except HamError as e:
            self.ws.event("mirror_failed", error=f"following the project's branch: {e}"[:300])
        self.notice_checkout()
        self.handle([], now, push)
        if time.monotonic() - getattr(self, "_collected", -1e9) > 3600:     # uploads nothing uses, hourly
            self._collected = time.monotonic()
            with self.ws.lock():
                library.collect(self.ws, self.clock() if now is None else now)
        turn = Turn(self)
        waiting = [{"id": t, "role": r["role"], "state": r["state"], "node": r.get("node")}
                   for t, r in sorted(turn.tasks.items()) if r["state"] in ("open", "leased")]
        return engine.view(self.ws, self.ws.state(), waiting=waiting)


    def notice_checkout(self):
        """Edits in the hub's own checkout that nobody committed reach no agent: every task starts from ham/main,
        which follows the project's commits only, so an owner who edits a README here and stops there has told
        nobody. Said once for each set of such files, in the hub's log and its events; nothing is touched."""
        out = git(self.root, "diff", "--name-only", "HEAD", "--", ".", f":!{WS}", ":!.ham-node", check=False)
        files = sorted({ln.strip() for ln in (out or "").splitlines() if ln.strip()})
        if files and files != getattr(self, "_dirty_seen", None):
            self.ws.event("checkout_dirty", files=files[:20])
        self._dirty_seen = files


def task_branch(ws, rec, tid, attempt) -> str:
    """The branch one hand-in is kept on, and published to the mirror as `ham/tasks/<it>`: one branch for each
    task. A board task's is its id and title (`T012-add-a-login-page`), a round's its task id; another attempt at
    the same task ends in `.2`, `.3`. The commit on it says whose agent made it."""
    name = tid
    if "item" in rec:
        title = (board.descriptor(ws, rec["item"]) or {}).get("title") or ""
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-")
        part = tid.partition(".")[2]
        name = rec["item"] + (f"-{slug}" if slug else "") + (f"-{part}" if part not in ("", "do") else "")
    return name + (f".{attempt}" if attempt > 1 else "")


def github_repo(url) -> str | None:
    """owner/name of a GitHub remote, from its https or ssh address."""
    m = re.match(r"(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$",
                 str(url).strip())
    return m.group(1) if m else None


CODE = "code.git"        # the run's repository as the hub serves it, under .hamstercule/local/git/
GUARD = """#!/bin/sh
# Members push only their own submissions: refs/heads/ham/sub/<their agent id>/...  The hub itself pushes here
# from its own machine (no REMOTE_USER) and may push anything.
[ -z "$REMOTE_USER" ] && exit 0
while read old new ref; do
  case "$ref" in
    refs/heads/ham/sub/"$REMOTE_USER"/*) ;;
    *) echo "refused: $REMOTE_USER may push only under refs/heads/ham/sub/$REMOTE_USER/" >&2; exit 1 ;;
  esac
done
"""


def serve_code(ws) -> str:
    """Make the repository the hub serves members over HTTP, next to its API: they need no access to any other
    remote. Returns the git remote name the hub publishes to."""
    bare = ws.p("local", "git", CODE)
    if not (bare / "HEAD").exists():
        private_dir(ws.p("local"))
        bare.parent.mkdir(parents=True, exist_ok=True)
        git(ws.root, "init", "-q", "--bare", str(bare))
        for k, v in (("http.receivepack", "true"), ("receive.denyDeletes", "false"), ("core.sharedRepository", "false")):
            git(bare, "config", k, v)
        git(bare, "symbolic-ref", "HEAD", "refs/heads/ham/main")
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(GUARD)
    os.chmod(hook, 0o755)
    git(ws.root, "remote", "remove", "ham-code", check=False)
    git(ws.root, "remote", "add", "ham-code", str(bare))
    return "ham-code"


MARK = "refs/ham/run"    # on a mirror that gets the code alone: the sign, in place of ham/state, that a run publishes there


def mirror_state(root, mirror, app=False):
    """What says on the mirror whose it is, ham/state and the mark, and its ham/main: `git ls-remote`'s answer (read it
    with `refs_in`), empty when there is none of them."""
    try:
        target, env = githubapp.reach(root, mirror, app)
    except HamError as e:
        return 1, "", str(e)
    return git_rc(root, "ls-remote", target, STATE, MARK, board.MAIN, env=env, timeout=NET)


def refs_in(out) -> dict:
    """{ref: commit} of what `git ls-remote` printed. It matches the ends of names, so a name is looked up whole."""
    return {ref: sha for sha, ref in (ln.split(None, 1) for ln in out.splitlines() if ln.strip())}


def short(ref) -> str:
    return ref.removeprefix("refs/heads/")


def foreign(root, there) -> list:
    """Which of ham/state and the mark on a mirror another run published: those this hub's own do not descend from."""
    return [ref for ref in (STATE, MARK) if there.get(ref) and
            (not rev(root, ref) or git_rc(root, "merge-base", "--is-ancestor", there[ref], ref)[0])]


def mirror_free(root, mirror, app=False, own=False):
    """Refuse to mirror a run where another run already is. Two hubs mirroring to one repository overwrite each
    other there: ham/state and ham/champion are force-pushed, their agents' and drafts' branches pruned, and the
    second one's ham/main is refused once the two have landed different work. A run's ham/state is the sign, or its
    mark where it publishes the code alone. With `own`, what this very run published there is no reason to refuse."""
    rc, out, err = mirror_state(root, mirror, app)
    if rc:
        raise HamError(f"could not reach {mirror} to check that no other run is mirrored there: {err[-300:]}. Fix "
                       "access to it, or share the run without it: `ham hub init --no-mirror`")
    there = refs_in(out)
    found = foreign(root, there) if own else [ref for ref in (STATE, MARK) if there.get(ref)]
    if found:
        url = git(root, "remote", "get-url", mirror, check=False) or mirror
        what = " and ".join(f"its {'branch' if ref == STATE else 'mark'} {short(ref)}" for ref in found)
        gone = " ".join(short(ref) for ref in (*found, board.MAIN) if ref in there)
        raise HamError(
            f"{url} already has a Hamstercule run: {what} is there (last published "
            f"{there[found[0]][:10]}). A second hub mirroring to it would overwrite that run's branches. To work on "
            "that run, join it: ask its owner for the join line. If that run is over and this one replaces it, "
            f"delete it there first (`git push {mirror} --delete {gone}`, and its ham/champion, "
            "ham/tasks/, ham/draft/ and ham/try/ branches if nobody needs them), then run this again. Or share "
            "this run without mirroring it there: `ham hub init --no-mirror`.")


def same_repository(root, one, other) -> bool:
    """Do two of a remote's name, `owner/name` and an address stand for one repository? Each is compared as it is
    written and as git's `insteadOf` settings turn it."""
    def places(where):
        url = git(root, "config", "--get", f"remote.{where}.url", check=False) or where
        if on_github(root, url):
            url = f"https://github.com/{url}.git"
        for u in (url, git(root, "ls-remote", "--get-url", url, check=False) or url):
            hit = re.match(r"(?:[a-z+]+://)?(?:[^@/]+@)?(?:ssh\.|www\.)?github\.com(?::\d+)?[:/]+([^/]+/[^/]+?)(?:\.git)?/*$",
                           u, re.I)             # more spellings than github_repo reads
            path = os.path.join(root, u.removeprefix("file://"))
            path = next((p for p in (path, path.rstrip("/") + ".git") if os.path.exists(p)), None)
            yield (f"github.com/{hit[1]}".lower() if hit else os.path.realpath(path).removesuffix("/.git") if path else
                   u.rstrip("/"))
    return bool(set(places(one)) & set(places(other)))


def on_github(root, target) -> bool:
    """Is it `owner/name`, and not a path that is there?"""
    return bool(re.fullmatch(r"[\w.-]+/[\w.-]+", target)) and not os.path.exists(os.path.join(root, target))


def code_policy(ws) -> dict:
    """The run's unpublished policy (local/policy.json): `min_code_commit`, the code floor of `ham hub require-code`."""
    got = ws.read_json(ws.p("local", "policy.json"), {})
    return got if isinstance(got, dict) else {}


def set_code_floor(ws, value) -> str | None:
    """`ham hub require-code <sha|hub|off>`: keep the floor in local/policy.json and give it. A sha (or any name
    of a commit) is resolved in the run's clone to the full commit; one that is not there is refused."""
    value = (value or "").strip()
    if value == "off":
        floor = None
    elif value == "hub":
        floor = "hub"
    else:
        rc, out, _ = git_rc(ws.root, "rev-parse", "--verify", "--quiet", f"{value}^{{commit}}")
        floor = out.strip().lower() if rc == 0 else ""
        if not CODE_SHA.fullmatch(floor):
            raise HamError(f"no commit {value!r} in the run's clone ({ws.root}): fetch it there first, or give "
                           "`hub` (the hub's own code) or `off`")
    ws.write_json(ws.p("local", "policy.json"), {**code_policy(ws), "min_code_commit": floor})    # the hub reads
                                                                                                    # it per want
    return floor


def set_mirror(root, target, create=False, out=print) -> str | None:
    """`ham hub mirror`: publish a run that is already shared to a repository on GitHub too (or stop, with
    `off`). `target` is a git remote of the hub's clone, `owner/name` on GitHub, or a URL; a repository that is not
    there is made, private, with `create`. From then on every push of the hub goes there as well: ham/main, the
    workspace on ham/state, and each task's work on its own branch under ham/tasks/. Two more words are settings, kept
    in team.json as `mirror_code_only` whatever the mirror is, also through `off`: after `code-only` a mirror gets
    ham/main and the run's mark, and nothing else; `everything` goes back. Returns the remote's name."""
    hub = Hub(root)
    if hub.team() is None:
        raise HamError("share the run first: `ham hub init`")
    if target == "code-only":
        return code_only(hub, out)
    if target == "everything":
        return everything(hub, out)
    team = hub.team()
    private = bool(team.get("mirror_code_only"))
    if target == "off":
        with hub.ws.lock():
            team = hub.team()
            was = team.pop("mirror", None)
            team.pop("github_app", None)
            hub.save_team(team)
        out((f"no longer publishing to {was}" if was else "this run had no mirror")
            + (". The code-only setting stays: a mirror set later gets the landed code alone (`ham hub mirror everything` "
               "ends that)" if private else ""))
        return None
    if private and same_repository(root, team.get("remote") or "origin", target):
        raise HamError(f"{scrub_url(target)} is this run's own remote ({team.get('remote') or 'origin'}): its nodes read the notes and "
                       "reports there, on ham/state, so it cannot have the code alone, as this run is set to publish. "
                       "Nothing was changed. Mirror to another repository, or publish everything: `ham hub mirror "
                       "everything` first")
    mirror = target
    if not git(root, "remote", "get-url", target, check=False):
        named = on_github(root, target)
        repo = target if named else github_repo(target)        # anything else is an address or a path, as git takes it
        url = f"https://github.com/{target}.git" if named else target
        if repo and shutil.which("gh") and not githubapp.installed(repo):
            there = subprocess.run(["gh", "repo", "view", repo, "--json", "name"], capture_output=True, text=True,
                                   timeout=60).returncode == 0
            if not there and not create:
                raise HamError(f"{repo} is not on GitHub, or this machine's `gh` cannot see it: add --create to make "
                               "it (a private repository)")
            if not there:
                made = subprocess.run(["gh", "repo", "create", repo, "--private"], capture_output=True, text=True,
                                      timeout=60)
                if made.returncode:
                    raise HamError(f"could not make {repo}: {(made.stderr or made.stdout).strip()[-300:]}")
                out(f"made {repo} on GitHub (private)")
            if url.startswith("https://github.com/"):       # this clone pushes there with gh's own login
                # A second run finds two values here, which plain `git config` refuses to overwrite.
                git(root, "config", "--unset-all", "credential.https://github.com.helper", check=False)
                git(root, "config", "credential.https://github.com.helper", "")
                git(root, "config", "--add", "credential.https://github.com.helper", "!gh auth git-credential")
        mirror = "github"
        if private and team.get("remote") == mirror:        # the run's own remote, where all of ham/state goes: not to
            mirror = "github-mirror"                        # be pointed at the mirror
        git(root, "remote", "remove", mirror, check=False)
        git(root, "remote", "add", mirror, url)
    app = githubapp.installed(githubapp.remote_repo(root, mirror))
    mirror_free(root, mirror, app, own=True)        # out of reach, or another run's: said, with what to do
    reached, env = githubapp.reach(root, mirror, app)
    if not private and not git(root, "ls-remote", "--heads", reached, env=env, timeout=NET):
        git(root, "push", "-q", reached, f"{board.MAIN}:{board.MAIN}", env=env, timeout=NET)    # an empty repository:
    up = git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)     # ham/main first, so it is what GitHub shows
    with hub.ws.lock():
        team = hub.team()
        team["mirror"] = mirror
        team.pop("github_app", None)
        if app:
            team["github_app"] = True
        if up and up != "HEAD" and not up.startswith("ham/") and git(root, "ls-remote", "--heads", reached, up,
                                                                      env=env, timeout=NET):
            team["upstream"] = up
        hub.save_team(team)
    hub.push()
    if hub.mirror_error or hub.push_error:
        raise HamError(f"the mirror is set, but the first push to it failed: {hub.mirror_error or hub.push_error}")
    out(f"publishing to {scrub_url(git(root, 'remote', 'get-url', mirror))}"
        + (f" as the GitHub App {githubapp.load()['slug']}" if app else "")
        + (f": the landed code alone, on ham/main, with the run's mark {MARK} (`ham hub mirror everything` ends that)."
           if private else ": ham/main and ham/state (work that has not landed stays here)." if app else
           ": ham/main, ham/state, and each task's work on its own branch under ham/tasks/.")
        + " A hub that is serving picks this up with its next change."
        + ("" if private else " `ham hub mirror code-only` publishes only the code."))
    if private:
        already_public(hub, out)
    return mirror


def code_only(hub, out) -> str | None:
    """`ham hub mirror code-only`: from now on a mirror gets the landed code alone. Kept also with no mirror yet."""
    root = hub.root
    with hub.ws.lock():
        team = hub.team()
        mirror, remote = team.get("mirror"), team.get("remote") or "origin"
        served = ("Nothing was changed. A run whose code the hub serves itself (`ham hub init` without `--remote`) is what "
                  "keeps them private")
        if mirror and same_repository(root, remote, mirror):
            raise HamError(f"this run's own remote ({remote}) and its mirror are one repository, and the run's nodes read "
                           f"the notes and reports there, on ham/state: they cannot be kept off it. {served}")
        if not mirror and not team.get("serves_code"):
            raise HamError(f"this run has no mirror, and its own remote ({remote}) carries the notes and reports to its "
                           f"nodes, on ham/state: this setting would not hide them there. {served}. If that remote is "
                           'private and you will mirror the run to another repository, put "mirror_code_only": true in '
                           ".hamstercule/team.json first, then `ham hub mirror <repo>`")
        team["mirror_code_only"] = True
        hub.save_team(team)
    if mirror:
        hub.push()
        if hub.mirror_error:            # perhaps this run's serving hub moved the mark at the same moment
            hub.push()
        if hub.mirror_error or hub.push_error:
            raise HamError("the setting is saved, so nothing but code goes to the mirror from now on, but the push to it "
                           f"failed: {hub.mirror_error or hub.push_error}")
        out(f"from now on {mirror} gets the landed code alone: ham/main, and the run's mark {MARK}. Notes, reports and the "
            "board stay on the hub.")
        already_public(hub, out)
    else:
        out("saved: this run has no mirror now, and one set later (`ham hub mirror <repo>`) gets the landed code alone, on "
            f"ham/main, with the run's mark {MARK}.")
    out("Still to be seen there: task titles and node names, in the commit messages on ham/main.")
    if team.get("check_on") == "github":
        out("Checks run on GitHub, so each change is pushed there to be checked before it passes, also one that then fails "
            "(`ham hub checks hub` runs them here).")
    if git(root, "log", "-1", "--format=%H", board.MAIN, "--", WS, check=False):
        out(f"The project's own history on ham/main has commits with files under {WS}/: this setting cannot hide those.")
    out("A hub that was started before this version of Hamstercule must be restarted now: until then it goes on publishing "
        "everything.")
    return mirror


def everything(hub, out) -> str | None:
    """`ham hub mirror everything`: the end of `code-only`."""
    with hub.ws.lock():
        team = hub.team()
        team.pop("mirror_code_only", None)
        hub.save_team(team)
    mirror = team.get("mirror")
    all_of_it = "everything written since the start of the run, also while it was private"
    if not mirror:
        out(f"the code-only setting is off. This run has no mirror now; one set later gets {all_of_it}.")
        return None
    hub.push()
    if hub.mirror_error or hub.push_error:
        raise HamError(f"the code-only setting is off, but the push to {mirror} failed: {hub.mirror_error or hub.push_error}. "
                       f"The next one that succeeds publishes {all_of_it}; to stop that: `ham hub mirror code-only`")
    out(f"publishing everything to {mirror}: {all_of_it}, is now public to whoever can read that repository. "
        "`ham hub mirror code-only` publishes only the code from then on, and takes nothing back.")
    return mirror


def already_public(hub, out):
    """After a push of the code alone: make sure the mirror shows the run's mark, then say which of a run's branches
    are there from before, and how to delete them. Deletes nothing."""
    team = hub.team()
    mirror = team["mirror"]
    target, env = githubapp.reach(hub.root, mirror, team.get("github_app"))
    there = refs_in(git(hub.root, "ls-remote", target, MARK, "refs/heads/ham/*", env=env, timeout=NET))
    if MARK not in there:
        raise HamError(f"the code was pushed, but {mirror} does not list the run's mark {MARK}, by which this hub knows the "
                       "mirror as its own: every later push there would be refused. The code-only setting is kept; "
                       "publish to another repository, or stop with `ham hub mirror off`")
    names = sorted(short(r) for r in there if r.startswith("refs/heads/ham/") and
                   r not in (board.MAIN, "refs/heads/ham/checks"))
    if not names:
        out("Nothing else of the run was public there under ham/.")
        return
    families = {}
    for name in names:
        families.setdefault(name[:name.find("/", 4) + 1] or name, []).append(name)
    said = [f"{len(got)} branches under {family}" if len(got) > 3 else ", ".join(got) for family, got in families.items()]
    out(f"Already public there, and left as it is: {', '.join(said)}. To delete these branches, in {hub.root}:")
    out(f"  git push {shlex.quote(mirror)} --delete {' '.join(map(shlex.quote, names))}")
    out("That recalls nothing: clones and forks keep their copies, and GitHub can go on showing a commit to anyone who has "
        "its hash. Change any password or key that is in them. "
        "https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/"
        "removing-sensitive-data-from-a-repository")


def init(root, remote=None, base="HEAD", mirror=None) -> Hub:
    """Turn a set-up workspace into a shared run: roster, champion code branch, first published state. With no
    `remote`, the hub serves the code itself (members need only its address and the password); `mirror` is a
    remote it also publishes to, for the owner to browse."""
    ws = Workspace(root)
    if ws.team() is not None:
        raise HamError("this workspace already has a team")
    if not ws.p("frozen.json").exists():
        raise HamError("set the run up first: `ham doctor`, `ham freeze`, `ham baseline`")
    sha = rev(ws.root, base)
    if sha is None:
        raise HamError(f"{base} is not a commit; commit the project before sharing it")
    app = bool(mirror) and githubapp.installed(githubapp.remote_repo(ws.root, mirror))
    if mirror:
        mirror_free(ws.root, mirror, app)
    serving = remote is None
    if serving:
        remote = serve_code(ws)
    upstream = git(ws.root, "rev-parse", "--abbrev-ref", base if base != "HEAD" else "HEAD", check=False) if mirror else ""
    with ws.lock():
        ws.write_json(ws.p("team.json"), {"proto": PROTO, "remote": remote, "members": {}, "serves_code": serving,
                                          **({"mirror": mirror} if mirror else {}),
                                          **({"github_app": True} if app else {}),
                                          **({"upstream": upstream} if upstream and upstream != "HEAD" else {})})
        private_dir(ws.p("local"))
        if rev(ws.root, CHAMPION) is None:          # on top of the project's own history, so that ham/main can be
            git(ws.root, "update-ref", CHAMPION,    # merged back into it (and a pull request opened)
                strip_workspace(ws.root, sha, sha, "code at the start of the shared run", ws.p("local", "index")))
        if rev(ws.root, board.MAIN) is None:        # the board's integration branch starts from the same code
            git(ws.root, "update-ref", board.MAIN, rev(ws.root, CHAMPION))
        hub = Hub(root)
        hub.publish()
    ws.event("team_init", remote=remote, base=sha)
    return hub
