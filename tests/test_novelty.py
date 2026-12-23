import ast
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import novelty
from hamstercule.novelty import ast_similarity, check_novelty, fingerprint, profile, similarity, token_similarity

BUBBLE = '''
def sort(items):
    """Sort by swapping neighbours."""
    out = list(items)
    for i in range(len(out)):
        for j in range(len(out) - i - 1):
            if out[j] > out[j + 1]:
                out[j], out[j + 1] = out[j + 1], out[j]
    return out
'''
RENAMED = '''
def sort(xs):
    res = list(xs)
    for a in range(len(res)):
        for b in range(len(res) - a - 1):
            if res[b] > res[b + 1]:
                res[b], res[b + 1] = res[b + 1], res[b]
    return res
'''
COMMENTED = '''# a new idea

def sort( items ):
    """Something else."""
    out = list(items)   # copy

    for i in range(len(out)):
        for j in range(len(out)-i-1):
            # swap
            if (out[j] > out[j+1]):
                out[j], out[j+1] = out[j+1], out[j]
    return out
'''
MERGE = '''
def sort(items):
    if len(items) < 2:
        return list(items)
    mid = len(items) // 2
    left, right = sort(items[:mid]), sort(items[mid:])
    out = []
    while left and right:
        out.append(left.pop(0) if left[0] <= right[0] else right.pop(0))
    return out + left + right
'''
C = 'int add(int a, int b) {\n    return a + b;\n}\n'
BROKEN = 'def f(x:\n    return x + 1\n'
DIFF = '''diff --git a/m.py b/m.py
index 111..222 100644
--- a/m.py
+++ b/m.py
@@ -10,5 +10,5 @@ def step():
     a = 1
-    rate = base * 0.5
+    rate = base * decay ** step
+    total = rate + momentum * previous
     b = 2
'''


def same(a, b):
    return similarity(a, b)[0] == 1.0


class Python(unittest.TestCase):
    def test_cosmetic_rewrites_are_identical(self):
        for other in (BUBBLE, RENAMED, COMMENTED, BUBBLE.replace("\n", "\r\n"), "\ufeff" + BUBBLE):
            v = check_novelty(other, {"P1": BUBBLE})
            self.assertEqual((v.novel, v.similarity, v.nearest_id), (False, 1.0, "P1"))
            self.assertEqual(v.method_scores, {"tokens": 1.0, "ast": 1.0})
            self.assertEqual(fingerprint(other), fingerprint(BUBBLE))

    def test_a_different_algorithm_is_novel(self):
        v = check_novelty(MERGE, {"P1": BUBBLE})
        self.assertTrue(v.novel)
        self.assertLess(v.similarity, 0.5)

    def test_renames_in_every_kind_of_scope(self):
        for a, b in (
            ("n = 3\nfor i in range(n): print(i)", "k = 3\nfor q in range(k): print(q)"),
            ("def f(a, *b, c=1, **d): return a, b, c, d", "def f(w, *x, y=1, **z): return w, x, y, z"),
            ("def f(v): return [x * y for x in v for y in x if y]", "def f(q): return [a * b for a in q for b in a if b]"),
            ("def f(v): return {k: w for k, w in v}", "def f(q): return {a: b for a, b in q}"),
            ("f = lambda x: x + 1", "g = lambda y: y + 1"),
            ("def f():\n def g(x): return x\n return g", "def f():\n def h(y): return y\n return h"),
            ("def f():\n n = 0\n def g():\n  nonlocal n\n  n += 1", "def f():\n m = 0\n def h():\n  nonlocal m\n  m += 1"),
            ("n = 0\ndef f():\n global n\n n += 1", "m = 0\ndef f():\n global m\n m += 1"),
            ("try: pass\nexcept E as e: print(e)", "try: pass\nexcept E as err: print(err)"),
            ("def f(v):\n if any((y := x) for x in v): return y", "def f(q):\n if any((b := a) for a in q): return b"),
            ("def f(v):\n match v:\n  case [a, *b]: return a, b\n  case {'k': c, **d}: return c, d",
             "def f(q):\n match q:\n  case [w, *x]: return w, x\n  case {'k': y, **z}: return y, z"),
            ("def f(x): return f'{x} is {x!r}'", "def f(y): return f'{y} is {y!r}'"),
            ('def f():\n "doc"', "def f(): pass"),
        ):
            self.assertTrue(same(a, b), (a, b))

    def test_what_changes_behaviour_or_interface_is_not_cosmetic(self):
        for a, b in (
            ("def f(a, b): return a - b", "def f(a, b): return b - a"),
            ("def f(a, b): return a - b", "def f(a, b): return a + b"),
            ("def f(a): return a * 0.1", "def f(a): return a * 0.2"),
            ("def f(a): return a * 1", "def f(a): return a * 1.0"),
            ("def f(a): return sin(a)", "def f(a): return cos(a)"),
            ("def f(a): return a.min", "def f(a): return a.max"),
            ("def encode(a): return a", "def decode(a): return a"),
            ("class A:\n x = 1", "class A:\n y = 1"),
            ("f(); f()", "f()"),
            # The class's x is not the one its method sees.
            ("def f(x):\n class A:\n  x = 1\n  def g(self): return x", "def f(y):\n class A:\n  x = 1\n  def g(self): return x"),
        ):
            score, by = similarity(a, b)
            self.assertLess(score, 1.0, (a, b))
            self.assertLess(by["ast"], 1.0, (a, b))

    def test_a_renamed_copy_with_a_small_edit_stays_near(self):
        self.assertGreater(similarity(BUBBLE, RENAMED.replace("return res", "return res[:]"))[0], 0.8)


