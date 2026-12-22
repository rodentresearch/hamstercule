"""Board checks in the repository's own GitHub Actions, so that agents' code never runs on the hub.

With `ham hub checks github`, every check of the board (board.run_check) goes this way: the merged change is pushed
to a ref that is no branch, a workflow is started on it, and its outcome is the check's. The workflow is a file the
owner puts on the project's default branch (templates/ham-check.yml). Three things keep the agents' code from
anything worth having:

- the change is pushed to refs/ham/check/<commit>: GitHub describes pushes that start the project's other workflows,
  which may hold secrets, for branches and tags only, and the trial looks whether that is so;
- the workflow holds no secret and a token that only reads (one that names a secret is refused here);
- it runs on ham/checks, a branch that holds the workflow file and nothing else. On the default branch, a run could
  leave something in the cache that the project's real workflows later restore.

A check GitHub could not run is no verdict (board.INFRA): the change waits and is tried again, and it is never run
on the hub instead.

The candidates of score rounds go the same way (`score`): the project and the one artifact as a commit, the frozen
evaluator as the command. Its result is the evaluator's own exit code and output, or gate.NoVerdict. An evaluator
that reads the owner's private data cannot go (`unmovable`), and before any candidate the champion is scored there,
to see that GitHub gives the score this run has on record (`champion_differs`).

`ham hub checks github` (`turn_on`) first makes a trial of all this on the project's own GitHub (`trial`) and writes
what it measured to .hamstercule/github_trial.md."""
from __future__ import annotations

import base64
import copy
import hashlib
import http.client
import json
import os
import re
import secrets
import shlex
import stat
import threading
import time
import types
import urllib.parse
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import gate, githubapp
from .gitio import NET, git, git_rc, read_blobs, rev
from .ws import WS, HamError

FILE = "ham-check.yml"
PATH = githubapp.WORKFLOWS + FILE
BRANCH = "ham/checks"
STEP = "Run the check"          # the step whose outcome is the check's
SETUP = ("Set up job", "Get the change")        # steps before any of the project's own code: failing is no verdict
NOT_RUN = "not run on GitHub Actions"           # in board.INFRA
POLL, QUEUE, PATIENCE = 5.0, 3600, 600          # seconds: between looks, for a machine, without an answer
LONGEST = 19800                 # seconds an evaluator may take there: GitHub ends a job, setup included, at 6 hours
ANSWERS = 20                    # answers of `champion_differs` kept
LOG_WAIT = 30.0                 # seconds a log GitHub does not give is asked for again, when it holds a score
CLOSING = "##[error]Process completed with exit code"      # GitHub's last line on a step whose command failed
TRIAL_RUNS, TRIAL_SLEEP = 4, 20                 # side by side; seconds each lasts, more than machines differ in starting
TRIAL_LOG = 300.0               # the trial asks for a log longer than LOG_WAIT, to learn how long it takes
# Guesses, as GitHub gives no figure: seconds the control's run may take to be listed, and seconds the ref's may take
# after it. The trial's report gives the time measured.
SEEN, GRACE = 120.0, 30.0
PROBE, PROBE_PATH = "ham/probe", githubapp.WORKFLOWS + "ham-probe.yml"
PROBE_TEXT = """# Runs on every push that holds this file. `ham hub checks github` uses it to see which pushes start a workflow.
# Keep it on the branch ham/probe: never merge it.
name: Hamstercule probe
on: push
permissions: {}
jobs:
  probe:
    runs-on: ubuntu-latest
    steps:
      - run: echo started
"""
_PUSH = threading.Lock()        # one push at a time: every run pushes BRANCH, and side by side they refuse each other
WHEN = {"GIT_AUTHOR_NAME": "ham", "GIT_AUTHOR_EMAIL": "ham@localhost", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "ham", "GIT_COMMITTER_EMAIL": "ham@localhost",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}     # one content, one commit: pushed again, it changes nothing


def template() -> str:
    return (Path(__file__).parent / "templates" / FILE).read_text()


def workflow(repo) -> bytes | None:
    """The workflow as it is on the project's default branch, where only people put things; None when it is not."""
    try:
        got = githubapp.call(repo, "GET", f"/contents/{PATH}")
    except githubapp.GitHubError as e:
        if e.status == 404:
            return None
        raise
    return base64.b64decode(got["content"])


def unfit(text) -> str:
    """Why this workflow may not run agents' code, or ''."""
    if re.search(r"\$\{\{.*?\bsecrets\b", text, re.I | re.S) or re.search(r"^\s*secrets\s*:", text, re.I | re.M):
        return "it uses a secret, which the agents' code it runs could read"
    if re.search(r":\s*[\"']?write(-all)?\b", text):
        return "it asks for a permission to write"
    if not re.search(r"^permissions\s*:", text, re.M):
        return "it does not limit its token (`permissions:` with `contents: read`)"
    if not re.search(rf"^\s*-?\s*name\s*:\s*[\"']?{STEP}[\"']?\s*$", text, re.M):
        return f"it has no step named {STEP!r}, whose outcome is the check's"
    return ""


def new_file_url(repo, branch, path=PATH, text=None) -> str:
    """GitHub's page for a new file, filled in: the person reads it and presses Commit."""
    q = urllib.parse.urlencode({"filename": path, "value": template() if text is None else text})
    return f"{githubapp.WEB}/{repo}/new/{urllib.parse.quote(branch)}?{q}"


def alone(root, data, path=PATH, message="The workflow that runs checks") -> str:
    """A commit with no parent that holds one workflow file and nothing else."""
    with githubapp.scratch_index() as env:
        src = Path(env["GIT_INDEX_FILE"]).with_name("workflow")
        src.write_bytes(data)
        blob = git(root, "hash-object", "-w", "--no-filters", str(src))
        git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        return git(root, "commit-tree", git(root, "write-tree", env=env), "-m", message, env=WHEN)


