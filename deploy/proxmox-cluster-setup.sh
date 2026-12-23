#!/bin/sh
# Set up the compute cluster of a Hamstercule run. Safe to run again: each step checks first and only does what
# is missing.
#
# 1. On the hub machine, once cluster.toml is written (INFO.md: A compute cluster; in ~/.config/hamstercule/ it
#    serves every run on the machine):
#      sh deploy/proxmox-cluster-setup.sh hub
#    gives each executor of cluster.toml a key and prints the line to run on it.
# 2. On each executor guest, as root, from a clone of Hamstercule:
#      HAM_KEY=<its key> sh deploy/proxmox-cluster-setup.sh executor --hub <the hub's address> [--data DIR]
#    makes the user `ham`, installs Hamstercule for it and task-spooler (the machine's job queue), checks the
#    NVIDIA driver and CUDA, installs rootless Podman (with CDI for the GPU) so that a project with a Dockerfile
#    runs its jobs in its own image (--no-containers: not), writes /etc/hamstercule/executor.env (root's, 0600)
#    and starts ham-executor.service. Run again with only --hub, it points the executor at another address and
#    keeps its key.
# 3. Back on the hub machine, in a run's folder:
#      sh deploy/proxmox-cluster-setup.sh doctor        (the same as `ham cluster doctor`)
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
ham="$here/bin/ham"
say() { printf '%s\n' "$*"; }
die() { printf 'proxmox-cluster-setup: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
  hub)
    "$ham" cluster keys
    ;;
  doctor)
    "$ham" cluster doctor
    ;;
  executor)
    shift
    hub="" data="" containers=1
    while [ $# -gt 0 ]; do
      case "$1" in
        --hub) hub=${2:-}; shift 2 ;;
        --data) data=${2:-}; shift 2 ;;
        --no-containers) containers=0; shift ;;
        *) die "unknown option $1 (executor --hub <address> [--data DIR] [--no-containers], with HAM_KEY set)" ;;
      esac
    done
    [ -n "$hub" ] || die "executor needs --hub <the run's address>"
    [ "$(id -u)" = 0 ] || die "run the executor step as root: it makes a user and a system service"
    if [ -z "${HAM_KEY:-}" ] && [ ! -f /etc/hamstercule/executor.env ]; then
      die "set HAM_KEY to the key \`ham cluster keys\` printed for this machine"
    fi
    command -v python3 >/dev/null || die "python3 is not installed"
    command -v git >/dev/null || die "git is not installed"
    if command -v tsp >/dev/null; then say "task-spooler: there"
    elif command -v apt-get >/dev/null && apt-get install -y -q task-spooler >/dev/null 2>&1; then say "task-spooler: installed"
    else say "note: no task-spooler (tsp): jobs run as the hub places them, with no queue on this machine itself"; fi
    if id ham >/dev/null 2>&1; then say "user ham: there"; else useradd -m -s /bin/sh ham; say "user ham: made"; fi
    for g in video render; do
      if getent group "$g" >/dev/null && ! id -nG ham | tr ' ' '\n' | grep -qx "$g"; then
        usermod -aG "$g" ham && say "user ham: added to $g"
      fi
    done
    if [ -x /home/ham/hamstercule/bin/ham ]; then
      su - ham -c "git -C ~/hamstercule pull -q --ff-only" && say "hamstercule: updated"
    else
      su - ham -c "git clone -q $(git -C "$here" remote get-url origin 2>/dev/null || echo https://github.com/rodentresearch/hamstercule) ~/hamstercule" \
        && say "hamstercule: installed for ham"
    fi
    if command -v nvidia-smi >/dev/null; then
      if su - ham -c "nvidia-smi -L" >/dev/null 2>&1; then
        say "NVIDIA: $(su - ham -c 'nvidia-smi --query-gpu=name,memory.total,compute_cap --format=csv,noheader' | tr '\n' ';')"
      else
        say "WARNING: nvidia-smi is here but fails for ham: in an LXC guest, pass the /dev/nvidia* devices through and"
        say "         install the same driver version as the host's, without its kernel module"
      fi
      if command -v nvcc >/dev/null || [ -d /usr/local/cuda ]; then say "CUDA toolkit: there"
      else say "note: no CUDA toolkit (nvcc); jobs that bring their own (a PyTorch wheel) do not need it"; fi
    else
      say "no nvidia-smi: this executor takes CPU jobs only, unless cluster.toml gives it GPUs (then fix the driver)"
    fi
    # Containers. A project with a Dockerfile runs every job in its image, built here by the executor (see
    # hamstercule/executor.py). Rootless Podman: no daemon and nothing that runs as root (Docker's daemon is root,
    # and its group is root to whoever is in it); it runs in an unprivileged LXC guest with nesting=1 as in a VM,
    # and gives a job the GPU through CDI, which needs no hook or runtime of NVIDIA's in the container's path.
    if [ "$containers" = 1 ]; then
      if command -v podman >/dev/null; then say "podman: there ($(podman --version))"
      elif command -v apt-get >/dev/null && { apt-get install -y -q podman uidmap >/dev/null 2>&1 \
          || { apt-get update -q >/dev/null 2>&1 && apt-get install -y -q podman uidmap >/dev/null 2>&1; }; }; then
        say "podman: installed ($(podman --version))"
      else say "WARNING: podman could not be installed: jobs of a project with a Dockerfile do not come here"; fi
    fi
    if [ "$containers" = 1 ] && command -v podman >/dev/null; then
      # ham's subordinate ids (the users inside a container) must lie within the ids this guest maps. An
      # unprivileged LXC guest maps 65536 (0-65535), and useradd gives ham 100000 and up, outside it: then ham
      # gets 10000-65533 instead, and images whose files belong to ids past that are unpacked as root's.
      short=0
      for f in uid gid; do
        extent=$(awk '{n += $3} END {print n}' /proc/self/${f}_map)
        range=$(grep "^ham:" /etc/sub$f | head -n 1 | cut -d: -f2,3)
        if [ -z "$range" ] || [ $(( ${range%:*} + ${range#*:} )) -gt "$extent" ]; then
          [ "$extent" -gt 165536 ] && start=165536 count=65536 || start=10000 count=$(( extent - 10002 ))
          sed -i '/^ham:/d' /etc/sub$f
          echo "ham:$start:$count" >> /etc/sub$f
          say "sub${f}s of ham: $start-$(( start + count - 1 )) (this guest maps $extent ids)"
        fi
        [ "$extent" -gt 165536 ] || short=1
      done
      ham_home=$(getent passwd ham | cut -d: -f6)
      su - ham -c 'mkdir -p ~/.config/containers'
      if [ ! -f "$ham_home/.config/containers/containers.conf" ]; then
        # The executor is a system service, with no login session of ham's: no systemd cgroups or journal for it.
        su - ham -c 'printf "[engine]\ncgroup_manager = \"cgroupfs\"\nevents_logger = \"file\"\n" > ~/.config/containers/containers.conf'
        say "podman: ~ham/.config/containers/containers.conf written"
      fi
      if [ "$short" = 1 ] && [ ! -f "$ham_home/.config/containers/storage.conf" ]; then
        su - ham -c 'printf "[storage]\ndriver = \"overlay\"\n\n[storage.options.overlay]\nignore_chown_errors = \"true\"\n" > ~/.config/containers/storage.conf'
        say "podman: ~ham/.config/containers/storage.conf written (fewer than 65536 ids: chown errors ignored)"
      fi
      if ! grep -rqs '^ *unqualified-search-registries' /etc/containers/registries.conf /etc/containers/registries.conf.d; then
        mkdir -p /etc/containers/registries.conf.d       # `FROM python:3.12` means Docker Hub, as Docker reads it
        echo 'unqualified-search-registries = ["docker.io"]' > /etc/containers/registries.conf.d/50-hamstercule.conf
        say "podman: short image names are looked up on docker.io"
      fi
      command -v loginctl >/dev/null && loginctl enable-linger ham 2>/dev/null || true    # /run/user/<ham's id>
      su - ham -c 'podman system migrate' >/dev/null 2>&1 || true                        # the new subordinate ids
      if got=$(su - ham -c 'podman unshare cat /proc/self/uid_map && podman info --format "{{.Store.GraphDriverName}}"' 2>&1); then
        say "podman for ham: works, storage $(echo "$got" | tail -n 1)"
      else
        say "WARNING: rootless podman fails for ham: $(echo "$got" | tail -n 3 | tr '\n' ' ')"
        say "         in an LXC guest: turn on nesting (pct set <id> -features nesting=1) and restart it"
      fi
      if command -v nvidia-smi >/dev/null; then
        if ! command -v nvidia-ctk >/dev/null && command -v apt-get >/dev/null; then
          apt-get install -y -q --no-install-recommends ca-certificates curl gnupg >/dev/null 2>&1 || true
          curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
            | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg \
            && curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
            | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
              > /etc/apt/sources.list.d/nvidia-container-toolkit.list \
            && apt-get update -q >/dev/null 2>&1 && apt-get install -y -q nvidia-container-toolkit >/dev/null 2>&1 \
            && say "nvidia-container-toolkit: installed" \
            || say "WARNING: nvidia-container-toolkit could not be installed: GPU jobs in a container get no card"
        fi
        if command -v nvidia-ctk >/dev/null; then
          rm -f /usr/share/containers/oci/hooks.d/oci-nvidia-hook.json   # the old hook clashes with CDI
          # The CDI spec names the devices and the driver's libraries: made again on each run of this script,
          # after a driver update too. Toolkit 1.18 and later keeps it fresh itself (nvidia-cdi-refresh).
          if systemctl list-unit-files nvidia-cdi-refresh.service >/dev/null 2>&1; then
            systemctl enable -q nvidia-cdi-refresh.path 2>/dev/null || true
            systemctl restart nvidia-cdi-refresh.service 2>/dev/null || nvidia-ctk cdi generate --output=/var/run/cdi/nvidia.yaml >/dev/null 2>&1
          else
            mkdir -p /etc/cdi && nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml >/dev/null 2>&1
          fi
          if nvidia-ctk cdi list 2>/dev/null | grep -q 'nvidia.com/gpu=0'; then
            say "CDI: $(nvidia-ctk cdi list 2>/dev/null | grep -c '^nvidia.com/gpu=') GPU device names (nvidia.com/gpu=0, =all)"
          else say "WARNING: no CDI device nvidia.com/gpu=0 (nvidia-ctk --debug cdi list): GPU jobs in a container get no card"; fi
        fi
      fi
    fi
    mkdir -p /etc/hamstercule
    umask 077
    if [ -n "${HAM_KEY:-}" ]; then
      { printf 'HAM_HUB=%s\nHAM_KEY=%s\n' "$hub" "$HAM_KEY"; if [ -n "$data" ]; then printf 'HAM_DATA=%s\n' "$data"; fi; } \
        > /etc/hamstercule/executor.env.new
      mv /etc/hamstercule/executor.env.new /etc/hamstercule/executor.env
      say "/etc/hamstercule/executor.env: written"
    else                                # its key stays: only where the hub is changes
      { printf 'HAM_HUB=%s\n' "$hub"; grep -v '^HAM_HUB=' /etc/hamstercule/executor.env; } > /etc/hamstercule/executor.env.new
      mv /etc/hamstercule/executor.env.new /etc/hamstercule/executor.env
      say "/etc/hamstercule/executor.env: now serves $hub, with the key it had"
    fi
    install -m 0644 "$here/deploy/ham-executor.service" /etc/systemd/system/ham-executor.service
    systemctl daemon-reload
    systemctl enable -q ham-executor
    systemctl restart ham-executor
    sleep 2
    if systemctl is-active -q ham-executor; then say "ham-executor: running (journalctl -u ham-executor -f)"
    else die "ham-executor did not start: journalctl -u ham-executor -n 50"; fi
    ;;
  *)
    sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
