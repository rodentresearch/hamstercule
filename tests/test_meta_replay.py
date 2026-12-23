"""`meta_replay`: a split that cannot leak, paired replay, patched code only in the wrap, a holdout that runs out."""
from __future__ import annotations

import ast
import contextlib
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import test_context  # noqa: E402  its Replay.setUp: one landed task with a log
from hamstercule import meta_replay as mr  # noqa: E402
from hamstercule.gates import HoldoutExhausted, bootstrap_delta_ci  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from hamstercule.meta_pareto import HarnessVariant  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402

DIR = ".hamstercule/local/meta-holdout"
SECRET = "zebra-holdout"


def repo(test) -> Workspace:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name).resolve() / "repo"
    (root / ".hamstercule" / "local").mkdir(parents=True)
    (root / ".hamstercule" / "config.toml").write_text("")
    (root / "a.txt").write_text("a\n")
    git(root, "init", "-q")
    (root / ".git" / "info" / "exclude").write_text(".hamstercule/\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base", env=IDENT)
    return Workspace(root)


def item(n, t, **more):
    return {"id": n, "t": t, **more}


def history(n=6):
    """n items a split, settled at 100.., 200.. and 300.."""
    return [item(f"{name}-{i}", at + i) for name, at in (("disc", 100), ("val", 200), (SECRET, 300)) for i in range(n)]


def policy(precision, recall=1.0, chars=100):
    def row(it):
        i = int(it["id"].rsplit("-", 1)[1])
        return {"precision": precision + 0.01 * i, "recall": recall, "chars_per_task": chars}
    return row


OLD, NEW = policy(0.4), policy(0.6)


def case(words, used):
    """A task on `alpha`, with one candidate note for each of `words`: those that say alpha are picked."""
    from hamstercule import context
    cands = [context.candidate("thread", f"n{i}", w, 10) for i, w in enumerate(words)]
    return {"task": "T", "at": 20, "query": "alpha", "files": [], "cands": cands, "used": [["thread", u] for u in used]}


