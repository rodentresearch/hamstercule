"""The gate: the harness, not an agent, runs the frozen evaluator and decides what a candidate scores."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from .ws import WS, HamError

NUM = re.compile(r"[-+]?(?:\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?)")
SAFE = re.compile(r"[A-Za-z0-9._/+-]+")
KEEP = 1 << 20          # bytes of the evaluator's stdout (and of its stderr) kept: the score is at the end


class NoVerdict(HamError):
    """The evaluator did not get to run, or its output was lost. It says nothing about the candidate, so nothing is
    written about it: it stays unscored, and is scored later."""


def parse_score(stdout: str, cfg: dict):
    try:
        if cfg["score_json"]:
            for line in reversed(stdout.strip().splitlines()):
                try:
                    v = json.loads(line)[cfg["score_json"]]
                except (ValueError, KeyError, TypeError, IndexError):
                    continue
                if not isinstance(v, bool):     # true is not a score of 1
                    return float(v)
            return None
        if cfg["score_regex"]:
            try:
                hits = re.findall(cfg["score_regex"], stdout)
            except re.error:
                return None
            if not hits:
                return None
            last = hits[-1]
            return float(last[0] if isinstance(last, tuple) else last)
        lines = [ln for ln in stdout.strip().splitlines() if ln.strip()]
        nums = NUM.findall(lines[-1]) if lines else []
        return float(nums[-1]) if nums else None
    except (ValueError, TypeError):
        return None


def artifact_path(ws, artifact):
    """(the artifact as a repo-relative path, None), or (None, what is wrong with it). An artifact is named by a
    prover, and its name goes into a shell command and is copied from: so it has to be a plain path inside the
    repository, made of letters, digits and . _ / + -, not starting with -, with no `..`, and not under .git/ or
    the run's private local/ directory."""
    a = str(artifact or "").strip()
    if not a:
        return None, "no artifact path given"
    if os.path.isabs(a):           # a person may name it absolutely; what is stored and run is the relative form
        p = Path(a)
        try:
            a = (p.parent.resolve() / p.name).relative_to(ws.root).as_posix()
        except (ValueError, OSError):
            return None, f"artifact {artifact!r} is outside the repository; name a file inside it"
    if not SAFE.fullmatch(a):
        return None, (f"artifact path {a!r} may use only letters, digits and . _ / + - (no spaces or shell "
                      "characters): rename the file")
    if a.startswith("-"):
        return None, f"artifact path {a!r} starts with -, which a command would read as an option: rename it"
    parts = PurePosixPath(a).parts
    if ".." in parts:
        return None, f"artifact path {a!r} uses ..; name the file by its path from the repository root"
    if not parts:
        return None, "the artifact has to be a file or directory inside the repository, not the repository itself"
    rel = PurePosixPath(*parts).as_posix()
    local = f"{WS}/local".lower()
    try:
        real = (ws.root / rel).resolve().relative_to(ws.root.resolve()).as_posix()
    except (ValueError, OSError, RuntimeError):
        return None, f"artifact {rel!r} leads outside the repository (through a link); name a file inside it"
    for x in {rel.lower(), real.lower()}:       # nor the repo root itself, or a directory that holds local/
        if x in (".", ".git") or x.startswith(".git/") or x == local or x.startswith(local + "/") or local.startswith(x + "/"):
            return None, f"artifact {rel!r} is inside .git/ or {WS}/local/, which no evaluator may read"
    return rel, None


def _drain(pipe, buf):
    """Read a pipe to its end, keeping only its last KEEP bytes."""
    try:
        for chunk in iter(lambda: pipe.read(65536), b""):
            buf += chunk
            if len(buf) > 2 * KEEP:
                del buf[:-KEEP]
    except (OSError, ValueError):
        pass


