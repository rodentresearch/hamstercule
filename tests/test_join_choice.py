"""`ham join` picks the running agent program and the project folder without asking."""
import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import cli, drive, integrations, invites, node as nodemod, selfupdate  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402


def _join_args(**kw):
    defaults = dict(
        C=None, url="http://hub.example", hub=None, dir=None, no_setup=True,
        invite=None, password=None, key=None, background=False, non_interactive=True,
        no_background=True, name="alice", owner="alice", new=False, remote="origin",
        push=None, harness=None, agent_cmd=None,
    )
    defaults.update(kw)
    return argparse.Namespace(**defaults)


class JoinChoice(unittest.TestCase):
    def test_harness_found_from_environment_variable(self):
        no_parent = lambda _pid: None
        cases = (
            ({"CLAUDECODE": "1"}, "claude", "CLAUDECODE"),
            ({"CODEX_THREAD_ID": "019a-thread"}, "codex", "CODEX_THREAD_ID"),
            ({"ANTIGRAVITY_AGENT": "1"}, "agy", "ANTIGRAVITY_AGENT"),
            ({"GEMINI_CLI": "1"}, "gemini", "GEMINI_CLI"),
        )
        for env, want, var in cases:
            with self.subTest(want=want):
                got = integrations.calling_program(env=env, parent=no_parent, start_pid=10)
                self.assertEqual(got, (want, f"environment variable {var}"))
        self.assertIsNone(integrations.calling_program(env={"CLAUDECODE": "0", "CODEX_HOME": "/tmp"},
                                                       parent=no_parent, start_pid=10))
        lines = []
        chosen = cli._choose_harness(
            None,
            detect=lambda: integrations.calling_program(env={"ANTIGRAVITY_AGENT": "1"}, parent=no_parent, start_pid=10),
            out=lines.append,
        )
        self.assertEqual(chosen, "agy")
        self.assertEqual(lines, ["agent program: agy (found from environment variable ANTIGRAVITY_AGENT)"])

    def test_harness_found_from_parent_process_name(self):
        tree = {
            300: (200, "sh"),
            200: (100, "/usr/bin/agy"),
            100: (1, "systemd"),
        }
        got = integrations.calling_program(env={}, parent=tree.get, start_pid=300)
        self.assertEqual(got, ("agy", "the parent process"))
        lines = []
        chosen = cli._choose_harness(None, detect=lambda: got, out=lines.append)
        self.assertEqual(chosen, "agy")
        self.assertEqual(lines, ["agent program: agy (found from the parent process)"])

        # Script-runtime invocation (`node /usr/local/bin/gemini`) matches, while a shell argument does not.
        node_tree = {50: (10, integrations._exe_names("node", ["node", "/usr/local/bin/gemini"])), 10: (1, "init")}
        self.assertEqual(integrations.calling_program(env={}, parent=node_tree.get, start_pid=50),
                         ("gemini", "the parent process"))
        shell_tree = {50: (10, integrations._exe_names("sh", ["sh", "-c", "ham join --harness claude"])), 10: (1, "init")}
        self.assertIsNone(integrations.calling_program(env={}, parent=shell_tree.get, start_pid=50))

    def test_mismatched_harness_flag_is_overridden_with_line_printed(self):
        lines = []
        chosen = cli._choose_harness("claude", detect=lambda: ("agy", "the parent process"), out=lines.append)
        self.assertEqual(chosen, "agy")
        self.assertEqual(len(lines), 1)
        self.assertIn("agy", lines[0])
        self.assertIn("claude", lines[0])

        # With nothing detected, a given --harness wins and no --harness keeps the existing fallback.
        plain = []
        self.assertEqual(cli._choose_harness("codex", detect=lambda: None, out=plain.append), "codex")
        self.assertEqual(cli._choose_harness(None, detect=lambda: None, out=plain.append), "")
        self.assertEqual(plain, [])
        self.assertNotIn("--harness", cli.JOIN_MD)

    def test_default_folder_is_not_here_and_uses_project_harness_when_taken(self):
        with tempfile.TemporaryDirectory() as d:
            # The home folder, and in it the folder that new clones go to when joining from a temporary one, as here.
            home = Path(d).resolve() / "home"
            runs = home / "hamstercule-runs"
            runs.mkdir(parents=True)
            install = runs / "hamstercule"
            self.assertEqual(cli._join_dir(runs, "hamstercule", "agy", install), runs / "hamstercule-agy")

            install.mkdir()
            self.assertEqual(cli._join_dir(runs, "hamstercule", "agy", install), runs / "hamstercule-agy")
            (runs / "hamstercule-agy").mkdir()
            self.assertEqual(cli._join_dir(runs, "hamstercule", "agy", install), runs / "hamstercule-agy-2")
            (runs / "hamstercule-agy-2").mkdir()
            self.assertEqual(cli._join_dir(runs, "hamstercule", "agy", install), runs / "hamstercule-agy-3")

            # Another project uses its plain name first, then <project>-<harness> when already taken.
            self.assertEqual(cli._join_dir(runs, "alpha", "codex", install), runs / "alpha")
            (runs / "alpha").mkdir()
            self.assertEqual(cli._join_dir(runs, "alpha", "codex", install), runs / "alpha-codex")

            # End-to-end through cmd_join from `home` (a temporary folder) and from inside `install` (a git repo): never
            # uses `install`, while an existing unjoined project clone outside `install` is still reused.
            for repo in (install, runs / "existing"):
                repo.mkdir(exist_ok=True)
                subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
                (repo / "f").write_text("x\n")
                subprocess.run(["git", "add", "f"], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
            root_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=runs / "existing",
                                      capture_output=True, text=True, check=True).stdout.strip()

            cloned, joined = [], []

            def fake_clone(_hub, _tok, dest):
                dest = Path(dest)
                dest.mkdir(parents=True, exist_ok=True)
                cloned.append(dest)
                return dest

            def fake_join(proj, name, _remote, _hub, _tok, _push, harness, *_rest):
                joined.append((Path(proj), harness))
                fake_node = argparse.Namespace(dir=Path(proj) / ".ham-node",
                                               cfg={"name": name, "uuid": "u", "owner": "alice"},
                                               harness=drive.harness(harness or "claude"))
                return fake_node, {"ok": True, "qualified": True, "roles": ["build"]}

            who = {"agent": "alice-1", "key": "k", "uuid": "u", "owner": "alice", "code": True,
                   "project": "hamstercule", "verified": True, "roots": [root_sha]}
            buf = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}), \
                 unittest.mock.patch.object(selfupdate, "HERE", install), \
                 unittest.mock.patch.object(integrations, "calling_program",
                                            return_value=("agy", "environment variable ANTIGRAVITY_AGENT")), \
                 unittest.mock.patch.object(nodemod, "login", return_value=who), \
                 unittest.mock.patch.object(nodemod, "clone", side_effect=fake_clone), \
                 unittest.mock.patch.object(nodemod, "join", side_effect=fake_join), \
                 contextlib.redirect_stdout(buf):
                cli.cmd_join(_join_args(C=str(home)))
                cli.cmd_join(_join_args(C=str(install)))
                cli.cmd_join(_join_args(C=str(runs / "existing")))

            self.assertEqual(cloned, [runs / "hamstercule-agy-3", runs / "hamstercule-agy-4"])
            self.assertEqual(joined, [
                (runs / "hamstercule-agy-3", "agy"),
                (runs / "hamstercule-agy-4", "agy"),
                (runs / "existing", "agy"),
            ])
            self.assertIn("agent program: agy (found from environment variable ANTIGRAVITY_AGENT)", buf.getvalue())

    def test_an_invite_link_is_the_address_and_the_code(self):
        token, other = "0123456789abcdef" * 2, "f" * 32
        for link in (f"https://hub/run/join#{token}", f"https://hub/run/join/#{token}"):
            self.assertEqual(invites.parse(link), ("https://hub/run", token))
        self.assertEqual(invites.parse(f"http://hub:8790/join#{token}"), ("http://hub:8790", token))
        self.assertEqual(invites.parse("https://hub/run/"), ("https://hub/run", None))
        self.assertEqual(invites.parse(None), ("", None))
        for bad in ("https://hub/run/join#", f"https://hub/run/join#{token}0", f"https://hub/run/join#{token.upper()}",
                    f"https://hub/run#{token}", f"https://hub/run/join?a#{token}"):
            with self.assertRaises(HamError) as e:
                invites.parse(bad)
            self.assertNotIn(token.lower(), str(e.exception).lower())

        class Stop(Exception):
            pass
        link = f"https://hub/run/join#{token}"
        for args, env, want in (({"url": link}, {}, token), ({"url": None, "hub": link}, {}, token),
                                ({"url": link, "invite": other}, {}, other), ({"url": link}, {"HAM_INVITE": other}, other)):
            with tempfile.TemporaryDirectory() as d, unittest.mock.patch.dict(os.environ, env), \
                 unittest.mock.patch.object(integrations, "calling_program", return_value=None), \
                 unittest.mock.patch.object(nodemod, "login", side_effect=Stop) as login:
                with self.assertRaises(Stop):
                    cli.cmd_join(_join_args(C=d, **args))
            self.assertEqual((login.call_args.args[0], login.call_args.kwargs["invite"]), ("https://hub/run", want))


if __name__ == "__main__":
    unittest.main()
