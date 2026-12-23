import ast
import json
import random
import sys
import unittest
from itertools import combinations
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import ablation
from hamstercule.ablation import (AblationPlan, Block, Selection, Trial, check_python_syntax, classify_block,
                                  decompose_diff, reconstruct, select_pruned_subset)

BASE = '''"""Doc."""
import os

RATE = 1


def fit(x):
    a = x
    b = a
    return b


def score(x):
    return x


if __name__ == "__main__":
    fit(1)
'''
CAND = '''"""Doc."""
import os
import sys

RATE = 2


def fit(x):
    a = x + 1
    b = a
    return b * 2


# helps score
@staticmethod
def extra(x):
    return x


def score(x):
    return x


if __name__ == "__main__":
    fit(1)
'''


def ids(blocks):
    return [b.id for b in blocks]


def named(blocks):
    return {b.symbol: b for b in blocks}


def cut(old, new, path="m.py", **kw):
    return decompose_diff({path: old}, {path: new}, **kw)


def rebuilt(old, blocks, keep, path="m.py"):
    return reconstruct({path: old}, blocks, keep)[path]


def flat(n):
    """`n` one-line changes in one text file, far enough apart to be a block each."""
    base = "".join(f"line {i}\n" for i in range(n * 10))
    cand = "".join(f"LINE {i}\n" if i % 10 == 0 else f"line {i}\n" for i in range(n * 10))
    return {"a.txt": base}, {"a.txt": cand}


class Semantic(unittest.TestCase):
    def test_one_block_a_symbol(self):
        blocks = cut(BASE, CAND)
        self.assertEqual([(b.id, b.symbol) for b in blocks],
                         [("B01", "imports"), ("B02", "RATE"), ("B03", "fit"), ("B04", "extra")])
        self.assertEqual({b.kind for b in blocks}, {"py_symbol"})
        self.assertEqual([b.priority for b in blocks], ["low_drop", "normal", "normal", "normal"])
        self.assertEqual(len(named(blocks)["fit"].edits), 2)            # both hunks of one function
        self.assertEqual(named(blocks)["fit"].size, 4)
        self.assertEqual(blocks, cut(BASE, CAND))

    def test_dropping_an_added_function_takes_its_comment_decorator_and_blank_lines(self):
        blocks = cut(BASE, CAND)
        extra = CAND[CAND.index("# helps score"):CAND.index("def score")]
        self.assertEqual(rebuilt(BASE, blocks, ["B01", "B02", "B03"]), CAND.replace(extra, ""))

    def test_neighbouring_new_functions_are_separate_blocks(self):
        new = BASE.replace("def score", "def one():\n    pass\n\n\ndef two():\n    pass\n\n\ndef score")
        blocks = cut(BASE, new)
        self.assertEqual([b.symbol for b in blocks], ["one", "two"])
        self.assertEqual(rebuilt(BASE, blocks, ["B02"]), new.replace("def one():\n    pass\n\n\n", ""))

    def test_blank_lines_go_with_the_change_beside_them(self):
        blocks = cut("def f():\n    pass\n", "def g():\n    pass\n\n\ndef f():\n    pass\n")
        self.assertEqual([b.symbol for b in blocks], ["g"])
        self.assertEqual([b.symbol for b in cut("a = 1\nb = 2\n", "a = 1\n\nb = 2\n")], ["<blank lines>"])

    def test_a_moved_function_is_one_block(self):
        f, g, h = ("def %s():\n    return '%s'\n" % (n, n) for n in "fgh")
        blocks = cut(f + g + h, g + h + f)
        self.assertEqual([b.symbol for b in blocks], ["f"])
        self.assertEqual(len(blocks[0].edits), 2)

    def test_a_long_class_is_cut_into_methods_and_a_short_one_is_not(self):
        def source(n, a, b):
            pad = "".join(f"        y{i} = {i}\n" for i in range(n))
            return f"class Net(Base):\n    # sizes\n    width = 1\n\n    def a(self):\n{pad}        return {a}\n\n" \
                   f"    def b(self):\n        return {b}\n"
        blocks = cut(source(90, 1, 1), source(90, 2, 2))
        self.assertEqual([b.symbol for b in blocks], ["Net.a", "Net.b"])
        self.assertEqual(rebuilt(source(90, 1, 1), blocks, ["B02"]), source(90, 1, 2))
        self.assertEqual([b.symbol for b in cut(source(3, 1, 1), source(3, 2, 2))], ["Net"])
        self.assertEqual([b.symbol for b in cut("x = 1\n", "x = 1\n" + source(90, 1, 1))], ["Net"])

    def test_statements_on_one_line_and_property_pairs_stay_together(self):
        self.assertEqual(len(cut("a = 1; b = 2\n", "a = 2; b = 3\n")), 1)
        pair = "class C:\n" + "    z = 0\n" * 90 + \
               "    @property\n    def x(self):\n        return {0}\n\n    @x.setter\n    def x(self, v):\n        {0}\n"
        self.assertEqual([b.symbol for b in cut(pair.format(1), pair.format(2))], ["C.x"])

    def test_an_added_statement_among_like_ones_is_the_only_change(self):
        old = "print(1)\nprint(2)\nprint(3)\n"
        blocks = cut(old, "print(1)\nprint(9)\nprint(2)\nprint(3)\n")
        self.assertEqual([(b.symbol, b.added, b.removed) for b in blocks], [("<expr>", 1, 0)])