def _end(p):
    """Kill the evaluator's whole process group; it may have gone already."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def fill(wrap, **values) -> str:
    """A [runner] wrap with its places filled in one pass, so no value is read again as a place."""
    return re.sub(r"\{(dir|tmp|cmd)\}", lambda m: values.get(m.group(1), ""), wrap)


NO_WRAP = "not run here: [runner] require_wrap is on, but wrap is empty or has no {cmd}; set it in config.toml"


def unwrapped(cfg) -> str:
    """Why this run's commands may not run on this machine (`runner.require_wrap` with no usable wrap), or ""."""
    r = cfg["runner"]
    return NO_WRAP if r.get("require_wrap") and "{cmd}" not in (r.get("wrap") or "") else ""


def run_eval(ws, artifact, cmd=None) -> dict:
    """Run the evaluator (eval.cmd, or the command given) on one artifact from the repo root. No state changes.

    The artifact's path replaces {artifact} in the command and is in the evaluator's environment as HAM_ARTIFACT;
    `artifact_path` decides which paths are allowed. With a [runner] wrap configured the evaluator runs inside it,
    as the board's checks do; without one it runs as it is, or, with `runner.require_wrap`, not at all (NoVerdict:
    the candidate is not to blame). A NoVerdict from `ws.offload` goes to the caller: a
    candidate sent elsewhere is never run here instead. `ws.offload` is asked too before a command that reads private
    data runs here (`private=True`). A workspace without one, opened on the hub's machine by `ham score`, `ham
    baseline` or `ham audits --run-one`, uses the hub's when the checks are on GitHub or eval.compute names the cluster."""
    cfg, mode = ws.cfg["eval"], ws.cfg["problem"]["mode"]
    template = cmd or cfg["cmd"]
    if not template:
        return {"ok": False, "error": "eval.cmd is not set in config.toml"}
    shown, why = artifact_path(ws, artifact)
    if why:
        return {"cmd": template, "artifact": str(artifact), "ok": False, "score": None, "error": why}
    path = ws.root / shown
    cmd = template.replace("{artifact}", shlex.quote(shown))  # only safe characters: the same text, quoted or not
    res = {"cmd": cmd, "artifact": shown, "ok": False, "score": None}
    if "{artifact}" in template and not path.exists():
        return {**res, "error": "artifact path does not exist"}
    from . import actions
    team = ws.team()
    on_github = (team or {}).get("check_on") == "github"
    if hasattr(ws, "offload"):
        away = ws.offload
    elif (on_github or team and cfg.get("compute") in ("gpu", "cpu-heavy")) and ws.p("local").is_dir():
        # the hub never publishes local/: a member's copy has none
        from .hub import Hub
        away = Hub(ws.root).offload_eval
    else:
        away = None
    if away:
        private = template != cfg["cmd"] and template in (cfg["heldout_cmd"], cfg["final_cmd"]) \
            or on_github and actions.names_local(template)
        # the hub's cluster, or GitHub Actions; a private command only asks whether it may run here
        got = away(cmd, shown, private=True) if private else away(cmd, shown)
        if got is not None:
            res.update(seconds=got.get("seconds"), returncode=got.get("exit"), stdout_tail=got["tail"][-1500:],
                       stderr_tail=got.get("stderr", "")[-1500:], executor=got.get("executor"))
            if got.get("timed_out"):        # by the executor: a candidate can hang
                return {**res, "error": f"evaluator timed out after {got['timed_out']}s on "
                                        f"{got.get('executor') or 'the cluster'}"}
            if got.get("killed"):
                return {**res, "error": f"the evaluator's shell was killed on {got.get('executor')}"}
            if got.get("exit") != 0:
                return {**res, "error": f"evaluator exited {got.get('exit')} on {got.get('executor') or 'the cluster'} "
                                        f"(candidate invalid or evaluator failed)"}
            if mode == "satisfy":
                return {**res, "ok": True, "score": 1.0}
            score = parse_score(got["log"], cfg)
            if score is None or math.isnan(score) or math.isinf(score):
                return {**res, "error": "could not parse a finite score from the evaluator's output"}
            return {**res, "ok": True, "score": score}
    why = unwrapped(ws.cfg)
    if why:
        raise NoVerdict(why)
    wrap, tmp = ws.cfg["runner"]["wrap"], None
    env, full = {**os.environ, "HAM_ARTIFACT": shown}, cmd
    if wrap:
        if "{cmd}" not in wrap:
            return {**res, "error": "[runner] wrap has no {cmd} placeholder"}
        tmp = Path(tempfile.mkdtemp(prefix="ham-eval-"))
        full = fill(wrap, dir=shlex.quote(str(ws.root)), tmp=shlex.quote(str(tmp)), cmd=shlex.quote(cmd))
    t0 = time.time()
    try:
        p = subprocess.Popen(full, shell=True, cwd=ws.root, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)  # its own group: a timeout ends all of it, not only the shell
        bufs = (bytearray(), bytearray())
        readers = [threading.Thread(target=_drain, args=(pipe, b), daemon=True) for pipe, b in zip((p.stdout, p.stderr), bufs)]
        for r in readers:
            r.start()
        try:
            p.wait(timeout=cfg["timeout"])
        except subprocess.TimeoutExpired:
            _end(p)
            return {**res, "error": f"evaluator timed out after {cfg['timeout']}s"}
        finally:
            for r, pipe in zip(readers, (p.stdout, p.stderr)):
                r.join(timeout=5)   # a process the evaluator left running may hold a pipe open: not waited on,
                if not r.is_alive():    # and that pipe is left to its reader (closing it would wait as well)
                    pipe.close()
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    out, err = (bytes(b[-KEEP:]).decode(errors="replace") for b in bufs)
    res.update(seconds=round(time.time() - t0, 1), returncode=p.returncode,
               stdout_tail=out[-1500:], stderr_tail=err[-1500:])
    if p.returncode != 0:
        return {**res, "error": f"evaluator exited {p.returncode} (candidate invalid or evaluator failed)"}
    if mode == "satisfy":
        return {**res, "ok": True, "score": 1.0}
    score = parse_score(out, cfg)
    if score is None or math.isnan(score) or math.isinf(score):
        return {**res, "error": "could not parse a finite score from evaluator stdout"}
    return {**res, "ok": True, "score": score}


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def better(a, b, mode, min_delta=0.0) -> bool:
    """Is score a an improvement on score b (None = no incumbent)? A score that is not a finite number never
    is, and an incumbent that is not one is no incumbent. A run with no score (mode none) improves on nothing."""
    if a is None or mode not in ("satisfy", "max", "min") or mode != "satisfy" and not _finite(a):
        return False
    if b is None or mode == "satisfy" or not _finite(b):
        return True
    return a > b + min_delta if mode == "max" else a < b - min_delta


