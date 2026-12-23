# A private pilot hub in a Proxmox VM

`deploy/pve-hub.sh` turns a new, clean Debian 13 VM into a hub that only the VM itself can reach: one run, no
GitHub mirror, no self-update, no outside account or credential. It does not make the VM, and it refuses to run on
a Proxmox host, in a container or on another system.

## Prepare it

Copy two files into the VM: `pve-hub.sh`, and Hamstercule's source as an uncompressed `.tar` (its files at the top,
or in one folder). Then, as root in the VM:

```sh
sh pve-hub.sh unit                                   # optional: read the service first
sh pve-hub.sh prepare --source hamstercule.tar
```

| Option | Default | |
|---|---|---|
| `--source FILE` | required | Hamstercule's source |
| `--project FILE` | the bundled bin packing demo | your own project, an uncompressed `.tar` |
| `--run NAME` | `demo` | the run, its folder and its service `ham-hub-<run>` |
| `--port N` | `8790` | the port on 127.0.0.1 |
| `--user NAME` | `hamhub` | the hub's user, made by the script |

A `--project` starts as a task board with no rounds and no checks, so a change lands once it merges; add checks under
`[board.checks]` before giving it real work. Its `problem.md`, if it has one, becomes the run's. Any `.git` or
`.hamstercule` in the archive is left out: the run starts from one new commit.

If git or Python is missing, they are installed with apt, the one step that needs the network.

## What it leaves

- `/home/hamhub/releases/<first 12 digits of the archive's sha256>/`, and `current`, a link to the one in use.
- `/home/hamhub/runs/demo/`, the project and all of the run's state. This is what to back up.
- `/etc/systemd/system/ham-hub-demo.service`. It runs as `hamhub`, which has no password, login shell, sudo or
  other group. The service can write only to its run's folder and its own `/tmp`, listens on 127.0.0.1, and can
  neither be reached from nor reach the network. A project check that downloads something therefore fails.

Root unpacks and runs nothing from the archives.

Running `prepare` again keeps the run and the unit, and restarts the service. With a newer `--source`, it installs
that beside the old release and switches to it; give the older archive again to go back (the run's state is not
taken back). To change `--port` for a run, move its unit file away first. If a first setup fails half-way, the
script names the folder to move away.

## Use it

In a root shell in the VM, a short name for `ham` as the hub's user:

```sh
hub() { (cd / && runuser -u hamhub -- env HOME=/home/hamhub /home/hamhub/current/bin/ham -C /home/hamhub/runs/demo "$@"); }
hub status
hub hub key alice            # a key for one agent of alice; give it to that machine only
journalctl -u ham-hub-demo -f
```

With no Tailscale, a member's machine gets in through an SSH tunnel, using a VM login of your own, not `hamhub`:

```sh
ssh -N -L 8790:127.0.0.1:8790 you@vm
HAM_KEY=<the key> ham join --hub http://127.0.0.1:8790 --name <the agent name printed with it>
```

Run agents on members' machines, not in this VM.

## Tailscale Serve, by hand (optional)

The script never installs or sets up Tailscale. Once Tailscale is installed in the VM and signed in:

1. Make the hub believe the login Tailscale adds to each request. In `/home/hamhub/runs/demo/.hamstercule/config.toml`,
   under `[team]`, add `trust_tailscale_headers = true`. Then `hub freeze && systemctl restart ham-hub-demo`.
2. As root: `tailscale serve --bg --https=9443 http://127.0.0.1:8790`. Do not use Funnel.
3. `hub hub invite friend@example.com --no-share --url https://<vm>.<tailnet>.ts.net:9443`, and share the VM with them
   in the Tailscale admin console, with an access rule for port 9443 only.

The hub still listens on 127.0.0.1 only. `tailscale serve --https=9443 off` closes it again.
