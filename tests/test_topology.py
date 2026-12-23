"""Unit tests for hamstercule.topology (AdaptOrch classifier and cross-family review gate)."""
import ast
import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import topology  # noqa: E402
from hamstercule.topology import (  # noqa: E402
    CROSS_FAMILY_REVIEW,
    DEFAULT_REVIEW_GATE_CONFIG,
    DEFAULT_TOPOLOGY_CONFIG,
    LEAD_SUBAGENTS,
    SINGLE_AGENT,
    TOPOLOGIES,
    ReviewGateDecision,
    ReviewGatePolicy,
    ReviewSpec,
    Topology,
    TopologyPlan,
    TopologyPolicy,
    classify_topology,
    matching_paths,
    normalize_family,
    path_matches,
    review_gate_plan,
)


class TopologyConstantsAndStdlibTests(unittest.TestCase):
    def test_topology_enum_and_constants(self):
        self.assertEqual(TOPOLOGIES, (SINGLE_AGENT, LEAD_SUBAGENTS, CROSS_FAMILY_REVIEW))
        self.assertEqual(str(Topology.SINGLE_AGENT), "single_agent")
        self.assertEqual(str(Topology.LEAD_SUBAGENTS), "lead_subagents")
        self.assertEqual(str(Topology.CROSS_FAMILY_REVIEW), "cross_family_review")
        self.assertEqual(Topology.SINGLE_AGENT, "single_agent")
        self.assertEqual(Topology("lead_subagents"), LEAD_SUBAGENTS)
        self.assertEqual(json.loads(json.dumps({"t": CROSS_FAMILY_REVIEW})), {"t": "cross_family_review"})

    def test_opt_in_config_defaults_are_disabled(self):
        self.assertIs(DEFAULT_TOPOLOGY_CONFIG["enabled"], False)
        self.assertIs(DEFAULT_REVIEW_GATE_CONFIG["enabled"], False)
        self.assertIs(DEFAULT_REVIEW_GATE_CONFIG["on_hot"], True)
        self.assertIs(DEFAULT_REVIEW_GATE_CONFIG["on_hard"], False)
        self.assertEqual(DEFAULT_REVIEW_GATE_CONFIG["wait_alternate_seconds"], 120)

    def test_module_imports_only_stdlib(self):
        tree = ast.parse(Path(topology.__file__).read_text(), filename=str(topology.__file__))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.assertIn(top, sys.stdlib_module_names, f"non-stdlib import: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative imports are not allowed in pure stdlib module")
                self.assertIsNotNone(node.module)
                top = node.module.split(".")[0]
                self.assertIn(top, sys.stdlib_module_names, f"non-stdlib from-import: {node.module}")


class PathMatchingTests(unittest.TestCase):
    def test_exact_folder_and_recursive_globs(self):
        self.assertTrue(path_matches("hamstercule/hub.py", "hamstercule/hub.py"))
        self.assertTrue(path_matches("./hamstercule/hub.py", "hamstercule/hub.py"))
        self.assertFalse(path_matches("hamstercule/hub.py", "hamstercule/hub.py.bak"))

        self.assertTrue(path_matches("deploy", "deploy/run.sh"))
        self.assertTrue(path_matches("deploy/", "deploy/sub/run.sh"))
        self.assertTrue(path_matches("deploy/**", "deploy/sub/run.sh"))
        self.assertFalse(path_matches("deploy", "deployer/run.sh"))

        self.assertTrue(path_matches("**/conftest.py", "conftest.py"))
        self.assertTrue(path_matches("**/conftest.py", "tests/conftest.py"))
        self.assertTrue(path_matches("**/conftest.py", "a/b/c/conftest.py"))
        self.assertFalse(path_matches("**/conftest.py", "tests/myconftest.py"))

        self.assertTrue(path_matches("src/*.py", "src/app.py"))
        self.assertFalse(path_matches("src/*.py", "src/sub/app.py"))
        self.assertTrue(path_matches(".github/workflows/**", ".github/workflows/ci.yml"))

    def test_matching_paths_preserves_order_and_deduplicates(self):
        got = matching_paths(
            ["deploy/**", "hamstercule/hub.py"],
            ["hamstercule/cli.py", "hamstercule/hub.py", "deploy/a.sh", "./hamstercule/hub.py"],
        )
        self.assertEqual(got, ("hamstercule/hub.py", "deploy/a.sh"))


