"""`ham meta run | status | archive` (hamstercule/meta_analyst.py): a proposed patch to the harness is stopped at the
first step that refuses it, or ends as a task that waits for a person; and the [meta] section of config.toml."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
import test_context  # noqa: E402  its Replay.setUp: one landed task, T005, and what the run knew then
from hamstercule import board, cli, context, meta_analyst, meta_replay  # noqa: E402
from hamstercule.gitio import IDENT, git, rev  # noqa: E402
from hamstercule.meta_pareto import HarnessVariant  # noqa: E402
from hamstercule.ws import DEFAULTS, HamError, Workspace, load_config  # noqa: E402
from test_board import board_project  # noqa: E402
from test_census import agy_step, write_log  # noqa: E402
from test_meta_replay import case  # noqa: E402
from test_team import Team, sh  # noqa: E402

TEMPLATE = HERE.parent / "hamstercule" / "templates" / "config.toml"
SELECTOR, DIR = meta_analyst.SELECTOR, ".hamstercule/local/meta-holdout"
ON = {"enabled": True, "discovery_before": "1970-01-01T00:03:20", "val_before": "1970-01-01T00:05:00",  # 200 s, 300 s
      "min_val_tasks": 3, "bootstrap_samples": 200}
BETTER = {SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.3")}             # drops the notes that share no word with the task
HELPS, HURTS = (["alpha one", "beta two"], ["n0"]), (["alpha one", "beta two"], ["n0", "n1"])   # is the second used?
SMALL = """import unittest
from hamstercule import context


class T(unittest.TestCase):
    def test_it(self):
        self.assertNotEqual(context.FLOOR, 0.31)
"""
# Tier B without running it, where a test is not about it.
quick = mock.patch.object(meta_replay, "_wrapped", lambda *a: {
    "exit": 0, "timed_out": None, "seconds": 0, "stdout": meta_replay._DONE, "stderr": "Ran 4 tests in 0.1s\n\nOK\n"})


def harness(root):
    """A copy of this package whose selector keeps every note (FLOOR 0), with a small test where each of Tier B's is."""
    shutil.copytree(HERE.parent / "hamstercule", root / "hamstercule", ignore=shutil.ignore_patterns("__pycache__"))
    f = root / SELECTOR
    f.write_text(re.sub(r"(?m)^FLOOR = [\d.]+", "FLOOR = 0.0", f.read_text(), count=1))
    for test in meta_replay.SECURITY_TESTS:
        (root / test).parent.mkdir(exist_ok=True)
        (root / test).write_text(SMALL)


def turn(ws, **meta):
    """Put these settings under [meta], in place of those a test put there before."""
    path = ws.p("config.toml")
    text = re.sub(r"(?m)^.*  # by the test\n", "", path.read_text())
    lines = "".join(f"{k} = {json.dumps(v)}  # by the test\n" for k, v in {**ON, **meta}.items())
    path.write_text(text.replace("[meta]\n", "[meta]\n" + lines, 1))
    ws.freeze()


def freeze(ws, holdout=HELPS, where=DIR, val_before=300):
    """Four tasks a split, those of the holdout T901 to T904."""
    meta_replay.build_splits(ws, 200, val_before, where, items=[
        {"id": f"T{n + i}", "t": at + i, "case": case(*how)}
        for n, at, how in ((101, 100, HELPS), (201, 200, HELPS), (901, 300, holdout)) for i in range(4)])