def _time(text) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def plain(log) -> list:
    """A job's log as lines, without GitHub's times."""
    return [re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?", "", ln) for ln in log.splitlines()]


def listed(lines) -> int | None:
    """Where GitHub, opening the check's step, lists the last of its environment."""
    return next((i for i, ln in enumerate(lines) if re.fullmatch(r"\s+HAM_SECONDS: \d+", ln)), None)


def said(log) -> str:
    """The check's own part of a job's log: without GitHub's times, what GitHub did to set the machine up, and what
    follows the check. GitHub opens the step by listing its environment, up to an `##[endgroup]`."""
    lines = plain(log)
    env = listed(lines)
    floor = env if env is not None else 0
    end = next((i for i in range(len(lines) - 1, floor - 1, -1) if lines[i].startswith("##[error]Process completed with")),
               None)
    if end is None:
        end = next((i for i in range(len(lines) - 1, floor - 1, -1) if lines[i] == "Post job cleanup."), len(lines))
    start = next((i + 1 for i in range(env, end) if lines[i] == "##[endgroup]"), 0) if env is not None else 0
    return "\n".join(lines[start:end])


def closed(log) -> int | None:
    """The exit code in GitHub's closing line on a failed check, or None. Only what follows the environment GitHub
    lists counts: the command is in that, and may hold such a line itself."""
    lines = plain(log)
    env = listed(lines)
    codes = [m[1] for ln in lines[env:] if (m := re.match(re.escape(CLOSING) + r" (-?\d+)", ln))] if env is not None else []
    return int(codes[-1]) if codes else None


def job_log(repo, job, again=False, stop=None, log_wait=None) -> tuple[str, bool]:
    """(a job's log, True), or (why there is none, False); with `again`, once it was asked for during `log_wait`
    seconds (LOG_WAIT when None)."""
    until = time.time() + ((LOG_WAIT if log_wait is None else log_wait) if again else 0)
    lost = (HamError, http.client.HTTPException) if again else HamError         # the second: cut off on its way
    while True:
        try:
            return githubapp.call(repo, "GET", f"/actions/jobs/{job['id']}/logs", raw=True).decode(errors="replace"), True
        except lost as e:
            left = min(POLL, until - time.time())
            if left <= 0 or (stop.wait(left) if stop is not None else time.sleep(left)):
                return f"(its log could not be read: {e})", False


def outcome(repo, run_id, timeout, full=False, stop=None, log_wait=None) -> dict:
    """What a finished run came to, as a check's result. With `full` also what a score is read from: `log` (all the
    check said), `log_read`, `closed` (see there) and `failed`, the first step that failed; and for the trial
    `log_after`, the seconds from here, where the run was just seen to have ended, to having its log (None without
    one), and `began` and `ended`, the job's times by GitHub's clock. `log_wait`: see job_log."""
    t0 = time.time()
    jobs = githubapp.call(repo, "GET", f"/actions/runs/{run_id}/jobs")["jobs"]
    job = next((j for j in jobs if any(s.get("name") == STEP for s in j.get("steps") or [])), jobs[0] if jobs else None)
    if not job:
        return refused("the run had no job")
    steps = {s.get("name"): s.get("conclusion") for s in job.get("steps") or []}
    began, ended, made = _time(job.get("started_at")), _time(job.get("completed_at")), _time(job.get("created_at"))
    out = {**({"seconds": round(ended - began, 1)} if began and ended else {}),
           **({"queued": round(max(0.0, began - made), 1)} if began and made else {}), "url": job.get("html_url")}
    log, read = job_log(repo, job, full, stop, log_wait)
    failed = [n for n, c in steps.items() if c == "failure"]
    if full:
        out.update(log=said(log), log_read=read, closed=closed(log) if read else None,
                   failed=failed[0] if failed else None, log_after=round(time.time() - t0, 2) if read else None,
                   began=began, ended=ended)
    if job.get("conclusion") == "success" and steps.get(STEP) == "success":
        return {**out, "ok": True, "exit": 0, "tail": said(log)[-3000:]}
    if not failed or failed[0] in SETUP:        # canceled, no machine, or the change could not be fetched
        why = f"the step {failed[0]!r} failed" if failed else f"the run ended as {job.get('conclusion')!r}"
        return {**out, **refused(f"{why} ({job.get('html_url')})")}
    code = closed(log)
    if code is None:
        codes = re.findall(r"##\[error\]Process completed with exit code (-?\d+)", log)
        code = int(codes[-1]) if codes else 1
    if failed[0] == STEP and (code == 124 or code == 137 and (out.get("seconds") is None or out["seconds"] >= timeout)):
        return {**out, "ok": False, "exit": None, "timed_out": timeout, "tail": said(log)[-3000:]}
    return {**out, "ok": False, "exit": code,
            "tail": ("" if failed[0] == STEP else f"the step {failed[0]!r}, before the check, failed:\n") + said(log)[-3000:]}


def refused(why) -> dict:
    text = f"{NOT_RUN}: {why}"
    return {"ok": False, "exit": None, "tail": text, "error": text}


def run(hub, name, commit, cmd, timeout, full=False, log_wait=None) -> dict:
    """Run one check on `commit` in GitHub Actions and wait for it. `full` and `log_wait`: see outcome."""
    team, stop, t0 = hub.team() or {}, getattr(hub, "stop", None), time.time()
    ref, run_id, finished = f"refs/ham/check/{commit}", None, False
    try:
        repo = githubapp.remote_repo(hub.root, team.get("mirror") or "origin")
        if not (team.get("github_app") and repo):
            raise HamError("the run does not publish as a GitHub App (`ham hub app`, then `ham hub mirror <owner/repo>`)")
        data = workflow(repo)
        why = unfit(data.decode(errors="replace")) if data is not None else "it is not on the default branch"
        if why:
            raise HamError(f"{PATH}: {why}. `ham hub checks github` says what to do")
        push(hub.root, repo, f"+{alone(hub.root, data)}:refs/heads/{BRANCH}", f"+{commit}:{ref}")
        try:
            got = githubapp.call(repo, "POST", f"/actions/workflows/{FILE}/dispatches",
                                 {"ref": BRANCH, "inputs": {"commit": commit, "name": name, "command": cmd,
                                                            "seconds": str(int(timeout))}})
            run_id = int((got or {}).get("workflow_run_id") or 0) or None
            if not run_id:
                raise HamError("GitHub did not say which run it started")
            state = wait(repo, run_id, timeout, stop)
            finished = state != "waiting"
            if state == "stopped":              # the hub is stopping, not the check failing: no verdict
                finished = False
                return {"ok": None, "interrupted": True, "seconds": round(time.time() - t0, 1)}
            if not finished:
                raise HamError(f"no result after {round(time.time() - t0)}s ({githubapp.WEB}/{repo}/actions/runs/{run_id})")
            return {"seconds": round(time.time() - t0, 1), **outcome(repo, run_id, timeout, full, stop, log_wait)}
        finally:
            if run_id and not finished:
                quietly(lambda: githubapp.call(repo, "POST", f"/actions/runs/{run_id}/cancel"))
            quietly(lambda: push(hub.root, repo, f":{ref}"))
    except (HamError, KeyError, TypeError, ValueError) as e:
        return {**refused(str(e) or type(e).__name__), "seconds": round(time.time() - t0, 1)}


def quietly(do):
    """Tidying up: a leftover ref or run does no harm."""
    try:
        do()
    except (HamError, http.client.HTTPException, OSError):
        pass


def push(root, repo, *specs):
    env = githubapp.auth_env(repo)
    with _PUSH:
        rc, _, err = git_rc(root, "push", "-q", f"{githubapp.WEB}/{repo}.git", *specs, env=env, timeout=NET)
    if rc:
        raise HamError(f"could not push the change to be checked: {err[-300:]}")


def wait(repo, run_id, timeout, stop=None) -> str:
    """Until the run is over: 'done', 'waiting' when it ran past every allowance, or 'stopped' with the hub. An
    answer GitHub fails to give is asked for again, for PATIENCE seconds."""
    until, heard = time.time() + timeout + QUEUE, time.time()
    while time.time() < until:
        try:
            if githubapp.call(repo, "GET", f"/actions/runs/{run_id}").get("status") == "completed":
                return "done"
            heard = time.time()
        except githubapp.GitHubError:
            if time.time() - heard > PATIENCE:
                raise
        if stop is not None:
            if stop.wait(POLL):
                return "stopped"
        else:
            time.sleep(POLL)
    return "waiting"


# --------------------------------------------------------------------------- scoring a candidate

def _overlap(a, b) -> bool:
    """Is one of two paths the other, or inside it?"""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _artifact_files(ws, artifact) -> list:
    """The artifact's files as repo-relative paths. Links are refused: what they lead to would not be pushed."""
    at = ws.root
    for part in artifact.split("/"):
        at = at / part
        if at.is_symlink():
            raise gate.NoVerdict(f"the artifact {artifact} is or lies under a link ({at.relative_to(ws.root)})")
    found = [at]
    if at.is_dir():
        def unread(e):
            raise e
        found = [Path(d) / n for d, dirs, names in os.walk(at, onerror=unread)
                 for n in (*names, *(x for x in dirs if (Path(d) / x).is_symlink()))]
    for f in found:
        if not stat.S_ISREG(f.lstat().st_mode):
            raise gate.NoVerdict(f"the artifact {artifact} holds a link or special file ({f.relative_to(ws.root)})")
    return sorted(f.relative_to(ws.root).as_posix() for f in found)


def _frozen_in_git(ws, frozen):
    """Raise NoVerdict unless HEAD holds every protected file the evaluator may read, as it was frozen. This finds
    data that git ignores, and git-lfs files, of which git holds only a pointer."""
    tree = {}
    for ln in git(ws.root, "ls-tree", "-r", "-z", "HEAD", binary=True).split(b"\0"):
        head, _, name = ln.partition(b"\t")
        if name:
            mode, _, blob = head.decode().split()
            tree[os.fsdecode(name)] = mode, blob
    want, private = {}, ws.cfg["eval"].get("private_on_hub") is True
    for rel, fp in sorted(frozen.items()):
        if rel in (f"{WS}/config.toml", f"{WS}/problem.md") or rel.startswith(githubapp.WORKFLOWS):
            continue
        if private and rel.startswith(f"{WS}/local/"):      # for the private commands, which stay on the hub
            continue
        if rel.startswith(WS + "/"):        # it would be missing there, and the candidate would be blamed for it
            raise gate.NoVerdict(f"{rel} is protected but in {WS}/, which is not sent to GitHub: keep it elsewhere")
        if rel not in tree:
            raise gate.NoVerdict(f"{rel} is protected but not in git, so GitHub would not have it: commit it, or, if it must "
                                 "stay private, run `ham hub checks hub`")
        if not tree[rel][0].startswith("100"):
            raise gate.NoVerdict(f"{rel} is protected but not a regular file in git")
        want[rel] = tree[rel][1], fp.get("sha")
    blobs = read_blobs(ws.root, [blob for blob, _ in want.values()])
    for rel, (blob, sha) in want.items():
        if blob not in blobs or hashlib.sha256(blobs[blob]).hexdigest() != sha:
            raise gate.NoVerdict(f"{rel} is protected and differs from git's copy")


def scoring_commit(ws, artifact, nonce, parent) -> str:
    """The commit a candidate is scored on: HEAD's files and the artifact, nothing else of the workspace, and the
    workflows exactly as `parent` has them, since the App may not push a change to one. `parent` is a commit GitHub
    has (or None): without one git sends the whole project each time, and the hub's own history may be unpublished.
    The nonce keeps two equal candidates off one ref, which the first to end deletes. NoVerdict when what git holds
    is not what the evaluator would read here."""
    root, frozen, flows = ws.root, ws.read_json(ws.p("frozen.json"), {}), githubapp.WORKFLOWS.rstrip("/")
    edited = [f for f in git(root, "diff", "--name-only", "-z", "HEAD", raw=True,
                             env={"GIT_OPTIONAL_LOCKS": "0"}).split("\0")
              if f and not f.startswith(WS + "/") and f != artifact and not f.startswith(artifact + "/")]
    if edited:
        raise gate.NoVerdict("tracked files differ from the last commit: " + ", ".join(edited[:10])
                             + (f" and {len(edited) - 10} more" if len(edited) > 10 else "")
                             + ". GitHub scores the last commit: commit these changes or undo them")
    _frozen_in_git(ws, frozen)
    files = _artifact_files(ws, artifact)
    held = next((p for p in frozen if _overlap(artifact, p)), None) or \
        next((p for p in (artifact, *files) if ws.protected(p)), None)
    if held:
        raise gate.NoVerdict(f"the artifact {artifact} overlaps the protected path {held}")
    if _overlap(artifact, flows):
        raise gate.NoVerdict(f"the artifact {artifact} overlaps {flows}/, which is never pushed changed")
    with githubapp.scratch_index() as env:
        git(root, "read-tree", "HEAD", env=env)
        git(root, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", WS, flows, artifact, env=env)
        if parent and git(root, "ls-tree", "-d", parent, "--", flows):
            git(root, "read-tree", f"--prefix={flows}/", f"{parent}:{flows}", env=env)
        for i in range(0, len(files), 200):
            some = files[i:i + 200]
            blobs = git(root, "hash-object", "-w", "--no-filters", "--", *some).split()
            entries = [f"{'100755' if (root / f).stat().st_mode & 0o100 else '100644'},{b},{f}" for f, b in zip(some, blobs)]
            git(root, "update-index", "--add", *(x for e in entries for x in ("--cacheinfo", e)), env=env)
        return git(root, "commit-tree", git(root, "write-tree", env=env), *(["-p", parent] if parent else []),
                   "-m", f"A candidate to score ({nonce})", env=WHEN)


def framed_cmd(cmd, artifact, nonce) -> str:
    """The evaluator's command, made to print its two outputs apart and whole at the end: `outcome` keeps 3000
    characters of a log, and a log mixes stderr into stdout.

    The nonce tells this frame from anything else in the log by accident, not from a forgery: an evaluator that
    executes the candidate can be fooled by it here, as it can on the hub."""
    q = shlex.quote
    return (f'd=$(mktemp -d); HAM_ARTIFACT={q(artifact)} sh -c {q(cmd)} >"$d/out" 2>"$d/err"; c=$?; echo; '
            f'for f in out err; do echo "ham-$f {nonce} $c"; tail -c {gate.KEEP} "$d/$f" | gzip -c | base64; done; '
            f'echo "ham-end {nonce} $c"; exit $c')


def _unpack(text) -> str | None:
    """One output out of its frame: at most KEEP bytes of it, whatever it would unpack to. None when it is cut."""
    z = zlib.decompressobj(wbits=31)
    try:
        data = z.decompress(base64.b64decode(text), gate.KEEP)
    except (ValueError, zlib.error):
        return None
    return data.decode(errors="replace") if z.eof or len(data) == gate.KEEP else None


def unframed(log, nonce) -> tuple[int, str, str] | None:
    """(exit code, stdout, stderr) from the frame in a log, or None when it is not all there."""
    m = re.search(rf"^ham-out {nonce} (\d+)\n([A-Za-z0-9+/=\n]*)^ham-err {nonce} \1\n([A-Za-z0-9+/=\n]*)"
                  rf"^ham-end {nonce} \1$", log, re.M)
    out, err = (_unpack(m[2]), _unpack(m[3])) if m else (None, None)
    return None if out is None or err is None else (int(m[1]), out, err)


def score(hub, cmd, artifact, timeout) -> dict:
    """Run the evaluator on one artifact in GitHub Actions: {"exit", "log" (its stdout), "tail", "stderr", ...}, with
    `timed_out` or `killed` when it did not end by itself. Anything that is not the evaluator's own end is NoVerdict."""
    nonce, commit = secrets.token_hex(8), ""
    try:
        commit = scoring_commit(hub.ws, artifact, nonce, rev(hub.root, "refs/ham/upstream"))
        got = run(hub, "score", commit, framed_cmd(cmd, artifact, nonce), timeout, full=True)
    except gate.NoVerdict:
        raise
    except (HamError, http.client.HTTPException, OSError) as e:
        got = refused(str(e) or type(e).__name__)
    res = {"exit": got.get("exit"), "log": "", "tail": "", "stderr": "", "seconds": got.get("seconds"),
           "executor": "GitHub Actions"}
    frame = unframed(got.get("log") or "", nonce)
    if frame:
        return {**res, "exit": frame[0], "log": frame[1], "tail": frame[1][-3000:], "stderr": frame[2]}
    code = got.get("closed")
    if got.get("failed") == STEP and code is not None:
        # `timeout` ends with 137 when it had to kill the evaluator, and when something else did (no memory left)
        if code == 124 or code == 137 and got.get("seconds", timeout) >= timeout:
            return {**res, "exit": None, "timed_out": timeout}
        return {**res, "exit": code, "killed": True}
    if got.get("ok") is None:
        why = f"{NOT_RUN}: the hub is stopping"
    elif got.get("error"):
        why = got["error"]
    elif got.get("failed") not in (None, STEP):
        why = f"{NOT_RUN}: the step {got['failed']!r} failed ({got.get('url')})"
    else:
        lost = "is incomplete" if got.get("log_read") else "could not be read"
        why = f"the evaluator's output was lost: its log on GitHub {lost} ({got.get('url')})"
    raise gate.NoVerdict(why.replace(commit, "<commit>") if commit else why)    # the same reason reads the same each time


def names_local(cmd) -> bool:
    """Does a command name the run's private directory, which is never pushed?"""
    return f"{WS}/local" in re.sub(r"/(\./)+", "/", re.sub(r"/{2,}", "/", cmd))


def _private(ws) -> list:
    """The run's evaluators that read what only the hub may hold: [(key, command)]."""
    e = ws.cfg["eval"]
    return [(k, e[k]) for k, private in (("cmd", names_local(e["cmd"])), ("heldout_cmd", bool(e["heldout_cmd"])),
                                         ("final_cmd", e["final_cmd"] not in ("", e["cmd"]))) if private]


def _on_cluster(ws) -> bool:
    from . import board
    return board.offloaded(types.SimpleNamespace(ws=ws, compute=True), {"compute": ws.cfg["eval"].get("compute") or ""})


def private_refused(commands) -> str:
    named = " and ".join(f"[eval] {k} (`{c}`)" if k else f"`{c}`" for k, c in commands)
    return (f"{named} cannot run on GitHub: held-out and final commands, and any that names {WS}/local, read private "
            "data, which everyone who can read the repository could then read. Nothing was scored, and nothing ran on "
            "this machine. Either set `private_on_hub = true` under [eval], if you accept that these commands read "
            "members' files on this machine, beside the App's key (then `ham freeze`, and restart the hub), or run "
            "`ham hub checks hub`")


def too_long(ws) -> str:
    e = ws.cfg["eval"]
    if e["timeout"] <= LONGEST:
        return ""
    return (f"[eval] cmd (`{e['cmd']}`) cannot run on GitHub: its timeout is {e['timeout']} s, and a job there ends at 6 "
            f"hours, so at most {LONGEST} s fit. Nothing was scored, and nothing ran on this machine. Either lower "
            "[eval] timeout, or set [eval] compute to score on the hub's cluster (then `ham freeze`, and restart the "
            "hub), or run `ham hub checks hub`")


def unmovable(ws) -> str:
    """Why this run's evaluators cannot run on GitHub, or ''. It does not ask whether the checks are there."""
    private = _private(ws)
    if private and ws.cfg["eval"].get("private_on_hub") is not True:
        return private_refused(private)
    return "" if names_local(ws.cfg["eval"]["cmd"]) or _on_cluster(ws) else too_long(ws)


def score_eval(hub, cmd, artifact) -> dict:
    """`score` with the run's [eval] settings, or NoVerdict when they ask for what GitHub does not have."""
    e = hub.ws.cfg["eval"]
    if e.get("compute") == "gpu":
        raise gate.NoVerdict("[eval] compute asks for a GPU: the cluster has no executor, and GitHub's "
                             "standard machine has none")
    why = too_long(hub.ws)
    if why:
        raise gate.NoVerdict(why)
    return score(hub, cmd, artifact, int(e["timeout"]))


def _compared(ws, champ) -> str:
    """Score the champion on GitHub, by the evaluator's own rules: why it does not hold there, or ''. NoVerdict when
    that gives no answer about GitHub's machine."""
    e, mode, known = ws.cfg["eval"], ws.cfg["problem"]["mode"], champ.get("score")
    res = gate.run_eval(ws, champ.get("stored") or champ["artifact"])
    who = f"the champion ({champ.get('source')}, recorded score {known})"
    after = ("No candidate is scored until this is settled: commit what the evaluator needs, or add it to the workflow "
             "(`ham hub checks hub` scores on this machine again)")
    if not res["ok"]:
        if not res.get("executor"):
            raise gate.NoVerdict(f"{who} could not be scored on GitHub: {res.get('error')}")
        last = (res.get("stderr_tail") or "").strip().rsplit("\n", 1)[-1][-200:]
        return f"{who} fails on GitHub: {res.get('error')}{f': {last}' if last else ''}. {after}"
    got = res["score"]
    if mode == "satisfy" or not gate._finite(known) or \
            abs(got - known) <= e["min_delta"] + 1e-9 * max(abs(got), abs(known)):
        return ""
    return (f"{who} scores {got} on GitHub, which differs by more than [eval] min_delta ({e['min_delta']}). A noisy "
            f"evaluator needs min_delta set to its noise. {after}")


def champion_differs(hub) -> str:
    """Why scores from GitHub cannot be compared with this run's, or '': the champion, scored there once. A file that
    is neither in git nor protected is seen in no other way, and every candidate would be blamed for it. The answer,
    good or bad, is kept for as long as the evaluator, the project's commit and the workflow stay as they are.
    NoVerdict, when GitHub gave no answer, is not kept."""
    ws = hub.ws
    champ = ws.state().get("champion")
    if not champ or names_local(ws.cfg["eval"]["cmd"]) or _on_cluster(ws):
        return ""
    repo = githubapp.remote_repo(hub.root, (hub.team() or {}).get("mirror") or "origin")
    try:
        flow = (workflow(repo) if repo else None) or b""
    except (HamError, http.client.HTTPException, OSError) as e:
        raise gate.NoVerdict(f"{NOT_RUN}: {e or type(e).__name__}")
    frozen = {rel: fp.get("sha") for rel, fp in ws.read_json(ws.p("frozen.json"), {}).items() if rel != f"{WS}/config.toml"}
    champ_id = {k: champ.get(k) for k in ("source", "score", "artifact", "stored", "commit")}
    key = hashlib.sha256(json.dumps([ws.cfg["eval"], frozen, rev(hub.root, "HEAD"), hashlib.sha256(flow).hexdigest(),
                                     champ_id], sort_keys=True, default=str).encode()).hexdigest()
    path = ws.p("local", "score_github.json")
    known = ws.read_json(path, {})
    if key not in known:
        there = copy.copy(ws)           # `hub checks github` asks before check_on is set
        there.offload = lambda cmd, artifact: score_eval(hub, cmd, artifact)
        why = _compared(there, champ)
        known = {**dict(list(known.items())[1 - ANSWERS:]),
                 key: {"champion": champ.get("source"), "why": why, "t": int(time.time())}}
        ws.write_json(path, known)
    return known[key]["why"]


# --------------------------------------------------------------------------- the trial

REPORT = "github_trial.md"
TITLES = {"run": "A check runs", "score": "A noisy score comes back whole", "together": f"{TRIAL_RUNS} runs at once",
          "log": "How soon a log can be read", "push": "Workflows started by a push to refs/ham/check/"}
# What a careless evaluator might print, long and with lines like GitHub's own, then its score and a number on stderr
NOISE = ("seq 1 40000; echo '##[error]Process completed with exit code 9.'; echo '::error::not an error'; "
         "echo '##[endgroup]'; echo 'Post job cleanup.'; echo score 32.5; echo 99 >&2")
NOISE_OUT = "".join(f"{i}\n" for i in range(1, 40001)) + ("##[error]Process completed with exit code 9.\n::error::not an "
                                                         "error\n##[endgroup]\nPost job cleanup.\nscore 32.5\n")
NOISE_ERR = "99\n"


def _part(state, text, **more) -> dict:
    return {"state": state, "text": text, **more}


def _brief(text, most=400) -> str:
    """A reason on one line; of a long one, how it starts and how it ends."""
    text = " ".join(str(text).split())
    return text if len(text) <= most else f"{text[:most // 2]} ... {text[-most // 2:]}"


def side_by_side(got) -> int:
    """The most runs that were at work at one moment, by GitHub's clock."""
    spans = [(g["began"], g["ended"]) for g in got if g.get("began") and g.get("ended")]
    return max((sum(b <= at < e for b, e in spans) for at, _ in spans), default=0)


def pushed_runs(repo, sha) -> list:
    """The runs GitHub lists for a commit. A dispatched run is listed under BRANCH's commit, so these are a push's."""
    got = githubapp.call(repo, "GET", f"/actions/runs?head_sha={sha}&per_page=100")
    return [r for r in got["workflow_runs"] if r.get("head_sha") == sha]


def _started(runs) -> dict:
    return _part("started", f"such a push started {runs[0].get('path')} ({runs[0].get('html_url')})")


def probe(hub, repo) -> tuple[bytes | None, str]:
    """The workflow that every push starts, as GitHub has it on PROBE, or (None, why there is none to use). A person
    puts it there, once: the App may not add a workflow. The branch for it is made here."""
    try:
        got = githubapp.call(repo, "GET", f"/contents/{PROBE_PATH}?ref={urllib.parse.quote(PROBE, safe='')}")
    except githubapp.GitHubError as e:
        if e.status != 404:
            raise
        rc, there, err = git_rc(hub.root, "ls-remote", f"{githubapp.WEB}/{repo}.git", f"refs/heads/{PROBE}",
                                env=githubapp.auth_env(repo), timeout=NET)
        if rc:
            raise HamError(f"could not look for the branch {PROBE}: {err[-300:]}")
        if not there:
            data = workflow(repo)
            if data is None:
                raise HamError(f"{PATH} is not on the default branch")
            push(hub.root, repo, f"{alone(hub.root, data)}:refs/heads/{PROBE}")
        return None, (f"no run was listed for the trial's {TRIAL_RUNS} commits, but that shows nothing without a workflow "
                      f"that every push starts. To add one, once, on the branch {PROBE}: open this, press Commit, and "
                      f"run `ham hub checks github` again: {new_file_url(repo, PROBE, PROBE_PATH, PROBE_TEXT)}")
    data = base64.b64decode(got["content"])
    if data.decode(errors="replace").split() != PROBE_TEXT.split():
        return None, (f"{PROBE_PATH} on the branch {PROBE} is not the file this trial gives, so it was not used: delete "
                      "that branch and run `ham hub checks github` again")
    return data, ""


def pushes(hub, repo, shas) -> dict:
    """Does a push to refs/ham/check/ start a workflow? `started` whenever a run is listed for a commit pushed there.
    `none` only beside a control: the same file in another commit, pushed to a branch AFTER the ref, whose run was
    listed, while none was for the ref's commit, then or GRACE seconds on. Anything else is `not known`."""
    for sha in shas:
        runs = pushed_runs(repo, sha)
        if runs:
            return _started(runs)
    data, why = probe(hub, repo)
    if data is None:
        return _part("not known", why)
    root, stop, nonce = hub.root, getattr(hub, "stop", None), secrets.token_hex(8)
    ours, control = (alone(root, data, PROBE_PATH, f"A trial: {what} ({nonce})") for what in ("the ref", "a branch"))
    ref, branch = f"refs/ham/check/{ours}", f"refs/heads/{PROBE}-{nonce}"
    try:
        push(root, repo, f"{ours}:{ref}")
        push(root, repo, f"{control}:{branch}")
        t0, took = time.time(), None
        while True:
            now = time.time() - t0              # before the looks: the last one at the ref is GRACE after the control's
            runs = pushed_runs(repo, ours)
            if runs:
                return _started(runs)
            if took is not None and now >= took + GRACE:
                return _part("none", f"such a push starts no workflow: the run of the same file pushed to a branch was "
                                     f"listed after {took:.1f} s, and none for the ref's commit {now - took:.0f} s later")
            if took is None:
                if pushed_runs(repo, control):
                    took = time.time() - t0
                elif now >= SEEN:
                    return _part("not known", f"the run that a push to a branch starts was not listed within {SEEN:g} s, "
                                              "so that none is listed for the ref shows nothing")
            if stop.wait(POLL) if stop is not None else time.sleep(POLL):
                return _part("not known", "stopped before there was an answer")
    finally:
        for made in (ref, branch):
            quietly(lambda: push(root, repo, f":{made}"))


def _score_part(got, nonce) -> dict:
    if got.get("error") or got.get("ok") is None:
        return _part("not known", f"its run gave no answer: {_brief(got.get('error') or 'stopped')}")
    if got.get("failed") not in (None, STEP):
        return _part("not known", f"it did not get to run: the step {got['failed']!r} failed ({got.get('url')})")
    if not got.get("log_read"):
        return _part("failed", f"its log could not be read within {TRIAL_LOG:g} s ({got.get('url')})")
    frame = unframed(got["log"], nonce)
    if frame is None:
        return _part("failed", f"it is not all there in the log, which has {len(got['log'])} characters ({got.get('url')})")
    code, out, err = frame
    if frame != (0, NOISE_OUT, NOISE_ERR):
        return _part("failed", f"what came back is not what was printed: exit {code}, {len(out)} characters on stdout for "
                               f"{len(NOISE_OUT)}, {len(err)} on stderr for {len(NOISE_ERR)} ({got.get('url')})")
    return _part("works", f"exit 0, and all {len(out)} characters on stdout and {len(err)} on stderr came back as printed")


def _together_part(got, passed, wall) -> dict:
    most = side_by_side(got)
    untimed = sum(not (g.get("began") and g.get("ended")) for g in passed)
    state = "failed" if len(passed) < len(got) else "not known" if untimed else "works" if most == len(got) else "failed"
    waits = ", ".join(str(g.get("queued", "?")) for g in got)
    errors = dict.fromkeys(_brief(g["error"], 200) for g in got if g.get("error"))
    return _part(state, f"{len(passed)} of {len(got)} passed, {most} at one moment, {wall:.0f} s in all; they waited "
                        f"{waits} s for a machine" + (f"; GitHub gave no times for {untimed}" if untimed else "")
                        + "".join(f"; {e}" for e in errors))


def _log_part(got) -> dict:
    """`longest`: the longest wait seen, in words."""
    waits = [g["log_after"] for g in got if g.get("log_read")]
    unread = sum(g.get("log_read") is False for g in got)
    how = f"asked every {POLL:g} s; a score waits {LOG_WAIT:g} s"
    never = f"{unread} not within {TRIAL_LOG:g} s"
    if not waits:
        return _part("not known", f"no log was read: {never if unread else 'no run got that far'} ({how})",
                     longest=f"over {TRIAL_LOG:g} s")
    return _part("works" if not unread and max(waits) <= LOG_WAIT else "failed",
                 f"read {', '.join(f'{w:.1f}' for w in waits)} s after the run was seen to end"
                 + (f", {never}" if unread else "") + f" ({how})",
                 longest=f"over {TRIAL_LOG:g} s" if unread else f"{max(waits):.1f} s")


def trial(hub, repo) -> dict:
    """Try all that checks and scores need of GitHub, on ham/main: TRIAL_RUNS runs at once, one with a noisy score, and
    then what a push starts. {part of TITLES: {"state", "text" (with the numbers measured), ...}}, where a part that
    fails keeps no other from being told."""
    from . import board
    root, stop, nonce = hub.root, getattr(hub, "stop", None), secrets.token_hex(8)
    main = git(root, "rev-parse", board.MAIN)
    # `run` deletes its commit's ref when it ends, so no two may share one: ham/main's files, and a message of its own
    shas = [git(root, "commit-tree", main + "^{tree}", "-p", main, "-m", f"A trial, run {n + 1} ({nonce})", env=WHEN)
            for n in range(TRIAL_RUNS)]
    cmds = [framed_cmd(f"{NOISE}; sleep {TRIAL_SLEEP}", "", nonce)] + [f"sleep {TRIAL_SLEEP}"] * (TRIAL_RUNS - 1)

    def one(sha, cmd) -> dict:
        try:
            return run(hub, "trial", sha, cmd, TRIAL_SLEEP + 60, full=True, log_wait=TRIAL_LOG)
        except Exception as e:                  # whatever it is, it is this run's failure and not the trial's
            return refused(f"{type(e).__name__}: {e}")
    t0 = time.time()
    with ThreadPoolExecutor(TRIAL_RUNS) as pool:
        try:
            got = list(pool.map(one, shas, cmds))
        except BaseException:                   # Ctrl-C: each run cancels itself and tidies up, and the pool waits for it
            if stop is not None:
                stop.set()
            raise
    wall, passed = time.time() - t0, [g for g in got if g.get("ok")]
    if passed:
        ran = _part("works", f"{len(passed)} of {len(got)} runs passed ({passed[0].get('url')})", url=passed[0].get("url"))
    else:                                       # the last one's words, not the first's: those are the noise
        why = next((g["error"] for g in got if g.get("error")), None) or got[-1].get("tail") or "stopped"
        ran = _part("failed", f"none of {len(got)} runs passed: {_brief(why)}")
    parts = {"run": ran, "score": _score_part(got[0], nonce), "together": _together_part(got, passed, wall),
             "log": _log_part(got)}
    try:
        parts["push"] = pushes(hub, repo, shas)
    except Exception as e:                      # refused, or GitHub is away: the other parts stand
        parts["push"] = _part("not known", f"it could not be found out: {_brief(str(e) or type(e).__name__)}")
    return parts


def report(repo, parts) -> str:
    """The trial as a page. It names the address that was asked, so that a stand-in's cannot pass for GitHub's."""
    rows = []
    for part, p in parts.items():
        text = " ".join(p["text"].split()).replace("|", "\\|")
        rows.append(f"| {TITLES[part]} | {p['state']} | {text} |\n")
    return (f"# Trial of checks on GitHub\n\n{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}, repository {repo}, asked "
            f"at {githubapp.API}\n\n| What | Result | Measured |\n|---|---|---|\n{''.join(rows)}")


def decide(parts, rounds) -> tuple[str, list]:
    """(why checks may not go to GitHub after this trial, or '', and what the owner should know if they do)."""
    state = {part: p["state"] for part, p in parts.items()}
    if state["run"] != "works":
        return "no run passed", []
    if state["push"] == "started":
        return ("a push to refs/ham/check/ starts workflows, so code that nobody checked could meet the project's "
                "secrets"), []
    if state["score"] == "failed" and rounds:
        return "a score does not come back whole, and this run has rounds to score", []
    if state["score"] == "not known" and rounds:
        return "it is not known whether a score comes back whole, and this run has rounds to score: run it again", []
    notes = []
    if state["score"] == "failed":
        notes.append("a score does not come back whole: this run has no rounds, so its checks can go there, but rounds "
                     "could not be scored there")
    if state["together"] == "failed":
        notes.append("the runs did not all pass side by side: keep `parallel` at 1 under [board]")
    if state["log"] != "works":
        notes.append(f"the longest wait for a log was {parts['log']['longest']}, and a score waits {LOG_WAIT:g} s (LOG_WAIT in "
                     "hamstercule/actions.py): one whose log comes later is not read, and is tried again")
    unknown = [TITLES[part] for part, st in state.items() if st == "not known"]
    if unknown:
        notes.append(f"still not known: {'; '.join(unknown)}")
    return "", notes


def turn_on(hub, out=print) -> int:
    """`ham hub checks github`: see that everything is there, make the trial and write its report, and only then
    switch, if nothing it found speaks against it (`decide`)."""
    team = hub.team() or {}
    repo = githubapp.remote_repo(hub.root, team.get("mirror") or "origin")
    if not (team.get("github_app") and repo):
        raise HamError("checks on GitHub need the run to publish as a GitHub App: `ham hub app <owner>`, then "
                       "`ham hub mirror <owner/repo>`")
    ws = hub.ws
    rounds = ws.cfg["problem"]["mode"] != "none" and ws.cfg["eval"]["cmd"] and ws.p("frozen.json").exists()
    why = unmovable(ws) if rounds else ""
    if why:
        out(f"checks stay where they are: {why}")
        return 1
    data = workflow(repo)
    why = unfit(data.decode(errors="replace")) if data is not None else ""
    if data is None or why:
        where = githubapp.call(repo, "GET", "").get("default_branch") or "main"
        if why:
            out(f"{PATH} in {repo} cannot be used: {why}. The one it should follow:\n\n{template()}")
        else:
            out(f"One thing first: the workflow that runs the checks. Open this, read it, and press Commit "
                f"(on {where}):\n\n  {new_file_url(repo, where)}\n\nThen run this again.")
        return 1
    out(f"trying it: {TRIAL_RUNS} short runs on ham/main at once, and 1 more if {PROBE} holds the probe (a few minutes) ...")
    parts = trial(hub, repo)
    for part, p in parts.items():
        out(f"  {TITLES[part]}: {p['state']}. {p['text']}")
    ws.write_text(ws.p(REPORT), report(repo, parts))
    out(f"written to {WS}/{REPORT}")

    def stay(why) -> int:
        if (hub.team() or {}).get("check_on") == "github":
            out(f"checks were on GitHub already and are not switched off: {why}. To run them on this machine again: "
                "`ham hub checks hub`")
        else:
            out(f"checks stay where they are: {why}")
        return 1
    why, notes = decide(parts, rounds)
    if why:
        return stay(why)
    if rounds:
        if ws.state().get("champion"):
            out("comparing the champion's score there with the recorded one ...")
        try:
            why = champion_differs(hub)
        except gate.NoVerdict as e:
            why = str(e)
        if why:
            return stay(why)
    switch(hub, "github")
    for note in notes:
        out(note)
    if rounds and ws.cfg["eval"].get("private_on_hub") is True:
        out("private_on_hub is true: held-out and final commands go on reading members' files on this machine")
    out(f"checks now run in {repo}'s GitHub Actions, never on this machine: {parts['run']['url']}")
    return 0


def switch(hub, where):
    with hub.ws.lock():
        team = hub.team()
        team.pop("check_on", None)
        if where == "github":
            team["check_on"] = "github"
        hub.save_team(team)
