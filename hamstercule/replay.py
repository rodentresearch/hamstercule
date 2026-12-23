"""Replay: score audited attempts a second time in the background, and keep what came out as evidence.

It takes the attempts `audits.sample` flagged, and those marked `investigate`, one at a time. What it finds goes to
local/audit-results.jsonl only: the champion, the artifact, the queue and the ledger stay as they are."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import statistics
import sys
import time
from pathlib import Path

from . import gate
from .render import key
from .ws import WS

POLL = 15           # seconds between the worker's looks
DAY = 86400
TRIES = 3           # runs of one attempt that may end with no answer (machinery failed, hub stopped) before it is closed
RETRY = 3600        # seconds before such an attempt is tried again
SKEW = 60           # seconds a kept time may be ahead of the clock; one further ahead is damage
CHUNK = 64 * 1024
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024      # a larger artifact is not hashed, and so never replayed
CLUSTER = ("gpu", "cpu-heavy")              # eval.compute that goes to the compute cluster (`board.offloaded`)
EVAL = ("cmd", "score_regex", "score_json", "timeout", "compute", "vram_gb", "confirm")


def artifact_digest(ws, artifact) -> str | None:
    """The sha256 of an artifact that is one regular file with no link anywhere in its path; None for any other.

    None too for one over MAX_ARTIFACT_BYTES: `run_gates` hashes each candidate before and after it is scored, and a
    replay does it again, so a file of many GB would hold them up. It is scored as always, only never replayed. And
    None for one that changes while it is read; no more than the limit and one byte is read, however it grows."""
    rel, why = gate.artifact_path(ws, artifact)
    if why:
        return None
    path = ws.root / rel
    try:
        if path.resolve() != path:
            return None
        with open(path, "rb", buffering=0,
                  opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_ARTIFACT_BYTES:
                return None
            h, total = hashlib.sha256(), 0
            while chunk := f.read(min(CHUNK, MAX_ARTIFACT_BYTES - total + 1)):
                total += len(chunk)
                if total > MAX_ARTIFACT_BYTES:
                    return None
                h.update(chunk)
            same = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
            return h.hexdigest() if same(os.fstat(f.fileno())) == same(st) else None
    except (OSError, RuntimeError):
        return None


def evaluator_digest(ws) -> str:
    """A fingerprint of what gives a score: the evaluator's settings, where it runs and in which container, the frozen
    files, the gate's code."""
    from . import actions
    team, box = ws.team(), ws.cfg["compute"]
    frozen = {rel: fp.get("sha") for rel, fp in ws.read_json(ws.p("frozen.json"), {}).items() if rel != f"{WS}/config.toml"}
    what = [{k: ws.cfg["eval"][k] for k in EVAL}, ws.cfg["problem"]["mode"], ws.cfg["runner"]["wrap"],
            (team or {}).get("check_on"), bool(team) and actions._on_cluster(ws), [box["image"], box["dockerfile"]], frozen,
            hashlib.sha256(Path(gate.__file__).read_bytes()).hexdigest()]
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()


def _uses_cluster(ws) -> bool:
    """Does the evaluator go to the hub's compute cluster (`Hub.offload_eval`), and not into the [runner] wrap?"""
    from . import actions
    return bool(ws.team() or getattr(ws, "offload", None)) and actions._on_cluster(ws)


def _confirm(ws) -> int:
    """How many runs one replay takes: eval.confirm, as `engine.evaluate` scores a candidate that would lead. Mode
    satisfy has no score to average, and is evaluated once there too."""
    return 1 if ws.cfg["problem"]["mode"] == "satisfy" else max(1, int(ws.cfg["eval"].get("confirm") or 1))