class OtherFiles(unittest.TestCase):
    def test_hunks_three_lines_apart_are_one_block(self):
        old = "".join(f"{i}\n" for i in range(20))
        near = cut(old, old.replace("\n5\n", "\nX\n").replace("\n9\n", "\nY\n"), "a.txt")
        self.assertEqual([(b.kind, len(b.edits)) for b in near], [("hunk", 2)])
        far = cut(old, old.replace("\n5\n", "\nX\n").replace("\n10\n", "\nY\n"), "a.txt")
        self.assertEqual([(b.kind, len(b.edits)) for b in far], [("hunk", 1)] * 2)

    def test_python_that_does_not_parse_and_other_granularities(self):
        self.assertEqual({b.kind for b in cut("def f(:\n  1\n", "def f(:\n  2\n")}, {"hunk"})
        self.assertEqual({b.kind for b in cut(BASE, CAND, granularity="hunk")}, {"hunk"})
        self.assertEqual([b.kind for b in cut(BASE, CAND, granularity="file")], ["file"])
        for bad in ({"granularity": "line"}, {"max_blocks": 0}, {"max_blocks": True}):
            with self.assertRaises(ValueError):
                cut(BASE, CAND, **bad)

    def test_whole_files_are_one_block_each(self):
        base = {"bin": b"\0\1", "latin": b"caf\xe9\n", "gone.py": "x = 1\n", "same": "s", "empty": ""}
        cand = {"bin": b"\0\2", "latin": b"caf\xe8\n", "new.py": "y = 1\nz = 2\n", "same": "s", "empty": "", "e2": ""}
        blocks = decompose_diff(base, cand)
        self.assertEqual([(b.path, b.kind) for b in blocks],
                         [("bin", "binary_file"), ("e2", "file_add"), ("gone.py", "file_del"),
                          ("latin", "binary_file"), ("new.py", "file_add")])
        self.assertEqual(reconstruct(base, blocks, ids(blocks)), cand)
        self.assertEqual(reconstruct(base, blocks, []), base)
        some = reconstruct(base, blocks, ["B03", "B04"])
        self.assertEqual(some, {"bin": b"\0\1", "latin": b"caf\xe8\n", "same": "s", "empty": ""})

    def test_a_file_that_became_a_directory_is_kept_whole(self):
        blocks = decompose_diff({"a": "1", "c/d": "1", "x": "1"}, {"a/b/c": "1", "c": "1", "y": "1"})
        self.assertEqual({b.path for b in blocks if b.status == "ablatable"}, {"x", "y"})

    def test_python_that_ast_cannot_place_goes_by_hunk(self):
        for old in ("x" + ".a" * 3000 + " = 1\n", "# coding: unicode_escape\nx = 1\\ny = 2\\nz = 1\n"):
            new = old.replace("= 1\n", "= 4\n")
            blocks = cut(old, new)
            self.assertEqual({b.kind for b in blocks}, {"hunk"})
            self.assertEqual(rebuilt(old, blocks, ids(blocks)), new)

    def test_a_large_file_is_never_cut_or_dropped(self):
        base, cand = {"a.txt": "a\n" * 20, "b.txt": "b\n"}, {"a.txt": "c\n" * 20, "b.txt": "d\n"}
        with mock.patch.object(ablation, "LARGE", 30):
            blocks = decompose_diff(base, cand, max_blocks=1)
        self.assertEqual([(b.kind, b.status) for b in blocks], [("large_file", "unablated_kept"), ("hunk", "ablatable")])
        self.assertEqual(reconstruct(base, blocks, ids(blocks)), cand)