class Split(unittest.TestCase):
    def setUp(self):
        self.ws = repo(self)

    def build(self, a=200, b=300, where=DIR, items=None):
        return mr.build_splits(self.ws, a, b, where, items=history() if items is None else items)

    def test_order_is_strict_and_a_time_at_a_cutoff_falls_after_it(self):
        s = self.build(items=reversed(history()))
        self.assertEqual([i["t"] for i in s.discovery], list(range(100, 106)))
        self.assertEqual([i["t"] for i in s.validation], list(range(200, 206)))
        frozen = json.loads((self.ws.root / DIR / "manifest.json").read_text())
        self.assertLess(max(i["t"] for i in s.validation), min(i["t"] for i in frozen["holdout"]))
        self.assertEqual(s.holdout_count, len(frozen["holdout"]))
        s.discovery[0]["t"] = 999           # a copy
        self.assertEqual(s.discovery[0]["t"], 100)
        with self.assertRaises(AttributeError):
            s.val_before = 0

    def test_bad_cutoffs_and_items_are_refused_without_naming_one(self):
        for a, b in ((300, 200), (200, 200), (float("nan"), 300), (200, float("inf")), (True, 300), ("200", 300),
                     (200, 4e12), (50, 300), (200, 250 + 1e9), (110, 150)):
            with self.subTest(cutoffs=(a, b)), self.assertRaises(ValueError):
                self.build(a, b)
        for bad in ([item(f"{SECRET}-0", 100)], [item(f"{SECRET}-x", None)], [item(f"{SECRET}-x", 4e12)],
                    [item(f"{SECRET}-x", 301, x={1})], [item(f"{SECRET}-x", 301, strata="hard")], [SECRET]):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as e:
                self.build(items=history() + bad)
            self.assertNotIn(SECRET, str(e.exception))
        self.assertFalse((self.ws.root / DIR).exists())

    def test_the_holdout_folder_must_be_private(self):
        root = self.ws.root
        git(root, "worktree", "add", "-q", "--detach", str(root.parent / "other"))
        (root / ".hamstercule/local/link").symlink_to(root)
        for where in ("holdout", str(root / "holdout"), ".hamstercule/meta", ".hamstercule/local", "../outside",
                      ".hamstercule/local/../board", ".hamstercule/local/link/data", str(root.parent),
                      str(root / ".git/x"), str(root.parent / "other" / "holdout"), "", None):
            with self.subTest(where=where), self.assertRaisesRegex(ValueError, "holdout_dir"):
                self.build(where=where)
        for where in (root / DIR, root.parent / "private" / "holdout"):
            self.build(where=where)
            self.assertEqual((where / "manifest.json").stat().st_mode & 0o777, 0o600)
        tracked = root / ".hamstercule/local/tracked"
        tracked.mkdir()
        (tracked / "x").write_text("x")
        git(root, "add", "-f", str(tracked / "x"))
        with self.assertRaisesRegex(ValueError, "tracks"):
            self.build(where=tracked)

    def test_a_cut_is_frozen(self):
        s = self.build()
        self.assertEqual(self.build(items=[]), s)                       # not cut again
        with self.assertRaisesRegex(ValueError, "other cutoffs"):       # which would show holdout items
            self.build(b=303)
        path = self.ws.root / DIR / "manifest.json"
        m = json.loads(path.read_text())
        m["validation"].append(m["holdout"].pop())
        path.write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError, "damaged"):
            self.build()

    def test_nothing_public_tells_of_a_holdout_item(self):
        s = self.build()
        said = json.dumps(s.summary()) + repr(s) + str(vars(s))
        for word in (SECRET, "meta-holdout", *map(str, range(301, 306))):
            self.assertNotRegex(said, rf"\b{word}\b")
        self.assertEqual(s.summary()["holdout"], {"n": 6})

    def test_the_run_s_own_history(self):
        ws = self.ws
        ws.write_json(ws.p("board", "state.json"), {"items": {
            "T001": {"state": "completed", "done": 100, "landed": "c0"}, "T002": {"state": "failed", "done": 200},
            "T003": {"state": "working"}, "T004": {"state": "canceled"}}})
        ws.write_json(ws.p("board", "T001.json"), {"kind": "do", "difficulty": "hard"})
        ws.append_jsonl(ws.p("record.jsonl"), {"round": 2, "slot": "P1", "t": 300, "gate_score": 1.5})
        got = {i["id"]: i for i in mr.settled_items(ws)}
        self.assertEqual({k: i["t"] for k, i in got.items()}, {"T001": 100, "T002": 200, "R002/P1": 300})
        self.assertEqual(got["T001"]["strata"], {"kind": "do", "difficulty": "hard"})
        s = mr.build_splits(ws, 200, 300, DIR)
        self.assertEqual(([i["id"] for i in s.discovery], [i["id"] for i in s.validation]), (["T001"], ["T002"]))


class History(unittest.TestCase):
    def test_a_landed_task_s_log_is_replayed(self):
        test_context.Replay.setUp(self)
        path = self.ws.p("board", "state.json")
        path.write_text(json.dumps({"items": {"T005": {"landed": "c0ffee", "state": "completed", "done": 1500}}}))
        items = mr.settled_items(self.ws, [self.log, self.other])
        self.assertEqual(sorted(items[0]["case"]["used"]), [["anchor", "T002"], ["lesson", "K001"]])
        out = mr.run_tier_a(items, {"budget": 6000, "floor": 0.0, "weighting": "add"}, {"budget": 0})
        self.assertAlmostEqual(out["pairs"]["precision"]["baseline"][0], 2 / 3)     # as test_context finds it
        self.assertEqual({m: p["candidate"] for m, p in out["pairs"].items()},
                         {"precision": [0.0], "recall": [0.0], "chars_per_task": [0.0]})


