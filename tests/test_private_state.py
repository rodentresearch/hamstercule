"""`ham hub mirror code-only`: a mirror gets the landed code and the run's mark, and the notes, reports and board stay on
the hub. On local bare repositories and the stand-in GitHub of test_platform.py; no network."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from hamstercule import actions, adopt, board, cli, hubs, invites, messages  # noqa: E402
from hamstercule import hub as hubmod  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
import fake_agent  # noqa: E402
import test_platform  # noqa: E402  (as modules: a test class imported by name would run here again)
import test_team  # noqa: E402
from test_board import MUL  # noqa: E402
from test_team import project, sh  # noqa: E402

MAIN, MARK, STATE = board.MAIN, hubmod.MARK, hubmod.STATE


def objects(bare) -> list:
    """(type, content) of every object in a repository, whether a ref leads to it or not."""
    out = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=bare, capture_output=True,
                         check=True).stdout
    got, i = [], 0
    while i < len(out):
        j = out.index(b"\n", i)
        _, kind, size = out[i:j].decode().split()
        got.append((kind, out[j + 1:j + 1 + int(size)]))
        i = j + 2 + int(size)
    return got


def found(bare, words) -> dict:
    """{word: the kinds of object it is in}, for the words that are there."""
    objs = objects(bare)
    hits = {w: {kind for kind, data in objs if w.encode() in data} for w in words}
    return {w: kinds for w, kinds in hits.items() if kinds}


def refs(bare) -> dict:
    return dict(ln.split() for ln in sh(bare, "for-each-ref", "--format=%(refname) %(objectname)").splitlines())


class Leaks(test_platform.Platform):
    """A run played by scripted agents, with a word of its own in each kind of content; then every object searched."""
    BOARD = ("MKBODY", "MKNOTE", "MKREPORT", "MKFILE", "MKLESSON", "MKLIB", "MKOWNER", "MKBAD")
    ROUNDS = ("MKDRAFT", "MKLIB", "MKOWNER")
    NAMES = ("mktitle", "alice")            # these may be in commit messages

    def play(self, app, private, rounds=False):
        real = fake_agent.act

        def act(sidecar, sc=None):
            real(sidecar, sc)
            task, root = json.loads(Path(sidecar).read_text()), Path(sidecar).resolve().parents[2]
            for kind, name in task["outputs"].items():
                p = root / name
                word = "MKREPORT" if kind == "report" else "MKDRAFT" if task["role"] == "prover" and p.suffix == ".md" else ""
                if word and p.exists():
                    p.write_text(f"{p.read_text()}\n{word}\n")
        if app:
            self.app()
        t = self.team(mirror=False, **({"new": test_team.Team, "rounds": 1} if rounds else {}))
        root, hub = t.hub.root, t.hub
        if not app:
            sh(root, "remote", "set-url", "github", str(self.gh.bare))
        with hub.ws.lock():                 # a run with a private --remote: set by hand before there is a mirror
            team = hub.team()
            team["members"]["alice"]["owner"] = "MKOWNER"
            if private:
                team["mirror_code_only"] = True
            hub.save_team(team)
        hubmod.set_mirror(root, "github", out=lambda *a: None)
        self.assertEqual(bool(hub.team().get("github_app")), app)
        t.nodes["alice"].share("idea", "MKLIB", summary="MKLIB summary")
        with unittest.mock.patch.object(fake_agent, "act", act):
            if rounds:
                t.play({"code": {"R001.P1": {"lib.py": "# MKGOOD\n"}}})
            else:
                good, bad = (t.post(f"mktitle {x}", body="MKBODY", check="tests") for x in ("good", "bad"))
                asked = t.post("mktitle question", body="MKBODY", kind="research")
                with hub.ws.lock():
                    messages.append(hub.ws, good, "human", "note", "MKNOTE", 1)
                lesson = {"title": "MKLESSON", "sentence": "MKLESSON", "content": "MKLESSON", "pitfall": False}
                t.go({"worker": {good: {"append": {"calc.py": MUL + "\n# MKGOOD\n"}, "files": {"x.txt": "MKFILE"},
                                        "lessons": [lesson]}, bad: {"write": {"BROKEN": "MKBAD"}}}},
                     until=lambda st: st["items"][good]["state"] == st["items"][asked]["state"] == "completed" and
                     st["items"][bad]["attempt"] > 1)
        hub.push()
        hub.track_upstream()
        hub.push()
        self.assertEqual((hub.push_error, hub.mirror_error), ("", ""))
        return t

    def private(self, app, rounds):
        t = self.play(app, True, rounds)
        self.assertEqual({r for r in refs(self.gh.bare) if r != "refs/heads/main"}, {MAIN, MARK})
        self.assertEqual(refs(self.gh.bare)[MAIN], sh(t.hub.root, "rev-parse", MAIN))
        words = self.ROUNDS if rounds else self.BOARD
        self.assertEqual(found(self.gh.bare, words), {})
        self.assertLessEqual(set().union(*found(self.gh.bare, self.NAMES).values()), {"commit"})
        self.assertEqual(set(found(t.hub.root, words)), set(words))         # they were written, and the search finds them
        if not rounds:
            self.assertIn("MKGOOD", found(self.gh.bare, ["MKGOOD"]))        # the landed code is there
        return t

    def public(self, app, rounds):
        self.play(app, False, rounds)
        words = set(self.ROUNDS if rounds else self.BOARD) - ({"MKBAD"} if app else set())      # the App: landed work only
        self.assertEqual(set(found(self.gh.bare, words)), words)
        self.assertIn(STATE, refs(self.gh.bare))
        self.assertNotIn(MARK, refs(self.gh.bare))

    def test_board_with_the_app(self):
        self.private(True, False)
        body = self.gh.pulls[0]["body"]
        self.assertIn("Each commit names its task", body)
        self.assertNotRegex(body, "ham/tasks|Ham-Agent")

    def test_board_with_a_login(self):
        self.private(False, False)

    def test_rounds_with_the_app(self):
        self.private(True, True)

    def test_rounds_with_a_login(self):
        self.private(False, True)

    def test_the_search_finds_the_words_with_the_setting_off_board_app(self):
        self.public(True, False)

    def test_the_search_finds_the_words_with_the_setting_off_board_login(self):
        self.public(False, False)

    def test_the_search_finds_the_words_with_the_setting_off_rounds_app(self):
        self.public(True, True)

    def test_the_search_finds_the_words_with_the_setting_off_rounds_login(self):
        self.public(False, True)


class Mirrors(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)

    def hub(self, name, remote=None):
        (self.tmp / name).mkdir()
        ws, _ = project(self.tmp / name, rounds=1)
        return hubmod.init(ws.root, remote=remote)

    def bare(self, name):
        sh(self.tmp, "init", "-q", "--bare", str(self.tmp / name))
        return self.tmp / name

    def mirror(self, h, *targets) -> str:
        said = []
        for target in targets:
            hubmod.set_mirror(h.root, str(target), out=said.append)
        return "\n".join(said)

    def land(self, h, name="landed"):
        """Work lands and the board changes; then the serving hub publishes."""
        main = sh(h.root, "rev-parse", MAIN)
        sh(h.root, "update-ref", MAIN, sh(h.root, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", name))
        h.ws.write_text(h.ws.p("board", f"{name}.md"), f"SECRET {name}\n")
        h.ws.event("x")
        h.publish()
        return sh(h.root, "rev-parse", MAIN)

    def test_a_second_hub_is_refused_in_every_pairing_of_modes(self):
        a, b = self.hub("a"), self.hub("b")
        for i, (first, second) in enumerate(((x, y) for x in (True, False) for y in (True, False))):
            with self.subTest(first=first, second=second):
                g = self.bare(f"g{i}.git")
                for h, private in ((a, first), (b, second)):
                    team = h.team()
                    team.pop("mirror", None)
                    h.save_team({**team, "mirror_code_only": private})
                self.mirror(a, g)
                before, sign = refs(g), MARK if first else "ham/state"
                with self.assertRaisesRegex(HamError, rf"already has a Hamstercule run.* {sign} (?s:.)*--delete {sign}"):
                    self.mirror(b, g)
                team = b.team()                                     # and one that is set to publish there anyway
                b.save_team({**team, "mirror": str(g)})
                b.pushed = None
                b.push()
                self.assertRegex(b.mirror_error, f"another run is mirrored there: its {sign} ")
                self.assertEqual(refs(g), before)
                main = self.land(a, f"more{i}")
                self.assertEqual((a.mirror_error, refs(g)[MAIN]), ("", main))

    def test_ham_main_alone_is_no_run_and_both_signs_are_named(self):
        a, g = self.hub("a"), self.bare("g.git")
        sh(a.root, "push", "-q", str(g), f"{MAIN}:{MAIN}")
        hubmod.mirror_free(a.root, str(g))
        sh(a.root, "push", "-q", str(g), f"{MAIN}:{MARK}", f"{MAIN}:{STATE}")
        with self.assertRaisesRegex(HamError, "--delete ham/state refs/ham/run ham/main`"):
            hubmod.mirror_free(a.root, str(g))

    def test_a_mark_taken_over_during_the_push_stops_it(self):
        a, g = self.hub("a"), self.bare("g.git")
        self.mirror(a, "code-only", g)
        main, theirs = refs(g)[MAIN], sh(a.root, "commit-tree", f"{MARK}^{{tree}}", "-m", "another run's")
        sh(a.root, "push", "-q", str(g), f"{theirs}:refs/heads/tmp")
        relay = self.tmp / "relay"          # git has told the pusher what is there; before its commands arrive, it moves
        relay.write_text(f'''#!{sys.executable}
import os, subprocess, sys
p = subprocess.Popen(["git", "receive-pack", sys.argv[-1]], stdin=subprocess.PIPE)
got = os.read(0, 65536)
subprocess.run(["git", "update-ref", "{MARK}", "{theirs}"], cwd=sys.argv[-1], check=True)
while got:
    p.stdin.write(got)
    got = os.read(0, 65536)
p.stdin.close()
sys.exit(p.wait())
''')
        relay.chmod(0o755)
        sh(a.root, "config", "remote.github.receivepack", str(relay))
        self.land(a)
        self.assertIn("push -q --atomic failed", a.mirror_error)
        self.assertEqual((refs(g)[MAIN], refs(g)[MARK]), (main, theirs))
        sh(a.root, "config", "--unset", "remote.github.receivepack")
        a.push()
        self.assertIn("another run is mirrored there", a.mirror_error)

    def test_the_mark_says_nothing_and_grows_only_with_a_push_that_gets_there(self):
        a, g = self.hub("a"), self.bare("g.git")
        self.mirror(a, "code-only", g)
        first = refs(g)[MARK]
        self.assertRegex(sh(g, "log", "-1", "--format=%an <%ae>|%B", MARK),
                         r"^ham <ham@localhost>\|Hamstercule: a run publishes here \([0-9a-f]{32}\)$")
        self.assertEqual(sh(g, "ls-tree", "-r", MARK), "")
        a.ws.event("the board alone")
        a.publish()
        self.assertEqual((a.mirror_error, refs(g)[MARK]), ("", first))
        g.rename(self.tmp / "away")
        self.land(a, "one")
        self.assertTrue(a.mirror_error)
        (self.tmp / "away").rename(g)
        sh(g, "config", "receive.maxInputSize", "1")                # there, and refusing
        for name in ("two", "three"):
            self.land(a, name)
            self.assertIn("push -q --atomic failed", a.mirror_error)
        sh(g, "config", "--unset", "receive.maxInputSize")
        a.push()
        self.assertEqual((a.mirror_error, sh(g, "rev-list", "--count", MARK)), ("", "2"))
        main, theirs = refs(g)[MAIN], sh(a.root, "commit-tree", f"{MARK}^{{tree}}", "-m", "another run's")
        sh(a.root, "push", "-q", "-f", str(g), f"{theirs}:{MARK}")
        with unittest.mock.patch.object(hubmod, "mirror_state", return_value=(0, "", "")):      # another run's, not seen
            self.land(a, "four")
        self.assertIn("moved while this hub was pushing", a.mirror_error)
        self.assertEqual(refs(g)[MAIN], main)

    def test_turned_on_over_a_public_state(self):
        a, g = self.hub("a"), self.bare("g.git")
        main = sh(a.root, "rev-parse", MAIN)
        for ref in ("refs/ham/kept/T001-a", "refs/ham/kept/T002-$(id)", "refs/ham/kept/T003-c", "refs/ham/kept/T004-d",
                    "refs/heads/ham/try/T001.1"):
            sh(a.root, "update-ref", ref, main)
        said = self.mirror(a, g)
        self.assertIn("ham/state", said)
        self.assertIn("`ham hub mirror code-only` publishes only the code", said)
        sh(g, "update-ref", "refs/heads/ham/checks", main)
        before = refs(g)
        said = self.mirror(a, "code-only")
        self.assertEqual({**refs(g), MARK: None}, {**before, MARK: None})   # nothing deleted, nothing moved
        self.assertIn("4 branches under ham/tasks/", said)
        self.assertIn("its hash", said)
        self.assertIn(".hamstercule/: this setting cannot hide", said)      # this project committed its workspace
        self.assertIn("must be restarted", said)
        self.assertNotIn("Checks run on GitHub", said)
        landed = self.land(a)
        self.assertEqual({r: s for r, s in refs(g).items() if r != MARK}, {**before, MAIN: landed})
        self.assertEqual(found(g, ["SECRET"]), {})
        line = next(ln.strip() for ln in said.splitlines() if ln.strip().startswith("git push"))
        old = sorted(r.removeprefix("refs/heads/") for r in before if r not in (MAIN, "refs/heads/ham/checks"))
        self.assertEqual(shlex.split(line), ["git", "push", "github", "--delete", *old])
        subprocess.run(["sh", "-c", line], cwd=a.root, check=True, capture_output=True)
        self.assertEqual(set(refs(g)), {MAIN, MARK, "refs/heads/ham/checks"})
        landed = self.land(a, "after")
        self.assertEqual((a.mirror_error, refs(g)[MAIN]), ("", landed))
        self.assertIn("Nothing else of the run was public", self.mirror(a, "code-only"))

    def test_off_and_another_repository_keep_the_setting_and_everything_ends_it(self):
        a, one, two = self.hub("a"), self.bare("one.git"), self.bare("two.git")
        self.assertIn("this run has no mirror now", self.mirror(a, "code-only"))
        self.assertIn("the landed code alone", self.mirror(a, one))
        self.assertIn("The code-only setting stays", self.mirror(a, "off"))
        self.land(a, "while-private")
        for _ in range(2):                                          # the same repository again is this run's own
            said = self.mirror(a, two)
            self.assertNotIn("ham/state", said)
            self.assertEqual(set(refs(two)), {MAIN, MARK})
        self.mirror(a, one)
        self.assertEqual(set(refs(one)), {MAIN, MARK})
        self.assertEqual(found(one, ["SECRET"]) | found(two, ["SECRET"]), {})
        said = self.mirror(a, "everything")
        self.assertIn("also while it was private, is now public", said)
        self.assertNotIn("mirror_code_only", a.team())
        self.assertIn("SECRET while-private", sh(one, "show", "ham/state:.hamstercule/board/while-private.md"))
        self.assertIn("ham/state", self.mirror(a, one))             # again its own, with ham/state and a mark there
        a.save_team({**a.team(), "check_on": "github"})
        self.assertIn("Checks run on GitHub", self.mirror(a, "code-only"))
        self.assertEqual(a.team()["mirror_code_only"], True)

    def test_where_the_runs_own_remote_carries_the_notes_it_is_refused(self):
        a = self.hub("a", remote="origin")
        root, remote, other = a.root, self.tmp / "a" / "remote.git", self.bare("other.git")
        now = lambda: (a.ws.p("team.json").read_text(), refs(remote), (root / ".git" / "config").read_text())  # noqa: E731

        def refused(target, why):
            before = now()
            with self.assertRaisesRegex(HamError, why):
                self.mirror(a, target)
            self.assertEqual(now(), before)
        refused("code-only", 'has no mirror(?s:.)*"mirror_code_only": true')
        sh(root, "remote", "add", "again", f"file://{remote}")
        a.save_team({**a.team(), "mirror": "again"})
        refused("code-only", "are one repository")
        a.save_team({k: v for k, v in a.team().items() if k != "mirror"} | {"mirror_code_only": True})
        for target in ("origin", "again", remote, "../remote.git", str(remote)[:-4]):
            refused(target, "this run's own remote")
        self.mirror(a, other)                                       # another repository may have the code alone
        self.assertEqual(set(refs(other)), {MAIN, MARK})
        self.mirror(a, "code-only")

    def test_one_github_repository_in_its_several_spellings(self):
        a = self.hub("a")
        sh(a.root, "remote", "add", "gh", "git@github.com:Acme/App.git")
        for other in ("acme/app", "https://github.com/acme/app", "https://me:x@github.com/acme/app.git/",
                      "ssh://git@ssh.github.com:443/acme/app.git"):
            self.assertTrue(hubmod.same_repository(a.root, "gh", other), other)
        for other in ("acme/app2", "https://gitlab.com/acme/app", "origin"):
            self.assertFalse(hubmod.same_repository(a.root, "gh", other), other)

    def test_turned_on_during_a_slow_push_and_a_mark_moved_by_the_same_run(self):
        a, g = self.hub("a"), self.bare("g.git")
        real, raced = hubmod.git, []

        def slow(cwd, *args, **kw):
            if args[0] == "push":
                a.save_team({**a.team(), "mirror_code_only": True})
            return real(cwd, *args, **kw)
        sh(a.root, "remote", "add", "github", str(g))
        a.save_team({**a.team(), "mirror": "github"})
        with unittest.mock.patch.object(hubmod, "git", slow):
            self.land(a)
        self.assertEqual((a.mirror_error, set(refs(g))), ("", {MAIN, MARK}))
        main = sh(a.root, "rev-parse", MAIN)
        landed = sh(a.root, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "next")
        sh(a.root, "update-ref", MAIN, landed)

        def token(n, real=hubmod.secrets.token_hex):                # the serving hub is a moment ahead of the command
            if not raced:
                raced.append(1)
                hubmod.Hub(a.root).push()
            return real(n)
        with unittest.mock.patch.object(hubmod.secrets, "token_hex", token):
            self.mirror(a, "code-only")
        self.assertEqual((raced, refs(g)[MAIN], sh(g, "rev-list", "--count", MARK)), ([1], landed, "2"))

    def test_a_mirror_that_does_not_show_the_mark_is_said(self):
        a, g = self.hub("a"), self.bare("g.git")
        self.mirror(a, g)
        sh(g, "config", "uploadpack.hideRefs", "refs/ham")
        with self.assertRaisesRegex(HamError, "does not list the run's mark"):
            self.mirror(a, "code-only")
        self.assertTrue(a.team()["mirror_code_only"])


class FirstPush(unittest.TestCase):
    """`--code-only` on `ham hub init` and `ham hub new`: nothing private goes out, from the very first push on."""
    WORDS = ("MKBEFORE", "MKAFTER")

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        for p in (unittest.mock.patch.object(hubs, "tailnet_name", return_value=None),
                  unittest.mock.patch.dict("os.environ", {"HOME": str(self.tmp)})):
            p.start()
            self.addCleanup(p.stop)

    def project(self, name):
        (self.tmp / name).mkdir()
        ws, bare = project(self.tmp / name, rounds=1)
        self.note(ws, "MKBEFORE")
        return ws.root, bare

    def plain(self, name):
        """A repository no run was ever set up in, as `ham hub new` takes it."""
        root, bare = self.tmp / name, self.tmp / f"{name}.git"
        root.mkdir()
        sh(root, "init", "-q")
        (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        sh(root, "add", "-A")
        sh(root, "commit", "-qm", "project")
        sh(self.tmp, "clone", "-q", "--bare", str(root), str(bare))
        return bare

    def note(self, ws, word):
        for f in (("board", "N.md"), ("library", "N.md"), ("final", "N.md")):
            ws.write_text(ws.p(*f), f"{word} {f[0]}\n")

    def ham(self, *args) -> tuple:
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                code = cli.main([str(a) for a in args])
            except SystemExit as e:
                code = e.code
        return int(code or 0), said.getvalue()

    def init(self, root, *args):
        return self.ham("-C", root, "hub", "init", *args)

    def new(self, bare, *args):
        real = adopt.adopt

        def adopted(dest, **kw):
            real(dest, **kw)
            self.note(hubmod.Workspace(dest), "MKBEFORE")
        with unittest.mock.patch.object(adopt, "adopt", adopted):
            return self.ham("hub", "new", bare, "--root", self.tmp / "runs", "--run-name", "r", "--no-service", "--no-publish",
                            *args)

    def later(self, root):
        h = hubmod.Hub(root)
        self.note(h.ws, "MKAFTER")
        h.publish()
        self.assertEqual((h.push_error, h.mirror_error), ("", ""))
        self.assertEqual(set(found(root, self.WORDS)), set(self.WORDS))     # written, and the search finds them

    def code_alone(self, root, bare):
        self.later(root)
        self.assertEqual(found(bare, self.WORDS), {})
        self.assertEqual(set(refs(bare)), {"refs/heads/main", MAIN, MARK})

    def finish(self, root, said) -> list:
        """Run the lines printed under `finish it in <root>:`, as the owner would."""
        lines = [ln.strip() for ln in said.split(f"finish it in {root}:\n")[1].splitlines() if ln.startswith("  ham ")]
        for ln in lines:
            self.assertEqual(self.ham("-C", root, *shlex.split(ln)[1:])[0], 0)
        return lines

    def test_nothing_private_goes_out_and_without_the_flag_it_does(self):
        run = self.tmp / "runs" / "r"
        root, bare = self.project("a")
        code, said = self.init(root, "--code-only")
        self.assertEqual(code, 0, said)
        self.assertIn("publishes the landed code alone to origin", said)
        self.assertIn("next: ham hub password", said)
        self.assertIn("task titles and node names", said)
        self.assertNotIn("A hub that was started before", said)
        self.code_alone(root, bare)
        bare = self.plain("b")
        code, said = self.new(bare, "--code-only")
        self.assertEqual(code, 0, said)
        self.code_alone(run, bare)
        run.rename(self.tmp / "runs" / "first")
        root, bare = self.project("c")
        self.assertEqual(self.init(root)[0], 0)
        self.later(root)
        self.assertEqual(set(found(bare, self.WORDS)), set(self.WORDS))
        bare = self.plain("d")
        self.assertEqual(self.new(bare)[0], 0)
        self.later(run)
        self.assertEqual(set(found(bare, self.WORDS)), set(self.WORDS))

    def test_a_refused_first_push_keeps_the_run_and_the_printed_line_finishes_it(self):
        for name in ("init", "new"):
            with self.subTest(name):
                root, bare = self.project(name) if name == "init" else (self.tmp / "runs" / "r", self.plain(name))
                hook = bare / "hooks" / "pre-receive"
                hook.parent.mkdir(exist_ok=True)
                hook.write_text("#!/bin/sh\nexit 1\n")
                hook.chmod(0o755)
                code, said = self.init(root, "--code-only") if name == "init" else self.new(bare, "--code-only")
                self.assertEqual(code, 1, said)
                self.assertIn("WARNING: ", said)
                self.assertIs(hubmod.Hub(root).team()["mirror_code_only"], True)
                self.assertEqual(set(refs(bare)), {"refs/heads/main"})
                hook.unlink()
                self.assertEqual(self.finish(root, said), ["ham hub mirror origin"])
                self.code_alone(root, bare)

    def test_a_setting_that_could_not_be_saved_is_in_the_lines_that_finish_it(self):
        root, bare = self.project("a")
        with unittest.mock.patch.object(hubmod, "code_only", side_effect=HamError("no")):
            code, said = self.init(root, "--code-only")
        self.assertEqual(code, 1, said)
        self.assertEqual(self.finish(root, said), ["ham hub mirror code-only", "ham hub mirror origin"])
        self.code_alone(root, bare)

    def refused(self, root, bare, why, *args):
        before = refs(bare)
        code, said = self.init(root, *args)
        self.assertNotEqual(code, 0, said)
        self.assertRegex(said, why)
        self.assertFalse((root / ".hamstercule" / "team.json").exists())
        self.assertEqual(refs(bare), before)

    def test_what_is_refused_leaves_nothing_behind(self):
        root, bare = self.project("a")
        self.refused(root, bare, "nodes read its notes", "--code-only", "--remote", "origin")
        self.refused(root, bare, "check other out first", "--code-only", "--base", "other")
        self.refused(root, bare, "no remote of that name", "--code-only", "--mirror", "orgin")
        self.refused(root, bare, "no remote of that name", "--mirror", "orgin")
        for args, why in ((("--remote", "origin"), "nodes read its notes"), (("--base", "other"), "check other out first")):
            code, said = self.new(bare, "--code-only", *args)
            self.assertNotEqual(code, 0)
            self.assertRegex(said, why)
        code, said = self.ham("-C", root, "hub", "mirror", "origin", "--code-only")
        self.assertNotEqual(code, 0)
        self.assertIn("`ham hub mirror code-only`", said)
        sh(root, "push", "-q", "origin", "main:ham/state")
        self.refused(root, bare, "already has a Hamstercule run", "--code-only")
        before = refs(bare)
        code, said = self.new(bare, "--code-only")
        self.assertNotEqual(code, 0)
        self.assertIn("already has a Hamstercule run", said)
        self.assertFalse((self.tmp / "runs" / "r").exists())
        self.assertEqual(refs(bare), before)

    def test_unpublished_history_with_the_workspace_is_refused(self):
        def commit(root, *args):
            sh(root, *args)
            sh(root, "commit", "-qm", "x")
        for name in ("straight", "side", "ham/main", "ham/champion"):
            with self.subTest(name):
                root, bare = self.project(name.replace("/", "-"))
                start = sh(root, "rev-parse", "HEAD")
                if name == "side":
                    sh(root, "checkout", "-q", "-b", "side")
                commit(root, "add", "-f", ".hamstercule/board/N.md")
                if name == "side":
                    commit(root, "rm", "-q", "--cached", ".hamstercule/board/N.md")
                    sh(root, "checkout", "-q", "main")
                    sh(root, "commit", "-q", "--allow-empty", "-m", "y")
                    sh(root, "merge", "-q", "--no-ff", "-m", "merge", "side")
                    self.assertEqual(sh(root, "log", "--format=%h", "origin/main..", "--", ".hamstercule"), "")     # hidden
                elif name != "straight":                            # kept from before, and not in what is checked out
                    sh(root, "update-ref", f"refs/heads/{name}", "HEAD")
                    sh(root, "reset", "-q", "--soft", start)
                self.refused(root, bare, r"is not on origin yet(?s:.)*git fetch origin(?s:.)*--no-mirror", "--code-only")
                self.assertEqual(found(bare, self.WORDS), {})
                if name == "straight":                              # pushed already: nothing more to hide
                    sh(root, "push", "-q", "origin", "main")
                    self.assertEqual(self.init(root, "--code-only")[0], 0)

    def test_with_no_mirror_the_setting_waits_for_one(self):
        for name in ("flag", "no-origin"):
            with self.subTest(name):
                root, bare = self.project(name)
                if name == "no-origin":
                    sh(root, "remote", "remove", "origin")
                code, said = self.init(root, "--code-only", *(["--no-mirror"] if name == "flag" else []))
                self.assertEqual(code, 0, said)
                self.assertIn("(`ham hub mirror <repo>`) gets the landed code alone", said)
                self.assertEqual(set(refs(bare)), {"refs/heads/main"})
                if name == "no-origin":
                    sh(root, "remote", "add", "origin", str(bare))
                self.assertEqual(self.ham("-C", root, "hub", "mirror", "origin")[0], 0)
                self.code_alone(root, bare)

    def test_a_workspace_with_a_team_is_refused_with_the_lines(self):
        root, bare = self.project("a")
        h = hubmod.init(root)                                       # as after a run killed half way
        code, said = self.init(root, "--code-only")
        self.assertNotEqual(code, 0)
        self.assertIn("already has a team", said)
        self.assertIn("  ham hub mirror code-only\n  ham hub mirror origin", said)
        self.assertEqual(set(refs(bare)), {"refs/heads/main"})
        h.save_team({**h.team(), "mirror": "origin"})
        code, said = self.init(root, "--code-only")
        self.assertIn("  ham hub mirror code-only", said)
        self.assertNotIn("ham hub mirror origin", said)


class Decide(unittest.TestCase):
    def test_a_score_not_known_keeps_a_run_with_rounds_where_it_is(self):
        parts = {k: {"state": "works"} for k in ("run", "score", "together", "log", "push")}
        self.assertEqual(actions.decide(parts, True), ("", []))
        parts["score"] = {"state": "not known"}
        why, notes = actions.decide(parts, True)
        self.assertRegex(why, "not known whether a score comes back whole.*run it again")
        self.assertEqual(notes, [])
        why, notes = actions.decide(parts, False)
        self.assertEqual(why, "")
        self.assertIn(actions.TITLES["score"], notes[0])


class Documents(unittest.TestCase):
    """The commands the documents give for links, code-only and the owner's live steps are ones the CLI takes."""
    PHRASES = ("code-only", "mirror everything", "hub link", "ham join '<link>'")
    FILL = {"link": "https://hub.example.ts.net:9443/r/join#" + "0a" * 16, "owner/repo": "o/r", "N": "5", "D": "7"}

    def commands(self, text) -> list:
        """Each `ham ...` in fenced blocks and in `code` spans, a span over a line break too, as it is written."""
        fence = re.compile(r"^ *```.*?\n(.*?)^ *```", re.M | re.S)
        lines = [ln for block in fence.findall(text) for ln in block.splitlines()]
        for part in re.split(r"\n\s*\n", fence.sub("\n\n", text)):        # an odd backtick upsets its paragraph alone
            lines += [" ".join(s.split()) for s in re.findall(r"`([^`]+)`", part)]
        return [ln.strip() for ln in lines if re.match(r"\s*(?:[A-Z_]+=\S+ )*ham [a-z-]", ln)]

    def parse(self, command):
        class Parsed(Exception):
            pass
        real = argparse.ArgumentParser.parse_args

        def only(parser, args=None, namespace=None):
            raise Parsed(real(parser, args, namespace))
        words = shlex.split(re.sub(r"<([^<>]+)>", lambda m: self.FILL.get(m[1], "x"), command), comments=True)
        end = next((i for i, w in enumerate(words) if w in ("|", "&&", ";")), len(words))
        said = io.StringIO()
        with unittest.mock.patch.object(argparse.ArgumentParser, "parse_args", only), \
                contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                cli.main(words[words.index("ham") + 1:end])
            except Parsed as e:
                return e.args[0]
            except SystemExit:              # --help ends this way too, with 0
                if "--help" in words[:end] and "error:" not in said.getvalue():
                    return None
        self.fail(f"`{command}` does not parse: {said.getvalue()[-300:]}")

    def test_the_commands_parse(self):
        texts = {f: (HERE.parent / f).read_text() for f in ("README.md", "INFO.md", "ONBOARDING.md", "PLATFORM.md")}
        steps = re.search(r"^## The owner's live steps\n(.*?)(?=^## )", texts["INFO.md"], re.M | re.S)
        self.assertTrue(steps, "INFO.md has no section \"The owner's live steps\"")
        checklist = self.commands(steps[1])
        self.assertGreater(len(checklist), 10)
        found = {f: [c for c in self.commands(t) if any(p in c for p in self.PHRASES)] for f, t in texts.items()}
        for f, phrases in (("README.md", self.PHRASES[:1] + self.PHRASES[2:]), ("INFO.md", self.PHRASES),
                           ("ONBOARDING.md", self.PHRASES[2:])):
            for phrase in phrases:
                self.assertTrue(any(phrase in c for c in found[f]), f"{f} shows no command with {phrase}")
        for c in checklist + [c for got in found.values() for c in got]:
            with self.subTest(c):
                args = self.parse(c)
                if getattr(args, "action", None) == "mirror":       # argparse takes any word here
                    self.assertRegex(args.name or "", r"^(code-only|everything|off|origin|[\w.-]+/[\w.-]+)$")
                if "<link>" in c and "ham join" in c:
                    self.assertTrue(invites.parse(args.url)[1])


if __name__ == "__main__":
    unittest.main()