class Cap(unittest.TestCase):
    def test_the_closest_blocks_of_a_file_join_first(self):
        old = "".join(f"{i}\n" for i in range(60))
        new = old
        for i in (5, 11, 40):
            new = new.replace(f"\n{i}\n", f"\nX{i}\n")
        blocks = cut(old, new, "a.txt", max_blocks=2)
        self.assertEqual([[e.old_lo for e in b.edits] for b in blocks], [[5, 11], [40]])
        self.assertEqual({b.status for b in blocks}, {"ablatable"})

    def test_the_smallest_files_over_the_cap_are_kept_untested(self):
        base = {f"f{i}": "a\n" for i in range(5)}
        cand = {f"f{i}": "b\n" * (i + 1) for i in range(5)}
        blocks = decompose_diff(base, cand, max_blocks=2)
        self.assertEqual([b.path for b in blocks if b.status == "ablatable"], ["f3", "f4"])
        seen = []
        got = select_pruned_subset(AblationPlan(blocks, 1.0, 0.0), base, lambda f, keep: seen.append(keep) or 1.0)
        self.assertEqual(got.keep, ("B01", "B02", "B03"))
        self.assertTrue(all({"B01", "B02", "B03"} <= set(k) for k in seen))


class Reconstruct(unittest.TestCase):
    def test_every_subset_in_any_order(self):
        blocks = cut(BASE, CAND)
        parts = {"B01": ("import os\n", "import os\nimport sys\n"), "B02": ("RATE = 1", "RATE = 2"),
                 "B03": ("a = x\n    b = a\n    return b\n", "a = x + 1\n    b = a\n    return b * 2\n"),
                 "B04": ("def score", CAND[CAND.index("# helps"):CAND.index("def score")] + "def score")}
        for n in range(5):
            for keep in combinations(parts, n):
                want = BASE
                for i in keep:
                    want = want.replace(*parts[i])
                self.assertEqual(rebuilt(BASE, blocks, keep), want)
                self.assertEqual(rebuilt(BASE, blocks[::-1], keep[::-1]), want)

    def test_random_changes_come_back_exactly(self):
        rand = random.Random(7)
        lines = ["import os", "x = 1", "x = 2", "", "", "# c", "def f():", "    return 1", "    # end", "class C:",
                 "    def m(self):", "        pass", "@dec", "print(1)", "a = 1; b = 2", "'''", "\x0c", "\u2028y = 3"]
        parsed = 0
        for _ in range(3000):
            def source():
                eol = rand.choice(["\n", "\n", "\r\n", "\r"])
                return eol.join(rand.choice(lines) for _ in range(rand.randrange(12))) + rand.choice(["", eol])
            old, new = source(), source()
            parsed += not check_python_syntax({"a.py": old, "b.py": new})
            with mock.patch.object(ablation, "BIG_CLASS", rand.choice([1, 80])):
                blocks = cut(old, new, granularity=rand.choice(["semantic", "semantic", "hunk"]),
                             max_blocks=rand.choice([1, 3, 50]))
            self.assertEqual(rebuilt(old, blocks, ids(blocks)), new)
            self.assertEqual(rebuilt(old, blocks, []), old)
            keep = [i for i in ids(blocks) if rand.random() < 0.5]
            shuffled = rand.sample(blocks, len(blocks))
            self.assertEqual(rebuilt(old, blocks, keep), rebuilt(old, shuffled, keep[::-1]))
        self.assertGreater(parsed, 50)

    def test_lines_do_not_run_together_when_one_side_has_no_last_newline(self):
        old, new = "a = 1", "a = 1\nb = 2\nc = 3"
        blocks = cut(old, new)
        self.assertEqual([b.symbol for b in blocks], ["b", "c"])
        self.assertEqual(rebuilt(old, blocks, ["B02"]), "a = 1\nc = 3")

    def test_the_wrong_base_or_id_is_refused(self):
        blocks = cut(BASE, CAND)
        for base, keep in (({"m.py": BASE + "\n"}, ["B01"]), ({}, ["B01"]), ({"m.py": BASE}, ["B99"])):
            with self.assertRaises(ValueError):
                reconstruct(base, blocks, keep)
        with self.assertRaises(ValueError):
            reconstruct({"m.py": BASE}, blocks + blocks[:1], [])
        with self.assertRaises(TypeError):
            decompose_diff({"m.py": None}, {"m.py": CAND})

    def test_bytes_stay_bytes(self):
        blocks = cut(BASE.encode(), CAND.encode())
        self.assertEqual(rebuilt(BASE.encode(), blocks, ids(blocks)), CAND.encode())