def reached(score, target, mode) -> bool:
    if score is None or target is None or mode == "satisfy":
        return False
    return score >= target if mode == "max" else score <= target


def store_copy(ws, artifact, tag, limit=500 * 1024 * 1024):
    """Keep a copy of a champion artifact under .hamstercule/champion/<tag>/ so later rounds cannot lose it. A copy
    already there under the same tag is replaced (a baseline set again is a new baseline). A link is not copied:
    what it points at can change, and a copy of it keeps nothing."""
    rel, why = artifact_path(ws, artifact)
    if why:
        return None
    src = ws.root / rel
    try:
        if src.is_symlink() or not src.exists() or ws.dir.resolve().is_relative_to(src.resolve()):
            return None             # a link, or a directory holding the workspace itself (`.`)
        if src.is_file():
            size = src.stat().st_size
        else:
            size = sum(f.lstat().st_size for f in src.rglob("*") if f.is_file() and not f.is_symlink())
        if size > limit:
            return None
        dst = ws.p("champion", tag, src.name)
        if dst.resolve() == src.resolve():      # the stored copy itself, set again
            return str(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            if src.is_file():
                shutil.copy2(src, tmp, follow_symlinks=False)
            else:
                shutil.copytree(src, tmp, symlinks=True)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True) if tmp.is_dir() else tmp.unlink(missing_ok=True)
            raise
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        elif dst.exists() or dst.is_symlink():
            dst.unlink()
        os.replace(tmp, dst)
        return str(dst)
    except OSError:
        return None
