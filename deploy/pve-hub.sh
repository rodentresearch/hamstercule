#!/bin/sh
# Prepare a new, clean Debian 13 VM (never the Proxmox host) as a private pilot hub, from a source archive already on
# it. deploy/pve-hub.md has the whole procedure. As root, in the VM:
#
#   sh pve-hub.sh prepare --source hamstercule.tar [--project demo.tar] [--run demo] [--port 8790] [--user hamhub]
#
# It makes a locked user with no sudo and no other group, unpacks the archive as that user into
# ~/releases/<sha256, 12 digits>, sets up one run with no mirror and self_update = false (the bin packing demo, or
# --project's files as a task board), and serves it on 127.0.0.1 by a system service that runs as that user. Root runs
# nothing from either archive. Safe to run again: a run or unit already there is kept, and another --source is
# installed beside the old one and switched to.
#
#   sh pve-hub.sh unit [--run ..] [--port ..] [--user ..]      print the service's unit and change nothing
set -eu

say() { printf '%s\n' "$*"; }
die() { printf 'pve-hub: %s\n' "$*" >&2; exit 1; }

unit() {
  cat <<EOF
# Written by deploy/pve-hub.sh
[Unit]
Description=Hamstercule private hub ($run)
After=network.target

[Service]
User=$user
WorkingDirectory=$home/runs/$run
# On disk: /tmp is a tmpfs in RAM on Debian 13, too small for the checks' work trees on a small VM.
Environment=TMPDIR=$home/tmp
ExecStart=$home/current/bin/ham -C $home/runs/$run hub serve --host 127.0.0.1 --port $port
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=true
CapabilityBoundingSet=
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectControlGroups=true
ProtectKernelModules=true
LockPersonality=true
# Not RestrictNamespaces or ProtectKernelTunables: a [runner] wrap with bwrap or unshare needs namespaces and its own
# /proc, which the kernel refuses once parts of /proc are mounted over. This user cannot write kernel settings anyway.
ReadWritePaths=$home/runs/$run
ReadWritePaths=$home/tmp
# The hub and the checks it runs reach this machine only: nothing in from the LAN, nothing out.
IPAddressDeny=any
IPAddressAllow=localhost

[Install]
WantedBy=multi-user.target
EOF
}

unpack() {      # a tar on stdin into $1; a repository's or a run's own state in it is left out
  tar --exclude=.git --exclude=.hamstercule --no-same-owner --no-same-permissions -C "$1" -xf -
}

top() {         # the folder $1, or the one folder that is all it holds
  only=$(ls -A "$1")
  if [ "$(ls -A "$1" | wc -l)" -eq 1 ] && [ -d "$1/$only" ] && [ ! -L "$1/$only" ]; then say "$1/$only"
  else say "$1"; fi
}

set_cfg() {     # the setting $1 (a list or a number in the template) to $2 in $cfg, or stop: never a silent miss
  sed -i "s#^$1 = \(\[[^]]*\]\|[0-9][0-9]*\)#$1 = $2#" "$cfg"
  case "$(grep "^$1 = " "$cfg")" in "$1 = $2"|"$1 = $2 "*) ;; *) die "could not set $1 = $2 in $cfg" ;; esac
}

setup_run() {   # the project in $dir, committed, then a shared run that publishes to nothing
  mkdir -p "$home/runs"
  mkdir "$dir"
  if [ "$project" = 1 ]; then
    mkdir "$tmp/project"
    unpack "$tmp/project" <&4
    cp -R "$(top "$tmp/project")/." "$dir/"
  else
    cp -R "$release/examples/binpack/." "$dir/"
  fi
  git -C "$dir" init -q -b main
  printf '.hamstercule/\n' >> "$dir/.git/info/exclude"
  git -C "$dir" add -A
  git -C "$dir" -c user.name=ham -c user.email=ham@localhost commit -q -m "pilot project"
  cfg="$dir/.hamstercule/config.toml"
  if [ "$project" = 1 ]; then
    "$ham" -C "$dir" init --name "$run" --mode none >/dev/null
    [ -f "$dir/problem.md" ] || printf '# %s\n\nA private pilot. Work the tasks on the board.\n' "$run" \
      > "$dir/.hamstercule/problem.md"
  else
    "$ham" -C "$dir" init --name "$run" --mode min --eval 'python3 tools/score.py {artifact}' >/dev/null
    set_cfg protected '["tools/score.py", "data/items.json"]'
    set_cfg provers 2
    set_cfg rounds 2
    set_cfg survey '[]'
  fi
  [ ! -f "$dir/problem.md" ] || cp "$dir/problem.md" "$dir/.hamstercule/problem.md"
  sed -i 's/^\[team\]$/[team]\nself_update = false/' "$cfg"
  grep -qx 'self_update = false' "$cfg" || die "could not set self_update = false in $cfg"
  "$ham" -C "$dir" freeze
  [ "$project" = 1 ] || "$ham" -C "$dir" baseline baseline.json
  "$ham" -C "$dir" hub init --no-mirror
}

action=${1:-}
[ $# -eq 0 ] || shift
source="" project="" run=demo port=8790 user=hamhub home="" version=""
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || die "$1 needs a value"
  case "$1" in
    --source) source=$2 ;;
    --project) project=$2 ;;
    --run) run=$2 ;;
    --port) port=$2 ;;
    --user) user=$2 ;;
    --home) home=$2 ;;            # install only, as is --version
    --version) version=$2 ;;
    *) die "unknown option $1" ;;
  esac
  shift 2
