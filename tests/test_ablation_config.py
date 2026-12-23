"""The [ablation] section of config.toml: defaults, bounds, choices, unknown names, template."""
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule.ws import DEFAULTS, HamError, load_config  # noqa: E402

TEMPLATE = HERE.parent / "hamstercule" / "templates" / "config.toml"
EXPECTED = {
    "enabled": False, "surface": "auto", "granularity": "semantic", "max_blocks": 8, "max_evals": 12,
    "max_seconds": 1800, "eval_timeout": 0, "keep_margin": 0.0, "drop_tolerance": 0.0, "prune_harmful": True,
    "confirm_pruned": True, "heldout_pruned": True, "min_blocks": 2, "allow_satisfy": False, "max_ledger_entries": 4,
}
WHOLE = {"max_blocks": (1, 64), "max_evals": (1, 128), "max_seconds": (0, None), "eval_timeout": (0, None),
         "min_blocks": (2, 64), "max_ledger_entries": (0, 16)}
REAL = ("keep_margin", "drop_tolerance")
SWITCHES = [k for k, v in EXPECTED.items() if isinstance(v, bool)]


def load(text):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.toml"
        path.write_text(text)
        return load_config(path)


def setting(key, value):
    """What load_config makes of one [ablation] setting, `value` as TOML writes it."""
    return load(f"[ablation]\n{key} = {value}\n")["ablation"][key]


class AblationConfig(unittest.TestCase):
    def refused(self, key, value):
        with self.subTest(key=key, value=value), self.assertRaisesRegex(HamError, rf"ablation\.{key} must be"):
            setting(key, value)

    def test_defaults_are_off(self):
        self.assertEqual(DEFAULTS["ablation"], EXPECTED)
        for text in ("", "[ablation]\n"):
            cfg = load(text)
            self.assertEqual(cfg, DEFAULTS)
            self.assertIs(cfg["ablation"]["enabled"], False)

    def test_template_gives_the_defaults(self):
        section = TEMPLATE.read_text().split("\n[ablation]\n", 1)[1].split("\n[", 1)[0]
        given = "\n".join(re.findall(r"^# (\w+ = .*)$", section, re.M))
        self.assertEqual(tomllib.loads(given), EXPECTED)

    def test_overrides_are_kept_and_the_rest_stays_default(self):
        cfg = load('[ablation]\nenabled = true\nsurface = "repo"\nkeep_margin = 1\ndrop_tolerance = 0.25\n')
        self.assertEqual(cfg["ablation"], {**EXPECTED, "enabled": True, "surface": "repo", "keep_margin": 1,
                                           "drop_tolerance": 0.25})
        self.assertEqual(DEFAULTS["ablation"], EXPECTED)
        for key in SWITCHES:
            self.assertIs(setting(key, "true"), True)
            self.assertIs(setting(key, "false"), False)

    def test_bounds(self):
        for key, (least, most) in WHOLE.items():
            self.assertEqual(setting(key, least), least)
            self.assertEqual(setting(key, most or 10**6), most or 10**6)
            self.refused(key, least - 1)
            if most is not None:
                self.refused(key, most + 1)
        for key in REAL:
            self.assertEqual(setting(key, "0"), 0)
            self.refused(key, "-0.1")

    def test_wrong_kinds_are_refused(self):
        for key in (*WHOLE, *REAL):
            for value in ("nan", "inf", "-inf", "true", "false", '"3"', "[3]"):
                self.refused(key, value)
        for key in WHOLE:
            self.refused(key, "4.0")
        for key in SWITCHES:
            for value in ("1", "0", '"true"'):
                self.refused(key, value)

    def test_choices(self):
        for key, allowed in (("surface", ("auto", "repo", "artifact")), ("granularity", ("semantic", "hunk", "file"))):
            for value in allowed:
                self.assertEqual(setting(key, f'"{value}"'), value)
            for value in ('""', '"other"', f'"{allowed[0].upper()}"', "1", "true", f'["{allowed[0]}"]'):
                self.refused(key, value)

    def test_unknown_names_are_refused(self):
        with self.assertRaisesRegex(HamError, "ablation has no setting 'max_block'"):
            load("[ablation]\nmax_block = 3\n")
        with self.assertRaisesRegex(HamError, "ablation has no setting 'extra'"):
            load("[ablation.extra]\nenabled = true\n")


if __name__ == "__main__":
    unittest.main()
