#!/bin/sh
# Install approved commits of Hamstercule side by side, and choose by hand which one is `stable` (deploy/release.md).
#
#   sh stage-release.sh stage   --root DIR --allow FILE --repo CLONE <full commit>
#   sh stage-release.sh promote --root DIR --allow FILE <full commit>     # also the way back to an earlier version
#   sh stage-release.sh list    --root DIR
#
# DIR/versions/<commit> is a read-only copy with no .git; DIR/stable is a link to one of them. FILE is the operator's:
# the full commits they approve, one per line, each alone or followed by a space and a `# comment`; blank lines and
# lines that start with `#` say nothing. A line that is anything else, or a FILE that the group or others can write,
# and nothing in it is approved. Nothing of a commit runs before it is in there. The script reads CLONE's
# objects and never moves it, reaches no network, and starts, stops and edits no service.
# HAM_PYTHON names the Python to use (default python3).
set -eu
umask 022
LC_ALL=C
export LC_ALL

usage() { sed -n '2,/^set -eu/{/^#/s/^# \{0,1\}//p;}' "$0"; }
say() { printf '%s\n' "$*"; }
fail() { printf 'stage-release.sh: %s\n' "$*" >&2; exit 1; }

root="" allow="" repo="" sha="" new="" work="" locked=""
cmd=${1:-}
case "$cmd" in
  stage|promote|list) shift ;;
  -h|--help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac
while [ $# -gt 0 ]; do
  case "$1" in
    --root|--allow|--repo)
      [ -n "${2:-}" ] || fail "$1 needs a value"
      case "$1" in --root) root=$2 ;; --allow) allow=$2 ;; --repo) repo=$2 ;; esac
      shift 2 ;;
    -*) fail "unknown option $1" ;;
    *) [ -z "$sha" ] || fail "one commit at a time"
       sha=$1
       shift ;;
  esac
done
[ -n "$root" ] || fail "--root is needed: the folder that holds versions/ and stable"

if [ "$cmd" = list ]; then
  now=$(readlink "$root/stable" 2>/dev/null || true)
  for d in "$root"/versions/*; do
    [ -d "$d" ] || continue
    v=${d##*/}
    if [ "$now" = "versions/$v" ]; then say "$v stable"; else say "$v"; fi
  done
  exit 0
fi

