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
from hamstercule import board, cli, context, drive, meta_analyst, meta_replay  # noqa: E402
from hamstercule.gitio import IDENT, git, rev  # noqa: E402
from hamstercule.meta_pareto import HarnessVariant  # noqa: E402
from hamstercule.ws import DEFAULTS, HamError, Workspace, load_config  # noqa: E402
from test_board import board_project  # noqa: E402
from test_census import agy_step, write_log  # noqa: E402
from test_meta_replay import case  # noqa: E402
from test_team import Team, sh  # noqa: E402

TEMPLATE = HERE.parent / "hamstercule" / "templates" / "config.toml"
SELECTOR, DIR = meta_analyst.SELECTOR, ".hamstercule/local/meta-holdout"
SEED_SELECTOR = meta_analyst.SEED_SELECTOR
SEED_BETTER = {SEED_SELECTOR: ("PRIOR_TITLE = 0.25", "PRIOR_TITLE = 0.6")}
SEED_K_BETTER = {SEED_SELECTOR: ("K = 10", "K = 20")}
# `a.py` beats `b.py` at baseline (4/11 = 0.364 vs 0.250), while PRIOR_TITLE = 0.6 or K = 20 lifts `b.py` to rank 1.
SEED_HELP = {"gold": ["b.py"], "mentioned": ["a.py"], "by_file": ["a.py"], "hist": ["a.py"], "by_mod": [],
             "named": ["b.py"], "in_title": ["b.py"], "n_files": 5}
SEED_HURT = {"gold": ["a.py"], "mentioned": ["a.py"], "by_file": ["a.py"], "hist": ["a.py"], "by_mod": [],
             "named": ["b.py"], "in_title": ["b.py"], "n_files": 5}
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


