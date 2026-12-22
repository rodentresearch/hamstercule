"""Board checks in the repository's own GitHub Actions, so that agents' code never runs on the hub.

With `ham hub checks github`, every check of the board (board.run_check) goes this way: the merged change is pushed
to a ref that is no branch, a workflow is started on it, and its outcome is the check's. The workflow is a file the
owner puts on the project's default branch (templates/ham-check.yml). Three things keep the agents' code from
anything worth having:

- the change is pushed to refs/ham/check/<commit>: GitHub starts the project's other workflows, which may hold
  secrets, only for branches and tags;
- the workflow holds no secret and a token that only reads (one that names a secret is refused here);
- it runs on ham/checks, a branch that holds the workflow file and nothing else. On the default branch, a run could
  leave something in the cache that the project's real workflows later restore.

A check GitHub could not run is no verdict (board.INFRA): the change waits and is tried again, and it is never run
on the hub instead.

The candidates of score rounds go the same way (`score`): the project and the one artifact as a commit, the frozen
evaluator as the command. Its result is the evaluator's own exit code and output, or gate.NoVerdict."""
from __future__ import annotations

import base64
import hashlib
import http.client
import os
import re
import secrets
import shlex
import stat
import threading
import time
import urllib.parse
import zlib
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
LOG_WAIT = 30.0                 # seconds a log GitHub does not give is asked for again, when it holds a score
CLOSING = "##[error]Process completed with exit code"      # GitHub's last line on a step whose command failed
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
    if re.search(r"\$\{\{[^}]*\bsecrets\b", text) or re.search(r"^\s*secrets\s*:", text, re.M):
        return "it uses a secret, which the agents' code it runs could read"
    if re.search(r":\s*[\"']?write(-all)?\b", text):
        return "it asks for a permission to write"
    if not re.search(r"^permissions\s*:", text, re.M):
        return "it does not limit its token (`permissions:` with `contents: read`)"
    if not re.search(rf"^\s*-?\s*name\s*:\s*[\"']?{STEP}[\"']?\s*$", text, re.M):
        return f"it has no step named {STEP!r}, whose outcome is the check's"
    return ""


def new_file_url(repo, branch) -> str:
    """GitHub's page for a new file, filled in: the person reads it and presses Commit."""
    q = urllib.parse.urlencode({"filename": PATH, "value": template()})
    return f"{githubapp.WEB}/{repo}/new/{urllib.parse.quote(branch)}?{q}"


def alone(root, data) -> str:
    """A commit with no parent that holds the workflow file and nothing else."""
    with githubapp.scratch_index() as env:
        src = Path(env["GIT_INDEX_FILE"]).with_name(FILE)
        src.write_bytes(data)
        blob = git(root, "hash-object", "-w", "--no-filters", str(src))
        git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{PATH}", env=env)
        return git(root, "commit-tree", git(root, "write-tree", env=env), "-m", "The workflow that runs checks", env=WHEN)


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
    end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("##[error]Process completed with")),
               None)
    if end is None:
        end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == "Post job cleanup."), len(lines))
    env = listed(lines)
    start = next((i + 1 for i in range(env, end) if lines[i] == "##[endgroup]"), 0) if env is not None else 0
    return "\n".join(lines[start:end])


def closed(log) -> int | None:
    """The exit code in GitHub's closing line on a failed check, or None. Only what follows the environment GitHub
    lists counts: the command is in that, and may hold such a line itself."""
    lines = plain(log)
    env = listed(lines)
    codes = [m[1] for ln in lines[env:] if (m := re.match(re.escape(CLOSING) + r" (-?\d+)", ln))] if env is not None else []
    return int(codes[-1]) if codes else None


def job_log(repo, job, again=False, stop=None) -> tuple[str, bool]:
    """(a job's log, True), or (why there is none, False); with `again`, once it was asked for during LOG_WAIT."""
    until = time.time() + (LOG_WAIT if again else 0)
    lost = (HamError, http.client.HTTPException) if again else HamError         # the second: cut off on its way
    while True:
        try:
            return githubapp.call(repo, "GET", f"/actions/jobs/{job['id']}/logs", raw=True).decode(errors="replace"), True
        except lost as e:
            left = min(POLL, until - time.time())
            if left <= 0 or (stop.wait(left) if stop is not None else time.sleep(left)):
                return f"(its log could not be read: {e})", False