# Approval comes first: before the commit is read, unpacked or run.
case "$sha" in ""|*[!0-9a-f]*) fail "name the commit by its full hash, in lower case" ;; esac
case ${#sha} in 40|64) ;; *) fail "name the commit by its full hash, not a short one" ;; esac
[ -n "$allow" ] || fail "--allow is needed: the file of commits the operator approved"
py=$("${HAM_PYTHON:-python3}" -I -c 'import sys
print(sys.executable) if sys.version_info >= (3, 11) else sys.exit(1)' 2>/dev/null) ||
  fail "Hamstercule needs Python 3.11 or newer (${HAM_PYTHON:-python3})"
# The grammar of hamstercule/selfupdate.py (approval, LISTED): change both. What is checked is what is read.
why=$("$py" -I -c 'import os, re, stat, sys
name, want = sys.argv[1:]
try:
    with open(os.open(name, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
        mode = os.fstat(f.fileno()).st_mode
        if not stat.S_ISREG(mode):
            sys.exit(print("the approvals are not a regular file:", ascii(name)))
        if mode & 0o022:
            sys.exit(print(f"others can write {ascii(name)}, so it approves nothing: chmod go-w it"))
        lines = f.read().split(b"\n")
except OSError as e:
    sys.exit(print(f"cannot read the approvals in {ascii(name)} ({type(e).__name__})"))
listed = set()
for n, line in enumerate(lines, 1):
    if not line.strip() or line.lstrip().startswith(b"#"):
        continue
    m = re.fullmatch(rb"([0-9a-fA-F]{40}|[0-9a-fA-F]{64})(\s+#.*|\s*)", line)
    if not m:
        sys.exit(print(f"line {n} of {ascii(name)} is not a full commit id, so nothing in it is approved"))
    listed.add(m[1].decode().lower())
print("ok" if want in listed else f"{want} is not approved in {ascii(name)}")' "$allow" "$sha") ||
  fail "could not check the approvals in $allow"
[ "$why" = ok ] || fail "${why:-could not check the approvals in $allow}"

cleanup() {
  if [ -n "$new" ] && [ -d "$new" ]; then chmod -R u+w "$new" || true; rm -rf "$new" || true; fi
  [ -z "$work" ] || rm -rf "$work" || true
  [ -z "$locked" ] || rmdir "$root/.lock" || true
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# `ham --help` of the copy in $1, with none of this shell's environment and an empty home.
smoke() {
  mkdir -p "$work/home"
  (cd "$work/home" && env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$work/home" TMPDIR="$work/home" LC_ALL=C \
    HAM_PYTHON="$py" PYTHONDONTWRITEBYTECODE=1 "$py" -I -c 'import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL, timeout=60).returncode)
except (OSError, subprocess.TimeoutExpired) as e:
    sys.exit(str(e))' "$1/bin/ham" --help) >"$work/out" 2>&1 && return 0
  tail -n 5 "$work/out" >&2
  return 1
}

[ "$cmd" = promote ] || mkdir -p "$root/versions"
root=$(CDPATH= cd -- "$root" 2>/dev/null && pwd -P) || fail "no folder at --root: stage a commit first"
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
if git -C "$root" rev-parse --git-dir >/dev/null 2>&1; then
  fail "$root is inside a git clone: keep releases in a folder of their own"
fi
mkdir "$root/.lock" 2>/dev/null || fail "another run holds $root/.lock (if none is running, rmdir it)"
locked=1
work=$(mktemp -d "${TMPDIR:-/tmp}/ham-stage.XXXXXX")
work=$(CDPATH= cd -- "$work" && pwd -P)
dest=$root/versions/$sha

if [ "$cmd" = stage ]; then
  [ -n "$repo" ] || fail "--repo is needed: a local clone that has the commit"
  if [ -d "$dest" ]; then
    say "already staged: $dest"
    exit 0
  fi
  gitdir=$(git -C "$repo" rev-parse --absolute-git-dir 2>/dev/null) || fail "$repo is not a git clone"
  # The commit as it is: no replacement objects, no fetch of missing ones, no line-ending changes.
  repo_git() {
    GIT_NO_LAZY_FETCH=1 git --no-replace-objects -c tar.umask=0022 -c core.autocrlf=false -c core.eol=lf \
      --git-dir="$gitdir" "$@"
  }
  [ "$(repo_git cat-file -t "$sha" 2>/dev/null)" = commit ] || fail "$repo has no commit $sha (fetch it there first)"
  repo_git archive --format=tar -o "$work/tree.tar" "$sha" || fail "git archive of $sha failed"
  new=$(mktemp -d "$root/versions/.new.XXXXXX")
  tar -xof "$work/tree.tar" -C "$new"
  [ -f "$new/bin/ham" ] && [ -x "$new/bin/ham" ] && [ ! -L "$new/bin/ham" ] && [ -f "$new/hamstercule/__init__.py" ] ||
    fail "$sha is not a Hamstercule tree (bin/ham, hamstercule/)"
  # Compiled now, since nothing can write bytecode there later and every start would compile it again.
  "$py" -I -m compileall -q "$new/hamstercule" >"$work/out" 2>&1 ||
    { tail -n 5 "$work/out" >&2; fail "$sha does not compile"; }
  chmod -R a+rX,a-w "$new"
  smoke "$new" || fail "$sha: ham --help failed; nothing was staged"
  "$py" -I -c 'import os, sys; os.rename(*sys.argv[1:])' "$new" "$dest"
  new=""
  say "staged: $dest (stable has not moved)"
  exit 0
fi

[ -d "$dest" ] && [ ! -L "$dest" ] || fail "$sha is not staged in $root"
[ -L "$root/stable" ] || [ ! -e "$root/stable" ] || fail "$root/stable is not a link: move it away first"
smoke "$dest" || fail "$sha: ham --help failed; stable has not moved"
was=$(readlink "$root/stable" 2>/dev/null || true)
rm -f "$root/.stable.new"
ln -s "versions/$sha" "$root/.stable.new"
"$py" -I -c 'import os, sys; os.replace(*sys.argv[1:])' "$root/.stable.new" "$root/stable"
was=${was##*/}
say "stable: $sha (was ${was:-none})"
