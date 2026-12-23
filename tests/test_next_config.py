"""Config settings for audit sampling, pairing, node compute limits and the wrap requirement: defaults, bounds, template."""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule.ws import DEFAULTS, HamError, load_config  # noqa: E402

TEMPLATE = HERE.parent / "hamstercule" / "templates" / "config.toml"
NEW = {
    "round": ["audit_runs_per_day", "audit_tolerance", "blind_pair_percent", "revisit_percent", "gap_limit",
              "min_comparisons"],
    "compute": ["node_seconds_per_day", "node_jobs"],
    "runner": ["require_wrap"],
}


def load(text):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.toml"
        path.write_text(text)
        return load_config(path)


class Defaults(unittest.TestCase):
    def test_defaults_keep_the_current_behaviour(self):
        self.assertEqual({k: DEFAULTS["round"][k] for k in NEW["round"]},
                         {"audit_runs_per_day": 0, "audit_tolerance": 0.0, "blind_pair_percent": 0,
                          "revisit_percent": 0, "gap_limit": 0.0, "min_comparisons": 5})
        self.assertEqual((DEFAULTS["compute"]["node_seconds_per_day"], DEFAULTS["compute"]["node_jobs"]), (0, 0))
        self.assertIs(DEFAULTS["runner"]["require_wrap"], False)

    def test_template_names_every_new_setting(self):
        text = TEMPLATE.read_text()
        for section, keys in NEW.items():
            self.assertIn(f"[{section}]", text)
            for key in keys:
                self.assertIn(f"# {key} = ", text, key)

    def test_template_still_loads(self):
        text = TEMPLATE.read_text().replace("{{name}}", "toy").replace("{{mode}}", "max") \
            .replace("{{eval_cmd}}", "python3 score.py")
        cfg = load(text)
        self.assertEqual(cfg["round"]["min_comparisons"], 5)


class Bounds(unittest.TestCase):
    def test_valid_values_are_accepted_as_given(self):
        cfg = load("[round]\naudit_runs_per_day = 3\naudit_tolerance = 2\nblind_pair_percent = 100\n"
                   "revisit_percent = 0\ngap_limit = 0.25\nmin_comparisons = 2\n"
                   "[compute]\nnode_seconds_per_day = 86400\nnode_jobs = 0\n"
                   "[runner]\nrequire_wrap = true\n")
        self.assertEqual((cfg["round"]["audit_runs_per_day"], cfg["round"]["audit_tolerance"]), (3, 2))
        self.assertEqual((cfg["round"]["blind_pair_percent"], cfg["round"]["revisit_percent"]), (100, 0))
        self.assertEqual((cfg["round"]["gap_limit"], cfg["round"]["min_comparisons"]), (0.25, 2))
        self.assertEqual((cfg["compute"]["node_seconds_per_day"], cfg["compute"]["node_jobs"]), (86400, 0))
        self.assertIs(cfg["runner"]["require_wrap"], True)

    def test_out_of_bounds_or_wrong_kind_is_refused(self):
        bad = [
            "[round]\naudit_runs_per_day = -1\n", "[round]\naudit_runs_per_day = 1.5\n",
            "[round]\naudit_runs_per_day = true\n", '[round]\naudit_runs_per_day = "3"\n',
            "[round]\naudit_tolerance = -0.1\n", "[round]\naudit_tolerance = nan\n",
            "[round]\naudit_tolerance = inf\n", "[round]\naudit_tolerance = true\n",
            "[round]\nblind_pair_percent = 101\n", "[round]\nblind_pair_percent = -1\n",
            "[round]\nblind_pair_percent = 2.0\n", "[round]\nrevisit_percent = 101\n",
            "[round]\nrevisit_percent = true\n",
            "[round]\ngap_limit = -1.0\n", "[round]\ngap_limit = nan\n", "[round]\ngap_limit = false\n",
            "[round]\nmin_comparisons = 1\n", "[round]\nmin_comparisons = 2.5\n", "[round]\nmin_comparisons = true\n",
            "[compute]\nnode_seconds_per_day = -5\n", "[compute]\nnode_seconds_per_day = 1.0\n",
            "[compute]\nnode_seconds_per_day = true\n", "[compute]\nnode_jobs = -1\n",
            "[compute]\nnode_jobs = 0.5\n", "[compute]\nnode_jobs = inf\n",
            "[runner]\nrequire_wrap = 1\n", '[runner]\nrequire_wrap = "yes"\n',
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(HamError):
                load(text)

    def test_refusal_names_the_setting(self):
        with self.assertRaisesRegex(HamError, r"round\.blind_pair_percent must be a whole number from 0 to 100"):
            load("[round]\nblind_pair_percent = 101\n")
        with self.assertRaisesRegex(HamError, r"round\.gap_limit must be a finite number of at least 0"):
            load("[round]\ngap_limit = -2\n")

    def test_audit_percent_bounds_are_unchanged(self):
        self.assertEqual(load("[round]\naudit_percent = 100\n")["round"]["audit_percent"], 100)
        for text in ("[round]\naudit_percent = 101\n", "[round]\naudit_percent = 1.0\n"):
            with self.assertRaises(HamError):
                load(text)


if __name__ == "__main__":
    unittest.main()
