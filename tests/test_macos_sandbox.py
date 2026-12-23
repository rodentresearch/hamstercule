"""macOS's sandbox (drive.seatbelt), tried on any machine: the platform is stood in for, and what an agent could do is
worked out from the rules it would get. `OnAMac` has Seatbelt itself hold them."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

MINE = drive.harness(cmd="probe {prompt}")          # a program with no directories of its own
TOKEN = re.compile(r'''[\s']+|(\()|(\))|#"([^"]*)"|("(?:[^"\\]|\\.)*")|([^\s()"'#]+)''')


def parsed(text) -> list:
    """The rules of a profile as nested lists, each regex (#"...") compiled. What is no profile is an error."""
    stack, at = [[]], 0
    while at < len(text):
        m = TOKEN.match(text, at)
        at = m.end()
        if m.lastindex == 1:
            stack.append([])
        elif m.lastindex == 2:
            done = stack.pop()
            stack[-1].append(done)
        elif m.lastindex:
            stack[-1].append({3: re.compile, 4: json.loads, 5: str}[m.lastindex](m[m.lastindex]))
    rules, = stack
    return rules


class Rules:
    """What a profile lets a process do. The last rule that matches decides. One for a single operation
    (file-write-unlink) also holds against a later one for its whole family (file-write*): a profile has to come to the
    same with that and without."""

    def __init__(self, text):
        first, *rules = parsed(text)
        assert first == ["version", "1"], first
        self.rules = [r[2] if r[0] == "if" else r for r in rules]           # (if (defined? 'operation) (rule))

    def allows(self, op, path=None, **about) -> bool:
        hits = []
        for verdict, *rest in self.rules:
            ops = [w for w in rest if w in (op, "default") or str(w).endswith("*") and op.startswith(w[:-1])]
            filters = [f for f in rest if isinstance(f, list)]
            if ops and (not filters or any(self.fits(f, str(path or ""), about) for f in filters)):
                hits.append((op in ops, verdict))
        last = hits[-1][1]
        assert last == ([v for alone, v in hits if alone] or [last])[-1], f"{op} {path}: by the order of rules only"
        return last == "allow"

    def fits(self, f, path, about) -> bool:
        kind, *args = f
        if kind == "require-all":
            return all(self.fits(a, path, about) for a in args)
        if kind in ("target", "extension", "signal-number", "global-name"):
            return about.get(kind.replace("-", "_")) == args[0]
        if kind == "sysctl-name-prefix":
            return about["sysctl_name"].startswith(args[0])
        if kind == "remote":                        # (remote unix-socket (subpath "..."))
            return self.fits(args[1], path, about)
        if kind in ("regex", "path-regex"):
            return bool(args[0].search(path))
        return path == args[0] or {"literal": False, "prefix": path.startswith(args[0]),
                                   "subpath": path.startswith(args[0] + "/")}[kind]

    def writes(self, path) -> bool:
        says, = {self.allows(f"file-write-{x}", path) for x in ("create", "data", "unlink")}
        return says

    def moves(self, path) -> bool:
        return self.allows("file-write-unlink", path)

    def reads(self, path) -> bool:
        says, = {self.allows(f"file-read-{x}", path) for x in ("data", "metadata")}
        return says

    def connects(self, path) -> bool:
        return self.allows("network-outbound", path)


class Mac(unittest.TestCase):
    """A member's home directory, their clone, and a task's worktree in it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.proj = self.home / "proj"
        self.node = self.proj / ".ham-node"
        self.wt, self.var = self.node / "wt/T1.do", self.node / "var"
        for d in (self.wt, self.var, self.node / "host"):
            d.mkdir(parents=True)
        (self.wt / ".git").write_text("gitdir: elsewhere\n")
        # No variable that leads to a directory of whoever runs this: a sandbox makes what is missing there.
        named = {a[1:] for h in drive.HARNESSES.values() for spec in h.state + h.read for a in spec.split("|")}
        env = {k: v for k, v in os.environ.items() if k not in named | {"HAM_CONFIG_DIR"}}
        for patch in (mock.patch.object(sys, "platform", "darwin"),
                      mock.patch.dict(os.environ, {**env, "HOME": str(self.home)}, clear=True),
                      mock.patch.object(drive, "_probed", [drive.Probe("Seatbelt")])):
            patch.start()
            self.addCleanup(patch.stop)

    def rules(self, *a, h=MINE, **kw) -> Rules:
        cmd = drive.sandbox(*a, h=h, **kw)
        self.assertEqual(cmd[:2], ["/usr/bin/sandbox-exec", "-p"])
        return Rules(cmd[2])

    def check(self, says, yes=(), no=()):
        for path, want in [*((p, True) for p in yes), *((p, False) for p in no)]:
            with self.subTest(says.__name__, path=str(path)):
                self.assertIs(says(path), want)

    def test_the_probe_tries_an_agents_rules_once(self):
        drive._probed.clear()
        with mock.patch.object(drive.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(drive.probe_sandbox().level, "Seatbelt")
            self.assertIs(drive.need_sandbox(), drive.probe_sandbox())
        run.assert_called_once()
        cmd = run.call_args.args[0]
        self.assertEqual((cmd[:2], cmd[3:]), (["/usr/bin/sandbox-exec", "-p"], ["/usr/bin/true"]))
        self.check(Rules(cmd[2]).writes, yes=["/private/tmp/x"], no=["/Users/ada/x"])
        self.assertEqual([p.name for p in self.home.iterdir()], ["proj"])       # it left nothing of its own

    def test_no_sandbox_is_told_in_macos_terms(self):
        nested = "sandbox-exec: sandbox_apply: Operation not permitted"
        for ran, why in (({"return_value": mock.Mock(returncode=71, stderr=f"\n{nested}\n")}, nested),
                         ({"return_value": mock.Mock(returncode=65, stderr="")}, "exit 65"),
                         ({"side_effect": FileNotFoundError(2, "No such file", drive.SEATBELT)}, "No such file"),
                         ({"side_effect": subprocess.TimeoutExpired([drive.SEATBELT, "-p", "(version 1)"], 20)},
                          "it did not finish in 20 s")):
            drive._probed.clear()
            with self.subTest(why), mock.patch.object(drive.subprocess, "run", **ran):
                with self.assertRaises(HamError) as e:
                    drive.sandbox(self.wt)
                self.assertRegex(str(e.exception), f"/usr/bin/sandbox-exec cannot make a sandbox here: .*{why}.*"
                                                   "part of macOS.*--no-sandbox")
                self.assertNotRegex(str(e.exception), r"bubblewrap|sudo|AppArmor|namespace|\(version 1\)")

    def test_the_guidance_is_the_systems_own(self):
        show = ("import importlib, sys\nfrom hamstercule import drive\nsys.platform = sys.argv[1]\n"
                "print(importlib.reload(drive).HOW_TO_SANDBOX)")
        for system, has, lacks in (("darwin", "sandbox-exec is a part of macOS", "bubblewrap|sudo|AppArmor"),
                                   ("linux", "apt install bubblewrap.*dnf.*pacman.*AppArmor", "macOS|Seatbelt"),
                                   ("freebsd14", "need Linux, with bubblewrap, or macOS", "sudo|AppArmor")):
            with self.subTest(system):
                said = subprocess.run([sys.executable, "-c", show, system], cwd=HERE.parent, capture_output=True,
                                      text=True, check=True).stdout
                self.assertRegex(said, f"{has}.*--no-sandbox")
                self.assertNotRegex(said, lacks)

    def test_a_claude_agent_writes_its_worktree_and_what_its_program_needs(self):
        state = self.home / ".claude"
        other, script = state / "projects/-other/s.jsonl", state / "mine/run.sh"
        for f in (other, script):
            f.parent.mkdir(parents=True)
            f.write_text("")
        own = state / "projects" / re.sub("[^A-Za-z0-9]", "-", str(self.wt))
        p = self.rules(self.wt, [self.proj], [self.var], [self.wt / ".git"], h=drive.harness("claude"))
        keychains, user = self.home / "Library/Keychains", Path("/private/var/folders/ab/cd")
        self.check(p.writes, yes=[
            self.wt / "src/new.py", self.var / "out.json", state / "history.jsonl", own / "s.jsonl",
            self.home / ".claude.json", self.home / ".claude.json.lock", self.home / ".claude.lock",
            keychains / "login.keychain-db", "/private/tmp/node-compile-cache/x", user / "T/x", "/dev/null",
        ], no=[
            self.home / ".zshrc", self.home / "Library/LaunchAgents/x.plist", keychains / "work.keychain-db",
            self.proj / "README.md", self.proj / ".git/hooks/pre-commit", self.wt / ".git", other, script,
            state / "settings.json", state / "plugins/x/run", state / "commands/new.md", own / "memory/MEMORY.md",
            "/private/etc/hosts", "/private/var/tmp/_bazel_me/x", "/Applications/x", "/dev/ttys001",
            user / "C/x", user / "C/mds/mdsObject.db",
            # what its member's programs find there and run
            *(user / "T" / x for x in (
                "xcrun_db", "XCRUN_DB-1", "bunx-501-x@latest/x", "node-compile-cache/v24/x", "v8-compile-cache-501/x",
                "tsx-501/x", "Jest_dx/x", "jiti/x", "metro-cache/x", "playwright-transform-cache-501/x")),
        ])
        lock = user / "C/mds/mds.lock"              # without it no keychain opens, and its login is in one
        self.assertTrue(p.allows("file-write-data", lock))
        self.check(p.moves, no=[lock])
        self.assertTrue((state / "commands").is_dir())      # missing, it could be made as COMMANDS
        # What is closed is not opened by moving a directory it is in, and no link is left in the place of a root.
        self.check(p.moves, yes=[self.wt / "src"], no=[self.wt, self.var, state, own, script.parent])
        self.assertFalse(p.allows("file-write-create", self.wt))        # nor once the node has removed it

    def test_every_program_writes_its_own_directory_and_none_of_its_guarded_names(self):
        for name, h in drive.HARNESSES.items():
            p = self.rules(self.wt, h=h)
            for state in (s for spec in h.state for s in drive.expand(spec)):
                with self.subTest(name):
                    self.check(p.writes, yes=[state / "new/x", state / "configs"],
                               no=[q for g in h.guarded for q in (state / g, state / g / "x")])
                    # One that is not there could be made in other letters, and be found by its own name.
                    missing = [g for g in h.guarded if not (state / g).exists()]
                    self.check(p.writes, no=[state / q / "x" for g in missing
                                             for q in (g.upper(), g.replace("fi", "\N{LATIN SMALL LIGATURE FI}"))])

    def test_a_directory_name_too_long_to_know_leaves_every_memory_and_script_closed(self):
        base = self.home / ".claude/projects"
        (base / "-other/memory").mkdir(parents=True)
        (base / "-other/run.sh").write_text("")
        p = self.rules(self.home / ("d" * 200), h=drive.harness("claude"))
        self.check(p.writes, yes=[base / "-hashed/s.jsonl"], no=[base / "-other/memory/x", base / "-other/run.sh"])

    def test_antigravity_writes_its_helper_and_no_other_program(self):
        cli = self.home / ".gemini/antigravity-cli"
        p = self.rules(self.wt, h=drive.harness("agy"))
        self.check(p.writes, yes=[cli / "bin/agentapi", cli / "bin/agentapi.new", cli / "brain/x"],
                   no=[cli / "bin/other", cli / "settings.json", cli / "skills/x/SKILL.md"])
        self.check(p.moves, no=[cli, cli / "bin"])

    def test_keys_are_closed_behind_a_link_too_and_opened_only_from_inside(self):
        kept = self.home / "dotfiles/ssh"
        kept.mkdir(parents=True)
        (self.home / ".ssh").symlink_to(kept)
        os.environ["HAM_CONFIG_DIR"] = str(self.home / "ham")
        given = self.home / ".kube/dev/config"
        p = self.rules(self.wt, [self.home, given])         # a grant of the home directory opens none of them
        self.check(p.reads, yes=[given, self.home / ".gitconfig", self.home / "dotfiles/vimrc", "/usr/bin/git"],
                   no=[self.home / x for x in (
                       ".ssh/id", "dotfiles/ssh/id", ".aws/credentials", ".gnupg/x", ".kube/config", ".kube/dev/x",
                       ".config/gh/hosts.yml", ".config/hamstercule/github-app.pem", "ham/github-app.pem")])
        self.check(p.writes, no=[given])
        for d in (given.parent, given.parent.parent):       # on the way to it: passed through, and not listed
            self.assertTrue(p.allows("file-read-metadata", d))
            self.assertFalse(p.allows("file-read-data", d))
        for d in (self.home / ".aws/credentials", self.home / ".config", self.home, self.home.parent):
            self.assertFalse(p.allows("file-clone", d))     # a clone of a directory has all it holds
        self.assertTrue(p.allows("file-clone", self.proj))

    def test_nothing_outside_is_made_to_act_for_it(self):
        p = self.rules(self.wt, [self.proj], [self.var])
        temp = Path("/private/var/folders/ab/cd/T")
        known = [Path("/private/tmp/tmux-501/s"), Path("/private/tmp/com.apple.launchd.x/Listeners"),
                 temp / "emacs501/server", temp / "vscode-ipc-1.sock"]
        self.check(p.connects, yes=[None, self.wt / "s", self.var / "s", "/private/tmp/s", temp / "tmp.x/s",
                                    "/private/var/run/mDNSResponder"],                          # None: not a file's
                   no=[self.home / ".docker/run/docker.sock", "/private/var/run/docker.sock", "/private/var/tmp/s",
                       temp / "x.sock", *known])
        self.check(p.writes, no=known)
        self.check(p.moves, no=[known[0].parent, known[2].parent])
        for op in ("appleevent-send", "job-creation", "lsopen", "file-mount", "file-link", "signal"):
            with self.subTest(op):
                self.assertFalse(p.allows(op, self.wt))
        for service in ("com.apple.xpc.smd", "com.apple.pasteboard.1"):     # login items, and the clipboard
            self.assertFalse(p.allows("mach-lookup", global_name=service))
        self.assertTrue(p.allows("mach-lookup", global_name="com.apple.SecurityServer"))
        for tool in ("/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open",
                     "/Library/Developer/CommandLineTools/usr/libexec/git-core/git-credential-osxkeychain"):
            self.assertFalse(p.allows("process-exec", tool))
        # what another process was started with: closed in both ways there are to ask
        self.assertFalse(p.allows("sysctl-read", sysctl_name="kern.procargs2.42"))
        self.assertTrue(p.allows("sysctl-read", sysctl_name="hw.ncpu"))
        for op in ("process-info-pidinfo", "mach-priv-task-port", "mach-task-read"):       # nor its memory
            self.assertFalse(p.allows(op))
            self.assertTrue(p.allows(op, target="same-sandbox"))
        for op in ("file-read-data", "file-write-data"):    # a terminal: only one it opened itself
            self.assertFalse(p.allows(op, "/dev/ttys001"))
            self.assertTrue(p.allows(op, "/dev/ttys001", extension="com.apple.sandbox.pty"))
        self.assertTrue(p.allows("signal", target="same-sandbox"))
        self.assertTrue(p.allows("signal", signal_number="0"))
        self.assertTrue(p.allows("process-exec", "/bin/sh"))

    def test_what_listens_in_a_temporary_directory_already_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as s:
            tmp = Path(tmp).resolve()
            (tmp / "app/1").mkdir(parents=True)
            (tmp / "app/file").write_text("")
            s.bind(str(tmp / "app/1/s"))
            self.assertEqual(drive.listening([tmp]), [str(tmp / "app/1/s")])
            with mock.patch.object(drive.tempfile, "gettempdir", return_value=str(tmp)):
                self.check(self.rules(self.wt).connects, no=[tmp / "app/1/s"])
        there = Path("/private/tmp/app/1/s")
        with mock.patch.object(drive, "listening", return_value=[str(there), str(self.wt / "s")]):
            p = self.rules(self.wt)
        self.check(p.connects, yes=[there.parent / "other", self.wt / "s"], no=[there])
        self.check(p.writes, yes=[there.parent / "other", self.wt / "s"], no=[there])
        self.check(p.moves, no=[there.parent, there.parent.parent])

    def test_no_rule_is_too_long_for_seatbelt(self):
        state = self.home / ".claude"
        found = [state / f"{i}-{'n' * 200}.sh" for i in range(100)]
        with mock.patch.object(drive, "scripts_in", return_value=[state / ("d/" * 600), *found]):
            cmd = drive.sandbox(self.wt, h=drive.harness("claude"))
        self.assertLess(max(map(len, cmd[2].splitlines())), 16000)
        self.assertNotIn("d/" * 500, cmd[2])        # longer than a path that macOS opens
        self.check(Rules(cmd[2]).writes, no=[found[0], found[-1]])

    def test_a_clone_in_tmp_is_read_and_what_the_node_keeps_there_is_not_written(self):
        clone, temp = Path("/private/tmp/work/clone"), Path("/private/var/folders/ab/cd/T")
        with mock.patch.object(drive.tempfile, "gettempdir", return_value=str(temp)):
            p = self.rules(clone / ".ham-node/wt/T1.do", [clone], [temp / "ham-copy-1"])
        self.check(p.writes, yes=[clone / ".ham-node/wt/T1.do/x", temp / "ham-copy-1/s", temp / "x", "/private/tmp/x"],
                   no=[clone / "x", clone.parent / "x", temp / "ham-code-1.bundle"])
        self.check(p.connects, yes=[temp / "ham-copy-1/s"])
        self.check(p.moves, no=[clone.parent, clone, clone / ".ham-node/wt/T1.do"])

    def test_a_path_is_quoted_and_a_link_to_it_followed(self):
        odd, link = self.home / 'a "b" \\c', self.home / "link"
        odd.mkdir()
        link.symlink_to(odd)
        self.check(self.rules(link).writes, yes=[odd / "x"], no=[self.home / "x", link])

    def test_a_network_that_cannot_be_watched_or_closed_is_refused(self):
        with self.assertRaisesRegex(HamError, "Seatbelt cannot make a network namespace here: macOS has no"):
            drive.sandbox(self.wt, closed=True)
        with self.assertRaisesRegex(HamError, "does not run on macOS: use `--egress off`"):
            drive.egress_mode({"egress": {"mode": "log"}})
        self.assertIsNone(drive.egress_mode({"read": []}))

    def test_what_an_agent_started_ends_with_it_in_a_session_of_its_own_too(self):
        a, b, c, other = range(5_000_000, 5_000_004)            # no process has such a number
        with mock.patch.object(drive.subprocess, "run", return_value=mock.Mock(
                stdout=f"  PID  PPID\n{a} 1\n{b} {a}\n{c} {b}\n{other} 1\n")), \
                mock.patch.object(drive.os, "kill") as kill:
            drive.end_tree(a)
        self.assertEqual({call.args[0] for call in kill.call_args_list}, {a, b, c})

    def test_the_start_up_check_ends_and_names_a_sandbox_in_the_sandbox(self):
        h, late = drive.harness("claude"), subprocess.TimeoutExpired("x", 1)
        said = "sandbox-exec: sandbox_apply: Operation not permitted"
        ok, why = drive.probe_commands(h, [sys.executable, "-c", f"print({said!r})"], [], where=self.home)
        self.assertRegex(str((ok, why)), "False.*sandbox_apply.*starts no sandbox inside another: turn off the one")
        with mock.patch.object(drive.subprocess, "Popen") as run:       # something it left still holds its output
            run.return_value.configure_mock(pid=5_000_000, returncode=-9, **{"communicate.side_effect": [late, late]})
            self.assertEqual(drive.probe_commands(h, ["x"], [], where=self.home, timeout=1),
                             (False, "it did not finish in 1 s, and said nothing"))

    def test_a_task_runs_in_it_from_start_to_end(self):
        tool, agent = self.home / "sandbox-exec", self.home / "agent"
        tool.write_text('#!/bin/sh\nprintf %s "$2" > "$HOME/rules"\nshift 2\nexec "$@"\n')      # notes them, runs it
        agent.write_text('#!/bin/sh\npwd\necho "$npm_config_cache"\necho "$GIT_CONFIG_GLOBAL"\necho "$TMPDIR"\n')
        for f in (tool, agent):
            f.chmod(0o755)
        ws = SimpleNamespace(root=self.wt, p=lambda *a: self.wt.joinpath(".hamstercule", *a),
                             cfg={"drive": {"task_timeout": 20}, "board": {"copies": 0}})
        drive._probed.clear()
        with mock.patch.object(drive, "SEATBELT", str(tool)):
            done = drive.run_task(ws, {"id": "T1.do", "attempt": 1, "prompt": "x"}, logs=self.home / "logs",
                                  h=drive.harness(cmd=[str(agent), "{prompt}"]),
                                  box={"read": [self.proj], "write": [self.var], "host": self.node / "host"})
        cache = self.node / "host/caches/T1.do"
        self.assertEqual(done.log.read_text().splitlines(),
                         [str(self.wt), f"{cache}/npm", f"{cache}/gitconfig", "/tmp"], done)
        self.check(Rules((self.home / "rules").read_text()).writes,
                   yes=[self.wt / "x", self.var / "x", cache / "npm/x"],
                   no=[self.wt / ".git", self.proj / "x", self.node / "host/x", self.home / "x"])


TRY = """import ctypes, socket, sys
what, *args = sys.argv[1:]
libc, size = ctypes.CDLL(None), ctypes.c_size_t(1 << 20)
if what == "clone":
    sys.exit(libc.clonefile(*(a.encode() for a in args), 0))
if what == "connect":
    sys.exit(socket.socket(socket.AF_UNIX).connect(args[0]))
key = (ctypes.c_int * 3)(1, 49, int(args[0]))       # KERN_PROCARGS2: what a process was started with
sys.exit(libc.sysctl(key, 3, ctypes.create_string_buffer(1 << 20), ctypes.byref(size), None, 0))
"""


@unittest.skipUnless(sys.platform == "darwin" and drive.probe_sandbox().level, "needs macOS, outside any other sandbox")
class OnAMac(unittest.TestCase):
    def test_seatbelt_holds_the_rules(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir="/tmp") as shared, \
                mock.patch.dict(os.environ, {"HOME": tmp}), \
                socket.socket(socket.AF_UNIX) as own, socket.socket(socket.AF_UNIX) as other:
            home = Path(tmp).resolve()
            wt = home / "wt"
            for f in (wt / "pinned", home / "notes", home / "plain/x", home / ".ssh/id", home / ".config/gh/hosts.yml"):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("mine\n")
            for listener, path in ((own, wt / "s"), (other, Path(shared) / "s")):
                listener.bind(str(path))
                listener.listen()
            (wt / "try.py").write_text(TRY)
            pre, py = drive.sandbox(wt, pins=[wt / "pinned"], h=MINE), f'"{sys.executable}" try.py'
            for command, works in (("echo x > inside && mv inside moved", True), ("cat ../notes", True),
                                   ('f=$(mktemp) && echo x > "$f" && rm "$f"', True), ("sleep 9 & kill $!", True),
                                   ("echo x > ../outside", False), ("echo x > pinned", False), ("mv pinned x", False),
                                   ("echo x > /private/var/tmp/$$", False),
                                   ('mkdir "$(getconf DARWIN_USER_TEMP_DIR)node-compile-cache-$$"', False),
                                   ("mv ../wt ../x", False), ("ln ../notes x", False), ("cat ../.ssh/id", False),
                                   ("ls ../.ssh", False), (f"kill -WINCH {os.getpid()}", False),
                                   (f"{py} clone ../plain a", True), (f"{py} clone ../.config b", False),
                                   (f"{py} connect s", True), (f"{py} connect {shared}/s", False),
                                   (f"mv {shared}/s x", False), (f"{py} started $$", True),
                                   (f"{py} started {os.getpid()}", False), ("/bin/launchctl version", False)):
                with self.subTest(command):
                    p = subprocess.run([*pre, "/bin/sh", "-c", command], cwd=wt, capture_output=True, text=True)
                    self.assertEqual(p.returncode == 0, works, p.stdout + p.stderr)
            ask = ["/usr/bin/security", "find-generic-password", "-s", "ham-no-such-login"]
            out, inside = (subprocess.run([*a, *ask], capture_output=True, text=True) for a in ((), pre))
            self.assertEqual((inside.returncode, inside.stderr), (out.returncode, out.stderr))      # keychains open


if __name__ == "__main__":
    unittest.main()
