"""Landed work reaches the running hub and its executors, on a run whose project is Hamstercule itself.

The hub runs the code of the clone this package is imported from (`HERE`: ~/hamstercule on a hub machine), and
lands work on ham/main of the run's own clone. When the run's project is Hamstercule, each time ham/main moves
the hub brings it into HERE and restarts onto it (`Follow`):

1. it fetches ham/main into HERE (objects only: nothing it runs changes yet) and tries the new commit in a copy
   of its own: every module of the package must import there, and `ham --help` must answer;
2. at a safe moment (no check, merge or evaluation under way: it takes the hub's `busy` lock and keeps it), it
   stops serving, publishes, moves HERE forward to the new commit (fast-forward only) and execs its own command
   line again. Leases, the board, the round and the compute queue are on disk, so nothing is lost;
3. the new process says it started (`boot`), and once it has served a full cycle that it is well (`healthy`).
   If it fails before that, or the process ends before that (the service manager starts it again, and `boot`
   finds the start unfinished), HERE goes back to the commit it was on and the old code runs again.

A commit that could not be taken is kept in `local/selfupdate.json` and said on the status page; the next commit
that lands is tried. The hub tells each executor which commit it runs (in the answer to its beat). An executor
on another commit takes no new job (`draining`), and once its last job has ended fetches that commit from the hub
as a git bundle, tries it the same way and restarts onto it (`Keep`).

Nothing moves unless HERE is a git clone of its own (not the run's clone) with no uncommitted change to a tracked
file, and the new commit follows the one it has. Anything else (a clone someone works in, a commit ham/main does
not have) is left as it is, and said. `self_update = false` under [team] in config.toml turns it off.

Several processes may run from one clone HERE (a hub and worker nodes on one machine, or the nodes of several
agent programs). They take turns: every git command that changes HERE runs under `clone_lock`, a node holds
`Active` (shared) while any of its tasks run, and moves HERE only with `try_exclusive_active`. A process that finds
HERE already moved by a sibling restarts onto it without moving anything, and its marker says so (`moved_head`
false); then it never moves HERE back either, and a failed start is recorded as `rollback_failed` instead.

The hubs of other runs on the machine (and their index) import from HERE too, and never move it: every clock tick
each looks whether HERE has moved past the commit it imported to one that the process that moved it started on and
found well (shared record `ok`), and at the same safe moment restarts onto it (`moved_by_sibling`, `join`). When that
start fails, HERE stays where it is and the process runs the commit it ran before from a copy of its own in its
workspace (`run_copy`, marker `copy`), until a later commit reaches HERE and is found well.

With HAM_RELEASE_ALLOWLIST set in a process's environment (hub, index, node or executor, each its own), that process
tries and moves to only the commits listed in that file (`approval`, which gives its grammar; deploy/stage-release.sh
reads the same). Keep it outside every clone; one that the group or others can write approves nothing. It is read at
every decision, the last one under the clone's lock right before the restart. A commit not listed, or a list that
cannot be used, leaves the process at work on the code it has: nothing is recorded as failed, and the commit is taken
once it is listed. Only the commit ham/main is at is looked at, not listed ones before it. Code already installed in
HERE is not checked when a process starts, and the process may restart onto it (`exec_again`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

try:
    import fcntl
except ImportError:                                 # not POSIX: every lock below is a no-op
    fcntl = None

from .gitio import git, git_rc, rev
from .ws import HamError

COPY = "HAM_SELFUPDATE_COPY"                        # "<clone>\n<commit>": run from a copy of <commit> (`run_copy`)
_PKG = Path(__file__).resolve().parent.parent       # the folder this package was imported from
_COPIED = os.environ.pop(COPY, "").split("\n")      # popped: no command this process starts runs a copy
_COPIED = (Path(_COPIED[0]), _COPIED[1]) if len(_COPIED) == 2 and all(_COPIED) else None
HERE = _COPIED[0] if _COPIED else _PKG              # the clone this process runs (and follows, from a copy)
MARK = "selfupdate.json"
MAIN = "refs/heads/ham/main"
MARKERS = ("hamstercule/hub.py", "bin/ham")         # a project with these is Hamstercule
LOCK = "ham-selfupdate.lock"                        # in the clone's git common dir: one git command on it at once
ACTIVE = "ham-selfupdate-active.lock"               # shared while a process runs tasks on the clone's code
MOVING = "ham-selfupdate-moving.lock"               # held while a process moves the clone (`moving`)
COMMITS = "ham-selfupdate-commits.json"             # shared per-clone commit states (trying, ok, failed)
SIBLING_GRACE = 300                                 # seconds a sibling's `trying` start is waited for
ALLOWLIST = "HAM_RELEASE_ALLOWLIST"                 # absolute path of the commits that may be taken (`approval`)
# A line of it that lists a commit. deploy/stage-release.sh has the same: change both.
LISTED = re.compile(rb"([0-9a-fA-F]{40}|[0-9a-fA-F]{64})(\s+#.*|\s*)")
_RAN: dict = {}                                     # {clone: the commit this process runs of it} (`running`)

# Run in a copy of the new commit: every module imports, and the command line answers. Its own folder is first on
# sys.path (cwd, and PYTHONPATH), and it checks that the package came from there and not from the running clone.
TRY = r"""
import importlib, os, pkgutil, sys
import hamstercule
where, want = os.path.realpath(hamstercule.__file__), os.path.realpath(sys.argv[1])
if not where.startswith(want + os.sep):
    raise SystemExit(f"imported {where}, not the copy under test in {want}")
for m in pkgutil.iter_modules(hamstercule.__path__):
    if m.name != "__main__":
        importlib.import_module("hamstercule." + m.name)
