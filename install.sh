#!/bin/sh
# Install or update Hamstercule, and put `ham` on your PATH.
#
#   curl -fsSL https://raw.githubusercontent.com/rodentresearch/hamstercule/main/install.sh | sh
#   sh install.sh            # from a clone you already have: that clone is the one linked
#   sh install.sh --quiet    # only the install itself (what a run's join.sh does before `ham join`)
#   … | sh -s -- join <hub address> --invite <code>     # the line a run's owner sends: install, then join the run
#
# With `join`, it first checks what joining needs, in order, and stops at the first thing missing with what to do:
# Tailscale installed and signed in, and the hub reachable (the owner's Tailscale invite accepted). Running the
# same line again carries on from there. Everything after `join` goes to `ham join`.
#
# Hamstercule is plain Python (standard library only), so installing it is a clone and a link: the clone in
# $HAM_HOME (default ~/hamstercule), `ham` linked into $HAM_BIN_DIR (default ~/.local/bin). Running it again updates
# the clone. With `join` and no $HAM_HOME, a Hamstercule that already runs as $HAM_BIN_DIR/ham from somewhere else is
# used as it is: not updated, and no second clone. It installs no system packages and edits no shell files; it says
# what is missing and how to add it.
# HAM_PYTHON names the Python to use (default python3), here and every time `ham` runs.
set -eu

REPO=${HAM_REPO:-https://github.com/rodentresearch/hamstercule}
HOME_DIR=${HAM_HOME:-$HOME/hamstercule}
BIN_DIR=${HAM_BIN_DIR:-$HOME/.local/bin}
QUIET=""
JOIN=""
HUB=""
if [ "${1:-}" = join ]; then
  JOIN=1
  QUIET=1
  shift
  HUB=${1:-}
else
  for arg in "$@"; do
    case "$arg" in
      --quiet) QUIET=1 ;;
      *) printf 'install.sh: unknown option %s (it takes --quiet, or: join <hub address> --invite <code>)\n' "$arg" >&2; exit 2 ;;
    esac
  done
fi

say() { printf '%s\n' "$*"; }
q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }     # one word for a shell, as printed
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
stop_here() { printf '\n%s\n\nThen run the same line again: it carries on from here.\n' "$*" >&2; exit 1; }

command -v git >/dev/null 2>&1 || fail "Hamstercule needs git: install it, then run this again"
PY=${HAM_PYTHON:-python3}
command -v "$PY" >/dev/null 2>&1 || fail "Hamstercule needs Python 3.11 or newer ($PY): install it, then run this again"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null ||
  fail "Hamstercule needs Python 3.11 or newer; $PY here is $("$PY" -c 'import platform; print(platform.python_version())' 2>/dev/null || echo 'one that does not run')"

if [ -n "$JOIN" ]; then
  case "$HUB" in
    http://*|https://*) ;;
    *) fail "usage: … | sh -s -- join <hub address> --invite <code> (the line the run's owner sent you)" ;;
  esac
  command -v curl >/dev/null 2>&1 || fail "joining needs curl: install it, then run this again"
  host=${HUB#*://}              # the host alone: a path or a query naming .ts.net does not make a hub Tailscale's
  host=${host%%/*}
  host=${host%%\?*}
  host=${host##*@}
  host=${host%%:*}
  case "$host" in
    *.ts.net|*.ts.net.)         # a hub on Tailscale: this machine must be on it, and the hub shared with you
      ts=$(command -v tailscale || true)
      [ -n "$ts" ] || [ ! -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ] ||
        ts=/Applications/Tailscale.app/Contents/MacOS/Tailscale
      [ -n "$ts" ] || stop_here "Step 1 of 3: install Tailscale, which keeps the run private to the people in it:
  https://tailscale.com/download   (Linux: curl -fsSL https://tailscale.com/install.sh | sh)
and sign in to it (any account: Google, GitHub, Microsoft, ...)."
      "$ts" status >/dev/null 2>&1 || stop_here "Step 1 of 3: Tailscale is installed but not running or not signed in. Open the Tailscale
app and sign in, or run: sudo tailscale up"
      me=$("$ts" status --json 2>/dev/null | "$PY" -c 'import json,sys
d = json.load(sys.stdin); print(((d.get("User") or {}).get(str((d.get("Self") or {}).get("UserID", ""))) or {}).get("LoginName", ""))' 2>/dev/null || true)
      code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 "${HUB%/}/join.sh" || true)
      [ "$code" = 200 ] || stop_here "Step 2 of 3: this machine is on Tailscale${me:+ as $me}, but cannot reach the hub yet.
Accept the Tailscale invite from the run's owner: the link in their message, or the email from Tailscale.
Accept it signed in as ${me:-the account this machine uses}. If you have, the hub may be down: tell its owner."
      ;;
  esac
fi

# Run as a file from inside a clone: link that clone, and leave updating it to its owner.
here=""
case "$0" in
  */install.sh|install.sh) here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P) ;;