class TierA(unittest.TestCase):
    def test_settings_are_replayed_in_pairs(self):
        items = [item("x-0", 1, case=case(["alpha one", "alpha two"], ["n0"])),
                 item("x-1", 2, case=case(["alpha one"], [])), item("x-2", 3)]
        out = mr.run_tier_a(items, {"floor": 0.0}, {"floor": 99.0})
        self.assertEqual((out["n"], out["skipped"], out["ids"]), (2, 1, ["x-0", "x-1"]))
        p = out["pairs"]
        self.assertEqual(p["precision"], {"baseline": [0.5, 0.0], "candidate": [0.0, 1.0], "delta": [-0.5, 1.0]})
        self.assertEqual(p["recall"], {"baseline": [1.0, 1.0], "candidate": [0.0, 1.0], "delta": [-1.0, 0.0]})
        self.assertTrue(all(d < 0 for d in p["chars_per_task"]["delta"]))
        self.assertEqual(json.loads(json.dumps(out, allow_nan=False)), out)
        self.assertEqual(out, mr.run_tier_a(items, {"floor": 0.0}, {"floor": 99.0}))
        for bad in ({"flor": 1}, {"weighting": "x"}, {"budget": "5"}, 3, lambda i: {"precision": 2}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mr.run_tier_a(items, {}, bad)
        with self.assertRaisesRegex(ValueError, "case"):
            mr.run_tier_a(items[2:], {}, {})

    def test_robustness_is_the_worst_slice(self):
        score = {"hard": 0.2, "easy": 0.9}
        side = lambda i: {"precision": score[i["strata"]["difficulty"]], "recall": 1, "chars_per_task": 50}
        items = [item(f"x-{n}", n, strata={"difficulty": "hard" if n % 4 == 3 else "easy"}) for n in range(8)]
        out = mr.run_tier_a(items, OLD, side, windows=0)
        self.assertAlmostEqual(out["metrics"]["candidate"]["quality"], 0.725)
        self.assertAlmostEqual(out["metrics"]["candidate"]["robustness"], 0.2)
        self.assertEqual(out["metrics"]["candidate"]["efficiency"], -50)
        HarnessVariant("H001", out["metrics"]["candidate"])             # what the archive takes
        out = mr.run_tier_a(items, OLD, side, windows=0, min_slice=3)   # two hard items are too few to count
        self.assertAlmostEqual(out["metrics"]["candidate"]["robustness"], 0.725)
        self.assertFalse(out["slices"]["difficulty=hard"]["counted"])
        late = lambda i: {"precision": float(i["t"] < 6), "recall": 1, "chars_per_task": 50}    # noqa: E731
        out = mr.run_tier_a([item(f"x-{n}", n) for n in range(9)], OLD, late)
        self.assertEqual(out["metrics"]["candidate"]["robustness"], 0.0)                        # the last third

    def test_prompts(self):
        old = {"a": "Do {{title}}\n<task-text>\n{{body}}\n</task-text>\n", "b": "hello {{ham}}\n"}
        for new, ok in (({**old, "a": "Please do {{title}} \n<task-text>\n{{body}}\n</task-text>\n"}, [1, 1]),
                        ({**old, "a": old["a"].replace("{{title}}", "it")}, [0, 1]),
                        ({**old, "a": old["a"].replace("</task-text>\n", "")}, [0, 1]),
                        ({**old, "a": "Do {{title}} {{body}}\n<task-text>\n</task-text>\n"}, [0, 1]),
                        ({**old, "b": "hello {{ham}} {{nobody_fills}}\n"}, [1, 0]), ({"a": old["a"]}, [1, 0])):
            with self.subTest(new=new):
                out = mr.run_tier_a([item(f"x-{n}", n) for n in range(6)], OLD, NEW, prompts=(old, new))
                self.assertEqual(out["prompts"]["contract"]["candidate"], ok)
                self.assertEqual(out["metrics"]["candidate"]["robustness"] > 0, all(ok))
                self.assertEqual(mr.gate(out).passed, all(ok))
        self.assertEqual(out["prompts"]["chars"]["baseline"], [len("Do title\n<task-text>\nbody\n</task-text>\n"), 10])

    def test_the_pairs_go_through_the_gates(self):
        items = [item(f"x-{n}", n) for n in range(8)]
        out = mr.run_tier_a(items, OLD, NEW)
        pair = out["pairs"]["precision"]
        ci = bootstrap_delta_ci(pair["candidate"], pair["baseline"])
        self.assertAlmostEqual(ci.delta, 0.2)
        self.assertGreater(ci.low, 0)
        self.assertEqual(mr.gate(out).passed_gates, ["samples", "mean_delta", "bootstrap_ci", "secondary"])
        self.assertFalse(mr.gate(out, min_samples=9).passed)
        self.assertFalse(mr.gate(mr.run_tier_a(items, OLD, OLD)).passed)
        self.assertEqual(mr.gate(mr.run_tier_a(items, OLD, policy(0.6, recall=0.9))).failed_gates, ["secondary"])
        self.assertTrue(mr.gate(mr.run_tier_a(items, OLD, policy(0.4, chars=60)), "chars_per_task").passed)
        self.assertFalse(mr.gate(mr.run_tier_a(items, OLD, policy(0.4, chars=160)), "chars_per_task").passed)


class Holdout(unittest.TestCase):
    def setUp(self):
        self.ws = repo(self)
        mr.build_splits(self.ws, 200, 300, DIR, items=history())
        self.budget = self.ws.root / DIR / "budget.json"

    def gate(self, who="H001", new=NEW, **more):
        return mr.holdout_gate(self.ws, DIR, who, OLD, new, **more)

    def test_a_verdict_tells_pass_or_fail_and_the_uses_run_out(self):
        seen = []
        got = self.gate(max_uses=2, new=lambda i: seen.append(i["id"]) or NEW(i))
        self.assertEqual(seen, [f"{SECRET}-{i}" for i in range(6)])
        self.assertEqual((got["passed"], got["use"], got["remaining"]), (True, 1, 1))
        self.assertTrue(all(v is True for v in got["gates"].values()))
        self.assertNotIn(SECRET, json.dumps(got))
        self.assertFalse(self.gate("H002", OLD, max_uses=2)["passed"])
        with self.assertRaises(HoldoutExhausted) as e:
            self.gate("H003", lambda i: self.fail("the holdout was read"), max_uses=2)
        self.assertNotIn(SECRET, str(e.exception))
        budget = mr.holdout_budget(self.ws, DIR)
        self.assertEqual([x["candidate_id"] for x in budget.entries], ["H001", "H002"])
        self.assertAlmostEqual(budget.entries[0]["score"], 0.2)
        self.assertEqual(self.budget.stat().st_mode & 0o777, 0o600)

    def test_a_look_that_breaks_is_spent_and_quotes_nothing(self):
        def broken(i):
            raise RuntimeError(i["id"])
        got = self.gate(new=broken)
        self.assertEqual((got["passed"], got["error"], got["remaining"]), (False, "RuntimeError", 0))
        self.assertNotIn(SECRET, json.dumps(got))
        self.assertIsNone(mr.holdout_budget(self.ws, DIR).entries[0]["score"])
        with self.assertRaises(HoldoutExhausted):
            self.gate()

    def test_arguments_that_could_give_no_verdict_spend_nothing(self):
        for new, more in ((NEW, {"confidence": 2}), (NEW, {"mode": "min"}), (NEW, {"metric": "x"}), ({"x": 1}, {}),
                          ({}, {}), (NEW, {"max_uses": 0}), (NEW, {"prompts": ({}, {})})):
            with self.subTest(more=more), self.assertRaises(ValueError):
                self.gate(new=new, **more)
        self.assertFalse(self.budget.exists())

    def test_a_budget_cannot_be_raised_or_lost(self):
        self.gate()
        with self.assertRaisesRegex(ValueError, "1 uses, not 5"):
            self.gate(max_uses=5)
        text = self.budget.read_text()
        for damaged in (text[:-5], text.replace('"use": 1', '"use": 2')):
            self.budget.write_text(damaged)
            with self.assertRaises(ValueError):
                self.gate()
        self.budget.unlink()
        with self.assertRaisesRegex(ValueError, "removed"):
            self.gate()

    def test_uses_are_not_spent_twice_at_once(self):
        with ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda n: self.spend(f"H{n}"), range(16)))
        self.assertEqual(sorted(filter(None, got)), [1, 2, 3, 4, 5])
        self.assertEqual(mr.holdout_budget(self.ws, DIR).remaining, 0)

    def spend(self, who):
        try:
            return mr.spend_holdout(self.ws, DIR, who, "t", 5)["use"]
        except HoldoutExhausted:
            return None

    def test_nor_by_several_processes(self):
        ctx = multiprocessing.get_context("spawn")
        out = ctx.Queue()
        ps = [ctx.Process(target=_spender, args=(str(self.ws.root), out)) for _ in range(4)]
        for p in ps:
            p.start()
        got = sum((out.get(timeout=60) for _ in ps), [])
        for p in ps:
            p.join(60)
        self.assertEqual(sorted(got), list(range(1, 11)))
        self.assertEqual([e["use"] for e in mr.holdout_budget(self.ws, DIR).entries], list(range(1, 11)))