done
for name in "$run" "$user"; do      # they go into paths and a unit file
  case "$name" in ""|[!a-z]*|*[!a-z0-9-]*) die "a name is lower-case letters, digits and -, a letter first: '$name'" ;; esac
done
case "$port" in ""|0*|*[!0-9]*|??????*) die "--port is a number from 1024 to 65535" ;; esac
[ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || die "--port is a number from 1024 to 65535"

case "$action" in
  unit)
    home=/home/$user
    unit
    ;;
  install)      # prepare's own second half, as the hub's user: the source on fd 3, and with --project 1 a project on fd 4
    exec </dev/null                 # prepare gives this script on stdin: nothing below may read it
    [ "$(id -u)" != 0 ] || die "install never runs as root"
    [ -d "$home" ] && [ -n "$version" ] || die "install is run by prepare"
    umask 077
    release="$home/releases/$version" dir="$home/runs/$run"
    [ ! -e "$dir" ] || [ -f "$dir/.hamstercule/team.json" ] ||
      die "$dir is there and is not a shared run (a setup that failed half-way?): move it away, then run this again"
    mkdir -p "$home/releases" "$home/tmp"      # tmp: the service's TMPDIR
    chmod 0700 "$home/tmp"
    tmp=$(mktemp -d "$home/releases/.new.XXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    trap 'exit 1' HUP INT TERM      # dash runs the EXIT trap only on an exit
    if [ -d "$release" ]; then say "release $version: there"
    else
      mkdir "$tmp/source"
      unpack "$tmp/source" <&3
      new=$(top "$tmp/source")
      [ -x "$new/bin/ham" ] && [ -f "$new/hamstercule/cli.py" ] || die "the source archive is not Hamstercule's"
      "$new/bin/ham" --help >/dev/null || die "ham in the source archive does not run"
      mv "$new" "$release"
      python3 -I -m compileall -q "$release/hamstercule" || true     # the service cannot write there
      say "release $version: installed"
    fi
    ham="$release/bin/ham"
    if [ -e "$dir" ]; then say "run $run: there, kept as it is"
    else setup_run; fi
    ln -sfn "releases/$version" "$home/current.new"
    mv -T "$home/current.new" "$home/current"
    ;;
  prepare)
    [ "$(id -u)" = 0 ] || die "run prepare as root, in the VM: it makes a user and a system service"
    [ ! -e /etc/pve ] && ! command -v pveversion >/dev/null || die "this is a Proxmox host: run it inside the new VM"
    systemd-detect-virt -q --vm && ! systemd-detect-virt -q --container || die "this is not a virtual machine"
    (. /etc/os-release; [ "${ID:-}" = debian ] && [ "${VERSION_ID:-}" = 13 ]) || die "this is not Debian 13"
    [ -f "$source" ] || die "--source names the Hamstercule source archive (an uncompressed .tar) on this machine"
    [ -z "$project" ] || [ -f "$project" ] || die "no such project archive: $project"
    [ -f "$0" ] || die "run this from a file: sh pve-hub.sh prepare .."
    home=/home/$user service=ham-hub-$run.service
    path=/etc/systemd/system/$service want=$(unit)
    [ ! -e "$path" ] || [ "$(cat "$path")" = "$want" ] ||
      die "$path is there and differs from what these options make: move it away to have it written again"
    systemctl is-active -q "$service" || [ -z "$(ss -ltnH "sport = :$port")" ] || die "port $port is taken: give another --port"
    if id "$user" >/dev/null 2>&1; then
      [ "$(getent passwd "$user" | cut -d: -f5,6)" = "Hamstercule hub:$home" ] && [ "$(id -Gn "$user")" = "$user" ] ||
        die "user $user is there and is not one this script made (or is in other groups now): give another --user"
    else
      [ ! -e "$home" ] || die "$home is there already: give another --user"
    fi
    if ! command -v git >/dev/null || ! command -v python3 >/dev/null; then
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -q && apt-get install -y -q --no-install-recommends git python3 || die "could not install git and python3"
    fi
    if ! id "$user" >/dev/null 2>&1; then
      useradd --system --user-group --create-home --home-dir "$home" --shell /usr/sbin/nologin \
        --comment "Hamstercule hub" "$user"
      chmod 0700 "$home"
      say "user $user: made, with no password, sudo or other group"
    fi
    version=$(sha256sum < "$source" | cut -c1-12)
    # The files are opened here, by root: the user needs no access to where they lie.
    (cd / && runuser -u "$user" -- env -i HOME="$home" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
      sh -s -- install --home "$home" --version "$version" --run "$run" ${project:+--project 1}) \
      < "$0" 3< "$source" 4< "${project:-/dev/null}"
    if [ ! -e "$path" ]; then
      printf '%s\n' "$want" > "$path"
      chmod 0644 "$path"
      systemctl daemon-reload
    fi
    systemctl enable -q "$service"
    systemctl restart "$service"
    n=0         # signed out, the status page answers 401 and names Hamstercule
    until systemctl is-active -q "$service" && runuser -u "$user" -- python3 -I -c '
import sys, urllib.error, urllib.request
try:
    r = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(sys.argv[1], timeout=3)
except urllib.error.HTTPError as e:
    r = e
sys.exit(b"Hamstercule" not in r.read())' "http://127.0.0.1:$port/" 2>/dev/null; do
      n=$((n + 1))
      [ "$n" -lt 30 ] || die "$service does not answer: journalctl -u $service -n 50 (an older --source given again goes back to it)"
      sleep 1
    done
    say "$service: serving http://127.0.0.1:$port/ as $user, release $version (journalctl -u $service -f)"
    ;;
  *)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