class Syntax(unittest.TestCase):
    def test_what_does_not_compile_is_named(self):
        bad = check_python_syntax({"a.py": "x = 1\n", "b.py": "x = (\n", "c.txt": "x = (", "d.py": "return 1\n",
                                   "e.py": b"\0"})
        self.assertEqual(sorted(bad), ["b.py", "d.py", "e.py"])
        self.assertIn("line", bad["b.py"])

    def test_a_block_the_syntax_needs_costs_no_evaluation(self):
        gap = "\n" * 6
        base, cand = {"a.py": f"x = 1{gap}y = 1\n"}, {"a.py": f"x = (1,{gap})\n"}
        plan = AblationPlan(decompose_diff(base, cand, granularity="hunk"), 1.0, 0.0)
        self.assertEqual(len(plan.blocks), 2)
        got = select_pruned_subset(plan, base, lambda f, keep: self.fail("scored a variant that does not compile"))
        self.assertEqual(set(got.classes.values()), {"required_structural"})
        self.assertEqual((got.adopted, plan.evals_used), (False, 0))

    def test_a_winner_that_never_compiled_is_not_blamed_on_a_block(self):
        gap = "\n" * 6
        base, cand = {"a.py": f"print 1{gap}print 2\n"}, {"a.py": f"print 3{gap}print 4\n"}
        plan = AblationPlan(decompose_diff(base, cand), 1.0, 0.0)
        got = select_pruned_subset(plan, base, lambda f, keep: 1.0 if "B01" in keep else 0.5)
        self.assertEqual((got.classes["B01"], got.stripped), ("essential", ("B02",)))


class Classify(unittest.TestCase):
    def test_both_directions(self):
        for mode, sign in (("max", 1), ("min", -1)):
            for without, want in ((0.0, "essential"), (5.0, "essential"), (6.0, "beneficial"), (9.0, "neutral_cargo_cult"),
                                  (10.0, "neutral_cargo_cult"), (11.0, "neutral_cargo_cult"), (12.0, "harmful")):
                self.assertEqual(classify_block(sign * without, sign * 10.0, 0.0, mode, keep_margin=1.0), want)
        self.assertEqual(classify_block(9.0, 10.0, 0.0, min_delta=1.0), "neutral_cargo_cult")
        self.assertEqual(classify_block(0.0, 10.0), "beneficial")       # no incumbent: no win to have half of

    def test_no_score(self):
        self.assertEqual(classify_block({"ok": False, "error": "evaluator exited 1"}, 1.0), "required_structural")
        self.assertEqual(classify_block({"ok": False, "error": "evaluator timed out after 5s"}, 1.0), "timeout_kept")
        self.assertEqual(classify_block({"ok": False, "timed_out": True}, 1.0), "timeout_kept")
        for v in (None, float("nan"), float("inf"), True):
            self.assertEqual(classify_block(v, 1.0), "required_structural")
        for bad in ({"mode": "satisfy"}, {"keep_margin": -1}, {"min_delta": float("nan")}):
            with self.assertRaises(ValueError):
                classify_block(1.0, 1.0, **bad)