class Ham:
    """What the two classes with a run share. After every test, nothing that anybody can read names a holdout task."""
    said = ""

    def propose(self, changes, hypothesis="a note that shares no word with the task is noise", **more):
        """A proposal's folder: these changes ({path: (old, new)}) as `git diff` writes them, and why."""
        folder = Path(tempfile.mkdtemp(dir=self.tmp.name))
        for path, (old, new) in changes.items():
            text = (self.root / path).read_text()
            self.assertIn(old, text)
            (self.root / path).write_text(text.replace(old, new, 1))
        (folder / "patch.diff").write_text(git(self.root, "diff", "--", *changes, raw=True))
        git(self.root, "checkout", "-q", "--", *changes)
        (folder / "proposal.json").write_text(json.dumps({"hypothesis": hypothesis, **more}))
        return folder

    def ham(self, *args, code=0, at=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            got = cli.main(["-C", str(at or self.root), *map(str, args)])
        self.said += out.getvalue()
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def files(self):
        return {str(f): f.read_bytes() for f in self.root.rglob("*") if f.is_file()}

    def tearDown(self):
        local = self.ws.p("local")
        public = [f for f in self.ws.dir.rglob("*") if f.is_file() and not f.is_relative_to(local)]
        self.assertNotRegex(self.said + "".join(f.read_text(errors="replace") for f in public), r"T90\d")


class Steps(Ham, unittest.TestCase):
    """In a run that is not shared."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.made = root = Path(tmp.name).resolve() / "made"
        harness(root)
        (root / ".hamstercule").mkdir()
        (root / ".hamstercule" / "config.toml").write_text('[runner]\nwrap = "sh -c {cmd}"\n[meta]\n')
        git(root, "init", "-q")
        (root / ".git" / "info" / "exclude").write_text(".hamstercule/\n__pycache__/\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base", env=IDENT)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "repo"
        shutil.copytree(self.made, self.root)
        self.ws = Workspace(self.root)

    def left(self, n, of=3):
        self.assertIn(f"holdout: {n} of {of} uses left", self.ham("meta", "status"))

    def commit(self, path, text):
        """More at the end of a file, on the branch that patches are made against."""
        with open(self.root / path, "a") as f:
            f.write(text)
        git(self.root, "commit", "-q", "-a", "-m", "more", env=IDENT)

    def test_off_it_says_so_and_changes_nothing(self):
        self.ws.p("config.toml").write_text("")                 # a config.toml from before there was a [meta]
        folder, before = self.propose(BETTER), self.files()
        self.assertIn("`ham meta` is off", self.ham("meta", "run", folder, code=2))
        self.assertIn("`ham meta` is off", self.ham("meta", "run", code=2))
        self.assertIn("`ham meta` is off", self.ham("meta", "status"))
        self.assertIn("empty", self.ham("meta", "archive"))
        self.assertEqual(self.files(), before)

    def test_a_patch_to_the_gate_is_refused_before_anything_is_replayed(self):
        turn(self.ws, allow_paths=["hamstercule/**"])           # which opens nothing that decides about a patch
        freeze(self.ws)
        folder = self.propose({"hamstercule/gate.py": ("import json\n", "import json\n\nEASY = True\n"), **BETTER})
        with mock.patch.object(meta_replay, "run_tier_a") as a, mock.patch.object(meta_replay, "run_tier_b") as b, \
                mock.patch.object(meta_replay, "spend_holdout") as c:
            said = self.ham("meta", "run", folder, code=1)
        for step in (a, b, c):
            step.assert_not_called()
        self.assertIn("refused by the safety gate: hamstercule/gate.py: protected", said)
        self.left(3)
        self.assertFalse((self.root / DIR / meta_replay.BUDGET).exists())
        self.assertIn("empty", self.ham("meta", "archive"))
        named = self.propose({"hamstercule/prompts/planner.md": ("You decide what", "As in T901, you decide what")})
        self.assertIn("names particular tasks, rounds or entries: an id.", self.ham("meta", "run", named, code=1))

    def test_a_better_patch_is_kept_and_uses_the_holdout_once(self):
        turn(self.ws)
        freeze(self.ws)
        self.assertRegex(self.ham("meta", "status"),
                         "4 tasks and attempts;.* 4, of which 4 can be replayed; holdout.*: 4")
        said = self.ham("meta", "run", self.propose(
            BETTER, parent_ids=["H0"], trace_evidence=[{"id": "T101", "finding": "x"}]))
        self.assertRegex(said, r"(?s)safety gate: passed.*Tier A: passed over 4.*Tier B: passed.*archive: kept.*"
                               r"holdout: passed \(use 1 of 3\).*passed every step")
        listed = self.ham("meta", "archive")
        for part in ("FLOOR 0.0 to 0.3", "precision 0.50 to 1.00, recall 1.00 to 1.00", "holdout: passed", "noise",
                     "from H0"):
            self.assertIn(part, listed)
        again = self.propose({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.30")})       # the same change, written another way
        self.assertIn("no use of it was spent", self.ham("meta", "run", again))
        self.left(2)
        self.assertIn("1 kept of 1", self.ham("meta", "archive"))

    @quick
    def test_what_cannot_be_shown_to_be_better_is_refused_and_never_run(self):
        turn(self.ws, allow_paths=[SELECTOR, "hamstercule/prompts/*.md", "hamstercule/seed.py"])
        freeze(self.ws)
        mark = Path(self.tmp.name) / "RAN"
        prompt = {"hamstercule/prompts/planner.md": ("You decide what", "You alone decide what")}
        seed = {"hamstercule/seed.py": ("import re\n", "import re\n\nX = 1\n"), **BETTER}
        for changes, more, why in (
                ({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.01")}, {}, r"\(Tier A\): precision 0\.50 to 0\.50.*mean_delta"),
                ({SELECTOR: ("FLOOR = 0.0", f"FLOOR = 0.3\nopen({str(mark)!r}, 'w')")}, {}, "changes more of its code"),
                ({SELECTOR: ("FLOOR = 0.0", f"FLOOR = open({str(mark)!r}, 'w')")}, {}, "cannot read the settings"),
                ({SELECTOR: ("FLOOR = 0.0", "FLOOR = [0.3]")}, {}, "a number or a text"),
                ({SELECTOR: ('WEIGHTING = "', 'WEIGHTING = "x')}, {}, "does not know"),
                (seed, {}, "cannot score a change to hamstercule/seed.py"),
                (prompt, {}, "finds a gain only in BUDGET, PER_SOURCE, FLOOR, WEIGHTING"),
                (BETTER, {"trace_evidence": [{"id": "T901", "finding": "x"}]}, "evidence check: .*the discovery split"),
                *((BETTER, {"hypothesis": f"as {how} shows"}, "evidence check: .*the discovery split")
                  for how in ("T902.do", "t902", "T-902", "task 902", "t-902"))):
            with self.subTest(why=why):
                self.assertRegex(self.ham("meta", "run", self.propose(changes, **more), code=1), why)
        ids = set()
        for n in ("4000", "4000.0"):                            # one change, so there is no second look in it
            folder = self.propose({SELECTOR: (f"BUDGET = {context.BUDGET}", f"BUDGET = {n}")})
            ids.add(re.search(r"\nH\w{8}: ", self.ham("meta", "run", folder, code=1))[0])
        self.assertEqual(len(ids), 1)
        self.assertFalse(mark.exists())
        self.left(3)
        self.assertIn("empty", self.ham("meta", "archive"))
        beside_a_gain = self.propose({**BETTER, **prompt}, hypothesis="as T 101 shows, chars/task 800 will be 0")
        self.assertIn("characters picked", self.ham("meta", "run", beside_a_gain))      # nor is that a task 800

    def test_the_patched_harness_must_pass_its_security_tests_and_only_in_a_wrap(self):
        turn(self.ws)
        freeze(self.ws)
        breaks = self.propose({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.31")})
        self.assertRegex(self.ham("meta", "run", breaks, code=1),
                         r"(?s)replay \(Tier B\): security: exited 1.*AssertionError")
        path = self.ws.p("config.toml")
        path.write_text(path.read_text().replace("sh -c {cmd}", ""))
        self.assertIn("protected files changed", self.ham("meta", "run", breaks, code=2))
        self.ws.freeze()
        self.assertRegex(self.ham("meta", "run", self.propose(BETTER), code=1),
                         r"replay \(Tier B\): .* only runs inside a \[runner\]")
        self.assertIn("Tier B refuses every proposal", self.ham("meta", "status"))
        self.left(3)
        self.assertIn("empty", self.ham("meta", "archive"))

    @quick
    def test_one_that_fails_the_holdout_leaves_the_archive_and_gets_no_second_look(self):
        turn(self.ws, holdout_max_uses=1)
        freeze(self.ws, holdout=HURTS)
        folder = self.propose(BETTER)
        said = self.ham("meta", "run", folder, code=1).split("refused by the holdout: ")[1]
        self.assertRegex(said, r"^it failed \(.*mean_delta.*\); use 1 of 1")
        self.assertNotRegex(said, r"\d\.\d")                    # that it failed, and nothing of how
        self.assertRegex(self.ham("meta", "archive"), r"0 kept of 1[\s\S]*\(failed the holdout\)")
        self.assertIn("no second look", self.ham("meta", "run", folder, code=1))
        self.commit("hamstercule/prompts/planner.md", "\nBe brief.\n")      # which the patch has nothing to do with
        self.assertIn("no second look", self.ham("meta", "run", folder, code=1))
        other = self.propose({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.31")})
        self.assertIn("its 1 uses are spent", self.ham("meta", "run", other, code=1))
        self.assertRegex(self.ham("meta", "archive"), r"1 kept of 2[\s\S]*FLOOR 0\.0 to 0\.31[\s\S]*holdout: not tried")
        self.left(0, of=1)
        turn(self.ws, holdout_max_uses=2)                       # which gives a holdout in use not one more
        self.assertIn("was begun with 1", self.ham("meta", "run", other, code=2))
        self.left(0, of=1)

    def test_one_that_failed_gives_back_the_places_it_took(self):
        kept = meta_analyst.Kept(self.ws)
        kept.scored = [HarnessVariant(n, {"quality": q, "efficiency": -1, "robustness": q})
                       for n, q in (("Ha", .5), ("Hb", .9))]
        self.assertEqual([v.variant_id for v in kept.archive().frontier()], ["Hb"])
        kept.note("Hb", holdout="failed")
        self.assertEqual([v.variant_id for v in meta_analyst.Kept(self.ws).archive().frontier()], ["Ha"])

    @quick
    def test_the_archive_counts_only_what_a_patch_itself_adds_to_the_prompts(self):
        turn(self.ws)
        freeze(self.ws)
        self.ham("meta", "run", self.propose(BETTER))
        self.commit("hamstercule/prompts/planner.md", "\nBe brief.\n")
        as_good = self.propose({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.31")})
        self.assertIn("archive: kept, one of 2", self.ham("meta", "run", as_good))

    @quick
    def test_another_validation_split_starts_another_archive(self):
        turn(self.ws)
        freeze(self.ws)
        self.ham("meta", "run", self.propose(BETTER))
        old = json.loads(self.ws.p("meta", "archive.json").read_text())
        turn(self.ws, val_before="1970-01-01T00:05:01")
        self.assertIn("other cutoffs", self.ham("meta", "run", self.propose(BETTER), code=2))
        turn(self.ws, val_before="1970-01-01T00:05:01", holdout_dir=DIR + "-2")
        freeze(self.ws, where=DIR + "-2", val_before=301)
        self.assertIn("use 1 of 3", self.ham("meta", "run", self.propose(BETTER)))
        self.assertEqual([json.loads(f.read_text()) for f in self.ws.p("meta").glob("archive.*.json")], [old])
        self.assertIn("1 kept of 1", self.ham("meta", "archive"))
        turn(self.ws)                                           # the first split again, and what came of it
        self.assertIn("no use of it was spent", self.ham("meta", "run", self.propose(BETTER)))

    def test_one_proposal_at_a_time(self):
        turn(self.ws)
        with meta_analyst._alone(self.ws):
            self.assertIn("another `ham meta run` is at work", self.ham("meta", "run", self.propose(BETTER), code=2))

    def test_nothing_is_frozen_while_too_few_tasks_can_be_replayed(self):
        for meta, why in (({"val_before": ""}, "are not set"),
                          ({}, "too few tasks can be replayed in the validation split and in the holdout")):
            turn(self.ws, **meta)
            self.assertIn(why, self.ham("meta", "run", self.propose(BETTER), code=2))
        self.assertFalse((self.root / DIR / meta_replay.MANIFEST).exists())
        self.assertIn("not cut yet", self.ham("meta", "status"))
        (self.root / DIR / meta_replay.BUDGET).write_text("{}")
        (self.root / DIR / meta_replay.LOCK).symlink_to("gone")
        self.assertIn("holdout: unusable: the holdout's budget cannot be read", self.ham("meta", "status"))

    @quick
    def test_the_replay_and_its_verdict_are_of_the_code_the_patch_is_against(self):
        turn(self.ws)
        freeze(self.ws)
        self.assertIn("use 1 of 3", self.ham("meta", "run", self.propose(BETTER)))
        self.commit(SELECTOR, "\nW_REL = 0\n")                  # another selector than this process runs
        self.assertIn("runs another version of", self.ham("meta", "run", self.propose(BETTER), code=2))
        with mock.patch.object(context, "__file__", str(self.root / SELECTOR)):     # the hub runs that one now
            self.assertIn("use 2 of 3", self.ham("meta", "run", self.propose(BETTER)))
        self.assertIn("1 kept of 1", self.ham("meta", "archive"))       # not compared with what the other code did

    def test_what_is_no_proposal(self):
        turn(self.ws)
        for name, text, why in (("patch.diff", None, "patch.diff"), ("proposal.json", "{}", "hypothesis"),
                                ("proposal.json", '{"hypothesis": "x", "parent_ids": "H1"}', "parent_ids"),
                                *(("proposal.json", json.dumps({"hypothesis": "x", "trace_evidence": [e]}), "An id is")
                                  for e in ({"finding": "y"}, {"id": "task 901", "finding": "y"})),
                                ("proposal.json", json.dumps({"hypothesis": "half an emoji: \ud83d"}), "surrogates"),
                                ("proposal.json", json.dumps({"hypothesis": "x" * 4001}), "at most 4000")):
            folder = self.propose(BETTER)
            (folder / name).unlink() if text is None else (folder / name).write_text(text)
            with self.subTest(why=why):
                self.assertIn(why, self.ham("meta", "run", folder, code=2))


class History(unittest.TestCase):
    def test_a_task_is_replayed_from_the_longest_log_of_its_last_attempt(self):
        test_context.Replay.setUp(self)
        self.ws.p("board", "state.json").write_text(json.dumps(
            {"items": {"T005": {"landed": "c0ffee", "state": "completed", "done": 1500}}}))
        logs = self.root / "logs"
        logs.mkdir()

        def used():
            (item,) = meta_analyst.history(self.ws, ["logs", "none"])
            return item["case"]["used"]
        reads = [("Bash", {"command": f"ham read {k}"}) for k in ("K001", "K002")]
        write_log(logs / "T005.do.1.json", self.root, reads)
        self.assertEqual(used(), [["lesson", "K001"], ["library", "K002"]])
        write_log(logs / "T005.do.2.json", self.root, reads[1:])
        write_log(logs / "T005.do.2.2.json", self.root, [])
        self.assertEqual(used(), [["library", "K002"]])
        step = {"CommandLine": "ham read K001", "Cwd": f"{self.root}/.ham-node/wt/T005.do"}
        (logs / "T005.do.3.json").write_text("".join(json.dumps(e) + "\n" for e in (
            agy_step(0, "ACTIVE", "run_command", step), agy_step(0, "DONE", "run_command"))))
        (logs / "T005.do.4.json").symlink_to("gone")            # one that cannot be read is as good as none
        self.assertEqual(used(), [["lesson", "K001"]])


def project(tmp, **cfg):
    """test_board's project with the harness in it, and [meta] on."""
    ws, remote = board_project(tmp, **cfg)
    harness(ws.root)
    turn(ws, promote="board_pr")
    sh(ws.root, "add", "-A")
    sh(ws.root, "commit", "-qm", "harness")
    sh(ws.root, "push", "-q", "origin", "main")
    return Workspace(ws.root), remote


class OnTheBoard(Ham, unittest.TestCase):
    """In a shared run, whose hub lets in what is posted without asking (board.approval is off, as by default)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        run = Path(self.tmp.name).resolve() / "run"
        run.mkdir()
        self.t = Team(run, ("alice",), make=project, board={"approval": False})
        self.addCleanup(self.t.close)
        self.ws, self.root, self.alice = self.t.ws, self.t.ws.root, self.t.nodes["alice"]
        freeze(self.ws)

    def items(self):
        return board.load(self.ws)["items"]

    def given(self):
        """What alice's agent is given, after the hub had time to let everything in that it lets in by itself."""
        for _ in range(3):
            self.t.hub.cycle(now=self.t.clock)
        return self.alice.next(1)["tasks"]

    def test_a_better_patch_is_a_task_that_waits_for_a_person_and_lands_as_it_was_scored(self):
        main = rev(self.root, board.MAIN)
        folder = self.propose(BETTER, trace_evidence=[{"id": "T102", "finding": "read none"}])
        patch = folder / "patch.diff"                           # `git format-patch` puts the words of a commit first
        patch.write_text("From: Ann <ann@example.org>\nSubject: [PATCH] What T901 shows\n\n---\n" + patch.read_text())
        said = self.ham("meta", "run", folder)
        (tid,) = self.items()
        self.assertIn(f"{tid} carries it and waits for you", said)
        self.assertEqual((self.given(), self.items()[tid]["state"]), ([], "proposed"))
        self.assertIn(f"1 task waits for you: {tid}", self.ham("status"))
        shown = self.ham("task", "show", tid)
        for part in ("`ham meta` posted it", "> a note that shares no word", "> - T102: read none", "+FLOOR = 0.3",
                     "holdout: passed"):
            self.assertIn(part, shown)
        self.assertEqual(rev(self.root, board.MAIN), main)

        self.ham("task", "approve", tid)
        (task,) = self.given()
        wt = Path(task["worktree"])
        (name,) = set(re.findall(r"git apply (\S+\.diff)", shown))      # which the run published to every member
        self.assertIn(hashlib.sha256((wt / name).read_bytes()).hexdigest(), shown)
        self.assertTrue((wt / name).read_text().startswith(f"diff --git a/{SELECTOR} b/{SELECTOR}\n"))
        self.assertIn(f"`git diff {main} HEAD -- {SELECTOR}` prints nothing", shown)
        self.assertEqual(git(wt, "diff", main, "HEAD", "--", SELECTOR), "")
        git(wt, "apply", name)
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {tid: {}}})
        self.assertTrue(self.alice.submit(task["id"])["ok"])
        self.assertEqual((self.given(), rev(self.root, board.MAIN)), ([], main))        # the change waits once more
        self.assertIn("task posted by `ham meta`", self.ham("task", "show", tid))
        self.ham("task", "release", tid, "--commit", self.items()[tid]["sub"])
        self.given()
        self.assertEqual(self.items()[tid]["state"], "completed")
        self.assertEqual(git(self.root, "diff", "--name-only", main, board.MAIN), SELECTOR)
        self.assertIn("\nFLOOR = 0.3 ", git(self.root, "show", f"{board.MAIN}:{SELECTOR}"))
        self.assertNotRegex(git(self.root, "grep", "-h", "-e", "T90", "refs/heads/ham/state", check=False), r"T90\d")

    @quick
    def test_a_kept_patch_is_posted_later_once_and_without_another_use(self):
        folder = self.propose(BETTER)
        turn(self.ws, promote="archive_only")
        self.assertIn("posts nothing", self.ham("meta", "run", folder))
        self.assertEqual(self.items(), {})
        turn(self.ws, promote="board_pr")
        self.assertIn("no use of it was spent", self.ham("meta", "run", folder))
        (tid,) = self.items()
        self.assertIn(f"on it already, as {tid}", self.ham("meta", "run", folder, code=1))
        self.assertEqual(list(self.items()), [tid])
        self.assertIn(f"on the board as {tid} (proposed)", self.ham("meta", "archive"))
        self.assertIn("on the hub machine", self.ham("meta", "run", folder, code=2, at=self.alice.proj))
        self.ham("task", "cancel", tid)
        self.assertIn(f"`ham task reopen {tid}` takes it up again", self.ham("meta", "run", folder, code=1))
        with self.ws.lock():                                    # as the hub leaves one that ended in "No change"
            st = board.load(self.ws)
            st["items"][tid].update(state="completed", done=self.t.clock, by="alice", outcome="no change")
            board.save(self.ws, st)
        self.ham("meta", "run", folder)
        self.assertEqual([x["state"] for x in self.items().values()], ["completed", "proposed"])
        self.assertIn("2 of 3 uses left", self.ham("meta", "status"))

    @quick
    def test_a_hub_that_serves_must_know_todays_config(self):
        folder = self.propose(BETTER)
        self.t.hub.serve_alone()
        os.utime(self.ws.p("local", "serving.lock"), (1, 1))    # as if it had begun before config.toml was put there,
        os.utime(self.ws.p("config.toml"), (0, 0))              # and that is a copy which kept an older date
        self.assertIn("Restart it", self.ham("meta", "run", folder, code=2))
        self.assertEqual(self.items(), {})
        self.t.hub.serving.close()
        self.t.hub.serve_alone()                                # restarted
        self.ham("meta", "run", folder)                         # which leaves the board's next step to that hub
        self.assertEqual([(x["state"], x["held_task"]) for x in self.items().values()], [("proposed", True)])
        self.t.hub.serving.close()

    @quick
    def test_no_use_is_spent_on_a_patch_the_board_has_no_room_for(self):
        path = self.ws.p("config.toml")
        path.write_text(path.read_text().replace("[board]\n", "[board]\nmax_proposed = 1\n", 1))
        self.ws.freeze()
        with self.ws.lock():
            st = board.load(self.ws)
            board.post(self.ws, st, "one that waits already", approved=False)
            board.save(self.ws, st)
        self.assertIn("no use of the holdout was spent", self.ham("meta", "run", self.propose(BETTER), code=2))
        self.assertIn("3 of 3 uses left", self.ham("meta", "status"))


