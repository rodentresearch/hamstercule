"""routing.py: which program, model, effort and copies a task gets."""
import ast
import json
import sys
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import drive, routing  # noqa: E402
from hamstercule.routing import RouteDecision, RouteRule, RoutingError, RoutingPolicy, resolve_route  # noqa: E402

TOML = """
[[routing.rules]]
effort = "medium"

[[routing.rules]]
kind = "research"
harness = ["agy", "gemini"]
agy_model = "flash"
copies = 0

[[routing.rules]]
role = "worker"
kind = "do"
harness = ["claude", "codex"]
model = "sonnet"
codex_model = "gpt-6"

[[routing.rules]]
role = "worker"
kind = "do"
difficulty = "hard"
harness = ["claude", "codex"]
model = "opus"
effort = "high"
copies = 3

[[routing.rules]]
role = "verifier"
harness = "claude"
model = "opus"
codex_model = "gpt-6"
"""
POLICY = RoutingPolicy.from_dict(tomllib.loads(TOML)["routing"])
ALL = ["claude", "codex", "agy", "gemini"]
HARD = {"role": "worker", "kind": "do", "difficulty": "hard"}
EASY = {**HARD, "difficulty": "easy"}
RESEARCH = {"role": "worker", "kind": "research", "difficulty": "hard"}
VERIFY = {"role": "verifier", "kind": "review"}


def short(d: RouteDecision):
    return d.harness, d.model, d.effort, d.copies


class Precedence(unittest.TestCase):
    def test_most_specific_wins_whatever_the_order(self):
        for policy in (POLICY, RoutingPolicy(POLICY.rules[::-1])):
            hard = resolve_route(policy, HARD, ALL)
            self.assertEqual(short(hard), ("claude", "opus", "high", 3))
            self.assertEqual(hard.matched_rule, POLICY.rules[3])
            self.assertIsNone(hard.fallback_reason)
            self.assertEqual(short(resolve_route(policy, EASY, ALL)), ("claude", "sonnet", None, None))
            self.assertEqual(short(resolve_route(policy, RESEARCH, ALL)), ("agy", "flash", None, 0))
            self.assertEqual(short(resolve_route(policy, {"role": "steward"}, ALL)), ("claude", None, "medium", None))

    def test_ties_go_to_the_first_declared(self):
        a, b = RouteRule(role="worker", effort="low"), RouteRule(kind="do", effort="max")
        self.assertIs(resolve_route(RoutingPolicy((a, b)), HARD, ALL).matched_rule, a)
        self.assertIs(resolve_route(RoutingPolicy((b, a)), HARD, ALL).matched_rule, b)

    def test_unsaid_difficulty_matches_no_rule_that_asks_for_one(self):
        policy = RoutingPolicy((RouteRule(difficulty="hard", effort="max"),))
        for task in ({}, {"difficulty": None}, {"difficulty": ""}, {"difficulty": "easy"}):
            self.assertIsNone(resolve_route(policy, task, ALL).matched_rule)

    def test_defaults_fill_only_what_the_rule_leaves_out(self):
        hint = {"model": "haiku", "codex_model": "gpt-6-luna", "effort": "low", "copies": 2}
        self.assertEqual(short(resolve_route(POLICY, HARD, ALL, defaults=hint)), ("claude", "opus", "high", 3))
        self.assertEqual(short(resolve_route(POLICY, RESEARCH, ALL, defaults=hint)), ("agy", "flash", "low", 0))
        self.assertEqual(short(resolve_route(None, HARD, ALL, defaults=hint)), ("claude", "haiku", "low", 2))
        self.assertEqual(short(resolve_route(None, HARD, ["codex"], defaults=hint)), ("codex", "gpt-6-luna", "low", 2))
        self.assertEqual(resolve_route({}, HARD, ALL, defaults={"harness": "gemini"}).harness, "gemini")
        self.assertEqual(resolve_route(None, HARD, ALL), RouteDecision("claude"))

    def test_a_models_table_as_defaults(self):
        run = RoutingPolicy.from_models({"worker": {"model": "opus", "effort": "high"}, "prover": {},
                                         "default": {"model": "sonnet", "agy_model": "flash"}})
        self.assertEqual(short(resolve_route(None, HARD, ALL, defaults=run)), ("claude", "opus", "high", None))
        self.assertEqual(resolve_route(None, {"role": "prover"}, ALL, defaults=run).model, "sonnet")
        self.assertEqual(resolve_route(None, {"role": "scout"}, ["agy"], defaults=run).model, "flash")