from hamstercule import cli
try:
    cli.main(["--help"])
except SystemExit as e:
    if e.code:
        raise
"""


def head(d=HERE) -> str | None:
    """The commit `d` has checked out, when `d` is the top of a git clone; else None."""
    rc, top, _ = git_rc(d, "rev-parse", "--show-toplevel")
    if rc or not top or Path(top).resolve() != Path(d).resolve():
        return None
    return rev(d, "HEAD")


def running(d=HERE) -> str | None:
    """The commit this process runs of the clone `d`: the one it imported, also when that is a copy (`run_copy`).
    Read it once, at the start: `d` may move under the process later."""
    at = Path(d).resolve()
    got = _COPIED[1] if _COPIED and at == HERE.resolve() else head(d)
    _RAN.setdefault(at, got)                # the first read is the one from the start (`exec_again`)
    return got


def _dirty_status(d=HERE) -> tuple[list[str], str]:
    """The tracked paths with uncommitted changes in `d`, and why git could not tell ('' when it could)."""
    if head(d) is None:
        return [], f"{d} is not a git clone of its own"
    rc, out, err = git_rc(d, "status", "--porcelain", "--untracked-files=no")
    if rc:
        return [], f"git status in {d} failed: {err[-200:]}"
    # git_rc strips its output, so the first line may have lost the leading space of its status columns
    # (" M path" reads "M path"): take what follows the status word, not a fixed three characters
    return [ln.split(None, 1)[-1] for ln in out.splitlines() if ln.strip()], ""


def unmovable(d=HERE, status=None) -> str:
    """Why the code in `d` cannot be moved to another commit, or ''. `status`: what _dirty_status(d) gave."""
    paths, why = status if status is not None else _dirty_status(d)
    if why:
        return why
    if paths:
        return f"{d} has uncommitted changes ({', '.join(paths[:5])})"
    return ""


def git_common(d) -> Path | None:
    """The git common dir of the clone `d` (shared by all its worktrees), or None when `d` is not a git clone."""
    if not Path(d).is_dir():
        return None
    rc, out, _ = git_rc(d, "rev-parse", "--git-common-dir")
    if rc or not out:
        return None
    return (Path(d) / out).resolve()


def _lockfd(d, name):
    """An open fd on the lock file `name` in the git common dir of `d`; None when there is nothing to lock (not
    POSIX, not a git clone, or the file cannot be opened: git itself then fails on that clone and says why)."""
    common = git_common(d) if fcntl is not None else None
    if common is None:
        return None
    try:
        return os.open(common / name, os.O_RDWR | os.O_CREAT, 0o666)   # Python opens it close-on-exec
    except OSError:
        return None


def _flock(fd, op) -> bool:
    """Lock `fd`: False only when LOCK_NB was asked and another open file description holds a conflicting lock.
    A file system that does not lock (ENOLCK) counts as locked."""
    try:
        fcntl.flock(fd, op)
        return True
    except BlockingIOError:
        return False
    except OSError:
        return True


def _close(fd):
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


@contextmanager
def clone_lock(d=HERE):
    """Hold the exclusive lock of the clone `d` (blocking) while git fetches into it, merges or resets it, so that
    processes run from one clone never run git on it at once. Not reentrant: do not nest it."""
    fd = _lockfd(d, LOCK)
    if fd is None:
        yield
        return
    try:
        _flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        _close(fd)


class Active:
    """Held (LOCK_SH, blocking) by a process while any of its tasks run on the code of the clone `d`: no process
    moves that clone meanwhile (see `try_exclusive_active`). `acquire` and `release` may be called any number of
    times, from any thread. When `d` is not a git clone, or on a platform without fcntl, nothing is locked.

    flock locks belong to an open file description, not to a process: a process that holds its own `Active` and
    asks `try_exclusive_active` is refused by itself, so it releases its `Active` first. Python opens files
    close-on-exec, so `exec_again()` lets every lock go."""

    def __init__(self, d=HERE):
        self.d = Path(d)
        self.held, self._fd, self._mu = False, None, threading.Lock()

    def acquire(self):
        with self._mu:
            if self.held:
                return
            fd = _lockfd(self.d, ACTIVE)
            if fd is not None:
                _flock(fd, fcntl.LOCK_SH)
            self._fd, self.held = fd, True

    def release(self):
        with self._mu:
            if not self.held:
                return
            if self._fd is not None:
                _close(self._fd)
            self._fd, self.held = None, False

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def try_exclusive_active(d=HERE):
    """Try to take the active lock of the clone `d` exclusively, without waiting: an open fd that holds it (close
    it, or `release_exclusive(fd)`), or None while another open file description holds it shared (an `Active`,
    this process's own included: release that first). With nothing to lock, an fd on os.devnull."""
    fd = _lockfd(d, ACTIVE)
    if fd is None:
        return os.open(os.devnull, os.O_RDONLY)
    if not _flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB):
        os.close(fd)
        return None
    return fd


def release_exclusive(fd):
    if fd is not None:
        _close(fd)


@contextmanager
def moving(d=HERE):
    """Held (LOCK_EX) by a process that has the exclusive active lock of the clone `d` while it fetches, tries and
    merges the hub's commit (`Keep.take`), so that a sibling refused that lock can tell (`sibling_moving`) it is
    being moved rather than held by a task. Like every lock here it is let go on exec, so a restart frees it."""
    fd = _lockfd(d, MOVING)
    if fd is None:
        yield
        return
    try:
        _flock(fd, fcntl.LOCK_EX)           # blocks only for a sibling's probe, which lets go at once
        yield
    finally:
        _close(fd)


