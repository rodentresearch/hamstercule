#!/bin/bash
# Make a new Debian 13 VM for a Hamstercule hub on the Proxmox VE 9 node pve1. Run it there, as root:
#
#   bash deploy/provision-hub-vm.sh --image FILE.qcow2 --ssh-key KEY.pub            # checks, prints the commands
#   bash deploy/provision-hub-vm.sh --image FILE.qcow2 --ssh-key KEY.pub --apply    # the same checks, then does it
#
# FILE is Debian's debian-13-genericcloud-amd64 image, downloaded and verified beforehand; KEY.pub is one public key.
# How to get and verify the image, and what to do afterwards: deploy/provision-hub-vm.md.
#
# It makes VM 203 and touches nothing else. It stops if the id is taken anywhere in the cluster, never deletes or
# changes a guest that is there, and changes no firewall, network or storage settings of the host.
set -euo pipefail
export LC_ALL=C

NODE=pve1 VMID=203 NAME=ham-hub CORES=2 MEMORY=2048 DISK_GB=40 STORAGE=local-lvm BRIDGE=vmbr0 CIUSER=hamadmin

say() { printf '%s\n' "$*"; }
die() { printf 'provision-hub-vm: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; }
run() {                                 # print a command as a shell would read it; run it only with --apply
  printf '+'; printf ' %q' "$@"; printf '\n'
  [ "$apply" = 0 ] || "$@"
}
left() { die "$1 failed. VM $VMID was made and is left as it is: look at \`qm config $VMID\`. Nothing was deleted."; }

image="" key="" apply=0
while [ $# -gt 0 ]; do
  case "$1" in
    --image|--ssh-key)
      [ $# -ge 2 ] || die "$1 needs a file"
      if [ "$1" = --image ]; then image=$2; else key=$2; fi
      shift 2 ;;
    --apply) apply=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'provision-hub-vm: unknown option %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
if [ -z "$image" ] || [ -z "$key" ]; then usage >&2; exit 2; fi

# The machine. All of these checks only read, and a dry run makes them too.
[ "$(id -u)" = 0 ] || die "run it as root on $NODE"
here=$(hostname -s)
[ "$here" = "$NODE" ] || die "this is $here, not $NODE"
for c in pveversion pvesh pvesm qm qemu-img ip ssh-keygen; do
  command -v "$c" >/dev/null || die "$c is not here: is this a Proxmox VE node?"
done
version=$(pveversion) || die "pveversion failed"
[[ $version == pve-manager/9.* ]] || die "this is written for Proxmox VE 9; here is $version"

# The image. A backing or data file named inside a qcow2 would have the import read some other file of the host.
image=$(realpath -e -- "$image") || die "no such image"
[ -f "$image" ] && [ -r "$image" ] || die "$image is not a readable file"
[[ $image =~ ^[A-Za-z0-9/._+-]+$ ]] || die "move the image to a path of plain characters (no spaces or commas): $image"
[[ ${image##*/} == debian-13-genericcloud-amd64*.qcow2 ]] ||
  die "expected Debian's debian-13-genericcloud-amd64*.qcow2, not ${image##*/}"
info=$(qemu-img info -f qcow2 "$image") || die "$image is not a readable qcow2 image"
if grep -Eq '^(backing file| *data file):' <<<"$info"; then die "$image refers to another file: not Debian's image"; fi
size=$(sed -n 's/^virtual size:.*(\([0-9]*\) bytes)$/\1/p' <<<"$info")
[ -n "$size" ] || die "cannot tell the image's virtual size"
[ "$size" -le $((DISK_GB * 1024 ** 3)) ] || die "the image is larger than the $DISK_GB GB disk"

# The key: one public key, and not a private one given by mistake.
key=$(realpath -e -- "$key") || die "no such key file"
[ -f "$key" ] && [ -r "$key" ] || die "$key is not a readable file"
if grep -q 'PRIVATE KEY' "$key"; then die "$key is a private key: give the .pub file"; fi
keys=$(grep -Ev '^[[:space:]]*(#|$)' "$key" || true)
form='^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com) [A-Za-z0-9+/=]+( .*)?$'
[[ $keys != *$'\n'* && $keys =~ $form ]] || die "$key must hold exactly one OpenSSH public key"
fingerprint=$(ssh-keygen -l -f "$key") || die "$key is not a valid public key"

# The id, asked of the whole cluster, and any disk a deleted guest left under it.
pvesh get /cluster/nextid --vmid "$VMID" >/dev/null || die "VM id $VMID is in use, or the cluster cannot say it is free"
volumes=$(pvesm list "$STORAGE" --vmid "$VMID") || die "cannot list $STORAGE"
if grep -q "^$STORAGE:" <<<"$volumes"; then die "$STORAGE already holds volumes of id $VMID: look at them first"; fi

status=$(pvesm status --storage "$STORAGE" --content images) || die "cannot read the state of $STORAGE"
free=$(awk -v s="$STORAGE" '$1 == s && $3 == "active" {print $6}' <<<"$status")
[ -n "$free" ] || die "$STORAGE is not active for VM disks here"
[ "$free" -ge $((DISK_GB * 1024 ** 2)) ] || die "$STORAGE has less than $DISK_GB GB free"
ip link show dev "$BRIDGE" >/dev/null || die "no bridge $BRIDGE here"

say "VM $VMID ($NAME) on $NODE: $CORES cores, $MEMORY MB, $DISK_GB GB on $STORAGE, $BRIDGE with DHCP"
say "image: $image"
say "login: $CIUSER, by key only: $fingerprint"

# `qm create` itself refuses an id that is taken, so a guest made since the check above is safe too.
run qm create "$VMID" --name "$NAME" --ostype l26 --cores "$CORES" --memory "$MEMORY" --cpu x86-64-v2-AES \
  --net0 "virtio,bridge=$BRIDGE" --scsihw virtio-scsi-single \
  --scsi0 "$STORAGE:0,import-from=$image,discard=on,iothread=1" --ide2 "$STORAGE:cloudinit" --boot order=scsi0 \
  --serial0 socket --vga serial0 --agent enabled=1 --onboot 1 \
  --ciuser "$CIUSER" --sshkeys "$key" --ipconfig0 ip=dhcp ||
  die "qm create failed: see its message above. Nothing was deleted by this script."
run qm disk resize "$VMID" scsi0 "${DISK_GB}G" || left "the disk resize"
run qm start "$VMID" || left "the start"

if [ "$apply" = 0 ]; then
  say "dry run: nothing was changed. Add --apply to do it."
else
  say "VM $VMID is started. Next: deploy/provision-hub-vm.md, \"First login\" (the guest agent is installed there)."
fi
