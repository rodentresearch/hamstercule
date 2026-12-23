"""lineage: the graph of attempts built from record.jsonl, and bounded reads of raw traces that stay inside a root."""
import dataclasses
import json
import os
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import lineage  # noqa: E402
from hamstercule.lineage import LineageGraph, TraceRefused, read_trace  # noqa: E402


def row(key, parent=None, score=None, status="scored", direction="D1", **kw):
    r, slot = key.split("/")
    return {"round": int(r[1:]), "slot": slot, "parent": parent, "direction": direction, "status": status,
            "gate_ok": None if score is None else True, "gate_score": score, **kw}


RUN = [row("R001/P1", score=5), row("R001/P2", score=7, direction="D2"),
       row("R002/P1", "R001/P1", 9, "accepted", champion=True, approach="tree: a|b\nc"),
       row("R002/P2", "R001/P1", 3), row("R002/P3", "R001/P1", 99, "rejected"),
       row("R003/P1", "R002/P1", 7, also=["R001/P2"]), row("R003/P2", "R002/P1", 50, gate_ok=False),
       row("R003/P3", "R002/P1", status="no_draft"), row("R003/P4", "R002/P1", status="partial")]


class Graph(unittest.TestCase):
    def setUp(self):
        self.g = LineageGraph.from_records(RUN)

    def test_walks(self):
        g = self.g
        self.assertEqual(g.ancestors("R003/P1"), ("R002/P1", "R001/P2", "R001/P1"))
        self.assertEqual(g.ancestors("R001/P1"), ())
        self.assertEqual(g.descendants("R001/P1"), ("R002/P1", "R002/P2", "R002/P3", "R003/P1", "R003/P2", "R003/P3",
                                                    "R003/P4"))
        self.assertEqual(g.descendants("R001/P2"), ("R003/P1",))
        self.assertEqual(g.siblings("R002/P1"), ("R002/P2", "R002/P3"))
        self.assertEqual(g.siblings("R001/P1"), ())
        for q in (g.ancestors, g.descendants, g.siblings, g.failures_of):
            self.assertEqual(q("R099/P1"), ())

    def test_top_k_in_both_modes_leaves_failures_out(self):
        g = self.g
        self.assertEqual(g.top_k(3), ("R002/P1", "R001/P2", "R003/P1"))     # 7 twice: the earlier first
        self.assertEqual(g.top_k(2, mode="min"), ("R002/P2", "R001/P1"))
        self.assertEqual(g.top_k(9, "min", "D2"), ("R001/P2",))
        self.assertEqual((g.top_k(0), g.top_k(-1), g.top_k(3, direction="D9")), ((), (), ()))
        with self.assertRaises(ValueError):
            g.top_k(1, mode="none")

    def test_failures_of(self):
        self.assertEqual(self.g.failures_of("R002/P1"), ("R003/P2", "R003/P3"))
        self.assertEqual(self.g.failures_of("R001/P1"), ("R002/P3",))

    def test_summary_table(self):
        t = self.g.summary_table(["R002/P1", "R009/P9"]).splitlines()
        self.assertEqual(t[2], r"| R002/P1 | R001/P1 | D1 | accepted (champion) | 9 | tree: a\|b c |")
        self.assertEqual(t[3], "| R009/P9 | - | - | not in the record | - | - |")
        self.assertEqual(self.g.summary_table("R002/P1").splitlines(), t[:3])

    def test_a_reduced_attempt_counts_as_what_is_left_of_it(self):
        cut = {"adopted": True, "artifact": "reduced/s.py", "after": 6}
        whole = row("R001/P1", score=9, artifact="work/s.py", champion=True)
        g = LineageGraph.from_records([{**whole, "ablation": cut}, row("R001/P2", score=7)])
        a = g.get("R001/P1")
        self.assertEqual((a.score, a.artifact, a.reduced, g.top_k(1)), (6, "reduced/s.py", True, ("R001/P2",)))
        self.assertIn("| scored (champion) (reduced) | 6 |", g.summary_table("R001/P1"))
        for kept in (None, "x", {"adopted": True}, {**cut, "adopted": False}):      # kept whole, or a damaged row
            self.assertEqual(LineageGraph.from_records([{**whole, "ablation": kept}]).get("R001/P1"),
                             LineageGraph.from_records([whole]).get("R001/P1"))

    def test_it_does_not_change(self):
        with self.assertRaises(TypeError):
            self.g.attempts["x"] = None
        with self.assertRaises(TypeError):
            self.g.children["x"] = ()
        for obj, name in ((self.g, "attempts"), (self.g.get("R001/P1"), "score")):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(obj, name, 1)

    def test_cycles_end(self):
        g = LineageGraph.from_records([row("R001/P1", "R001/P3"), row("R001/P2", "R001/P1"), row("R001/P3", "R001/P2"),
                                       row("R001/P4", "R001/P4")])
        self.assertEqual(g.ancestors("R001/P1"), ("R001/P3", "R001/P2"))
        self.assertEqual(g.descendants("R001/P1"), ("R001/P2", "R001/P3"))
        self.assertEqual((g.ancestors("R001/P4"), g.descendants("R001/P4"), g.siblings("R001/P4")), ((), (), ()))

    def test_long_chain(self):
        g = LineageGraph.from_records(row(f"R{n:03d}/P1", f"R{n - 1:03d}/P1") for n in range(1, 5001))
        self.assertEqual(len(g.ancestors("R5000/P1")), 4999)

    def test_partial_rows(self):
        g = LineageGraph.from_records([
            {"round": 1, "slot": "P1"}, {"key": "R001/P2", "base": "R000/P1", "score": 2},
            row("R001/P3", {"bad": 1}, float("nan"), also=[["x"], None, "R001/P1"]), row("R001/P4", score=10 ** 400),
            row("R001/P5", score=True), row("R001/P6", claimed_score=8), None, [], 3, {"round": "1", "slot": "P1"},
            {"round": True, "slot": "P1"}, {"round": 1, "slot": ["P1"]}])
        self.assertEqual((list(g.attempts), g.skipped), ([f"R001/P{n}" for n in range(1, 7)], 6))
        self.assertEqual(g.get("R001/P1").status, "unknown")
        self.assertEqual(g.top_k(9), ("R001/P2",))
        self.assertEqual(g.get("R001/P3").parents, ("R001/P1",))
        self.assertEqual((g.ancestors("R001/P2"), g.descendants("R000/P1")), ((), ("R001/P2",)))

    def test_from_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "record.jsonl")
            self.assertEqual(len(LineageGraph.from_jsonl(p).attempts), 0)
            lines = [json.dumps(e).encode() for e in RUN]
            p.write_bytes(b"\n".join([lines[0], b"{broken", b"", b"\xff\xfe", b"[" * 100_000, b'"text"', *lines[1:],
                                      json.dumps(row("R001/P1", score=6)).encode(), lines[2][:20]]))
            g = LineageGraph.from_jsonl(p)
        self.assertEqual((len(g.attempts), g.skipped), (len(RUN), 5))
        self.assertEqual(g.get("R001/P1").score, 6)         # the later row for an attempt stands