class OtherText(unittest.TestCase):
    def test_not_python_falls_back_to_tokens(self):
        v = check_novelty("// add\nint add(int a,int b)\n{ return a + b; /* sum */ }", {"c": C})
        self.assertEqual((v.novel, v.similarity, v.method_scores["ast"]), (False, 1.0, None))
        self.assertTrue(check_novelty("void main() {\n  puts(\"hi\");\n}", {"c": C}).novel)
        self.assertLess(token_similarity("#include <a.h>\n" + C, "#include <b.h>\n" + C), 1.0)

    def test_broken_python(self):
        self.assertIsNone(ast_similarity(BROKEN, BUBBLE))
        self.assertTrue(same(BROKEN, "def f(x:  # why\n  return x+1"))
        self.assertLess(similarity(BROKEN, BUBBLE)[0], 0.5)
        self.assertLess(similarity(BROKEN + "y = a // b\n", BROKEN + "y = a // c\n")[0], 1.0)

    def test_input_the_parser_refuses(self):
        for text in ("x = 1\0", "(" * 5000, "-" * 100000 + "1", "\ud800"):
            self.assertIsNone(ast_similarity(text, BUBBLE))
            self.assertTrue(same(text, text))

    def test_empty_text(self):
        self.assertTrue(same("", "  \n# only a comment\n"))
        self.assertEqual(similarity("", BUBBLE)[0], 0.0)

    def test_text_is_required(self):
        with self.assertRaises(TypeError):
            check_novelty(None, {})


class Diffs(unittest.TestCase):
    def test_position_context_and_comments_do_not_count(self):
        moved = (DIFF.replace("@@ -10,5 +10,5 @@ def step():", "@@ -90,3 +95,4 @@").replace("index 111..222", "index 3..4")
                 .replace("     a = 1\n", "").replace("** step", "** step  # decays"))
        self.assertTrue(same(DIFF, moved))
        self.assertEqual(fingerprint(DIFF), fingerprint(moved))

    def test_a_different_change_in_the_same_place(self):
        other = DIFF.replace("base * decay ** step", "max(floor, cosine(epoch))").replace(
            "total = rate + momentum * previous", "clip(gradients)")
        self.assertTrue(check_novelty(other, {"P1": DIFF}).novel)

    def test_direction_and_file_count(self):
        lines = DIFF.split("\n")
        undo = "\n".join({"-": "+", "+": "-"}[s[0]] + s[1:] if s[:5] in ("-    ", "+    ") else s for s in lines)
        self.assertLess(similarity(DIFF, undo)[0], 0.5)
        self.assertLess(similarity(DIFF, DIFF.replace("m.py", "n.py"))[0], 1.0)

    def test_removed_and_added_lines_that_look_like_headers(self):
        diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n--- old note\n+++ new\n select 1\n"
        self.assertEqual(novelty._changes(diff), [("q.sql", "-", "-- old note"), ("q.sql", "+", "++ new")])

    def test_a_diff_that_creates_a_file_is_near_that_file(self):
        body = BUBBLE.strip("\n").split("\n")
        diff = f"--- /dev/null\n+++ b/s.py\n@@ -0,0 +1,{len(body)} @@\n" + "\n".join("+" + s for s in body)
        self.assertFalse(check_novelty(diff, {"P1": RENAMED}).novel)

    def test_code_that_quotes_a_diff_is_code(self):
        self.assertFalse(novelty.is_diff(f"D = '''{DIFF}'''"))

    def test_empty_diff_has_no_ast_and_matches_itself(self):
        empty = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1,1 +1,1 @@\n x = 1\n"
        self.assertIsNone(ast_similarity(empty, BUBBLE))
        self.assertEqual(similarity(empty, BUBBLE)[0], 0.0)
        self.assertTrue(same(empty, empty))
        self.assertEqual(fingerprint(empty), fingerprint(empty))

    def test_multi_file_diff(self):
        second = DIFF.replace("m.py", "other.py").replace("base * 0.5", "alpha + 1").replace("decay ** step", "beta")
        multi = DIFF + second
        self.assertEqual(fingerprint(multi), fingerprint(multi.replace("@@ -10,5 +10,5 @@ def step():", "@@ -50,2 +50,3 @@")))
        self.assertLess(similarity(multi, DIFF)[0], 1.0)
        self.assertGreater(similarity(multi, DIFF)[0], 0.2)