class Select(unittest.TestCase):
    def run_plan(self, score, n=4, **kw):
        """Select over `n` blocks scored by `score(set of blocks kept)`; the selection, the plan and what was scored."""
        base, cand = flat(n)
        plan, seen = AblationPlan(decompose_diff(base, cand, max_blocks=64), **{"win_score": 1.0, "incumbent_score": 0.0,
                                                                              **kw}), []

        def evaluate(files, keep):
            self.assertEqual(files, reconstruct(base, plan.blocks, keep))
            seen.append(keep)
            return score(set(keep))
        return select_pruned_subset(plan, base, evaluate), plan, seen

    def test_what_earned_nothing_goes(self):
        for mode, sign in (("max", 1), ("min", -1)):
            got, plan, seen = self.run_plan(lambda k: sign * (0.8 * ("B01" in k) + 0.2 * ("B02" in k) - 0.5 * ("B04" in k)),
                                            mode=mode, win_score=sign * 0.5, keep_margin=0.01)
            self.assertEqual(got.classes, {"B01": "essential", "B02": "beneficial", "B03": "neutral_cargo_cult",
                                           "B04": "harmful"})
            self.assertEqual((got.done, got.adopted, got.keep, got.stripped, got.score),
                             (True, True, ("B01", "B02"), ("B03", "B04"), sign * 1.0))
            self.assertEqual(len(seen), 5)
            self.assertAlmostEqual(got.contributions["B04"], -0.5)

    def test_harmful_blocks_stay_when_asked(self):
        got, _, _ = self.run_plan(lambda k: 1.0 * ("B01" in k) + 0.5 * ("B02" not in k), n=2, prune_harmful=False)
        self.assertEqual((got.adopted, got.classes["B02"]), (False, "harmful"))

    def test_all_needed(self):
        got, _, seen = self.run_plan(lambda k: len(k) / 4)
        self.assertEqual((got.adopted, got.keep, got.score, len(seen)), (False, ("B01", "B02", "B03", "B04"), 1.0, 4))

    def test_two_that_stand_in_for_each_other(self):
        got, _, _ = self.run_plan(lambda k: 1.0 if "B01" in k and k & {"B02", "B03"} else 0.0)
        self.assertEqual(got.stripped, ("B02", "B04"))
        self.assertEqual(got.classes, {"B01": "essential", "B02": "neutral_cargo_cult", "B03": "coupled_kept",
                                       "B04": "neutral_cargo_cult"})
        self.assertEqual((got.adopted, got.score), (True, 1.0))

    def test_the_most_harmful_is_tried_first(self):
        # B03 hurts most; without it B02 is needed.
        got, _, _ = self.run_plan(lambda k: 1.0 + 0.5 * ("B03" not in k) + 0.1 * ("B02" not in k)
                                  - 2 * (not k & {"B02", "B03"}), n=3)
        self.assertEqual(got.stripped, ("B01", "B03"))
        self.assertEqual(got.classes["B02"], "coupled_kept")

    def test_a_pruned_patch_must_hold_the_score_and_beat_the_incumbent(self):
        lose = {"keep_margin": 0.1, "n": 2}
        def score(k):
            return 1.0 - 0.05 * (2 - len(k))
        self.assertFalse(self.run_plan(score, **lose)[0].adopted)
        self.assertTrue(self.run_plan(score, drop_tolerance=0.2, **lose)[0].adopted)
        self.assertEqual(self.run_plan(score, drop_tolerance=0.2, incumbent_score=0.92, **lose)[0].keep, ("B02",))
        self.assertFalse(self.run_plan(score, drop_tolerance=0.2, incumbent_score=0.92, min_delta=0.05, **lose)[0].adopted)

    def test_failures_and_timeouts_keep_the_block(self):
        def score(k):
            if "B01" not in k:
                return {"ok": False, "error": "evaluator exited 1"}
            if "B02" not in k:
                return {"ok": False, "error": "evaluator timed out after 9s", "seconds": 9}
            return {"ok": True, "score": 1.0, "seconds": 1}
        got, _, _ = self.run_plan(score)
        self.assertEqual([got.classes[i] for i in ("B01", "B02")], ["required_structural", "timeout_kept"])
        self.assertEqual(got.stripped, ("B03", "B04"))

    def test_the_evaluations_are_capped_and_the_win_survives(self):
        # One is kept back for the combined patch once there is something to drop.
        got, _, seen = self.run_plan(lambda k: 1.0, n=6, max_evals=4)
        self.assertEqual(len(seen), 4)
        self.assertEqual((got.adopted, got.stripped, got.classes["B04"]), (True, ("B01", "B02", "B03"), "unablated_kept"))
        # A single droppable block was already scored alone.
        got, _, seen = self.run_plan(lambda k: 1.0, max_evals=1)
        self.assertEqual((len(seen), got.stripped), (1, ("B01",)))
        # The fallback stops at the cap with what it has.
        got, _, seen = self.run_plan(lambda k: 1.0 if len(k) > 3 else 0.0, n=5, max_evals=6)
        self.assertEqual((len(seen), got.adopted, len(got.stripped)), (6, True, 1))
        got, _, seen = self.run_plan(lambda k: {"ok": True, "score": len(k) / 4, "seconds": 5}, max_seconds=9)
        self.assertEqual((len(seen), got.adopted), (2, False))
        self.assertIn("limits", got.reason)

    def test_the_incumbent_is_never_scored_as_a_pruned_win(self):
        got, _, seen = self.run_plan(lambda k: 1.0, n=3, incumbent_score=None)
        self.assertEqual((got.keep, got.classes["B03"]), (("B03",), "coupled_kept"))
        self.assertNotIn((), seen)
        got, _, seen = self.run_plan(lambda k: 1.0, n=1, min_blocks=1)
        self.assertEqual((got.adopted, seen), (False, []))

    def test_a_timeout_counts_against_the_time_even_when_only_its_message_says_how_long(self):
        got, _, seen = self.run_plan(lambda k: {"ok": False, "error": "evaluator timed out after 600s"}, max_seconds=100)
        self.assertEqual((len(seen), got.adopted), (1, False))

    def test_too_few_blocks_cost_nothing(self):
        got, _, seen = self.run_plan(lambda k: 1.0, n=1)
        self.assertEqual((got.done, got.adopted, seen), (True, False, []))

    def test_imports_are_left_for_last(self):
        plan = AblationPlan(cut(BASE, CAND), 1.0, 0.0)
        self.assertEqual(plan.ablatable, ["B02", "B03", "B04", "B01"])

    def test_one_step_at_a_time_through_json_ends_the_same(self):
        def score(k):
            return 1.0 if "B01" in k and k & {"B02", "B03"} else 0.0
        whole, plan, seen = self.run_plan(score)
        base, _ = flat(4)
        text, asked = AblationPlan(plan.blocks, 1.0, 0.0).to_json(), []
        while True:
            step = AblationPlan.from_json(text)
            got = select_pruned_subset(step, base)
            if got.done:
                break
            asked.append(got.needs)
            step.record(got.needs, score(set(got.needs)))
            text = step.to_json()
        self.assertEqual((got, asked), (whole, seen))
        self.assertEqual(step, plan)

    def test_an_evaluator_that_raises_loses_nothing(self):
        base, cand = flat(3)
        plan, calls = AblationPlan(decompose_diff(base, cand), 1.0, 0.0), []

        def evaluate(files, keep):
            calls.append(keep)
            if len(calls) == 2:
                raise ConnectionError("no verdict")
            return 1.0
        with self.assertRaises(ConnectionError):
            select_pruned_subset(plan, base, evaluate)
        self.assertEqual(len(plan.trials), 1)
        self.assertEqual(select_pruned_subset(plan, base, evaluate).stripped, ("B01", "B02"))
        self.assertEqual(calls[1], calls[2])
        self.assertEqual(len(calls), 5)


