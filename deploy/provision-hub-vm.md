# A VM for a hub, on Proxmox VE 9

`provision-hub-vm.sh` makes one new VM on the node `pve1`: id 203, name `ham-hub`, Debian 13, 2 cores, 2048 MB, 40 GB
on `local-lvm`, on `vmbr0` with DHCP, started at boot. Its user is `hamadmin`, by SSH key only; no password is set,
for it or for root.

It only prints what it would do unless given `--apply`. It stops if it is not on `pve1`, if id 203 is in use anywhere
in the cluster, or if `local-lvm` still holds a disk of that id. It deletes nothing and leaves the host's firewall,
network and storage settings alone.

## 1. Get the image and verify it

On `pve1`, as root:

```sh
mkdir -p /root/ham-hub-image && cd /root/ham-hub-image
base=https://cloud.debian.org/images/cloud/trixie/latest
curl -fLO "$base/debian-13-genericcloud-amd64.qcow2"
curl -fLO "$base/SHA512SUMS"
sha512sum --ignore-missing -c SHA512SUMS       # must say: debian-13-genericcloud-amd64.qcow2: OK
```

Go no further without that `OK`. The checksum file comes from the same server, so this trusts Debian's HTTPS; if
Debian publishes a signature beside it, check that too. The script checks the file's name and format, not its
checksum. Copy your public key (the `.pub` file, never the private one) to `/root/ham-hub-image/admin.pub`.

## 2. Make the VM

From a copy of Hamstercule on `pve1`:

```sh
bash deploy/provision-hub-vm.sh --image /root/ham-hub-image/debian-13-genericcloud-amd64.qcow2 \
  --ssh-key /root/ham-hub-image/admin.pub              # read what it prints
# then the same line again with --apply
```

If a step fails after the VM was made, the VM stays as it is for you to look at (`qm config 203`), and running the
script again stops at the id. Removing it is yours to do by hand, once you are sure 203 is this VM.

## 3. First login

Find the address in your DHCP server's leases, by the MAC address in `qm config 203 | grep net0`. `qm terminal 203`
right after the start shows cloud-init's output, with the address and the SSH host key fingerprints to compare at
the first login (Ctrl-O leaves). Then, from your own machine:

```sh
ssh hamadmin@<address>
cloud-init status --wait                       # the first boot also upgrades packages
sudo apt-get update && sudo apt-get install -y qemu-guest-agent git python3 curl ca-certificates gh bubblewrap
sudo systemctl start qemu-guest-agent
sudo passwd -S root                            # the second word is L: locked
```

Install the guest agent before anything else: the image does not include it, and until it runs, Proxmox's shutdown
and backups wait for an answer that does not come. Check from `pve1` with `qm agent 203 ping` (silence is success).

## 4. Install the hub

Over the same SSH session, as `hamadmin`. Tailscale first, from its own repository:

```sh
ts=https://pkgs.tailscale.com/stable/debian/trixie
curl -fsSL $ts.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
curl -fsSL $ts.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list >/dev/null
sudo apt-get update && sudo apt-get install -y tailscale && sudo tailscale up
```

Then Hamstercule, and a run:

```sh
git clone https://github.com/rodentresearch/hamstercule ~/hamstercule && sh ~/hamstercule/install.sh
export PATH="$HOME/.local/bin:$PATH"
gh auth login
ham hub setup                                  # checks the machine and offers what is missing
ham hub new <owner/repo>
```

What the project's checks need (compilers, packages, data) has to be on this VM as well. With 2 GB of memory, keep
heavy jobs on the compute cluster. The rest is in [README.md](README.md).

## 5. Test it

```sh
cd ~/hamstercule && python3 tests/run.py test_rounds test_http
ham hub runs
systemctl --user status 'ham-hub@*'
grep HAM_PORT ~/ham-hub/<repo>.env             # the run's port
curl -fsS -o /dev/null http://127.0.0.1:<port>/ && echo up
```

Open the run's Tailscale address from another machine on the tailnet. Then `sudo reboot`, and see that the hub comes
back with nobody logged in.

## Keep it off the public internet

- Leave `HAM_HOST` at 127.0.0.1, so that `tailscale serve` is the only way in. `ss -ltn` in the VM should show the
  hub's port on 127.0.0.1 only, and `curl http://<LAN address>:<port>/` from another machine should fail.
- Forward no port to this VM on the router, SSH included, and do not use Tailscale Funnel (`tailscale funnel status`).
- Look at `ip -6 addr show scope global`: if your network hands out public IPv6 addresses, the router has to block
  inbound connections to them, or SSH is reachable from outside. The script does not set up a firewall.
- Add the access rule `ham hub setup` prints, so that people you share the machine with reach the hubs' port alone.