def outcome(repo, run_id, timeout, full=False, stop=None) -> dict:
    """What a finished run came to, as a check's result. With `full` also what a score is read from: `log` (all the
    check said), `log_read`, `closed` (see there) and `failed`, the first step that failed."""
    jobs = githubapp.call(repo, "GET", f"/actions/runs/{run_id}/jobs")["jobs"]
    job = next((j for j in jobs if any(s.get("name") == STEP for s in j.get("steps") or [])), jobs[0] if jobs else None)
    if not job:
        return refused("the run had no job")
    steps = {s.get("name"): s.get("conclusion") for s in job.get("steps") or []}
    began, ended, made = _time(job.get("started_at")), _time(job.get("completed_at")), _time(job.get("created_at"))
    out = {**({"seconds": round(ended - began, 1)} if began and ended else {}),
           **({"queued": round(max(0.0, began - made), 1)} if began and made else {}), "url": job.get("html_url")}
    log, read = job_log(repo, job, full, stop)
    failed = [n for n, c in steps.items() if c == "failure"]
    if full:
        out.update(log=said(log), log_read=read, closed=closed(log) if read else None,
                   failed=failed[0] if failed else None)
    if job.get("conclusion") == "success" and steps.get(STEP) == "success":
        return {**out, "ok": True, "exit": 0, "tail": said(log)[-3000:]}
    if not failed or failed[0] in SETUP:        # canceled, no machine, or the change could not be fetched
        why = f"the step {failed[0]!r} failed" if failed else f"the run ended as {job.get('conclusion')!r}"
        return {**out, **refused(f"{why} ({job.get('html_url')})")}
    codes = re.findall(r"##\[error\]Process completed with exit code (\d+)", log)
    code = int(codes[-1]) if codes else 1
    if failed[0] == STEP and code in (124, 137):
        return {**out, "ok": False, "exit": None, "timed_out": timeout, "tail": said(log)[-3000:]}
    return {**out, "ok": False, "exit": code,
            "tail": ("" if failed[0] == STEP else f"the step {failed[0]!r}, before the check, failed:\n") + said(log)[-3000:]}


def refused(why) -> dict:
    text = f"{NOT_RUN}: {why}"
    return {"ok": False, "exit": None, "tail": text, "error": text}


def run(hub, name, commit, cmd, timeout, full=False) -> dict:
    """Run one check on `commit` in GitHub Actions and wait for it. `full`: see outcome."""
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
            return {"seconds": round(time.time() - t0, 1), **outcome(repo, run_id, timeout, full, stop)}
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
    except HamError:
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
    want = {}
    for rel, fp in sorted(frozen.items()):
        if rel in (f"{WS}/config.toml", f"{WS}/problem.md") or rel.startswith(githubapp.WORKFLOWS):
            continue
        if rel.startswith(WS + "/"):        # it would be missing there, and the candidate would be blamed for it
            raise gate.NoVerdict(f"{rel} is protected but in {WS}/, which is not sent to GitHub: keep it elsewhere")
        if rel not in tree:
            raise gate.NoVerdict(f"{rel} is protected but not in git")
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
                             + (f" and {len(edited) - 10} more" if len(edited) > 10 else ""))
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


def turn_on(hub, out=print) -> int:
    """`ham hub checks github`: see that everything is there, try it once on ham/main, and only then switch."""
    from . import board
    team = hub.team() or {}
    repo = githubapp.remote_repo(hub.root, team.get("mirror") or "origin")
    if not (team.get("github_app") and repo):
        raise HamError("checks on GitHub need the run to publish as a GitHub App: `ham hub app <owner>`, then "
                       "`ham hub mirror <owner/repo>`")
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
    out("trying it: one run on ham/main that does nothing (a minute or so) ...")
    got = run(hub, "trial", git(hub.root, "rev-parse", board.MAIN), "true", 60)
    if not got.get("ok"):
        out(f"that did not work, so checks stay where they are: {got.get('tail') or 'stopped'}")
        return 1
    switch(hub, "github")
    out(f"checks now run in {repo}'s GitHub Actions, never on this machine: {got.get('url')}")
    return 0


def switch(hub, where):
    with hub.ws.lock():
        team = hub.team()
        team.pop("check_on", None)
        if where == "github":
            team["check_on"] = "github"
        hub.save_team(team)