class Json(unittest.TestCase):
    def test_round_trip(self):
        base = {"m.py": BASE, "bin": b"\xff\0", "gone": "x"}
        blocks = decompose_diff(base, {"m.py": CAND.replace("\n", "\r\n"), "bin": b"\xfe\0", "new": "\u00e9"})
        plan = AblationPlan(blocks, 2, 1.5, "min", keep_margin=0.1)
        plan.record(plan.ids[1:], 1.25)
        plan.record(plan.ids[:1], {"ok": False, "error": "evaluator timed out after 5s", "seconds": 5})
        back = AblationPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
        self.assertEqual(back, plan)
        self.assertEqual(back.to_json(), plan.to_json())
        self.assertEqual(reconstruct(base, back.blocks, back.ids), reconstruct(base, blocks, ids(blocks)))
        got = select_pruned_subset(plan, base)
        self.assertEqual(Selection.from_dict(json.loads(json.dumps(got.to_dict()))), got)
        self.assertEqual(plan.trials[plan.ids[1:]], Trial("scored", 1.25))

    def test_bad_settings_are_refused(self):
        blocks = cut(BASE, CAND)
        for bad in ({"win_score": float("nan")}, {"win_score": None}, {"incumbent_score": True}, {"mode": "satisfy"},
                    {"max_evals": 0}, {"min_blocks": 0}, {"drop_tolerance": -1}, {"max_seconds": float("inf")},
                    {"blocks": blocks * 2}):
            with self.assertRaises(ValueError):
                AblationPlan(**{"blocks": blocks, "win_score": 1.0, **bad})
        with self.assertRaises(ValueError):
            AblationPlan(blocks, 1.0).record(["B99"], 1.0)

    def test_only_the_standard_library(self):
        used = set()
        for n in ast.walk(ast.parse(Path(ablation.__file__).read_text())):
            if isinstance(n, ast.ImportFrom):
                self.assertFalse(n.level)
                used.add(n.module)
            elif isinstance(n, ast.Import):
                used.update(a.name for a in n.names)
        self.assertEqual(used, {"__future__", "ast", "dataclasses", "difflib", "hashlib", "json"})


if __name__ == "__main__":
    unittest.main()
