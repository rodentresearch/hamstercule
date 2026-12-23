"""deploy/provision-hub-vm.sh against stand-ins for Proxmox's commands: what it refuses, and what it would run."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

SCRIPT = HERE.parent / "deploy" / "provision-hub-vm.sh"
STUB = r"""#!/bin/sh
name=${0##*/}
case "$name" in
  id) echo 0 ;;
  hostname) echo "${T_NODE:-pve1}" ;;
  pveversion) echo "pve-manager/${T_PVE:-9.1.1}/abc (running kernel: 6.17)" ;;
  pvesh) [ -z "${T_TAKEN:-}" ] || { echo "VM 203 already exists" >&2; exit 1; }; echo 203 ;;
  pvesm)
    if [ "$1" = list ]; then echo "Volid Format Type Size VMID"; [ -z "${T_ORPHAN:-}" ] || echo "local-lvm:vm-203-disk-0 raw images 1 203"
    else echo "Name Type Status Total Used Available %"; echo "local-lvm lvmthin active 900000000 1 ${T_FREE:-800000000} 1%"; fi ;;
  qemu-img) echo "file format: qcow2"; echo "virtual size: 3 GiB (3221225472 bytes)"; [ -z "${T_BACKING:-}" ] || echo "backing file: /etc/shadow" ;;
  ssh-keygen) echo "256 SHA256:abc admin (ED25519)" ;;
  qm) echo "$*" >> "$T_LOG"; [ "${T_FAIL:-}" != "$1" ] ;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class ProvisionHubVm(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        (self.dir / "bin").mkdir()
        for name in ("id", "hostname", "pveversion", "pvesh", "pvesm", "qemu-img", "ssh-keygen", "qm", "ip"):
            stub = self.dir / "bin" / name
            stub.write_text(STUB)
            stub.chmod(0o755)
        self.image = self.dir / "debian-13-genericcloud-amd64.qcow2"
        self.image.write_text("image")
        self.key = self.dir / "admin.pub"
        self.key.write_text("ssh-ed25519 AAAAC3Nza admin\n")
        self.log = self.dir / "qm.log"

    def provision(self, *flags, image=None, **env):
        return subprocess.run(
            ["bash", str(SCRIPT), "--image", str(image or self.image), "--ssh-key", str(self.key), *flags],
            env={**os.environ, "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "T_LOG": str(self.log), **env},
            capture_output=True, text=True, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def refused(self, why, **kw):
        got = self.provision("--apply", **kw)
        self.assertEqual(got.returncode, 1, got.stdout + got.stderr)
        self.assertIn(why, got.stderr)
        self.assertEqual(self.calls(), [])

    def test_dry_run_changes_nothing(self):
        got = self.provision()
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("+ qm create 203 ", got.stdout)
        self.assertIn("nothing was changed", got.stdout)
        self.assertEqual(self.calls(), [])

    def test_apply_creates_resizes_and_starts(self):
        got = self.provision("--apply")
        self.assertEqual(got.returncode, 0, got.stderr)
        create, *rest = self.calls()
        for part in ("create 203 ", "--cores 2 ", "--memory 2048 ", "bridge=vmbr0", "--agent enabled=1",
                     f"local-lvm:0,import-from={self.image}", "--ciuser hamadmin", f"--sshkeys {self.key}",
                     "--ipconfig0 ip=dhcp"):
            self.assertIn(part, create)
        self.assertNotIn("cipassword", create)
        self.assertEqual(rest, ["disk resize 203 scsi0 40G", "start 203"])

    def test_refuses_the_wrong_machine(self):
        self.refused("not pve1", T_NODE="pve2")
        self.refused("Proxmox VE 9", T_PVE="8.4.1")

    def test_refuses_an_id_in_use_or_its_leftover_disk(self):
        self.refused("in use", T_TAKEN="1")
        self.refused("already holds volumes", T_ORPHAN="1")

    def test_refuses_a_full_storage(self):
        self.refused("less than 40 GB free", T_FREE="1000")

    def test_refuses_another_image(self):
        other = self.dir / "debian-13-generic-arm64.qcow2"
        other.write_text("image")
        self.refused("expected Debian's", image=other)
        self.refused("refers to another file", T_BACKING="1")

    def test_refuses_a_private_key_or_several(self):
        self.key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        self.refused("private key")
        self.key.write_text("ssh-ed25519 AAAA a\nssh-ed25519 BBBB b\n")
        self.refused("exactly one")

    def test_a_failure_after_create_deletes_nothing(self):
        got = self.provision("--apply", T_FAIL="disk")
        self.assertEqual(got.returncode, 1)
        self.assertIn("left as it is", got.stderr)
        self.assertEqual([c.split()[0] for c in self.calls()], ["create", "disk"])


if __name__ == "__main__":
    unittest.main()