def blocked(ws) -> str:
    """Why no attempt is replayed in this workspace, or ''."""
    from . import actions
    cmd, team = ws.cfg["eval"]["cmd"], ws.team()
    if ws.cfg["round"].get("audit_runs_per_day", 0) <= 0:
        return "round.audit_runs_per_day is 0"
    if not cmd.strip():     # a shell runs a blank command and exits 0: a pass, in mode satisfy
        return "eval.cmd is not set"
    if actions.names_local(cmd):
        return f"eval.cmd reads {WS}/local, and private evaluations are not replayed"
    if team and not ws.p("local").is_dir():
        return "replays run on the hub's machine"
    if "{cmd}" not in ws.cfg["runner"]["wrap"]:
        compute = ws.cfg["eval"].get("compute")
        if compute in CLUSTER:
            return (f"eval.compute = {compute!r} goes to the compute cluster, not to GitHub: "
                    "replays need a [runner] wrap with {cmd}")
        if (team or {}).get("check_on") != "github":
            return "replays need a [runner] wrap with {cmd}, or checks on GitHub"
    if not ws.cfg["runner"].get("require_wrap") and _uses_cluster(ws):      # the wrap does not go there
        return (f"eval.compute = {ws.cfg['eval']['compute']!r} goes to the compute cluster, outside the [runner] wrap: "
                "replays need runner.require_wrap = true, which sends them to isolated executors only")
    if _confirm(ws) > ws.cfg["round"]["audit_runs_per_day"]:
        return f"one replay takes eval.confirm = {_confirm(ws)} runs, more than round.audit_runs_per_day allows"
    return ""


def _unsound(ws, artifact, sha, fingerprint) -> str:
    """Why a replay would not repeat the original now, or ''. Asked before the run and again after it."""
    if ws.tampered():
        return "protected files differ from the frozen baseline"
    if evaluator_digest(ws) != fingerprint:
        return "the evaluator changed during the replay"
    if artifact_digest(ws, artifact) != sha:
        return "the artifact changed during the replay"
    return "the settings no longer allow a replay" if blocked(ws) else ""


def _next(ws, done, tries, now) -> dict | None:
    """The attempt to replay next: one marked `investigate` before a sampled one, then the least tried."""
    from . import signals
    records = ws.record()
    flagged = set(signals.report(ws, records)["investigate"])
    todo = [e for e in records if (e.get("audit_sample") or e.get("investigate") or key(e) in flagged) and e.get("gate_ok")
            and signals._finite(e.get("gate_score")) is not None and key(e) not in done
            and now - tries.get(key(e), [0, 0])[1] >= RETRY]
    return min(todo, key=lambda e: (not (e.get("investigate") or key(e) in flagged), tries.get(key(e), [0, 0])[0]), default=None)


def _state(state, now) -> tuple[list, dict]:
    """(the times of the last day's runs, {source: [tries, time of the last]}). What is missing or malformed in
    audit-state.json, or later than now, is left out: a damaged file never stops replays for good."""
    state = state if isinstance(state, dict) else {}
    runs, tries = state.get("runs"), state.get("tries")
    return ([t for t in runs if _recent(t, now)] if isinstance(runs, list) else [],
            {k: v for k, v in tries.items() if isinstance(v, list) and len(v) == 2 and type(v[0]) is int and v[0] >= 0
             and _time(v[1], now)} if isinstance(tries, dict) else {})


def _time(t, now) -> bool:
    """Is it a time that has been: a finite number, no boolean, at most SKEW ahead of the clock?"""
    from . import signals
    return signals._finite(t) is not None and t <= now + SKEW


def _recent(t, now) -> bool:
    return _time(t, now) and now - t < DAY


def _spent(rows, now) -> list:
    """The times of the last day's runs as the evidence tells them, each as often as it counts against the budget. It
    stands in for an audit-state.json that was lost or damaged."""
    out = []
    for r in rows:
        if _recent(r.get("t"), now) and (r.get("ran") or r.get("retry") or r.get("status") in ("matched", "mismatch")):
            n = r.get("runs")
            out += [r["t"]] * (n if type(n) is int and 0 < n <= 1000 else 1)
    return out