class Trace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.out = Path(tmp.name, "ws"), Path(tmp.name, "ws-other")
        for d in (self.root, self.out):
            d.mkdir()
        (self.out / "secret").write_text("secret")

    def put(self, data, name="log"):
        (self.root / name).write_bytes(data if isinstance(data, bytes) else data.encode())

    def read(self, *a, **kw):
        got = read_trace(self.root, "log", *a, **kw)
        self.assertLessEqual(len(got["text"].encode()), kw.get("max_bytes", 65536))
        return got["text"], got["truncated"]

    def test_head_and_tail(self):
        self.put("a\nb\nc\nd")
        self.assertEqual(read_trace(self.root, "log"),
                         {"path": "log", "truncated": False, "total_bytes": 7, "text": "a\nb\nc\nd"})
        self.assertEqual(self.read("head", 2), ("a\nb\n", True))
        self.assertEqual(self.read("tail", 2), ("c\nd", True))
        self.assertEqual(self.read("head", max_bytes=3), ("a\nb", True))
        self.assertEqual(self.read("tail", max_bytes=3), ("c\nd", True))
        self.assertEqual(self.read("head", 4, max_bytes=7), ("a\nb\nc\nd", False))
        self.put("")
        self.assertEqual((self.read("head"), self.read("tail")), (("", False), ("", False)))

    def test_the_cap_holds_for_text_that_is_not_ascii(self):
        self.put("é" * 10)
        for mode in ("head", "tail"):
            self.assertEqual(self.read(mode, max_bytes=5), ("éé", True))
        self.put(b"\xff" * 10)
        for mode in ("head", "tail"):
            self.assertEqual(self.read(mode, max_bytes=10), ("\ufffd" * 3, True))

    def test_patterns(self):
        self.put("x.1\r\nxy2\nno\nx.3\nx.4")
        self.assertEqual(self.read("literal", pattern="x."), ("x.1\nx.3\nx.4\n", False))
        self.assertEqual(self.read("regex", pattern=r"^x.\d$", lines=2), ("x.1\nxy2\n", True))
        self.assertEqual(self.read("tail", 1, "x."), ("x.4\n", True))
        self.assertEqual(self.read("head", 1, "x."), ("x.1\n", True))
        self.assertEqual(self.read("literal", 3, "x."), ("x.1\nx.3\nx.4\n", False))
        self.assertEqual(self.read("literal", pattern="x.", max_bytes=6), ("x.1\nx.", True))
        self.assertEqual(self.read("tail", pattern="x.", max_bytes=6), ("x.4\n", True))
        self.assertEqual(self.read("literal", pattern="gone"), ("", False))

    def test_a_match_far_into_an_overlong_line_is_shown(self):
        self.put("a" * 5000 + "NEEDLE" + "b" * 5000 + "\n")
        for mode in ("literal", "tail"):
            text, cut = self.read(mode, pattern="NEEDLE", max_bytes=100)
            self.assertTrue("NEEDLE" in text and cut)

    def test_a_huge_file_stays_out_of_memory(self):
        with open(self.root / "log", "wb") as f:
            f.write(b"first\n")
            f.truncate(64 << 20)                # sparse: one line of 64 MiB
            f.seek(0, 2)
            f.write(b"\nlast\n")
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(self.read("head", 1), ("first\n", True))
        self.assertEqual(self.read("tail", 1), ("last\n", True))
        self.assertEqual(self.read("literal", pattern="last"), ("last\n", False))
        self.assertLess(tracemalloc.get_traced_memory()[1], 16 << 20)

    def test_bad_arguments(self):
        self.put("a")
        for kw in ({"mode": "all"}, {"lines": 0}, {"max_bytes": 0}, {"max_bytes": True}, {"mode": "literal"},
                   {"mode": "regex", "pattern": "("}, {"pattern": b"a"}):
            with self.subTest(kw), self.assertRaises(ValueError):
                read_trace(self.root, "log", **kw)

    def test_paths_inside(self):
        (self.root / "r").mkdir()
        self.put("g", "r/gate.json")
        (self.root / "link").symlink_to("r")
        for p in ("r/gate.json", "link/gate.json", "r/../r/gate.json", self.root / "r/gate.json"):
            self.assertEqual(read_trace(self.root, p)["path"], "r/gate.json")
        with self.assertRaises(FileNotFoundError):
            read_trace(self.root, "r/none")

    def test_paths_outside_are_refused(self):
        (self.root / "file").symlink_to(self.out / "secret")
        (self.root / "dir").symlink_to(self.out)
        (self.root / "hop").symlink_to("dir/secret")
        (self.root / "gone").symlink_to(self.out / "none")
        os.mkfifo(self.root / "pipe")
        for p in ("../ws-other/secret", "..", self.out / "secret", "/etc/passwd", "file", "dir/secret", "hop", "gone",
                  "dir/../ws/file", "a\0b", ".", "", "pipe"):
            with self.subTest(p), self.assertRaises(TraceRefused):
                read_trace(self.root, p)

    def test_a_link_swapped_in_after_the_check_is_not_followed(self):
        (self.root / "dir").symlink_to(self.out)
        with mock.patch.object(lineage.os.path, "realpath", side_effect=os.path.abspath):    # resolved before the swap
            with self.assertRaises(OSError):
                read_trace(self.root, "dir/secret")


if __name__ == "__main__":
    unittest.main()
