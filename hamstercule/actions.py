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
on the hub instead."""
from __future__ import annotations

import base64
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

from . import githubapp
from .gitio import NET, git, git_rc
from .ws import HamError

FILE = "ham-check.yml"
PATH = githubapp.WORKFLOWS + FILE
BRANCH = "ham/checks"
STEP = "Run the check"          # the step whose outcome is the check's
SETUP = ("Set up job", "Get the change")        # steps before any of the project's own code: failing is no verdict
NOT_RUN = "not run on GitHub Actions"           # in board.INFRA
POLL, QUEUE, PATIENCE = 5.0, 3600, 600          # seconds: between looks, for a machine, without an answer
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


def said(log) -> str:
    """The check's own part of a job's log: without GitHub's times, what GitHub did to set the machine up, and what
    follows the check. GitHub opens the step by listing its environment, up to an `##[endgroup]`."""
    lines = [re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?", "", ln) for ln in log.splitlines()]
    end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("##[error]Process completed with")),
               None)
    if end is None:
        end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == "Post job cleanup."), len(lines))
    env = next((i for i, ln in enumerate(lines) if re.fullmatch(r"\s+HAM_SECONDS: \d+", ln)), None)
    start = next((i + 1 for i in range(env, end) if lines[i] == "##[endgroup]"), 0) if env is not None else 0
    return "\n".join(lines[start:end])


def outcome(repo, run_id, timeout) -> dict:
    """What a finished run came to, as a check's result."""
    jobs = githubapp.call(repo, "GET", f"/actions/runs/{run_id}/jobs")["jobs"]
    job = next((j for j in jobs if any(s.get("name") == STEP for s in j.get("steps") or [])), jobs[0] if jobs else None)
    if not job:
        return refused("the run had no job")
    steps = {s.get("name"): s.get("conclusion") for s in job.get("steps") or []}
    began, ended, made = _time(job.get("started_at")), _time(job.get("completed_at")), _time(job.get("created_at"))
    out = {**({"seconds": round(ended - began, 1)} if began and ended else {}),
           **({"queued": round(max(0.0, began - made), 1)} if began and made else {}), "url": job.get("html_url")}
    try:
        log = githubapp.call(repo, "GET", f"/actions/jobs/{job['id']}/logs", raw=True).decode(errors="replace")
    except HamError as e:
        log = f"(its log could not be read: {e})"
    if job.get("conclusion") == "success" and steps.get(STEP) == "success":
        return {**out, "ok": True, "exit": 0, "tail": said(log)[-3000:]}
    failed = [n for n, c in steps.items() if c == "failure"]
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


def run(hub, name, commit, cmd, timeout) -> dict:
    """Run one check on `commit` in GitHub Actions and wait for it."""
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
            return {"seconds": round(time.time() - t0, 1), **outcome(repo, run_id, timeout)}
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
    rc, _, err = git_rc(root, "push", "-q", f"{githubapp.WEB}/{repo}.git", *specs, env=githubapp.auth_env(repo), timeout=NET)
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