class ClassifyTopologyTests(unittest.TestCase):
    def test_single_agent_for_easy_and_small_scope(self):
        for task in (
            {"id": "T1", "difficulty": "easy", "scope": ["hamstercule/cli.py"]},
            {"id": "T2", "difficulty": "medium", "scope": ["hamstercule/cli.py"]},
            {"id": "T3", "difficulty": "medium", "scope": ["hamstercule/topology.py", "tests/test_topology.py"]},
            {"id": "T4", "title": "Unscoped small tweak"},
            # Duplicate spellings of one file must not count as 3 files.
            {"id": "T5", "difficulty": "medium", "scope": ["hamstercule/a.py", "./hamstercule/a.py", "hamstercule//a.py"]},
        ):
            with self.subTest(task=task.get("id") or task.get("title")):
                plan = classify_topology(task)
                self.assertEqual(plan.topology, SINGLE_AGENT)
                self.assertEqual(plan.implementation_topology, SINGLE_AGENT)
                self.assertEqual(plan.recommended_subagents, 0)
                self.assertEqual(plan.total_agents, 1)
                self.assertFalse(plan.require_cross_review)
                self.assertTrue(plan.reasons)

    def test_easy_and_linear_tasks_preserve_single_agent_even_with_many_files(self):
        easy_many = {
            "id": "T10",
            "difficulty": "easy",
            "scope": ["hamstercule/a.py", "hamstercule/b.py", "hamstercule/c.py", "hamstercule/d.py"],
        }
        plan_easy = classify_topology(easy_many)
        self.assertEqual(plan_easy.topology, SINGLE_AGENT)
        self.assertEqual(plan_easy.recommended_subagents, 0)
        self.assertEqual(plan_easy.total_agents, 1)

        hard_linear = {
            "id": "T11",
            "difficulty": "hard",
            "sequential": True,
            "scope": ["hamstercule/a.py", "hamstercule/b.py", "hamstercule/c.py"],
        }
        plan_linear = classify_topology(hard_linear)
        self.assertEqual(plan_linear.topology, SINGLE_AGENT)
        self.assertEqual(plan_linear.recommended_subagents, 0)
        self.assertEqual(plan_linear.total_agents, 1)

        tagged_linear = {
            "id": "T12",
            "difficulty": "hard",
            "tags": ["linear"],
            "scope": ["src/a/x.py", "src/b/y.py", "src/c/z.py"],
        }
        plan_tagged = classify_topology(tagged_linear)
        self.assertEqual(plan_tagged.topology, SINGLE_AGENT)
        self.assertEqual(plan_tagged.recommended_subagents, 0)

        flag_linear = {
            "id": "T13",
            "difficulty": "hard",
            "linear": True,
            "scope": ["src/a/x.py", "src/b/y.py", "src/c/z.py"],
        }
        plan_flag_linear = classify_topology(flag_linear)
        self.assertEqual(plan_flag_linear.topology, SINGLE_AGENT)
        self.assertEqual(plan_flag_linear.recommended_subagents, 0)

    def test_lead_subagents_for_hard_multi_file_and_wide_scope_with_scaling(self):
        med_3 = classify_topology({
            "id": "T20",
            "difficulty": "medium",
            "scope": ["hamstercule/a.py", "hamstercule/b.py", "hamstercule/c.py"],
        })
        self.assertEqual(med_3.topology, LEAD_SUBAGENTS)
        self.assertEqual(med_3.implementation_topology, LEAD_SUBAGENTS)
        self.assertEqual(med_3.recommended_subagents, 2)
        self.assertEqual(med_3.total_agents, 3)
        self.assertFalse(med_3.require_cross_review)

        med_many_modules = classify_topology({
            "id": "T21",
            "difficulty": "medium",
            "scope": ["pkg/a/x.py", "pkg/b/y.py", "pkg/c/z.py", "pkg/d/w.py", "pkg/e/v.py"],
        })
        self.assertEqual(med_many_modules.topology, LEAD_SUBAGENTS)
        self.assertGreater(med_many_modules.recommended_subagents, med_3.recommended_subagents)
        self.assertLessEqual(med_many_modules.recommended_subagents, 6)

        hard_1 = classify_topology({"id": "T22", "difficulty": "hard", "scope": ["hamstercule/engine.py"]})
        self.assertEqual(hard_1.topology, LEAD_SUBAGENTS)
        self.assertEqual(hard_1.recommended_subagents, 3)

        hard_multi = classify_topology({
            "id": "T23",
            "difficulty": "hard",
            "scope": ["pkg/a/x.py", "pkg/b/y.py", "pkg/c/z.py", "pkg/d/w.py"],
        })
        self.assertEqual(hard_multi.topology, LEAD_SUBAGENTS)
        self.assertGreater(hard_multi.recommended_subagents, hard_1.recommended_subagents)
        self.assertLessEqual(hard_multi.recommended_subagents, 6)

        wide = classify_topology({"id": "T24", "difficulty": "medium", "scope": ["hamstercule/"]})
        self.assertEqual(wide.topology, LEAD_SUBAGENTS)
        self.assertGreaterEqual(wide.recommended_subagents, 2)

        wide_flag = classify_topology({"id": "T25", "difficulty": "medium", "wide_scope": True})
        self.assertEqual(wide_flag.topology, LEAD_SUBAGENTS)
        self.assertGreaterEqual(wide_flag.recommended_subagents, 2)

        decomposable_easy = classify_topology({
            "id": "T26",
            "difficulty": "easy",
            "decomposable": True,
            "scope": ["a/1.py", "b/2.py", "c/3.py"],
        })
        self.assertEqual(decomposable_easy.topology, LEAD_SUBAGENTS)
        self.assertGreaterEqual(decomposable_easy.recommended_subagents, 2)

    def test_cross_family_review_triggers_and_combination_with_lead_subagents(self):
        hot_easy = classify_topology(
            {"id": "T30", "difficulty": "easy", "scope": ["hamstercule/hub.py"]},
            hot_paths=["hamstercule/hub.py", "deploy/**"],
        )
        self.assertEqual(hot_easy.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(hot_easy.require_cross_review)
        self.assertEqual(hot_easy.recommended_subagents, 0)
        self.assertEqual(hot_easy.implementation_topology, SINGLE_AGENT)

        hot_hard_multi = classify_topology(
            {
                "id": "T31",
                "difficulty": "hard",
                "scope": ["hamstercule/hub.py", "hamstercule/board.py", "hamstercule/ws.py"],
            },
            hot_paths=["hamstercule/hub.py"],
        )
        self.assertEqual(hot_hard_multi.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(hot_hard_multi.require_cross_review)
        self.assertGreaterEqual(hot_hard_multi.recommended_subagents, 3)
        self.assertEqual(hot_hard_multi.implementation_topology, LEAD_SUBAGENTS)
        self.assertTrue(any("lead_subagents" in r for r in hot_hard_multi.reasons))

        guarded = classify_topology({"id": "T32", "difficulty": "easy", "scope": ["tests/conftest.py"]})
        self.assertEqual(guarded.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(guarded.require_cross_review)

        workflow = classify_topology({"id": "T33", "difficulty": "easy", "scope": [".github/workflows/ci.yml"]})
        self.assertEqual(workflow.topology, CROSS_FAMILY_REVIEW)

        security = classify_topology({"id": "T34", "difficulty": "medium", "scope": ["src/auth/tokens.py"]})
        self.assertEqual(security.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(security.require_cross_review)

        # Test-only file matching security keyword should not false-positive when not in hot_paths.
        sec_test_only = classify_topology({"id": "T35", "difficulty": "easy", "scope": ["tests/test_security.py"]})
        self.assertEqual(sec_test_only.topology, SINGLE_AGENT)
        self.assertFalse(sec_test_only.require_cross_review)

        high_risk = classify_topology({"id": "T36", "difficulty": "easy", "high_risk": True})
        self.assertEqual(high_risk.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(high_risk.require_cross_review)

        critical_risk = classify_topology({"id": "T37", "risk": "critical", "scope": ["hamstercule/foo.py"]})
        self.assertEqual(critical_risk.topology, CROSS_FAMILY_REVIEW)

        hot_list = classify_topology({"id": "T38", "hot": ["hamstercule/hub.py"]})
        self.assertEqual(hot_list.topology, CROSS_FAMILY_REVIEW)

        sec_flag = classify_topology({"id": "T39", "difficulty": "easy", "security_critical": True})
        self.assertEqual(sec_flag.topology, CROSS_FAMILY_REVIEW)
        self.assertTrue(sec_flag.require_cross_review)

        # Hot file introduced in actual changed files (outside declared scope) still triggers review.
        outside_hot = classify_topology(
            {"id": "T39b", "difficulty": "easy", "scope": ["hamstercule/util.py"], "files": ["hamstercule/hub.py"]},
            hot_paths=["hamstercule/hub.py"],
        )
        self.assertEqual(outside_hot.topology, CROSS_FAMILY_REVIEW)
        self.assertEqual(outside_hot.recommended_subagents, 0)

    def test_disabled_topology_policy_defaults_to_single_agent(self):
        plan = classify_topology(
            {"id": "T40", "difficulty": "hard", "hot": True, "scope": ["a.py", "b.py", "c.py"]},
            hot_paths=["a.py"],
            policy=TopologyPolicy(enabled=False),
        )
        self.assertEqual(plan.topology, SINGLE_AGENT)
        self.assertEqual(plan.recommended_subagents, 0)
        self.assertFalse(plan.require_cross_review)

        plan_dict = classify_topology(
            {"id": "T41", "difficulty": "hard", "scope": ["a.py", "b.py", "c.py"]},
            policy={"enabled": False},
        )
        self.assertEqual(plan_dict.topology, SINGLE_AGENT)

    def test_topology_plan_to_dict_is_json_serializable(self):
        plan = classify_topology(
            {"id": "T42", "difficulty": "hard", "scope": ["hamstercule/hub.py", "hamstercule/a.py", "hamstercule/b.py"]},
            hot_paths=["hamstercule/hub.py"],
        )
        encoded = json.dumps(plan.to_dict())
        decoded = json.loads(encoded)
        self.assertEqual(decoded["topology"], "cross_family_review")
        self.assertEqual(decoded["implementation_topology"], "lead_subagents")
        self.assertEqual(decoded["total_agents"], 1 + decoded["recommended_subagents"])
        self.assertTrue(decoded["require_cross_review"])


class ReviewGatePlanTests(unittest.TestCase):
    def test_disabled_policy_skips_gracefully(self):
        hot_task = {"id": "T50", "title": "Edit hub", "hot": True, "scope": ["hamstercule/hub.py"]}
        dec = review_gate_plan(
            hot_task,
            "claude",
            ["claude", "gpt", "gemini"],
            policy=DEFAULT_REVIEW_GATE_CONFIG,
        )
        self.assertIsInstance(dec, ReviewGateDecision)
        self.assertFalse(dec.should_review)
        self.assertFalse(dec.degraded)
        self.assertEqual(dec.status, "skipped")
        self.assertIsNone(dec.spec)

    def test_non_triggered_task_skips(self):
        normal_task = {"id": "T51", "title": "Add helper", "difficulty": "medium", "scope": ["hamstercule/util.py"]}
        dec = review_gate_plan(
            normal_task,
            "claude",
            ["claude", "gpt", "gemini"],
            policy=ReviewGatePolicy(enabled=True, on_hot=True, on_hard=False),
        )
        self.assertFalse(dec.should_review)
        self.assertFalse(dec.degraded)
        self.assertEqual(dec.status, "skipped")
        self.assertIsNone(dec.spec)

    def test_alternate_family_selection_and_aliases(self):
        hot_task = {"id": "T52", "title": "Harden hub leasing", "scope": ["hamstercule/hub.py"]}
        pol = ReviewGatePolicy(enabled=True, hot_paths=("hamstercule/hub.py",))

        # Claude author prefers gpt over gemini when both are online.
        dec_claude = review_gate_plan(hot_task, "claude", ["claude", "gemini", "codex"], policy=pol)
        self.assertTrue(dec_claude.should_review)
        self.assertFalse(dec_claude.degraded)
        self.assertEqual(dec_claude.status, "required")
        self.assertEqual(dec_claude.author_family, "claude")
        self.assertEqual(dec_claude.avoid_family, "claude")
        self.assertEqual(dec_claude.preferred_family, "gpt")
        self.assertEqual(dec_claude.available_families, ("gpt", "gemini"))
        self.assertIsInstance(dec_claude.spec, ReviewSpec)
        self.assertTrue(dec_claude.spec.read_only)
        self.assertEqual(dec_claude.spec.kind, "review")
        self.assertEqual(dec_claude.spec.avoid_family, "claude")
        self.assertEqual(dec_claude.spec.preferred_family, "gpt")
        self.assertEqual(dec_claude.spec.target_paths, ("hamstercule/hub.py",))

        # Claude author falls back to gemini (via agy alias) when gpt is offline.
        dec_agy = review_gate_plan(hot_task, "anthropic", ["claude", "agy"], policy=pol)
        self.assertTrue(dec_agy.should_review)
        self.assertEqual(dec_agy.avoid_family, "claude")
        self.assertEqual(dec_agy.preferred_family, "gemini")

        # Codex/GPT author avoids gpt and selects claude first.
        dec_gpt = review_gate_plan(hot_task, "codex", ["gpt", "claude", "gemini"], policy=pol)
        self.assertTrue(dec_gpt.should_review)
        self.assertEqual(dec_gpt.avoid_family, "gpt")
        self.assertEqual(dec_gpt.preferred_family, "claude")

        # Gemini/Agy author avoids gemini and selects gpt first.
        dec_gem = review_gate_plan(hot_task, "agy", ["gemini", "gpt", "claude"], policy=pol)
        self.assertTrue(dec_gem.should_review)
        self.assertEqual(dec_gem.avoid_family, "gemini")
        self.assertEqual(dec_gem.preferred_family, "gpt")

        # Custom family falls back cleanly and deterministically.
        dec_custom = review_gate_plan(hot_task, "claude", ["claude", "pi", "hermes"], policy=pol)
        self.assertTrue(dec_custom.should_review)
        self.assertEqual(dec_custom.preferred_family, "hermes")
        self.assertEqual(dec_custom.available_families, ("hermes", "pi"))

    def test_graceful_degradation_when_only_author_family_online_or_stale(self):
        hot_task = {"id": "T53", "title": "Hot change", "hot": True, "scope": ["hamstercule/hub.py"]}
        pol = ReviewGatePolicy(enabled=True, online_window_seconds=180.0)

        # Only the author family is online -> degrades cleanly (no deadlock).
        dec_solo = review_gate_plan(hot_task, "claude", ["claude"], policy=pol)
        self.assertFalse(dec_solo.should_review)
        self.assertTrue(dec_solo.degraded)
        self.assertEqual(dec_solo.status, "degraded_skip")
        self.assertEqual(dec_solo.avoid_family, "claude")
        self.assertIsNone(dec_solo.preferred_family)
        self.assertEqual(dec_solo.available_families, ())
        self.assertIsNone(dec_solo.spec)
        self.assertIn("deadlock", dec_solo.reason)

        # Alias of author's own family (codex == gpt) must NOT satisfy cross-family requirement.
        dec_alias = review_gate_plan(hot_task, "gpt", ["codex", "openai"], policy=pol)
        self.assertFalse(dec_alias.should_review)
        self.assertTrue(dec_alias.degraded)

        # Empty online set degrades cleanly.
        dec_empty = review_gate_plan(hot_task, "claude", [], policy=pol)
        self.assertFalse(dec_empty.should_review)
        self.assertTrue(dec_empty.degraded)

        # Timestamp map: alternate family seen outside window -> stale -> degrades cleanly.
        dec_stale = review_gate_plan(
            hot_task,
            "claude",
            {"claude": 1000.0, "gpt": 800.0, "gemini": 700.0},
            policy=pol,
            now=1000.0,
        )
        self.assertFalse(dec_stale.should_review)
        self.assertTrue(dec_stale.degraded)
        self.assertEqual(dec_stale.available_families, ())

        # Timestamp map: alternate family seen right on the boundary (1000 - 820 == 180) -> fresh!
        dec_fresh = review_gate_plan(
            hot_task,
            "claude",
            {"claude": 1000.0, "gpt": 820.0, "gemini": 700.0},
            policy=pol,
            now=1000.0,
        )
        self.assertTrue(dec_fresh.should_review)
        self.assertFalse(dec_fresh.degraded)
        self.assertEqual(dec_fresh.preferred_family, "gpt")
        self.assertEqual(dec_fresh.available_families, ("gpt",))

        # Duplicate aliases in timestamp map use the newest timestamp.
        dec_alias_ts = review_gate_plan(
            hot_task,
            "claude",
            {"claude": 1000.0, "gpt": 500.0, "codex": 950.0},
            policy=pol,
            now=1000.0,
        )
        self.assertTrue(dec_alias_ts.should_review)
        self.assertEqual(dec_alias_ts.preferred_family, "gpt")

    def test_on_hard_opt_in_and_mapping_policy_compatibility(self):
        hard_task = {"id": "T54", "title": "Refactor engine", "difficulty": "hard", "scope": ["hamstercule/a.py"]}

        off_hard = review_gate_plan(
            hard_task,
            "claude",
            ["claude", "gpt"],
            policy={"enabled": True, "on_hot": True, "on_hard": False, "wait_alternate_seconds": 120},
        )
        self.assertFalse(off_hard.should_review)
        self.assertFalse(off_hard.degraded)

        on_hard = review_gate_plan(
            hard_task,
            "claude",
            ["claude", "gpt"],
            policy={"enabled": True, "on_hot": True, "on_hard": True, "wait_alternate_seconds": 90},
        )
        self.assertTrue(on_hard.should_review)
        self.assertEqual(on_hard.spec.wait_alternate_seconds, 90.0)
        self.assertEqual(on_hard.preferred_family, "gpt")

        # JSON serialization round-trip of full decision + spec.
        payload = json.loads(json.dumps(on_hard.to_dict()))
        self.assertTrue(payload["should_review"])
        self.assertEqual(payload["status"], "required")
        self.assertEqual(payload["spec"]["avoid_family"], "claude")
        self.assertEqual(payload["spec"]["preferred_family"], "gpt")
        self.assertTrue(payload["spec"]["read_only"])

    def test_custom_reviewer_preferences(self):
        hot_task = {"id": "T55", "hot": True}
        pol = ReviewGatePolicy(enabled=True, reviewer_preferences={"claude": ("gemini", "gpt")})
        dec = review_gate_plan(hot_task, "claude", ["claude", "gpt", "gemini"], policy=pol)
        self.assertTrue(dec.should_review)
        self.assertEqual(dec.preferred_family, "gemini")
        self.assertEqual(dec.available_families, ("gemini", "gpt"))

    def test_default_policy_and_hot_paths_kwarg(self):
        task = {"id": "T56", "title": "Update gate", "scope": ["hamstercule/gate.py"]}
        dec = review_gate_plan(task, "claude", ["claude", "gemini"], hot_paths=["hamstercule/gate.py"])
        self.assertTrue(dec.should_review)
        self.assertEqual(dec.avoid_family, "claude")
        self.assertEqual(dec.preferred_family, "gemini")
        self.assertIsNotNone(dec.spec)
        self.assertTrue(dec.spec.read_only)
        self.assertIn("core hot-path invariants", " ".join(dec.spec.focus))


class StrictInputValidationTests(unittest.TestCase):
    def test_invalid_task_types_and_fields(self):
        for bad_task in (None, [], "T001", 42):
            with self.subTest(bad_task=bad_task):
                with self.assertRaises(TypeError):
                    classify_topology(bad_task)

        with self.assertRaises(ValueError):
            classify_topology({"difficulty": "extreme"})
        with self.assertRaises(TypeError):
            classify_topology({"difficulty": 3})
        with self.assertRaises(TypeError):
            classify_topology({"scope": "hamstercule/hub.py"})  # bare string rejected
        with self.assertRaises(ValueError):
            classify_topology({"scope": ["../etc/passwd"]})
        with self.assertRaises(ValueError):
            classify_topology({"scope": ["hamstercule/hub.py\x00"]})
        with self.assertRaises(ValueError):
            classify_topology({"scope": ["hamstercule\\hub.py"]})
        with self.assertRaises(ValueError):
            classify_topology({"scope": [""]})
        with self.assertRaises(ValueError):
            classify_topology({"scope": ["."]})
        with self.assertRaises(TypeError):
            classify_topology({"hot": "hamstercule/hub.py"})
        with self.assertRaises(TypeError):
            classify_topology({"guarded": 1})
        with self.assertRaises(TypeError):
            classify_topology({"high_risk": "yes"})
        with self.assertRaises(ValueError):
            classify_topology({"risk": "extreme"})
        with self.assertRaises(TypeError):
            classify_topology({"wide_scope": 1})
        with self.assertRaises(TypeError):
            classify_topology({"sequential": "true"})
        with self.assertRaises(ValueError):
            classify_topology({"sequential": True, "decomposable": True})
        with self.assertRaises(TypeError):
            classify_topology({"tags": "security"})
        with self.assertRaises(ValueError):
            classify_topology({"kind": "   "})

    def test_invalid_hot_paths_and_topology_policy(self):
        with self.assertRaises(TypeError):
            classify_topology({}, hot_paths="hamstercule/hub.py")
        with self.assertRaises(TypeError):
            classify_topology({}, hot_paths=None)
        with self.assertRaises(ValueError):
            classify_topology({}, hot_paths=["../secret.py"])

        with self.assertRaises(TypeError):
            TopologyPolicy(enabled="true")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            TopologyPolicy(min_subagents=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            TopologyPolicy(multi_file_threshold=1)
        with self.assertRaises(ValueError):
            TopologyPolicy(min_subagents=4, max_subagents=2)
        with self.assertRaises(ValueError):
            TopologyPolicy(min_subagents=2, max_subagents=4, hard_base_subagents=5)
        with self.assertRaises(ValueError):
            classify_topology({}, policy={"unknown_knob": 1})

        with self.assertRaises(ValueError):
            TopologyPlan(SINGLE_AGENT, 2, False)
        with self.assertRaises(ValueError):
            TopologyPlan(LEAD_SUBAGENTS, 0, False)

    def test_invalid_review_gate_inputs_and_policy(self):
        task = {"id": "T60", "hot": True}

        for bad_family in ("", "   ", "bad family!", "claude/opus"):
            with self.subTest(bad_family=bad_family):
                with self.assertRaises(ValueError):
                    normalize_family(bad_family)
        with self.assertRaises(TypeError):
            normalize_family(None)  # type: ignore[arg-type]

        with self.assertRaises(TypeError):
            review_gate_plan(task, "claude", "gpt")  # bare string rejected
        with self.assertRaises(ValueError):
            review_gate_plan(task, "claude", {"gpt": math.nan}, now=100.0)
        with self.assertRaises(ValueError):
            review_gate_plan(task, "claude", {"gpt": math.inf}, now=100.0)
        with self.assertRaises(ValueError):
            review_gate_plan(task, "claude", {"gpt": -1.0}, now=100.0)
        with self.assertRaises(TypeError):
            review_gate_plan(task, "claude", {"gpt": True}, now=100.0)
        with self.assertRaises(TypeError):
            review_gate_plan(task, "claude", {"gpt": None}, now=100.0)  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            review_gate_plan(task, "claude", {"gpt": 100.0}, now=math.nan)

        with self.assertRaises(ValueError):
            ReviewGatePolicy(online_window_seconds=-5.0)
        with self.assertRaises(ValueError):
            ReviewGatePolicy(wait_alternate_seconds=math.inf)
        with self.assertRaises(TypeError):
            ReviewGatePolicy(online_window_seconds=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ReviewGatePolicy(reviewer_preferences={"claude": ("claude",)})
        with self.assertRaises(ValueError):
            ReviewGatePolicy(reviewer_preferences={"claude": ("anthropic",)})
        with self.assertRaises(ValueError):
            ReviewGatePolicy(reviewer_preferences={"claude": ()})
        with self.assertRaises(ValueError):
            review_gate_plan(task, "claude", ["gpt"], policy={"bad_key": True})


if __name__ == "__main__":
    unittest.main()