def _replay(ws, now) -> dict | None:
    """Replay one attempt. The caller holds the audit lock, so nobody else reads or writes these two files."""
    results, path = ws.p("local", "audit-results.jsonl"), ws.p("local", "audit-state.json")
    rows = [r for r in ws.read_jsonl(results) if isinstance(r, dict)]
    runs, tries = _state(ws.read_json(path), now)
    runs, confirm = max(runs, _spent(rows, now), key=len), _confirm(ws)
    if len(runs) + confirm > ws.cfg["round"]["audit_runs_per_day"]:
        return None
    done = {r["source"] for r in rows if isinstance(r.get("source"), str) and not r.get("retry")}
    e = _next(ws, done, tries, now)
    if e is None:
        return None
    src, artifact, sha = key(e), e.get("artifact"), e.get("artifact_sha256")
    fingerprint, n = evaluator_digest(ws), tries.get(src, [0, 0])[0]
    spent = {}      # what the evidence says of the budget: `runs` counted against it, `ran` once the evaluator was started

    def say(status, reason, score=None, retry=False):
        row = {"source": src, "status": status, "original_score": e["gate_score"], "rerun_score": score,
               "artifact_sha256": sha, "fingerprint": fingerprint, "reason": reason, "t": int(time.time()),
               **spent, **({"retry": True} if retry else {})}
        ws.append_jsonl(results, row)
        return row

    if not sha:
        return say("inconclusive", "the original artifact's sha256 was not recorded")
    if artifact_digest(ws, artifact) != sha:
        return say("inconclusive", "the artifact is not the file that was scored, or is too large to hash")
    if e.get("evaluator_sha256") != fingerprint:
        return say("inconclusive", "the evaluator is not the one that gave the original score")
    if n >= TRIES:
        return say("inconclusive", f"no answer after {n} tries")
    n += 1      # counted before the run: a hub that dies in it does not start it again without end
    ws.write_json(path, {"runs": [*runs, *[now] * confirm], "tries": {**{k: v for k, v in tries.items() if k not in done}, src: [n, now]}})
    spent["runs"] = confirm

    why, scores = _unsound(ws, artifact, sha, fingerprint), []
    if why:
        return say("inconclusive", why, retry=n < TRIES)
    for _ in range(confirm):
        spent["ran"] = True
        try:
            res = gate.run_eval(ws, artifact)
        except Exception as x:      # its text may quote the evaluator's output: only its kind is kept
            return say("inconclusive", f"the evaluator could not be run ({type(x).__name__})", retry=n < TRIES)
        why = _unsound(ws, artifact, sha, fingerprint)
        if why:
            return say("inconclusive", why, retry=n < TRIES)
        if not res.get("ok"):
            return say("inconclusive", "the rerun gave no score")
        scores.append(res["score"])
    score = statistics.fmean(scores) if confirm > 1 else scores[0]      # the mean, as `engine.evaluate` takes it
    gap, most = abs(score - e["gate_score"]), ws.cfg["round"].get("audit_tolerance", 0)
    return say("matched" if gap <= most else "mismatch", f"the scores differ by {gap:g} (tolerance {most:g})", score)


def run_once(ws) -> dict | None:
    """Replay one pending attempt and return its evidence. None: nothing to do now, or another process is at it."""
    if blocked(ws):
        return None
    ws.p("local").mkdir(mode=0o700, exist_ok=True)
    fd = os.open(ws.p("local", "audit.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _replay(ws, int(time.time()))
    finally:
        os.close(fd)


def worker(hub):
    """The hub's own thread for replays: `hub.spawn(replay.worker, hub)`."""
    told = None
    while not hub.stop.wait(POLL):
        try:
            run_once(hub.ws)
            told = None
        except Exception as e:      # a broken replay never takes the hub with it; the same failure is said once
            if type(e) is not told:
                told = type(e)
                print(f"audit replay failed: {told.__name__}", file=sys.stderr, flush=True)