esac
# Joining with a `ham` that already runs from a clone elsewhere (a contributor's own): use it, and leave it alone.
# One that is the default clone is not "elsewhere": it is updated below, as ever.
reuse=""
if [ -n "$JOIN" ] && [ -z "$here" ] && [ -z "${HAM_HOME:-}" ] && [ -f "$BIN_DIR/ham" ] && [ -x "$BIN_DIR/ham" ]; then
  real() { "$PY" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
  linked=$(real "$BIN_DIR/ham")
  if [ "$linked" != "$(real "$HOME_DIR/bin/ham")" ]; then
    case "$("$BIN_DIR/ham" --help 2>/dev/null </dev/null && echo runs)" in     # stdin is this script when piped
      *Hamstercule*runs) reuse=1 ;;       # some other program called ham does not name it
    esac
  fi
fi
if [ -n "$reuse" ]; then
  say "using the Hamstercule already installed: $BIN_DIR/ham -> $linked (not updated; set HAM_HOME for a separate one)"
elif [ -n "$here" ] && [ -f "$here/bin/ham" ] && [ -d "$here/hamstercule" ]; then
  HOME_DIR=$here
  say "using the clone this script is in: $HOME_DIR"
elif [ -d "$HOME_DIR/.git" ]; then
  say "updating $HOME_DIR"
  git -C "$HOME_DIR" pull -q --ff-only ||
    say "note: could not update $HOME_DIR (local changes, or another branch); using it as it is"
elif [ -e "$HOME_DIR" ]; then
  fail "$HOME_DIR exists and is not a clone of Hamstercule: move it, or set HAM_HOME to another folder"
else
  say "installing into $HOME_DIR"
  git clone -q "$REPO" "$HOME_DIR"
fi

if [ -z "$reuse" ]; then
  mkdir -p "$BIN_DIR"
  ln -sf "$HOME_DIR/bin/ham" "$BIN_DIR/ham"
  "$BIN_DIR/ham" --help >/dev/null 2>&1 || fail "$BIN_DIR/ham does not run; try: $HOME_DIR/bin/ham --help"
  say "ham: $BIN_DIR/ham -> $HOME_DIR/bin/ham ($(git -C "$HOME_DIR" log --oneline -1 2>/dev/null || echo 'unknown version'))"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    case "${SHELL:-}" in
      */zsh) rc="$HOME/.zshrc" ;;
      */fish) rc="" ;;
      *) rc="$HOME/.bashrc" ;;
    esac
    if [ -n "$rc" ]; then
      say "note: $BIN_DIR is not on your PATH. Add it, then open a new shell:"
      say "  echo $(q "export PATH=\"$BIN_DIR:\$PATH\"") >> $(q "$rc")"
    else
      say "note: $BIN_DIR is not on your PATH. Add it: fish_add_path $(q "$BIN_DIR")"
    fi
    ;;
esac

if [ -n "$JOIN" ]; then
  say "Step 3 of 3: joining the run at $HUB"
  exec "$BIN_DIR/ham" join "$@"
fi
[ -z "$QUIET" ] || exit 0

# What else this machine has, for each way of taking part. Nothing here is required to install.
have() { command -v "$1" >/dev/null 2>&1; }
agents=""
others=""
for p in claude codex agy gemini opencode cursor-agent copilot pi omp hermes qwen droid kimi goose amp crush; do
  have "$p" || continue
  agents="$agents $p"
  [ "$p" = claude ] || others="$others $p"
done
say ""
if [ -n "$agents" ]; then
  say "agent programs here:$agents"
else
  say "no agent program here (Claude Code, Codex, ...): enough for a hub, which runs no model; a member needs one"
fi
missing=""
for t in gh tailscale; do
  have "$t" || missing="$missing $t"
done
[ -z "$missing" ] || say "not installed:$missing  (a hub uses gh for GitHub and tailscale to be reached)"

say ""
say "next:"
say "  join a run:     paste the line the run's owner sent you (ham join <hub address> --invite <code>)"
say "  host runs:      ham hub setup, then ham hub new <owner/repo>  (this machine becomes their hub)"
say "  one machine:    cd <project> && ham adopt"
case "$agents" in
  *claude*) say "  Claude Code:    claude plugin marketplace add rodentresearch/hamstercule && claude plugin install hamstercule@hamstercule" ;;
esac
[ -z "$others" ] || say "  other programs: ham skills install && ham hooks install"