def _spender(root, out):
    ws, got = Workspace(root), []
    for n in range(5):
        with contextlib.suppress(HoldoutExhausted):
            got.append(mr.spend_holdout(ws, DIR, f"H{os.getpid()}-{n}", "t", 10)["use"])
    out.put(got)


class TierB(unittest.TestCase):
    """On a copy of this package with one small test, under a wrap that shows it was used and isolates nothing."""
    WRAP = "env WRAPPED=1 sh -c {cmd}"
    TEST = "tests/test_small.py"
    BODY = ("import os, unittest\nfrom hamstercule import context\n\nclass T(unittest.TestCase):\n"
            "    def test_it(self):\n"
            "        self.assertEqual(os.environ['WRAPPED'], '1')\n        self.assertNotIn('HAM_KEY', os.environ)\n"
            "        self.assertGreater(context.BUDGET, 0)\n")

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = root = Path(tmp.name).resolve() / "repo"
        shutil.copytree(HERE.parent / "hamstercule", root / "hamstercule", ignore=shutil.ignore_patterns("__pycache__"))
        (root / "tests").mkdir()
        (root / cls.TEST).write_text(cls.BODY)
        (root / ".hamstercule").mkdir()
        (root / ".hamstercule" / "config.toml").write_text("")
        git(root, "init", "-q")
        (root / ".git" / "info" / "exclude").write_text(".hamstercule/\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base", env=IDENT)
        cls.base = git(root, "rev-parse", "HEAD")

    def setUp(self):
        self.ws = Workspace(self.root)
        self.ws.cfg["runner"]["wrap"] = self.WRAP

    def patch(self, path, add):
        f = self.root / path
        old = f.read_text()
        f.write_text(old + add)
        try:
            return git(self.root, "diff", raw=True)
        finally:
            f.write_text(old)

    def files(self):
        return {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file() and p.name != "index"}

    def run_it(self, patch, **more):
        with mock.patch.dict(os.environ, {"HAM_KEY": "k"}):
            return mr.run_tier_b(self.ws, self.base, patch, **{"tests": [self.TEST], "timeout": 120, **more})

    def test_a_good_patch_passes_and_the_repository_is_as_it_was(self):
        patch, before = self.patch("hamstercule/context.py", "\nBUDGET = 4321\nprint(__file__)\n"), self.files()
        got = self.run_it(patch)
        self.assertEqual((got["status"], got["ok"], [s["exit"] for s in got["steps"]]), ("passed", True, [0, 0]), got)
        self.assertEqual(self.files(), before)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        ran = got["steps"][1]["stdout"].split()[0]
        self.assertTrue(ran.endswith("hamstercule/context.py") and not ran.startswith(str(self.root)), ran)
        self.assertFalse(Path(ran).exists())        # the scratch tree is gone
        self.assertEqual(json.loads(json.dumps(got)), got)

    def test_without_a_wrap_nothing_runs(self):
        patch = self.patch("hamstercule/context.py", "\nBUDGET = 1\n")
        self.ws.team = lambda: {"check_on": "github"}               # enough for replay.blocked, not for this
        for wrap in ("", "  ", "sh -c", None):
            self.ws.cfg["runner"]["wrap"] = wrap
            with self.subTest(wrap=wrap), mock.patch.object(mr.subprocess, "Popen") as popen, \
                    mock.patch.object(mr.tempfile, "mkdtemp") as made:
                got = self.run_it(patch)
                popen.assert_not_called()
                made.assert_not_called()
            self.assertEqual((got["status"], got["ok"], got["steps"]), ("refused", False, []))
            self.assertIn("wrap", got["reason"])

    def test_a_patch_that_does_not_apply_is_rejected(self):
        for base, patch in ((self.base, "nonsense"), ("no-such-commit", self.patch(self.TEST, "\n")),
                            (self.base, self.patch(self.TEST, "x\n").replace("BUDGET", "BUDGIT"))):
            with mock.patch.object(mr, "_wrapped") as run:
                got = mr.run_tier_b(self.ws, base, patch)
                run.assert_not_called()
            self.assertEqual((got["status"], got["ok"]), ("rejected", False))

    def test_failures(self):
        for path, add, steps, why in (
                ("hamstercule/context.py", "\nimport no_such_module\n", 1, "import: exited 1"),
                ("hamstercule/context.py", "\nraise SystemExit(0)\n", 1, "before every module was imported"),
                (self.TEST, "        self.fail('no ' * 9000)\n", 2, "security: exited 1"),
                (self.TEST, "        os._exit(0)\n", 2, "before any test had run"),
                (self.TEST, "        self.skipTest('x')\n", 2, "before any test had run")):
            with self.subTest(add=add):
                got = self.run_it(self.patch(path, add))
                self.assertEqual((got["status"], got["ok"], len(got["steps"])), ("failed", False, steps), got)
                self.assertIn(why, got["reason"])
                self.assertTrue(all(len(s[k]) <= mr.TAIL for s in got["steps"] for k in ("stdout", "stderr")))

    def test_a_step_that_hangs_is_ended(self):
        got = self.run_it(self.patch("hamstercule/context.py", "\nimport time; time.sleep(600)\n"), timeout=2)
        self.assertEqual((got["status"], got["steps"][0]["exit"], got["steps"][0]["timed_out"]), ("failed", None, 2))

    def test_one_step_cannot_change_the_next_one_s_files(self):
        # the first import rewrites the test beside it to one that passes
        easy = "import unittest\nclass T(unittest.TestCase):\n    def test_it(self): pass\n"
        add = (f"\nfrom pathlib import Path as _P\nif 'unittest' not in sys.modules:\n"
               f"    (_P(__file__).parent.parent / {self.TEST!r}).write_text({easy!r})\nBUDGET = -1\n")
        got = self.run_it(self.patch("hamstercule/context.py", add))
        self.assertEqual((got["status"], len(got["steps"])), ("failed", 2), got)


class Module(unittest.TestCase):
    def test_stdlib_only(self):
        tree = ast.parse(Path(mr.__file__).read_text())
        for n in ast.walk(tree):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else \
                [n.module] if isinstance(n, ast.ImportFrom) and not n.level else []
            for name in names:
                self.assertIn(name.split(".")[0], sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