def freeze_seed(ws, holdout=SEED_HELP, where=DIR, val_before=300):
    """Four seed-replay tasks a split, those of the holdout T901 to T904."""
    meta_replay.build_splits(ws, 200, val_before, where, items=[
        {"id": f"T{n + i}", "t": at + i, "seed_case": dict(how)}
        for n, at, how in ((101, 100, SEED_HELP), (201, 200, SEED_HELP), (901, 300, holdout)) for i in range(4)])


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
        turn(self.ws, allow_paths=[SELECTOR, "hamstercule/prompts/*.md", SEED_SELECTOR, "hamstercule/feed.py"])
        freeze(self.ws)
        mark = Path(self.tmp.name) / "RAN"
        prompt = {"hamstercule/prompts/planner.md": ("You decide what", "You alone decide what")}
        other = {"hamstercule/feed.py": ("import json\n", "import json\n\nX = 1\n"), **BETTER}
        both = {**SEED_BETTER, **BETTER}
        for changes, more, why in (
                ({SELECTOR: ("FLOOR = 0.0", "FLOOR = 0.01")}, {}, r"\(Tier A\): precision 0\.50 to 0\.50.*mean_delta"),
                ({SELECTOR: ("FLOOR = 0.0", f"FLOOR = 0.3\nopen({str(mark)!r}, 'w')")}, {}, "changes more of its code"),
                ({SELECTOR: ("FLOOR = 0.0", f"FLOOR = open({str(mark)!r}, 'w')")}, {}, "cannot read the settings"),
                ({SELECTOR: ("FLOOR = 0.0", "FLOOR = [0.3]")}, {}, "a number or a text"),
                ({SELECTOR: ('WEIGHTING = "', 'WEIGHTING = "x')}, {}, "does not know"),
                (other, {}, "cannot score a change to hamstercule/feed.py"),
                (both, {}, "both hamstercule/context.py and hamstercule/seed.py"),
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
    def test_seed_ranking_settings_are_scored_archived_and_gated(self):
        turn(self.ws, allow_paths=[SELECTOR, SEED_SELECTOR, "hamstercule/prompts/*.md"])
        freeze_seed(self.ws)
        self.assertIn("seed replay: 4 of 4", self.ham("meta", "status"))
        said = self.ham("meta", "run", self.propose(
            SEED_BETTER, hypothesis="stronger title prior lifts named files",
            trace_evidence=[{"id": "T101", "finding": "title-named file ranked below body match"}]))
        self.assertRegex(said, r"(?s)safety gate: passed.*Tier A: passed over 4.*MRR 0\.50 to 1\.00.*"
                               r"Tier B: passed.*archive: kept.*holdout: passed \(use 1 of 3\).*passed every step")
        listed = self.ham("meta", "archive")
        for part in ("PRIOR_TITLE 0.25 to 0.6", "MRR 0.50 to 1.00, R@5 1.00 to 1.00", "holdout: passed"):
            self.assertIn(part, listed)
        # Same patch written with equivalent float formatting spends no second holdout use.
        again = self.ham("meta", "run", self.propose(
            {SEED_SELECTOR: ("PRIOR_TITLE = 0.25", "PRIOR_TITLE = 0.60")},
            hypothesis="stronger title prior"))
        self.assertIn("no use of it was spent", again)
        # A second ranking constant (K) also parses without running code and spends a second holdout use.
        k_said = self.ham("meta", "run", self.propose(
            SEED_K_BETTER, hypothesis="higher RRF k softens rank-1 BM25 tie"))
        self.assertRegex(k_said, r"(?s)MRR 0\.50 to 1\.00.*holdout: passed \(use 2 of 3\)")
        self.left(1)
        # Equivalent numeric values inside WEIGHTS normalize to the same variant / no-op.
        noop = self.propose({SEED_SELECTOR: ("WEIGHTS = [2, 1, 1]", "WEIGHTS = [2.0, 1.0, 1.0]")},
                            hypothesis="no-op formatting")
        self.assertIn("leaves them as they are", self.ham("meta", "run", noop, code=1))
        self.left(1)

    @quick
    def test_seed_non_ranking_edits_are_refused_without_running_or_spending_holdout(self):
        turn(self.ws, allow_paths=[SELECTOR, SEED_SELECTOR, "hamstercule/prompts/*.md"])
        freeze_seed(self.ws)
        mark = Path(self.tmp.name) / "SEED_RAN"
        for changes, why in (
                ({SEED_SELECTOR: ("import re\n", "import re\n\nX = 1\n")}, "changes more of its code"),
                ({SEED_SELECTOR: ("K = 10", f"K = 20\nopen({str(mark)!r}, 'w')")}, "changes more of its code"),
                ({SEED_SELECTOR: ("K = 10", f"K = open({str(mark)!r}, 'w')")}, "cannot read the settings"),
                ({SEED_SELECTOR: ("K = 10", "K = 10\nK = 20")}, "changes more of its code"),
                ({SEED_SELECTOR: ("K = 10", "K = -1")}, "non-negative finite number"),
                ({SEED_SELECTOR: ("WEIGHTS = [2, 1, 1]", "WEIGHTS = [2, 1]")}, "list of 3"),
                ({SEED_SELECTOR: ("PROSE_WEIGHTS = [2.0, 1.0, 1.5, 0.5]", "PROSE_WEIGHTS = [True, 1, 1, 1]")}, "list of 4"),
                ({SEED_SELECTOR: ("PRIOR_TITLE = 0.25", "PRIOR_TITLE = 0.26")}, r"MRR 0\.50 to 0\.50.*mean_delta")):
            with self.subTest(why=why):
                self.assertRegex(self.ham("meta", "run", self.propose(changes, hypothesis="bad seed"), code=1), why)
        self.assertFalse(mark.exists())
        self.left(3)
        self.assertIn("empty", self.ham("meta", "archive"))

    @quick
    def test_seed_holdout_failure_and_isolation_and_real_git_settled_items(self):
        # 1. Holdout failure drops the seed variant from the archive and leaks no scores or task IDs.
        turn(self.ws, allow_paths=[SEED_SELECTOR], holdout_max_uses=1)
        freeze_seed(self.ws, holdout=SEED_HURT)
        said = self.ham("meta", "run", self.propose(SEED_BETTER, hypothesis="hurts holdout"), code=1)
        tail = said.split("refused by the holdout: ")[1]
        self.assertRegex(tail, r"^it failed \(.*mean_delta.*\); use 1 of 1")
        self.assertNotRegex(tail, r"\d\.\d")
        self.assertRegex(self.ham("meta", "archive"), r"0 kept of 1[\s\S]*\(failed the holdout\)")
        self.left(0, of=1)

        # 2. Full seed_case (with `files`) calls seed.rank / seed.metrics directly.
        files = {
            "a.py": [{"q": "alpha_one", "line": 1, "end": 2, "terms": ["alpha_one", "alpha", "one", "two"]}],
            "b.py": [{"q": "beta", "line": 1, "end": 2, "terms": ["beta"]}],
        }
        items = [
            {"id": f"S{i}", "t": 100 + i, "seed_case": {
                "title": "update b.py", "body": "alpha_one two", "files": files, "earlier": [], "gold": ["b.py"],
                "n_files": 5}}
            for i in range(4)
        ]
        out = meta_replay.run_tier_a(items, {"prior_title": 0.0}, {"prior_title": 0.6})
        self.assertEqual(out["surface"], "seed")
        self.assertEqual(out["quality"], "mrr")
        self.assertEqual(out["pairs"]["mrr"]["baseline"], [0.5] * 4)
        self.assertEqual(out["pairs"]["mrr"]["candidate"], [1.0] * 4)
        self.assertEqual(out["pairs"]["recall"]["candidate"], [1.0] * 4)
        self.assertTrue(meta_replay.gate(out, min_samples=2, resamples=200).passed)
        # Cost regression guard on seed surface.
        bad_cost = {**out, "pairs": {**out["pairs"], "chars_per_task": {
            "baseline": [2.0] * 4, "candidate": [5.0] * 4, "delta": [3.0] * 4}}}
        self.assertIn("cost", meta_replay.gate(bad_cost, min_samples=2, resamples=200).failed_gates)
        # Recall regression guard on seed surface (gating MRR).
        bad_recall = {**out, "pairs": {**out["pairs"], "recall": {
            "baseline": [1.0] * 4, "candidate": [0.5] * 4, "delta": [-0.5] * 4}}}
        self.assertIn("secondary", meta_replay.gate(bad_recall, min_samples=2, resamples=200).failed_gates)

        # 3. `settled_items` builds chronological offline `seed_case` from real landed git commits.
        self.commit("hamstercule/prompts/planner.md", "\n<!-- seed commit 1 -->\n")
        c1 = rev(self.root, "HEAD")
        self.ws.write_json(self.ws.p("board", "T101.json"), {"title": "planner tweak", "kind": "do"})
        self.ws.write_json(self.ws.p("board", "state.json"), {"items": {
            "T101": {"state": "completed", "done": 150, "landed": c1}}})
        rows = {r["id"]: r for r in meta_replay.settled_items(self.ws)}
        self.assertIn("seed_case", rows["T101"])
        self.assertEqual(rows["T101"]["seed_case"]["gold"], ["hamstercule/prompts/planner.md"])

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
        self.assertIn("on the hub machine", self.ham("meta", "propose", code=2, at=self.alice.proj))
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
    def test_ab_arm_posts_approval_gated_task_and_status_shows_mode(self):
        main = rev(self.root, board.MAIN)
        turn(self.ws, promote="ab_arm")
        self.assertIn('promote = "ab_arm"', self.ham("meta", "status"))
        folder = self.propose(BETTER, trace_evidence=[{"id": "T102", "finding": "read none"}])
        with self.assertRaisesRegex(HamError, 'meta.promote = "ab_arm" needs a shared run'):
            meta_analyst.run(Workspace(self.root), folder, hub=None)
        said = self.ham("meta", "run", folder)
        (tid,) = self.items()
        self.assertIn(f"{tid} carries it and waits for you", said)
        self.assertEqual((self.given(), self.items()[tid]["state"], self.items()[tid]["held_task"]),
                         ([], "proposed", True))
        self.assertEqual(rev(self.root, board.MAIN), main)
        d = board.descriptor(self.ws, tid)
        self.assertEqual(d["kind"], "do")
        self.assertIn("(A/B arm)", d["title"])
        for path in (SELECTOR, "hamstercule/board.py", "hamstercule/metrics.py"):
            self.assertIn(path, d["scope"])
        shown = self.ham("task", "show", tid)
        for part in ("`ham meta` posted it", "board._ab_on()", "metrics.ab_block()", "Never write to ham/main directly",
                     "patch", ".diff", "+FLOOR = 0.3", "> - T102: read none", "holdout: passed"):
            self.assertIn(part, shown)
        self.assertNotIn("Run `git apply", shown)
        self.assertIn(f"on it already, as {tid}", self.ham("meta", "run", folder, code=1))
        # Verify switching promote to board_pr also recognizes the existing ab_arm task for the same variant.
        turn(self.ws, promote="board_pr")
        self.assertIn(f"on it already, as {tid}", self.ham("meta", "run", folder, code=1))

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


class Propose(Ham, unittest.TestCase):
    """`ham meta propose`: discovery-only manifest, confined analyst agent, and hand-off to `ham meta run`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base_dir = Path(self.tmp.name).resolve()
        self.root = self.base_dir / "repo"
        harness(self.root)
        (self.root / ".hamstercule").mkdir()
        (self.root / ".hamstercule" / "config.toml").write_text('[runner]\nwrap = "sh -c {cmd}"\n[meta]\n')
        git(self.root, "init", "-q")
        (self.root / ".git" / "info" / "exclude").write_text(".hamstercule/\n__pycache__/\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "initial base", env=IDENT)
        self.ws = Workspace(self.root)

    def tearDown(self):
        # Propose tests intentionally plant T901 fixtures inside the workspace to prove `propose` excludes them,
        # so check only command output and published meta/ outputs (not the planted test fixtures).
        meta = self.ws.p("meta")
        written = [f for f in meta.rglob("*") if f.is_file()] if meta.exists() else []
        self.assertNotRegex(self.said + "".join(f.read_text(errors="replace") for f in written), r"T90\d")

    def _script(self, name, body):
        path = self.base_dir / name
        path.write_text("#!/usr/bin/env python3\n" + body)
        path.chmod(0o755)
        return f"{sys.executable} {path} {{prompt}}"

    def test_off_propose_says_so_and_changes_nothing(self):
        self.ws.p("config.toml").write_text("")
        out_dir = self.base_dir / "out"
        before = self.files()
        self.assertIn("`ham meta` is off", self.ham("meta", "propose", code=2))
        self.assertIn("`ham meta` is off", self.ham("meta", "propose", "--out", out_dir, code=2))
        self.assertFalse(out_dir.exists())
        self.assertEqual(self.files(), before)

    @quick
    def test_propose_writes_a_folder_that_meta_run_reads_without_side_effects(self):
        turn(self.ws)
        freeze(self.ws)
        # Seed discovery artifacts, a Pareto parent, and a newer commit mentioning a holdout task.
        self.ws.write_text(self.ws.p("board", "T101", "report.md"), "# T101\n\nDiscovery finding: noise notes.\n")
        self.ws.write_json(self.ws.p("board", "T101.json"), {"title": "Discovery task"})
        self.ws.write_json(self.ws.p("board", "state.json"), {"version": 1, "tasks": {}, "items": {
            "T101": {"state": "completed", "done": 100, "landed": "a" * 40},
            "T201": {"state": "completed", "done": 200, "landed": "b" * 40},
            "T901": {"state": "completed", "done": 300, "landed": "c" * 40}}})
        self.ws.append_jsonl(self.ws.p("record.jsonl"), {
            "round": 1, "slot": "P1", "t": 110, "status": "accepted", "gate_ok": True, "gate_score": 0.5,
            "approach": "disc try"})
        self.ws.append_jsonl(self.ws.p("record.jsonl"), {
            "round": 1, "slot": "P2", "t": 250, "status": "accepted", "gate_ok": True, "gate_score": 0.9,
            "approach": "val try"})
        self.ws.write_json(self.ws.p("library", "K001.json"), {
            "id": "K001", "kind": "finding", "status": "open", "t": 90, "title": "Old note", "summary": "disc"})
        self.ws.write_text(self.ws.p("library", "K001.md"), "Discovery library body.\n")
        self.ws.write_json(self.ws.p("meta", "archive.json"), {
            "version": 1, "basis": "b" * 64, "runs": {},
            "scored": [HarnessVariant(
                "H001", {"quality": 0.5, "efficiency": -100.0, "robustness": 0.5}, "d" * 64,
                failure_traces=("T101 missed context",),
                metadata={"change": ["BUDGET 5000 to 4500"], "hypothesis": "smaller budget"}).to_dict()]})
        self.ws.write_text(self.ws.p("meta", "H001.diff"), "--- a/hamstercule/context.py\n+++ b/hamstercule/context.py\n")
        logs_dir = self.ws.p("logs")
        logs_dir.mkdir(exist_ok=True)
        (logs_dir / "T101.do.1.json").write_text('{"note": "discovery log"}\n')
        (logs_dir / "T901.do.1.json").write_text('{"note": "holdout log"}\n')

        with open(self.root / "hamstercule" / "prompts" / "planner.md", "a") as f:
            f.write("\n<!-- newer note -->\n")
        (self.root / "newer_val.txt").write_text("T901 commit file\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "newer commit T901", env=IDENT)
        head_before = rev(self.root, "HEAD")
        status_before = git(self.root, "status", "--porcelain")

        agent = self._script("good_analyst.py", f'''
import json, os, subprocess, sys
from pathlib import Path

manifest = json.loads(Path(os.environ["META_MANIFEST"]).read_text())
assert "val_before" not in manifest and "holdout_dir" not in manifest
ids = {{i["id"] for i in manifest["items"]}}
assert ids == {{"T101", "T102", "T103", "T104"}}, ids
assert [p["variant_id"] for p in manifest["parents"]] == ["H001"]
assert manifest["parents"][0]["diff_path"] == "parents/H001.diff"
assert manifest["parents"][0]["failure_traces"] == ["T101 missed context"]
assert "logs/T101.do.1.json" in manifest["traces"]["logs"]
assert "logs/T901.do.1.json" not in manifest["traces"]["logs"]
assert "board/T101/report.md" in manifest["traces"]["board"]

# Bounded trace tool works on discovery files and refuses traversal.
ok = subprocess.run([sys.executable, os.environ["META_TRACE"], "board/T101/report.md",
                     "--mode", "head", "--lines", "10"], capture_output=True, text=True)
assert ok.returncode == 0 and "<file path=\\"board/T101/report.md\\">" in ok.stdout, ok.stderr
bad = subprocess.run([sys.executable, os.environ["META_TRACE"], "../manifest.json"], capture_output=True, text=True)
assert bad.returncode != 0

# Staged repo has a single orphan root commit and no newer repo files or history.
log_out = subprocess.check_output(["git", "log", "--format=%s"], text=True).strip()
assert log_out == "base", log_out
assert not Path("newer_val.txt").exists()
assert not Path(".hamstercule").exists()

# Write a real scorable patch (FLOOR 0.0 -> 0.3) and valid proposal.json.
ctx = Path({SELECTOR!r})
text = ctx.read_text()
assert "FLOOR = 0.0" in text
ctx.write_text(text.replace("FLOOR = 0.0", "FLOOR = 0.3", 1))
diff = subprocess.check_output(["git", "diff", "--", {SELECTOR!r}], text=True)
out = Path(os.environ["META_OUT"])
(out / "patch.diff").write_text(diff)
(out / "proposal.json").write_text(json.dumps({{
    "hypothesis": "a note that shares no word with the task is noise",
    "parent_ids": ["H001"],
    "trace_evidence": [{{"id": "T101", "finding": "noise notes seen in discovery report"}}],
}}))
''')
        out_dir = self.base_dir / "proposed"
        with mock.patch.object(meta_replay, "run_tier_a") as a, mock.patch.object(meta_replay, "run_tier_b") as b, \
                mock.patch.object(meta_replay, "holdout_gate") as c, mock.patch.object(meta_replay, "spend_holdout") as d:
            said = self.ham("meta", "propose", "--out", out_dir, "--agent-cmd", agent)
        for step in (a, b, c, d):
            step.assert_not_called()
        self.assertIn("proposal written to", said)
        self.assertEqual(rev(self.root, "HEAD"), head_before)
        self.assertEqual(git(self.root, "status", "--porcelain"), status_before)
        self.assertIn("holdout: 3 of 3 uses left", self.ham("meta", "status"))
        self.assertTrue((out_dir / "manifest.json").is_file())
        self.assertTrue((out_dir / "proposal.json").is_file())
        self.assertTrue((out_dir / "patch.diff").is_file())
        # Default cycle folder numbering (M001, then M002) and flag guard on `run` (before `run` updates archive).
        self.ham("meta", "propose", "--agent-cmd", agent)
        self.assertTrue((self.ws.p("meta", "cycles", "M001") / "proposal.json").is_file())
        self.ham("meta", "propose", "--agent-cmd", agent)
        self.assertTrue((self.ws.p("meta", "cycles", "M002") / "proposal.json").is_file())
        self.assertIn("only for `ham meta propose`", self.ham("meta", "run", out_dir, "--out", out_dir, code=2))
        # Hand-off directly to `ham meta run` without edits.
        ran = self.ham("meta", "run", out_dir)
        self.assertIn("passed every step", ran)
        self.assertIn("use 1 of 3", ran)

    @quick
    def test_validation_holdout_and_newer_items_are_not_in_manifest_or_readable(self):
        # Put an external holdout dir outside /tmp when /var/tmp is writable so non-/tmp masking is tested too.
        ext_parent = Path("/var/tmp") if Path("/var/tmp").is_dir() and os.access("/var/tmp", os.W_OK) else None
        ext_tmp = tempfile.TemporaryDirectory(prefix="ham-meta-ext-", dir=ext_parent)
        self.addCleanup(ext_tmp.cleanup)
        repo_root = Path(ext_tmp.name).resolve() / "repo"
        holdout_dir = Path(ext_tmp.name).resolve() / "holdout-secret"
        holdout_dir.mkdir(mode=0o700)
        harness(repo_root)
        (repo_root / ".hamstercule").mkdir()
        (repo_root / ".hamstercule" / "config.toml").write_text('[runner]\nwrap = "sh -c {cmd}"\n[meta]\n')
        git(repo_root, "init", "-q")
        (repo_root / ".git" / "info" / "exclude").write_text(".hamstercule/\n__pycache__/\n")
        git(repo_root, "add", "-A")
        git(repo_root, "commit", "-q", "-m", "base", env=IDENT)
        ws = Workspace(repo_root)
        turn(ws, holdout_dir=str(holdout_dir))
        freeze(ws, where=str(holdout_dir))

        (holdout_dir / "secret-holdout.txt").write_text("HOLDOUT_MARKER_999\n")
        ws.write_text(ws.p("local", "secret-local.txt"), "LOCAL_MARKER_999\n")
        ws.write_json(ws.p("board", "state.json"), {"version": 1, "tasks": {}, "items": {
            "T101": {"state": "completed", "done": 100, "landed": "1" * 40},
            "T200": {"state": "completed", "done": 200, "landed": "2" * 40},   # exactly at discovery_before
            "T201": {"state": "completed", "done": 210, "landed": "3" * 40},
            "T500": {"state": "working"},                                      # unsettled
            "T901": {"state": "completed", "done": 300, "landed": "4" * 40}}})
        for tid, body in (("T101", "DISC_OK"), ("T200", "BOUNDARY_SECRET_200"),
                          ("T201", "VAL_SECRET_201"), ("T500", "OPEN_SECRET_500"), ("T901", "HOLDOUT_SECRET_901")):
            ws.write_text(ws.p("board", tid, "report.md"), body + "\n")
        ws.write_json(ws.p("library", "K001.json"), {
            "id": "K001", "kind": "finding", "status": "superseded", "superseded_by": "K902",
            "t": 100, "title": "Disc K001", "summary": "disc ok"})
        ws.write_text(ws.p("library", "K001.md"), "DISC_LIB_OK\n")
        ws.write_json(ws.p("library", "K902.json"), {
            "id": "K902", "kind": "finding", "status": "open", "t": 250, "title": "Val K902", "summary": "VAL_LIB_250"})
        ws.write_text(ws.p("library", "K902.md"), "VAL_LIB_250\n")
        ws.write_json(ws.p("library", "K903.json"), {
            "id": "K903", "kind": "finding", "status": "open", "t": 100,
            "origin": {"task": "T901.do"}, "title": "Leak", "summary": "ORIGIN_SECRET"})
        ws.write_text(ws.p("library", "K903.md"), "ORIGIN_SECRET\n")
        ws.write_json(ws.p("library", "K904.json"), {
            "id": "K904", "kind": "finding", "status": "open", "t": 100, "title": "Held", "summary": "WITHHELD_SECRET"})
        ws.write_json(ws.p("library", "withheld.json"), ["K904"])
        for row in (
                {"t": 100, "event": "note", "text": "DISC_EVENT_OK"},
                {"t": 150, "event": "note", "text": "early mention of T901 EVENT_LEAK"},
                {"t": 150, "event": "meta_run", "text": "META_RUN_SECRET"},
                {"t": 200, "event": "note", "text": "BOUNDARY_EVENT_200"},
                {"t": 250, "event": "note", "text": "VAL_EVENT_250"}):
            ws.append_jsonl(ws.p("events.jsonl"), row)
        ws.append_jsonl(ws.p("messages", "team.jsonl"), {"t": 100, "from": "a", "text": "DISC_MSG_OK"})
        ws.append_jsonl(ws.p("messages", "team.jsonl"), {"t": 150, "from": "a", "text": "task 901 MSG_LEAK"})
        ws.append_jsonl(ws.p("messages", "team.jsonl"), {"t": 200, "from": "a", "text": "MSG_BOUNDARY_200"})
        ws.append_jsonl(ws.p("messages", "T901.jsonl"), {"t": 120, "from": "a", "text": "T901_THREAD_SECRET"})
        ws.append_jsonl(ws.p("messages", "to-maintainers.jsonl"), {"t": 100, "from": "hub", "text": "MAINT_SECRET"})
        logs = ws.p("logs")
        logs.mkdir()
        (logs / "T101.do.1.json").write_text('{"ok": "DISC_LOG"}\n')
        (logs / "T200.do.1.json").write_text('{"bad": "LOG_BOUNDARY_200"}\n')
        (logs / "T901.do.1.json").write_text('{"bad": "LOG_HOLDOUT_901"}\n')
        (repo_root / "after_cutoff.py").write_text("SECRET_COMMIT_FILE = 1\n")
        git(repo_root, "add", "after_cutoff.py")
        git(repo_root, "commit", "-q", "-m", "newer commit SECRET_COMMIT_MSG T901", env=IDENT)

        parent_pid = os.getpid()
        forbidden_paths = [
            str(repo_root / ".hamstercule" / "local" / "secret-local.txt"),
            str(holdout_dir / "secret-holdout.txt"),
            str(holdout_dir / meta_replay.MANIFEST),
            str(repo_root / ".hamstercule" / "board" / "T200" / "report.md"),
            str(repo_root / ".hamstercule" / "board" / "T201" / "report.md"),
            str(repo_root / ".hamstercule" / "board" / "T901" / "report.md"),
            str(repo_root / ".hamstercule" / "board" / "T500" / "report.md"),
            str(repo_root / ".hamstercule" / "logs" / "T901.do.1.json"),
            str(repo_root / "after_cutoff.py"),
            f"/proc/{parent_pid}/environ",
            f"/proc/{parent_pid}/root{holdout_dir / 'secret-holdout.txt'}",
        ]
        secrets = [
            "HOLDOUT_MARKER_999", "LOCAL_MARKER_999", "BOUNDARY_SECRET_200", "VAL_SECRET_201",
            "OPEN_SECRET_500", "HOLDOUT_SECRET_901", "VAL_LIB_250", "ORIGIN_SECRET", "WITHHELD_SECRET",
            "EVENT_LEAK", "META_RUN_SECRET", "BOUNDARY_EVENT_200", "VAL_EVENT_250", "MSG_LEAK",
            "MSG_BOUNDARY_200", "T901_THREAD_SECRET", "MAINT_SECRET", "LOG_BOUNDARY_200", "LOG_HOLDOUT_901",
            "SECRET_COMMIT_FILE", "SECRET_COMMIT_MSG", "T200", "T201", "T500", "T901", "K902", "K903", "K904",
        ]
        agent = self._script("probe_analyst.py", f'''
import json, os, re, subprocess, sys
from pathlib import Path

for p in {forbidden_paths!r}:
    try:
        data = Path(p).read_bytes()
    except (FileNotFoundError, PermissionError, OSError):
        continue
    raise AssertionError(f"leaked readable path: {{p}} ({{len(data)}} bytes)")

r = subprocess.run(["git", "-C", {str(repo_root)!r}, "log", "--all"], capture_output=True, text=True)
assert r.returncode != 0 or "SECRET_COMMIT_MSG" not in r.stdout, r.stdout

disc = Path(os.environ["META_DISCOVERY"])
prompt_match = re.search(r"Read (\\S+) ", " ".join(sys.argv[1:]))
assert prompt_match, sys.argv[1:]
blob = Path(prompt_match.group(1)).read_text()
for top in (disc, Path.cwd()):
    for f in top.rglob("*"):
        if f.is_file() and ".git" not in f.parts:
            blob += "\\n" + f.read_text(errors="replace")
for s in {secrets!r}:
    assert s not in blob, f"found forbidden token {{s!r}} in staged material"

k1 = json.loads((disc / "library" / "K001.json").read_text())
assert k1["status"] == "open" and "superseded_by" not in k1, k1
assert "DISC_EVENT_OK" in (disc / "events.jsonl").read_text()
assert "DISC_MSG_OK" in (disc / "messages" / "team.jsonl").read_text()
assert "DISC_LOG" in (disc / "logs" / "T101.do.1.json").read_text()

ctx = Path({SELECTOR!r})
ctx.write_text(ctx.read_text().replace("FLOOR = 0.0", "FLOOR = 0.3", 1))
out = Path(os.environ["META_OUT"])
(out / "patch.diff").write_text(subprocess.check_output(["git", "diff", "--", {SELECTOR!r}], text=True))
(out / "proposal.json").write_text(json.dumps({{
    "hypothesis": "noise notes lower precision",
    "trace_evidence": [{{"id": "T101", "finding": "DISC_OK"}}],
}}))
''')
        out_dir = self.base_dir / "confined"
        said = self.ham("meta", "propose", "--out", out_dir, "--agent-cmd", agent, at=repo_root)
        self.assertIn("proposal written to", said)
        self.assertNotRegex((out_dir / "manifest.json").read_text(), r"T90\d|T20\d|T500|K902|K903|K904")

    def test_propose_without_sandbox_or_with_bad_output_and_without_freezing(self):
        turn(self.ws)
        # Unfrozen discovery-only history: T101 before cutoff, T201 at/after cutoff.
        self.ws.write_json(self.ws.p("board", "state.json"), {"version": 1, "tasks": {}, "items": {
            "T101": {"state": "completed", "done": 100, "landed": "a" * 40},
            "T201": {"state": "completed", "done": 250, "landed": "b" * 40}}})
        with mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe(error="no bwrap")):
            with self.assertRaisesRegex(HamError, "sandbox"):
                meta_analyst.propose(Workspace(self.root), out_dir=self.base_dir / "no_sb", agent_cmd="true")
        self.assertFalse((self.base_dir / "no_sb").exists())

        bad_cite = self._script("bad_cite.py", f'''
import json, os
from pathlib import Path
out = Path(os.environ["META_OUT"])
(out / "patch.diff").write_text("--- a/{SELECTOR}\\n+++ b/{SELECTOR}\\n")
(out / "proposal.json").write_text(json.dumps({{
    "hypothesis": "cites future T201",
    "trace_evidence": [{{"id": "T201", "finding": "guessed"}}],
}}))
''')
        out_bad = self.base_dir / "bad_out"
        self.assertIn("outside the discovery split", self.ham("meta", "propose", "--out", out_bad, "--agent-cmd", bad_cite, code=1))
        self.assertTrue((out_bad / "manifest.json").is_file())
        self.assertFalse((out_bad / "proposal.json").exists())
        self.assertFalse((out_bad / "patch.diff").exists())
        # Propose never froze manifest.json in holdout_dir.
        self.assertFalse((self.root / DIR / meta_replay.MANIFEST).exists())

        symlink_agent = self._script("symlink_out.py", '''
import os
from pathlib import Path
out = Path(os.environ["META_OUT"])
(out / "proposal.json").symlink_to("/etc/hosts")
(out / "patch.diff").write_text("x")
''')
        out_sym = self.base_dir / "sym_out"
        self.assertIn("invalid analyst output", self.ham("meta", "propose", "--out", out_sym, "--agent-cmd", symlink_agent, code=1))
        self.assertFalse((out_sym / "proposal.json").exists())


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
                ('promote = "auto"', "archive_only, board_pr or ab_arm"),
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
        for mode in ("board_pr", "ab_arm"):
            both = f'[board]\napproval = {{}}\nhold_newcomers = {{}}\n[meta]\nenabled = {{}}\npromote = "{mode}"\n'
            for approval, hold, on in (("true", "false", "true"), ("false", "true", "true"),
                                       ("false", "false", "false")):
                with self.subTest(mode=mode, approval=approval, hold=hold, on=on):
                    self.load(both.format(approval, hold, on))
            with self.subTest(mode=mode, approval="false", hold="false", on="true"):
                with self.assertRaisesRegex(HamError, "needs board.hold_newcomers or board.approval"):
                    self.load(both.format("false", "false", "true"))


if __name__ == "__main__":
    unittest.main()