def sibling_moving(d=HERE) -> bool:
    """Is another process moving the clone `d` (holding `moving`) now? Probes without waiting; False when there
    is nothing to lock."""
    fd = _lockfd(d, MOVING)
    if fd is None:
        return False
    try:
        return not _flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    finally:
        _close(fd)


def approval(commit) -> str:
    """Why `commit` may not be tried or run yet, or '' (always, with no HAM_RELEASE_ALLOWLIST). The file is read
    each time. It must be a regular file that neither the group nor others can write. Blank lines, and lines whose
    first character after any whitespace is `#`, say nothing; every other line is a full commit id (40 or 64 hex
    digits, in either case), alone or followed by whitespace and a `# comment`. One line that is anything else, and
    the whole file approves nothing. Never a failure to remember (`fail`): the maintainer may list the commit any
    moment."""
    name = os.environ.get(ALLOWLIST)
    if name is None:
        return ""
    wait = "waiting for release approval: "
    try:
        if not os.path.isabs(name):
            return f"{wait}{ALLOWLIST} is not an absolute path"
        # what is checked is what is read; O_NONBLOCK: a fifo would block here
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                return f"{wait}{ALLOWLIST} is not a regular file"
            if mode & 0o022:
                return f"{wait}others can write the file {ALLOWLIST} names, so it approves nothing: chmod go-w it"
            with open(fd, "rb", closefd=False) as f:
                lines = f.read().split(b"\n")
        finally:
            os.close(fd)
    except (OSError, ValueError) as e:
        return f"{wait}{ALLOWLIST} cannot be read ({type(e).__name__})"
    listed = set()
    for n, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith(b"#"):
            continue
        m = LISTED.fullmatch(line)
        if not m:
            return f"{wait}line {n} of {ALLOWLIST} is not a full commit id, so none of it counts"
        listed.add(m[1].decode().lower())
    return "" if commit and commit in listed else f"{wait}not listed in {ALLOWLIST}"


def not_runnable(d, commit) -> str:
    """Why starting the code in `d` now would not run `commit`, approved, or ''. The last check before a restart:
    the caller holds `clone_lock(d)`, and keeps it until the restart is made."""
    at = rev(d, "HEAD")
    if at != commit:
        return f"{d} is at {str(at)[:10]} now, not {commit[:10]}"
    return approval(commit)


def follows(d, old, new) -> bool:
    return git_rc(d, "merge-base", "--is-ancestor", old, new)[0] == 0


def trial(d, commit, timeout=300) -> str:
    """Try `commit` of the clone `d` in a copy of its own: '' when every module of the package imports and
    `ham --help` answers, else what went wrong."""
    from .compute import untar
    tmp = Path(tempfile.mkdtemp(prefix="ham-selfupdate-"))
    try:
        untar(git(d, "archive", "--format=tar", commit, binary=True), tmp)
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONSAFEPATH", "PYTHONPATH", "PYTHONHOME")}
        env["PYTHONPATH"] = str(tmp)
        p = subprocess.run([sys.executable, "-c", TRY, str(tmp)], cwd=tmp, env=env, capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if p.returncode:
            return "it does not import: " + ((p.stderr or p.stdout).strip()[-400:] or f"exit {p.returncode}")
        return ""
    except subprocess.TimeoutExpired:
        return f"importing it took more than {timeout}s"
    except (HamError, OSError, ValueError) as e:
        return f"could not try it: {e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- the marker: what the last restart onto new code was, and how it went ---------------------------------
def read(path) -> dict:
    try:
        got = json.loads(Path(path).read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path, m):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(m, indent=1))
    os.replace(tmp, path)


def fail(path, commit, why):
    """Remember that `commit` could not be taken, and why: it is not tried again, and the status page says so."""
    m = read(path)
    m.update(phase="ok", failed={"commit": commit, "why": str(why)[:600], "at": int(time.time())})
    write(path, m)