class Fallback(unittest.TestCase):
    def test_absent_program(self):
        d = resolve_route(POLICY, EASY, ["gemini", "codex"])
        self.assertEqual(short(d), ("codex", "gpt-6", None, None))
        self.assertEqual(d.fallback_reason, "claude is not available")
        d = resolve_route(POLICY, HARD, ["gemini"])         # none the rule names: still a program that is there
        self.assertEqual(short(d), ("gemini", None, "high", 3))
        self.assertIn("codex is not available", d.fallback_reason)
        self.assertIn("model opus is not for gemini", d.fallback_reason)

    def test_cooling_down(self):
        d = resolve_route(POLICY, RESEARCH, ALL, cooling_down={"agy"})
        self.assertEqual((d.harness, d.model), ("gemini", None))
        self.assertEqual(d.fallback_reason, "agy is cooling down")
        self.assertEqual(resolve_route(POLICY, RESEARCH, ALL, cooling_down={"agy", "gemini"}).harness, "claude")
        d = resolve_route(POLICY, RESEARCH, ["claude", "agy"], cooling_down=["claude", "agy"])
        self.assertEqual(d.harness, "agy")
        self.assertEqual(d.fallback_reason, "every available program is cooling down")

    def test_other_family_for_a_check(self):
        self.assertEqual(resolve_route(POLICY, VERIFY, ALL, avoid_family="gpt").harness, "claude")
        d = resolve_route(POLICY, VERIFY, ALL, avoid_family="claude")
        self.assertEqual((d.harness, d.model), ("codex", "gpt-6"))
        self.assertIn("claude is of the avoided family claude", d.fallback_reason)
        self.assertEqual(resolve_route(POLICY, RESEARCH, ["gemini", "agy", "codex"], avoid_family="gemini").harness,
                         "codex")                               # both programs of the family are passed over
        self.assertEqual(resolve_route(POLICY, VERIFY, ALL, avoid_family={"claude", "gpt"}).harness, "agy")
        d = resolve_route(POLICY, VERIFY, ["claude", "mine"], {"mine": "claude"}, avoid_family="claude")
        self.assertEqual(d.harness, "claude")                   # nothing else: the check is still done
        self.assertIn("no eligible program outside the avoided family claude", d.fallback_reason)

    def test_cooling_down_outweighs_the_family(self):
        d = resolve_route(POLICY, VERIFY, ["claude", "codex"], cooling_down=["codex"], avoid_family="claude")
        self.assertEqual(d.harness, "claude")
        d = resolve_route(POLICY, VERIFY, ["claude", "codex"], cooling_down=["codex", "claude"], avoid_family="claude")
        self.assertEqual(d.harness, "codex")

    def test_a_set_of_programs_has_a_fixed_order(self):
        self.assertEqual(resolve_route(None, {}, {"gemini", "codex", "agy"}).harness, "agy")

    def test_families_agree_with_the_drivers(self):
        for name, h in drive.HARNESSES.items():
            self.assertEqual(routing.FAMILIES.get(name, name), h.family, name)


class Validation(unittest.TestCase):
    def test_bad_rules(self):
        for bad in ({"copies": -1}, {"copies": True}, {"copies": 1.5}, {"copies": "2"}, {"harness": []},
                    {"harness": ""}, {"harness": 3}, {"harness": ["claude", None]}, {"harness": {"claude": 1}},
                    {"harness": "rm -rf"}, {"model": ""}, {"model": 5}, {"codex_model": 5}, {"_model": "x"},
                    {"effort": "huge"}, {"effort": 1}, {"difficulty": "brutal"}, {"role": 1}, {"role": ""},
                    {"kind": ["do"]}, {"modle": "opus"}, {1: 2}, "claude", None):
            with self.subTest(bad), self.assertRaisesRegex(RoutingError, r"routing\.rules\[1\]"):
                RoutingPolicy.from_dict({"rules": [{}, bad]})
        with self.assertRaises(RoutingError):
            RouteRule(copies=-1)                    # built by hand: checked the same

    def test_bad_policies(self):
        for bad in ([], "x", {"rules": {}}, {"rules": "x"}, {"rule": []}):
            with self.subTest(bad), self.assertRaises(RoutingError):
                RoutingPolicy.from_dict(bad)
        for bad in ([], {"worker": "opus"}, {"worker": {"role": "x"}}, {"worker": {"effort": "huge"}}):
            with self.subTest(bad), self.assertRaises(RoutingError):
                RoutingPolicy.from_models(bad)
        with self.assertRaises(RoutingError):
            RoutingPolicy(({"role": "worker"},))

    def test_bad_requests(self):
        for args, more in (((HARD, []), {}), ((HARD, "claude"), {}), ((HARD, None), {}), ((HARD, [1]), {}),
                           (("worker", ALL), {}), (({"role": 5}, ALL), {}), ((HARD, ALL), {"cooling_down": "claude"}),
                           ((HARD, ALL), {"harness_families": ["gpt"]}), ((HARD, ALL), {"avoid_family": 7}),
                           ((HARD, ALL), {"defaults": {"copies": -2}}), ((HARD, ALL), {"defaults": "opus"})):
            with self.subTest(args=args, **more), self.assertRaises(RoutingError):
                resolve_route(POLICY, *args, **more)


class Plain(unittest.TestCase):
    def test_toml_and_json_give_the_same_policy_and_keep_it(self):
        plain = tomllib.loads(TOML)["routing"]
        self.assertEqual(POLICY.to_dict(), plain)
        self.assertEqual(RoutingPolicy.from_dict(json.loads(json.dumps(POLICY.to_dict()))), POLICY)

    def test_wildcards(self):
        anything = {"role": "*", "kind": None, "difficulty": "*", "harness": "*"}
        self.assertEqual(RouteRule.from_dict(anything), RouteRule())
        self.assertEqual(RoutingPolicy.from_dict(None), RoutingPolicy())

    def test_stdlib_only(self):
        tree = ast.parse(Path(routing.__file__).read_text())
        used = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        used |= {"." * n.level + (n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual({u.split(".")[0] for u in used}, sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