class Config(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / ".hamstercule" / "config.toml"
            path.parent.mkdir()
            path.write_text(text)
            return load_config(path)

    def test_it_is_off_and_the_template_says_what_the_defaults_are(self):
        self.assertIs(self.load("")["meta"]["enabled"], False)
        section = TEMPLATE.read_text().split("\n[meta]\n", 1)[1].split("\n[", 1)[0]
        self.assertEqual(tomllib.loads("\n".join(re.findall(r"^# (\w+ = .*)$", section, re.M))), DEFAULTS["meta"])

    def test_what_is_refused(self):
        for line, why in (
                ("every_rounds = 5", "no setting 'every_rounds'"), ("live_eval_budget = 1", "no setting"),
                ('promote = "ab_arm"', "archive_only or board_pr"), ('promote = "auto"', "archive_only or board_pr"),
                ("min_val_tasks = 1", "of at least 2"), ("bootstrap_alpha = 1", "from 0.001 to 0.5"),
                ("bootstrap_samples = 10", "from 100"), ("max_pareto_size = 1", "from 2"),
                ("holdout_max_uses = 0", "of at least 1"),
                ("allow_paths = [1]", "a list of paths"), ('val_before = "soon"', "a date like"),
                ('discovery_before = "2026-02-01"\nval_before = "2026-01-01"', "later than"),
                ('holdout_dir = ".hamstercule/meta"', "below .hamstercule/local/"), ('holdout_dir = "."', "below"),
                ('holdout_dir = ".hamstercule/local/../meta"', "below"), ('holdout_dir = "../elsewhere"', "below")):
            with self.subTest(line=line), self.assertRaisesRegex(HamError, re.escape(why)):
                self.load(f"[meta]\n{line}\n")
        self.load('[meta]\nholdout_dir = "/srv/holdout"\ndiscovery_before = "2026-01-01"\n'
                  'val_before = "2026-01-01T12:00"\n')

    def test_a_promoted_patch_must_have_something_that_makes_it_wait(self):
        both = '[board]\napproval = {}\nhold_newcomers = {}\n[meta]\nenabled = {}\npromote = "board_pr"\n'
        for approval, hold, on in (("true", "false", "true"), ("false", "true", "true"), ("false", "false", "false")):
            self.load(both.format(approval, hold, on))
        with self.assertRaisesRegex(HamError, "needs board.hold_newcomers or board.approval"):
            self.load(both.format("false", "false", "true"))


if __name__ == "__main__":
    unittest.main()