def commit_state(d, sha) -> dict | None:
    """What processes on the clone `d` know of `sha` (`trying`, `ok` or `failed`), read without locking from
    `<git_common(d)>/ham-selfupdate-commits.json` (writers replace it atomically); None when unknown."""
    if not sha:
        return None
    common = git_common(d)
    if common is None:
        return None
    try:
        got = json.loads((common / COMMITS).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(got, dict):
        return None
    st = got.get(sha)
    return st if isinstance(st, dict) else None


def _put_commit(d, sha, state, why=""):
    """Record `state` (`trying`, `ok` or `failed`) for `sha` in `<git_common(d)>/ham-selfupdate-commits.json`,
    keeping at most the 20 newest entries by `at` (always keeping `sha`); a `state` of None forgets `sha`. Callers must already hold
    `clone_lock(d)` (`clone_lock` is not reentrant; never nest it)."""
    if not sha:
        return
    common = git_common(d)
    if common is None:
        return
    path = common / COMMITS
    try:
        got = json.loads(path.read_text())
        data = got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        data = {}
    data.pop(sha, None)
    if state is not None:
        data[sha] = {"state": state, "why": str(why)[:600], "at": int(time.time()), "pid": os.getpid()}
    if len(data) > 20:
        at = lambda v: v.get("at", 0) if isinstance(v, dict) and isinstance(v.get("at", 0), (int, float)) else 0
        others = [k for k in data if k != sha]
        others.reverse()
        others.sort(key=lambda k: at(data[k]), reverse=True)
        keep = set(others[:19]) | {sha}
        data = {k: v for k, v in data.items() if k in keep}
    tmp = common / f"{COMMITS}.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def argv() -> list:
    """This process's own command line, to run again: the interpreter, its options, the script or -c/-m."""
    got = getattr(sys, "orig_argv", None) or [sys.executable, "-m", "hamstercule", *sys.argv[1:]]
    return [sys.executable, *got[1:]]


def _flush():
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except (OSError, ValueError):
            pass


def _pythonpath(first=None) -> str:
    """PYTHONPATH without the copy this process runs from (if any), and with `first` before the rest."""
    drop = {str(_PKG)} if _COPIED else set()
    parts = [x for x in os.environ.get("PYTHONPATH", "").split(os.pathsep) if x and x not in drop]
    return os.pathsep.join(([str(first)] if first else []) + parts)


def exec_again(d=None, target=None, old=None, locked=False):
    """Replace this process with its own command line, run again: same pid (a service manager sees no stop),
    same environment. Files and sockets Python opened are not inherited, so locks and the port are let go. A
    process that ran from a copy (`run_copy`) runs the clone's code again.

    The lock of the clone `d` (HERE) is held until the exec itself lets it go (it is close-on-exec), so no sibling
    moves `d` between the check and the exec; `locked`: the caller holds it already. With HAM_RELEASE_ALLOWLIST set,
    HamError is raised, and nothing runs, when `d` has another commit than `target`, or `target` is not approved.
    With no `target`, `d` may have any approved commit, or `old`: the one gone back to, or by default the one this
    process runs (installed before, listed or not)."""
    d = HERE if d is None else d
    with nullcontext() if locked else clone_lock(d):
        if ALLOWLIST in os.environ:
            if target:
                why = not_runnable(d, target)
            else:
                at, old = head(d), old or _RAN.get(Path(d).resolve(), "")
                why = "" if at == old else approval(at)
                why = why and f"{d} is at {str(at)[:10]} now: {why}"
            if why:
                raise HamError(f"not restarting: {why}")
        _flush()
        if _COPIED:
            os.execve(sys.executable, argv(), {**os.environ, "PYTHONPATH": _pythonpath()})
        os.execv(sys.executable, argv())


def run_copy(d, commit, where) -> str:
    """Replace this process with its own command line run on `commit` of the clone `d`, from a copy of that
    commit in the folder `where` (made once, and the only one kept there): `d` itself is not touched, and the new
    process still follows `d` (`running` gives `commit`). Returns only when it could not, with why."""
    from .compute import untar
    where = Path(where)
    dest = where / commit[:12]
    try:
        if not (dest / "hamstercule" / "__init__.py").is_file():
            where.mkdir(parents=True, exist_ok=True)
            for old in where.iterdir():
                if old != dest and old.resolve() != _PKG:
                    shutil.rmtree(old, ignore_errors=True)
            tmp = Path(tempfile.mkdtemp(dir=where, prefix=".new-"))
            untar(git(d, "archive", "--format=tar", commit, binary=True), tmp)
            shutil.rmtree(dest, ignore_errors=True)
            os.replace(tmp, dest)
    except (HamError, OSError, ValueError) as e:
        return f"could not copy {commit[:10]} out of {d}: {e}"
    _flush()
    os.execve(sys.executable, argv(), {**os.environ, "PYTHONPATH": _pythonpath(dest),
                                       COPY: f"{Path(d).resolve()}\n{commit}"})
    return "exec returned"                  # never: execve replaces the process or raises


def spawn(env=None):
    """Start this process's own command line again as a new process (`exec_again`, but this one goes on), with
    `env` added to its environment. Its output goes where this process's does. Returns the subprocess.Popen."""
    _flush()
    return subprocess.Popen(argv(), env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)


def subreaper() -> bool:
    """Make this process the one that orphaned processes it started, and theirs, are handed to (Linux's
    PR_SET_CHILD_SUBREAPER): a process started by `spawn` that ends leaves the one it started to this one. True
    when it is."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0    # PR_SET_CHILD_SUBREAPER
    except (OSError, AttributeError):
        return False


def switch(path, new, d=HERE, running=None, restart=None) -> str:
    """Move `d` forward to `new` and run this process's command again on it. Returns only when it could not,
    with why; then nothing moved. When `d` is at `new` already (a sibling process or the hub moved it), nothing is
    merged and the marker says `moved_head` false, with `from` the commit this process runs (`running`).
    With `restart` (a callable giving why it could not, or ''), that starts the new code instead of an exec of this
    process, which goes on: '' once it did; when it could not, `d` goes back as after a failed start.
    A `new` that is not approved (`approval`) is refused, and no failure is remembered; so is one that `d` no longer
    has, or that was taken off the list, right before the restart (`not_runnable`). The clone's lock is held from the
    first check until the new code is started, so `restart` must not take it or wait for a process that does."""
    why = failed = ""
    with clone_lock(d):
        held = approval(new)
        if held:
            return held
        st = commit_state(d, new) or {}
        if st.get("state") == "failed":
            why = f"another ham process on {d} found {new[:10]} broken: {st.get('why', '')}"
        else:
            cur = head(d)
            if cur and cur == new:
                mark = {"from": running or cur, "moved_head": False}
            else:
                why = unmovable(d)
                if not why and not follows(d, cur, new):
                    why = f"{new[:10]} does not follow {str(cur)[:10]}, the commit {d} has: it is not moved"
                if not why:
                    rc, _, err = git_rc(d, "merge", "-q", "--ff-only", new)
                    if rc:
                        why = f"git merge --ff-only {new[:10]} in {d} failed: {err[-300:]}"
                    else:
                        _put_commit(d, new, "trying")
                mark = {"from": cur, "moved_head": True}
        if not why:
            m = read(path)
            before = dict(m)
            m.update({"phase": "switching", "to": new, "at": int(time.time()), **mark})
            m.pop("copy", None)             # a commit that fails here goes back by moving `d` (or not at all)
            write(path, m)
            stale, failed = _start(d, new, restart)
            if stale:
                if mark["moved_head"]:
                    _put_commit(d, new, None)
                    if rev(d, "HEAD") == new:       # else somebody moved it since: not ours to put back
                        rc, _, err = git_rc(d, "reset", "-q", "--keep", mark["from"])
                        if rc:
                            stale += f"; and git reset --keep {mark['from'][:10]} in {d} failed: {err[-300:]}"
                write(path, before)
                return stale
    if why:
        fail(path, new, why)
        return why
    if failed and mark["moved_head"]:       # `back` takes the lock itself
        back(path, f"no process could be started on it: {failed}", d, out=lambda *_: None, restart=False)
    elif failed:
        write(path, before)
    return failed


def _start(d, new, restart=None) -> tuple:
    """Start the code in `d`, which must be `new` and approved: by `restart`, or by an exec of this process. The
    caller holds `clone_lock(d)`. Returns (why it may not run, why `restart` could not start it), '' for neither."""
    stale = not_runnable(d, new)
    if stale:
        return stale, ""
    if restart is not None:
        return "", restart()
    try:
        exec_again(d, new, locked=True)
    except HamError as e:                   # it changed since the line above
        return str(e), ""
    return "", "exec returned"              # never: execv replaces the process or raises


def join(path, new, d=HERE, running=None, restart=None, copy=None) -> str:
    """Run this process's command again on `new`, which a sibling process already moved `d` to and found healthy
    (its shared commit record says `ok`): nothing is merged and `d` does not change, so no exclusive active lock is
    needed. The marker says `moved_head` false, with `from` the commit this process runs (`running`). Returns only
    when it could not (`d` is not at `new`, or `new` is not `ok` there, or not approved), with why; no failure is
    remembered, so the next pass tries again or finds the commit failed. `restart`: as for `switch` (the marker is put back when it
    could not). `copy`: a folder of this process's own; when the start on `new` fails, `back` runs `running` again
    from a copy put there (`run_copy`) rather than go on with `new`. Both checks are made again right before the
    restart, under the clone's lock, as for `switch`."""
    with clone_lock(d):
        held = approval(new)
        if held:
            return held
        cur = head(d)
        if cur != new:
            return f"{d} is at {str(cur)[:10]}, not {new[:10]}"
        st = commit_state(d, new) or {}
        if st.get("state") != "ok":
            return f"{new[:10]} is {st.get('state') or 'not verified'} in {d}, not ok"
        m = read(path)
        before = dict(m)
        m.update({"phase": "switching", "to": new, "from": running or cur, "moved_head": False,
                  "at": int(time.time())})
        m.pop("copy", None)
        if copy:
            m["copy"] = str(copy)
        write(path, m)
        stale, failed = _start(d, new, restart)
        if stale or failed:
            write(path, before)
        return stale or failed


def join_or_stay(path, new, d, running, copy) -> str:
    """`join` `new` (with `copy`), for a process that does not move `d`. When it could not because `d` moved
    again meanwhile (to a commit that may still be starting), run `running` again from a copy rather than whatever
    `d` has now (`run_copy`). Returns only when neither could, with why: then an exec runs what `d` has. Raises
    HamError instead when what `d` has is not approved (`approval`)."""
    why = join(path, new, d, running=running, copy=copy)
    if running and head(d) != running:
        why = f"{why}; and could not run {running[:10]} from a copy either: {run_copy(d, running, copy)}"
        if approval(head(d)):
            raise HamError(f"{why}; {d} has a commit that is not approved: not run")
    return why


def back(path, why, d=HERE, out=print, restart=True):
    """The new code failed while starting: put `d` back on the commit it came from, remember why, and (with
    `restart`) run the old code again. Only the process that moved `d` moves it back, and only from `new`. When it
    does not, or the reset fails, the marker says `rollback_failed` (written after the try) and nothing restarts:
    the same code would fail the same way again. A process that joined `new` with a `copy` folder (a hub of another
    run) runs the old commit again from a copy there instead (`run_copy`), and leaves `d` and the commit's shared
    record alone: the process that moved `d` runs `new` well, and the failure may be this run's own."""
    m = read(path)
    new, old = m.get("to"), m.get("from")
    moved = m.get("moved_head", True)       # markers from before moved_head: the hub and executors moved it
    err = ""
    if not moved and m.get("copy") and old and restart:
        now = int(time.time())
        m.update(phase="ok", failed={"commit": new, "why": str(why)[:600], "at": now})
        write(path, m)
        out(f"{str(new)[:10]} failed while starting: {why}. Back on {str(old)[:10]}, run from a copy: {d} stays "
            f"on {str(new)[:10]}, where another process put it")
        err = run_copy(d, old, m["copy"])   # returns only when it could not
        m.update(phase="ok", failed={"commit": new, "why": f"{why} (could not go back: {err})"[:600], "at": now,
                                     "rollback_failed": True})
        write(path, m)
        out(f"could not run {str(old)[:10]} from a copy: {err}. It keeps running {str(new)[:10]}")
        return
    with clone_lock(d):
        if new:
            _put_commit(d, new, "failed", why)
        at = head(d)
        if not moved:
            err = f"this process did not move {d} to {str(new)[:10]} (another one did), so it does not move it back"
        elif not old:
            err = "no commit to go back to"
        elif at != new:
            err = f"{d} is at {str(at)[:10]}, not at {str(new)[:10]}"
        else:
            rc, _, e = git_rc(d, "reset", "-q", "--keep", old)
            if rc:
                err = f"git reset --keep {old[:10]} failed: {e[-300:]}"
    now = int(time.time())
    if err:
        m.update(phase="ok", failed={"commit": new, "why": f"{why} (rollback failed: {err})"[:600], "at": now,
                                     "rollback_failed": True})
        write(path, m)
        out(f"{str(new)[:10]} failed while starting ({why}), and {d} was not put back on {str(old)[:10]}: {err}. "
            "It keeps running without a restart")
        return
    m.update(phase="ok", failed={"commit": new, "why": str(why)[:600], "at": now})
    write(path, m)
    out(f"{str(new)[:10]} failed while starting: {why}. Back on {str(old)[:10]}")
    if restart:
        exec_again(d, old=old)


def boot(path, d=HERE, out=print):
    """The first thing a process that may have been restarted onto new code does. Just switched: say so, and
    count the start as under way. A start that was under way already never got as far as `healthy`: the
    process ended while starting, so the old code runs again."""
    m = read(path)
    phase, to = m.get("phase"), m.get("to")
    if phase not in ("switching", "starting"):
        return
    if not to or to != head(d):             # moved by hand meanwhile: not ours to judge
        m["phase"] = "ok"
        write(path, m)
        return
    if phase == "switching":
        m["phase"] = "starting"
        write(path, m)
        out(f"running {to[:10]} (moved forward from {str(m.get('from'))[:10]}), starting")
        return
    back(path, "the process ended before it was serving (its log says why)", d, out)


def starting(path) -> bool:
    return read(path).get("phase") == "starting"


def healthy(path, d=HERE):
    """The new code has served: it stays, and a commit before it that could not be taken is history."""
    m = read(path)
    if m.get("phase") == "starting":
        cur = head(d)
        if cur and (not m.get("to") or cur == m.get("to")):
            with clone_lock(d):
                _put_commit(d, cur, "ok")
        m.update(phase="ok", running=cur)
        m.pop("failed", None)
        write(path, m)


def crashed(path, err, d=HERE, out=print):
    """The process fails with `err`: when that is new code still starting, the old code runs again."""
    m = read(path)
    if m.get("phase") == "starting" and m.get("to") == head(d):
        back(path, f"{type(err).__name__}: {err}", d, out)


def interrupted(path):
    """Stopped (SIGTERM, Ctrl-C) while starting: not a failure. The next start counts as the first."""
    m = read(path)
    if m.get("phase") == "starting":
        m["phase"] = "switching"
        write(path, m)


# ---- the hub's side ----------------------------------------------------------------------------------------
class Follow:
    """Notice ham/main moving, fetch it into HERE and try it, and say when there is a commit to restart onto.
    Also what executors are told to run, and the bundle they fetch it as."""

    def __init__(self, hub, d=HERE, out=print):
        self.hub, self.d, self.out = hub, Path(d), out
        self.path = hub.ws.p("local", MARK)
        self.commit = running(self.d)
        self.seen, self.ready, self.cycled = None, None, False
        self.joins, self.said = None, ""    # a commit another process moved HERE to (`sibling`); said once
        self.pending, self.told = None, None    # ham/main's commit, when it waits for approval (`held`); said once
        self.bundling = threading.Lock()   # two executors asking at once get one bundle made
        self.why_off = self.off()
        # what executors are told to run: this hub's own commit, when it follows ham/main with a clean clone
        self.offer = self.commit if not self.why_off and not unmovable(self.d) else None

    def off(self) -> str:
        """Why this hub does not follow ham/main with its own code, or ''."""
        if not self.hub.cfg("self_update"):
            return "self_update = false in config.toml"
        if self.d.resolve() == Path(self.hub.root).resolve():
            return "the hub runs from the run's own clone"
        if self.commit is None:
            return f"{self.d} is not a git clone"
        if not rev(self.hub.root, MAIN) or any(
                git_rc(self.hub.root, "cat-file", "-e", f"{MAIN}:{p}")[0] for p in MARKERS):
            return "the run's project is not Hamstercule"
        return ""

    def served(self, error=None):
        """One cycle of the serve loop ended (`error`: it raised). The first one decides a fresh start: well, or
        back to the old code. Returns why to go back, or ''."""
        if self.cycled:
            return ""
        self.cycled = True
        if not starting(self.path):
            return ""
        if error is None:
            healthy(self.path, self.d)
            return ""
        return f"its first cycle failed: {type(error).__name__}: {error}"

    def poll(self) -> str | None:
        """The commit to restart onto (`move`): ham/main once it has moved past the code this hub runs and is
        fetched and tried, or else the commit another process moved HERE to (`sibling`); None while there is none."""
        got = self.landed()
        self.joins = None if got else self.sibling()
        return got or self.joins

    def move(self, new) -> str:
        """Restart onto `new`, which `poll` gave (it execs). Returns only when it could not, with why."""
        if new == self.joins:
            return join_or_stay(self.path, new, self.d, self.commit, self.hub.ws.p("local", "code"))
        why = switch(self.path, new, self.d, running=self.commit)
        cur = head(self.d)
        if cur != self.commit and approval(cur):    # a sibling moved HERE: the caller's exec would run that
            why = f"{why}; {run_copy(self.d, self.commit, self.hub.ws.p('local', 'code'))}"
            raise HamError(f"{why}; {self.d} has a commit that is not approved: not run")
        return why

    def held(self, commit) -> bool:
        """Does `commit` wait for approval (`approval`)? Said once, and on the status page while it does."""
        why = approval(commit)
        self.pending = {"commit": commit, "why": why} if why else None
        if why and self.pending != self.told:
            self.out(f"ham/main is at {commit[:10]}, and the hub stays on its code: {why}")
        self.told = self.pending
        return bool(why)

    def sibling(self) -> str | None:
        """The commit another process moved HERE to (`moved_by_sibling`), when this hub may follow it; else None."""
        if not self.commit or self.d.resolve() == Path(self.hub.root).resolve() or not self.hub.cfg("self_update"):
            return None
        got, note = moved_by_sibling(self.d, self.commit, self.path)
        if note and note != self.said:
            self.out(note)
        self.said = note
        return got

    def landed(self) -> str | None:
        """The commit of ham/main to restart onto, once it has moved past the code this hub runs and the new
        commit is fetched and tried; None while there is none."""
        main = rev(self.hub.root, MAIN)
        if not main or main == self.seen:
            return self.ready if self.ready and not self.held(self.ready) else None
        self.seen, self.ready, self.pending = main, None, None
        self.why_off = self.off()
        if self.why_off or main == self.commit:
            return None
        if git_rc(self.d, "cat-file", "-e", f"{main}^{{commit}}")[0] == 0 and follows(self.d, main, self.commit):
            return None                     # the hub's code has that commit already
        if (read(self.path).get("failed") or {}).get("commit") == main:
            return None
        if self.held(main):
            self.seen = None                # looked at again at the next poll
            return None
        why = unmovable(self.d)
        if not why:
            with clone_lock(self.d):
                rc, _, err = git_rc(self.d, "fetch", "-q", "--no-tags", str(self.hub.root),
                                    f"+{MAIN}:refs/ham/landed", timeout=300)
            if rc:
                why = f"could not fetch ham/main into {self.d}: {err[-300:]}"
        if not why and not follows(self.d, self.commit, main):
            why = (f"{self.d} has commits ham/main does not ({self.commit[:10]} is not in it): it is not moved. "
                   "Bring them onto ham/main through the board, or reset that clone to ham/main")
        if not why:
            if self.held(main):             # taken off the list during the fetch: none of it runs
                self.seen = None
                return None
            why = trial(self.d, main)
        if why:
            fail(self.path, main, why)
            self.hub.ws.event("self_update_failed", commit=main, error=why[:400])
            return None
        self.out(f"ham/main is at {main[:10]}: it imports, and the hub restarts onto it once no check is running")
        self.ready = main
        return main

    def status(self) -> dict:
        m = read(self.path)
        failed = m.get("failed") or {}
        return {"commit": self.commit, "dir": str(self.d), "follows": not self.why_off,
                "off": self.why_off, "ready": self.ready or self.joins,
                "failed": failed if shown(failed, self.commit) else None,
                **({"pending": self.pending} if self.pending else {})}

    def bundle_path(self) -> Path:
        """The file of the commit this hub runs, as a git bundle, made once (an HTTP handler can stream it)."""
        if not self.offer:
            raise HamError("this hub gives no code to executors")
        f = Path(self.hub.ws.p("local", f"code-{self.offer[:12]}.bundle"))
        with self.bundling:
            if f.exists():
                return f
            f.parent.mkdir(parents=True, exist_ok=True)
            for old in f.parent.glob("code-*.bundle"):
                old.unlink(missing_ok=True)
            tmp = f.with_name(f.name + ".tmp")
            try:
                with clone_lock(self.d):
                    if head(self.d) == self.offer:
                        git(self.d, "bundle", "create", str(tmp), "HEAD", timeout=300)
                    else:
                        ref = f"refs/ham/offer-{self.offer[:12]}"
                        git(self.d, "update-ref", ref, self.offer)
                        try:
                            git(self.d, "bundle", "create", str(tmp), ref, timeout=300)
                        finally:
                            git(self.d, "update-ref", "-d", ref, check=False)
                os.replace(tmp, f)
            finally:
                tmp.unlink(missing_ok=True)
        return f

    def bundle(self) -> bytes:
        """The commit this hub runs, as a git bundle, for an executor to fetch."""
        return self.bundle_path().read_bytes()


def moved_by_sibling(d, commit, path) -> tuple:
    """(the commit the clone `d` has, what to say) when another process (the hub of the run that develops
    Hamstercule, or a node) moved `d` on from `commit`, the one this process runs, and its start there went well
    (the clone's shared record says `ok`); else (None, what to say or ''). A commit still starting there is waited
    for; one that failed, there or here (marker `path`), is left; `d` moved back or sideways (by hand) is left.
    Nothing is fetched or moved: two git commands and two small reads, cheap enough for every clock tick."""
    cur = head(d)
    if not cur or not commit or cur == commit:
        return None, ""
    if (commit_state(d, cur) or {}).get("state") != "ok":
        return None, ""
    if (read(path).get("failed") or {}).get("commit") == cur:
        return None, ""
    if not follows(d, commit, cur):
        return None, (f"{d} is at {cur[:10]}, which does not follow {commit[:10]} that this process runs: "
                      "it keeps running that")
    held = approval(cur)
    if held:
        return None, f"{d} was moved to {cur[:10]}, and this process keeps running {commit[:10]}: {held}"
    return cur, (f"{d} was moved to {cur[:10]} and runs well there: this process restarts onto it at its next "
                 "safe moment")


def shown(failed, running) -> bool:
    """Whether the status says the failure `failed`: a commit that is not the one running, or a rollback that
    failed (then the failed commit is the one running, and that is the news)."""
    return bool(failed.get("commit")) and (failed["commit"] != running or bool(failed.get("rollback_failed")))


_HEAD: dict = {}


def status(hub) -> dict:
    """What the status page says of the code the hub runs."""
    follow = getattr(hub, "follow", None)
    if follow is not None:
        return follow.status()
    if "commit" not in _HEAD:               # it does not change while the process runs
        _HEAD["commit"] = running(HERE)
    return {"commit": _HEAD["commit"], "dir": str(HERE), "follows": False, "off": "", "ready": None, "failed": None}


# ---- an executor's side ------------------------------------------------------------------------------------
class Keep:
    """An executor keeps to the commit its hub runs: it takes no new job while it runs another, and once its
    last job has ended fetches the hub's, tries it and restarts onto it."""

    def __init__(self, workdir, d=HERE, out=print, proj=None, follow_clone=False):
        self.path, self.d, self.out = Path(workdir) / MARK, Path(d), out
        self.proj = proj                    # the joined project's clone (a worker node): not moved unless...
        self.follow_clone = follow_clone    # ...its person opted in (`"follow_clone": true` in node.json)
        self._commit, self.said, self.want = running(self.d) or "", "", None
        self.told = {}                      # {commit: why it waits for approval}, each said once

    @property
    def commit(self):
        return self._commit

    def is_proj(self) -> bool:
        return self.proj is not None and self.d.resolve() == Path(self.proj).resolve()

    def why_unmovable(self, status=None, want=None) -> str:
        """Why this process's code cannot be moved, or ''. `status`: what _dirty_status(self.d) gave; `want`: the
        hub's commit, when known (the joined clone must not have a commit that one does not)."""
        why = unmovable(self.d, status)
        if not why and self.is_proj():
            why = self.why_clone_stays(want)
        return why

    def why_clone_stays(self, want=None) -> str:
        """Why the joined project clone itself is not moved, or '': it moves only with `follow_clone`, on ham/main,
        and to a commit that follows its own (fast-forward only: a local commit is never dropped). A `want` this
        clone does not have yet is checked once fetched (`take`)."""
        if not self.follow_clone:
            return f"{self.d} is the joined project clone itself"
        rc, branch, _ = git_rc(self.d, "symbolic-ref", "-q", "HEAD")
        if rc or branch != MAIN:
            on = branch.removeprefix("refs/heads/") if not rc and branch else "a detached HEAD"
            return f"{self.d}, the joined project clone (follow_clone), has {on} checked out, not ham/main"
        if want and self.commit and rev(self.d, want) and not follows(self.d, self.commit, want):
            return self.off_line(want)
        return ""

    def off_line(self, want) -> str:
        return (f"{self.d}, the joined project clone (follow_clone), has commits the hub's {want[:10]} does not "
                f"({self.commit[:10]} is not in it): it is not moved. Bring them onto ham/main through the board, "
                "or reset that clone to ham/main")

    def report(self) -> dict:
        failed = read(self.path).get("failed") or {}
        status = _dirty_status(self.d)              # one git status gives both what follows
        # a commit that waits for approval counts as unmovable: the hub then gives work, not "update first"
        why = self.why_unmovable(status, self.want) or (approval(self.want) if self.want else "")
        return {"commit": self.commit or None, "failed": failed if shown(failed, self.commit) else None,
                "unmovable": why or None, "dirty": bool(status[0])}

    def wants(self, want) -> bool:
        """Should this executor move to the commit `want` its hub runs?"""
        if not want or not isinstance(want, str) or want == self.commit:
            return False
        if (read(self.path).get("failed") or {}).get("commit") == want:
            return False
        held = approval(want)
        if held:                            # not draining meanwhile: the next beat or pass asks again
            self.want = want
            if self.told.get(want) != held:
                self.told[want] = held
                self.out(f"not moving to {want[:10]} yet: {held}")
            return False
        st = commit_state(self.d, want) or {}
        if st.get("state") == "failed":
            why = f"another ham process on {self.d} found {want[:10]} broken: {st.get('why', '')}"
            fail(self.path, want, why)
            self.out(f"not moving to {want[:10]}: {why}")
            return False
        self.want = want
        why = self.why_unmovable(want=want)
        if why and why != self.said:
            self.out(f"the hub runs {want[:10]}, and this executor's code cannot follow: {why}")
        self.said = why
        return not why

    def take(self, want, fetch, restart=None) -> str:
        """Fetch `want` (fetch() gives the hub's bundle), try it and restart onto it. Returns only when it did
        not, with why. `restart`: as for `switch`."""
        held = approval(want)
        if held:
            return held
        if self.is_proj():
            why = self.why_clone_stays()
            if why:
                return why
        fd, name = tempfile.mkstemp(suffix=".bundle", prefix="ham-code-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(fetch())
            with clone_lock(self.d):
                rc, _, err = git_rc(self.d, "fetch", "-q", "--no-tags", name, "+HEAD:refs/ham/hub", timeout=300)
        except HamError as e:
            rc, err = 1, str(e)
        finally:
            Path(name).unlink(missing_ok=True)
        got = None if rc else rev(self.d, "refs/ham/hub")
        if not rc and got != want:              # the hub moved meanwhile: the next beat names its new commit
            return f"the hub sent {str(got)[:10]}, not {want[:10]}"
        # Anything else that goes wrong is remembered, so that this executor goes back to work at once (it takes
        # no job while it waits to move); the next commit that lands is tried afresh.
        why = f"could not fetch the hub's code: {err[-300:]}" if rc else "" if follows(self.d, self.commit, want) \
            else self.off_line(want) if self.is_proj() \
            else f"{want[:10]} does not follow {self.commit[:10]}, the commit {self.d} has: it is not moved"
        if not why and self.is_proj():          # the clone's branch or files may have changed since `wants`
            why = self.why_unmovable(want=want)
        if not why:
            held = approval(want)               # taken off the list during the fetch: none of it runs
            if held:
                return held
            trial_why = trial(self.d, want)
            if trial_why:
                with clone_lock(self.d):
                    _put_commit(self.d, want, "failed", trial_why)
                why = trial_why
        if why:
            fail(self.path, want, why)
            self.out(f"not moving to {want[:10]}: {why}")
            return why
        self.out(f"moving to {want[:10]}, the hub's code, and restarting")
        return switch(self.path, want, self.d, running=self.commit, restart=restart)
