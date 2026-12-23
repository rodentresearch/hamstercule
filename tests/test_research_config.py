import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import ws


class ResearchConfigTest(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text(text, encoding="utf-8")
            return ws.load_config(path)

    def test_defaults(self):
        cfg = self.load("[round]\n")
        self.assertEqual(cfg["round"]["audit_percent"], 0)
        self.assertIs(cfg["round"]["independent_dead_ends"], False)

    def test_valid_values(self):
        cfg = self.load("[round]\naudit_percent = 100\nindependent_dead_ends = true\n")
        self.assertEqual(cfg["round"]["audit_percent"], 100)
        self.assertIs(cfg["round"]["independent_dead_ends"], True)
        cfg = self.load("[round]\naudit_percent = 0\n")
        self.assertEqual(cfg["round"]["audit_percent"], 0)

    def test_audit_percent_rejects_non_int_or_out_of_range(self):
        for value in ['"5"', "5.0", "true", "-1", "101"]:
            with self.subTest(value=value), self.assertRaises(ws.HamError):
                self.load(f"[round]\naudit_percent = {value}\n")

    def test_independent_dead_ends_rejects_non_bool(self):
        for value in ["1", '"true"', "0"]:
            with self.subTest(value=value), self.assertRaises(ws.HamError):
                self.load(f"[round]\nindependent_dead_ends = {value}\n")


if __name__ == "__main__":
    unittest.main()