class Verdict(unittest.TestCase):
    def test_empty_archive(self):
        for archive in ({}, [], iter(())):
            v = check_novelty(BUBBLE, archive)
            self.assertEqual((v.novel, v.similarity, v.nearest_id), (True, 0.0, None))
            json.dumps(v.to_dict())

    def test_to_dict_is_json(self):
        d = check_novelty(BUBBLE, {"P1": C}).to_dict()
        self.assertEqual(json.loads(json.dumps(d)), d)
        self.assertEqual(set(d), {"novel", "similarity", "nearest_id", "method_scores", "reason"})

    def test_threshold_is_inclusive(self):
        near = RENAMED.replace("return res", "return res[:]")
        score = similarity(near, BUBBLE)[0]
        self.assertTrue(0 < score < 1)
        self.assertFalse(check_novelty(near, {"P1": BUBBLE}, threshold=score).novel)
        self.assertTrue(check_novelty(near, {"P1": BUBBLE}, threshold=score + 1e-9).novel)
        self.assertFalse(check_novelty(BUBBLE, {"P1": BUBBLE}, threshold=1.0).novel)
        self.assertFalse(check_novelty(BUBBLE, {"P1": C}, threshold=0).novel)

    def test_ties_go_to_the_lowest_id_in_any_order(self):
        rows = [("b", BUBBLE), ("a", RENAMED), ("c", MERGE)]
        for archive in (rows, rows[::-1], dict(rows)):
            self.assertEqual(check_novelty(BUBBLE, archive).nearest_id, "a")
        self.assertEqual(check_novelty(BUBBLE, [("1", BUBBLE), (10, BUBBLE), (9, BUBBLE)]).nearest_id, 9)

    def test_nearest_wins_over_a_lower_id(self):
        self.assertEqual(check_novelty(BUBBLE, {"a": MERGE, "z": RENAMED}).nearest_id, "z")

    def test_weights(self):
        by = similarity(MERGE, BUBBLE)[1]
        for name in by:
            self.assertEqual(check_novelty(MERGE, {"P": BUBBLE}, weights={name: 2}).similarity, by[name])
        self.assertAlmostEqual(similarity(MERGE, BUBBLE, {"tokens": 3, "ast": 1})[0], (3 * by["tokens"] + by["ast"]) / 4)
        # The tree does not apply to C, so the tokens decide.
        self.assertEqual(check_novelty(C, {"P": C}, weights={"ast": 1}).similarity, 1.0)

    def test_bad_settings_are_refused(self):
        for kw in ({"threshold": 1.1}, {"threshold": -0.1}, {"threshold": float("nan")}, {"threshold": True},
                   {"weights": {"embed": 1}}, {"weights": {"ast": -1, "tokens": 2}}, {"weights": {"ast": 0}},
                   {"weights": {}}, {"weights": {"ast": float("inf")}}, {"weights": {"tokens": True}}):
            with self.assertRaises(ValueError):
                check_novelty(BUBBLE, {}, **kw)

    def test_verdict_is_deterministic_and_matches_precomputed_profiles(self):
        archive_raw = [("b", BUBBLE), ("a", RENAMED), ("c", MERGE)]
        archive_prof = [(cid, profile(src)) for cid, src in archive_raw]
        v1 = check_novelty(COMMENTED, archive_raw)
        v2 = check_novelty(profile(COMMENTED), archive_prof)
        self.assertEqual(v1, v2)
        self.assertIsInstance(v1.novel, bool)
        self.assertIsInstance(v1.similarity, float)
        self.assertTrue(0.0 <= v1.similarity <= 1.0)
        self.assertTrue(v1.reason)

    def test_records_and_profiles(self):
        archive = [{"id": 1, "code": profile(MERGE)}, {"id": 2, "diff": DIFF}, {"id": 3, "code": BUBBLE}]
        self.assertEqual(check_novelty({"code": RENAMED}, archive).nearest_id, 3)
        with self.assertRaises(TypeError):
            check_novelty(BUBBLE, [{"code": BUBBLE}])
        with self.assertRaises(ValueError):
            check_novelty({"id": 1}, {})

    def test_only_the_standard_library(self):
        tree = ast.parse(Path(novelty.__file__).read_text())
        for n in ast.walk(tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                self.assertFalse(getattr(n, "level", 0))
                for name in [n.module] if isinstance(n, ast.ImportFrom) else [a.name for a in n.names]:
                    self.assertIn(name.split(".")[0], sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
