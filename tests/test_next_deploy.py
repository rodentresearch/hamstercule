"""deploy/pve-hub.sh: what it does as the hub's user, the unit it writes, and what it refuses. The root half needs a VM."""
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule.ws import load_config  # noqa: E402

SCRIPT = HERE.parent / "deploy" / "pve-hub.sh"


def sh(*args):
    return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)


class Unit(unittest.TestCase):
    def test_the_service_is_unprivileged_and_on_loopback(self):
        p = sh("unit", "--run", "pilot", "--port", "8801", "--user", "hub2")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        for want in ("User=hub2", "NoNewPrivileges=true", "IPAddressDeny=any", "ReadWritePaths=/home/hub2/runs/pilot",
                     "ExecStart=/home/hub2/current/bin/ham -C /home/hub2/runs/pilot hub serve --host 127.0.0.1 --port 8801"):
            self.assertIn(want, lines)
        for want in ("ProtectSystem=strict", "PrivateDevices=true", "ProtectControlGroups=true", "ProtectKernelModules=true",
                     "LockPersonality=true", "CapabilityBoundingSet="):
            self.assertIn(want, lines)
        # either would break a [runner] wrap that uses bwrap or unshare
        self.assertFalse([x for x in lines if x.startswith(("RestrictNamespaces", "ProtectKernelTunables"))])

    def test_values_that_do_not_belong_in_a_unit_are_refused(self):
        for bad in (("--run", "../x"), ("--run", "a\nUser=root"), ("--user", "Root"), ("--user", ""), ("--port", "80"),
                    ("--port", "70000"), ("--port", "8790 --x"), ("--host", "0.0.0.0"), ("--run",)):
            p = sh("unit", *bad)
            self.assertEqual((p.returncode, p.stdout), (1, ""), bad)

    @unittest.skipIf(os.getuid() == 0, "prepare would go on as root")
    def test_prepare_needs_root(self):
        p = sh("prepare", "--source", str(SCRIPT))
        self.assertEqual(p.returncode, 1)
        self.assertIn("as root", p.stderr)


@unittest.skipIf(os.getuid() == 0, "install refuses to run as root")
class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.source = self.tmp / "source.tar"
        with tarfile.open(self.source, "w") as t:
            for name in ("bin", "hamstercule", "examples/binpack"):
                t.add(HERE.parent / name, f"hamstercule-x/{name}",
                      filter=lambda i: None if "__pycache__" in i.name else i)

    def install(self, version, *args, project="/dev/null"):
        """As prepare runs it: the script on stdin, the archives on fds 3 and 4."""
        return subprocess.run(["sh", "-c", 'src=$1 prj=$2 me=$3; shift 3; exec sh -s -- install "$@" <"$me" 3<"$src" 4<"$prj"',
                               "sh", str(self.source), str(project), str(SCRIPT), "--home", str(self.home),
                               "--version", version, *args], capture_output=True, text=True, cwd="/",
                              env={**os.environ, "HOME": str(self.home)})

    def test_the_demo_is_private_and_kept_by_later_installs(self):
        p = self.install("v1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        run = self.home / "runs" / "demo"
        cfg = load_config(run / ".hamstercule" / "config.toml")
        self.assertIs(cfg["team"]["self_update"], False)
        self.assertEqual(cfg["eval"]["protected"], ["tools/score.py", "data/items.json"])
        self.assertEqual((cfg["round"]["provers"], cfg["budget"]["rounds"], cfg["budget"]["survey"]), (2, 2, []))
        team = json.loads((run / ".hamstercule" / "team.json").read_text())
        self.assertTrue(team["serves_code"])
        self.assertNotIn("mirror", team)
        self.assertEqual(os.readlink(self.home / "current"), "releases/v1")

        (run / "mine.txt").write_text("kept")
        p = self.install("v2")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((run / "mine.txt").read_text(), "kept")
        self.assertEqual(json.loads((run / ".hamstercule" / "team.json").read_text()), team)
        self.assertEqual(os.readlink(self.home / "current"), "releases/v2")
        self.assertEqual(sorted(p.name for p in (self.home / "releases").iterdir()), ["v1", "v2"])

    def test_a_setting_the_template_no_longer_has_stops_the_setup(self):
        """A sed that matches nothing must not leave the demo with the template's own budget or an open evaluator."""
        template = "hamstercule/templates/config.toml"
        text = (HERE.parent / template).read_text()
        for n, key in enumerate(("protected", "provers", "rounds", "survey")):
            with self.subTest(key):
                changed = self.tmp / "config.toml"
                changed.write_text(text.replace(f"\n{key} = ", f"\n# {key} = "))
                with tarfile.open(self.source, "w") as t:
                    for name in ("bin", "hamstercule", "examples/binpack"):
                        t.add(HERE.parent / name, name,
                              filter=lambda i: None if "__pycache__" in i.name or i.name == template else i)
                    t.add(changed, template)
                p = self.install(f"v{n}", "--run", key)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(f"could not set {key} = ", p.stderr)
                self.assertFalse((self.home / "current").exists())
                self.assertEqual(list((self.home / "releases").glob(".new.*")), [])

    def test_a_supplied_project_is_a_board_without_its_old_state(self):
        src = self.tmp / "proj"
        (src / ".git").mkdir(parents=True)
        (src / ".git" / "config").write_text("not a config")
        (src / "a.py").write_text("print(1)\n")
        with tarfile.open(self.tmp / "proj.tar", "w") as t:
            t.add(src, ".")
        p = self.install("v1", "--run", "own", "--project", "1", project=self.tmp / "proj.tar")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        run = self.home / "runs" / "own"
        cfg = load_config(run / ".hamstercule" / "config.toml")
        self.assertEqual((cfg["problem"]["mode"], cfg["team"]["self_update"]), ("none", False))
        files = subprocess.run(["git", "-C", str(run), "ls-files"], capture_output=True, text=True).stdout.split()
        self.assertEqual(files, ["a.py"])

    def test_a_folder_that_is_not_a_run_is_left_alone(self):
        other = self.home / "runs" / "demo"
        other.mkdir(parents=True)
        (other / "x").write_text("x")
        p = self.install("v1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("move it away", p.stderr)
        self.assertEqual([f.name for f in other.iterdir()], ["x"])
        self.assertFalse((self.home / "current").exists())


if __name__ == "__main__":
    unittest.main()
