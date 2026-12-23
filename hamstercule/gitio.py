"""Git plumbing shared by the hub, the nodes and the workflows. Everything shells out to `git`."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from .ws import WS, HamError

STATE, CHAMPION = "refs/heads/ham/state", "refs/heads/ham/champion"
IDENT = {"GIT_AUTHOR_NAME": "ham", "GIT_AUTHOR_EMAIL": "ham@localhost",
         "GIT_COMMITTER_NAME": "ham", "GIT_COMMITTER_EMAIL": "ham@localhost"}


NET = 120       # seconds a fetch or push may take before it is given up: a hung remote must not hang the hub


_USERINFO = re.compile(r"([a-z][a-z0-9+.-]*://)[^/@\s]+@", re.I)


def scrub_url(text: str) -> str:
    """Text with the user and password taken out of any URL in it: git puts the remote's address in its errors,
    and an error ends up in logs, events and status pages."""
    return _USERINFO.sub(r"\1***@", text)


def _words(args, n):
    return scrub_url(" ".join(str(a) for a in args[:n]))


def git(cwd, *args, check=True, env=None, binary=False, timeout=600, raw=False):
    """Run git and give its output. Text is stripped of surrounding whitespace unless `raw` (a file's contents,
    or -z output, where leading and trailing whitespace is part of the answer)."""
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env={**os.environ, **(env or {})},
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        if check:
            raise HamError(f"git {_words(args, 2)} did not finish within {timeout}s")
        return b"" if binary else ""
    if check and p.returncode:
        raise HamError(f"git {_words(args, 3)} failed: "
                       f"{scrub_url(p.stderr.decode(errors='replace').strip()[-400:])}")
    if binary:
        return p.stdout
    out = p.stdout.decode(errors="replace")
    return out if raw else out.strip()


def git_rc(cwd, *args, env=None, timeout=600) -> tuple[int, str, str]:
    """For commands whose exit code is an answer and not an error (merge-tree, merge-base --is-ancestor)."""
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env={**os.environ, **(env or {})},
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"git {_words(args, 2)} did not finish within {timeout}s"
    return p.returncode, p.stdout.decode(errors="replace").strip(), scrub_url(p.stderr.decode(errors="replace").strip())


def _batch(cwd, mode, shas):
    """One `git cat-file` over many objects. A git that fails or hangs is an error, not an empty answer: an empty
    answer would read as "no such files" and let them through every size check."""
    try:
        p = subprocess.run(["git", "cat-file", mode], cwd=cwd, capture_output=True,
                           input=("\n".join(shas) + "\n").encode(), timeout=600)
    except subprocess.TimeoutExpired:
        raise HamError("git cat-file did not finish within 600s")
    if p.returncode:
        raise HamError(f"git cat-file failed: {p.stderr.decode(errors='replace').strip()[-400:]}")
    return p.stdout


def blob_sizes(cwd, shas) -> dict:
    """The sizes of many objects from one `git cat-file`, not one process per file: {sha: bytes}."""
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {}
    data = _batch(cwd, "--batch-check=%(objectname) %(objectsize)", shas)
    out = {}
    for line in data.decode(errors="replace").splitlines():
        sha, _, size = line.partition(" ")
        if size.isdigit():
            out[sha] = int(size)
    return out


def read_blobs(cwd, shas) -> dict:
    """The contents of many blobs from one `git cat-file --batch`: {sha: bytes}. A missing one is left out."""
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {}
    data, out, i = _batch(cwd, "--batch", shas), {}, 0
    for sha in shas:                    # each answer: "<sha> <type> <size>\n<content>\n", or "<sha> missing\n"
        j = data.find(b"\n", i)
        if j < 0:
            break
        head = data[i:j].split()
        if len(head) < 3:
            i = j + 1
            continue
        size = int(head[2])
        out[sha] = data[j + 1:j + 1 + size]
        i = j + 1 + size + 1
    return out


def rev(cwd, name):
    return git(cwd, "rev-parse", "-q", "--verify", "--end-of-options", f"{name}^{{commit}}", check=False) or None


def strip_workspace(cwd, sha, parent, message, index) -> str:
    """A commit with sha's tree minus the workspace: code and workspace state never share a commit."""
    env = {"GIT_INDEX_FILE": str(index), **IDENT}
    Path(index).unlink(missing_ok=True)
    try:
        git(cwd, "read-tree", sha, env=env)
        git(cwd, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", WS, env=env)
        tree = git(cwd, "write-tree", env=env)
    finally:
        Path(index).unlink(missing_ok=True)
    if parent and git(cwd, "rev-parse", f"{parent}^{{tree}}") == tree:
        return parent
    return git(cwd, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message, env=env)
