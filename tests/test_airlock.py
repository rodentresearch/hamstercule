"""`airlock`: what a reverted commit or a retired library entry taints, what it leaves alone, and what a fix frees."""
from __future__ import annotations

import ast
import copy
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hamstercule import airlock  # noqa: E402
from hamstercule.airlock import (  # noqa: E402
    ProvenanceGraph,
    compute_blast_radius,
    plan_quarantine,
    resolve_quarantine,
)


def sha(n):
    return f"{n:040x}"


def chain(*lands, start=1):
    """A graph with a commit for each (task, files), each on top of the one before it; commit 0 is the first base."""
    g = ProvenanceGraph()
    for n, (task, files) in enumerate(lands, start):
        g.record_land(task, sha(n), files=files, parents=[sha(n - 1)])
    return g


def paths(entry):
    return [r["path"] for r in entry["reasons"]]


class Taint(unittest.TestCase):
    def test_depends_on_is_followed_through_every_state(self):
        g = chain(("T001", ["a.py"]), ("T002", ["b.py"]))
        g.record_task("T002", after=["T001"])
        g.record_task("T003", after=["T002"])
        g.record_task("T004", after=["T003"])
        plan = plan_quarantine(g, "T001", {"T001": "completed", "T002": "completed", "T003": "working", "T004": "open"})
        self.assertEqual(list(plan["quarantine"]), ["T003", "T004"])
        self.assertEqual(list(plan["recheck"]), ["T002"])
        self.assertEqual((plan["faulted"], plan["warn"], plan["unaffected"]), (["T001"], {}, []))
        why, = plan["quarantine"]["T004"]["reasons"]
        self.assertEqual((why["root"], why["depth"], why["path"]), ("T001", 3, ["T001", "T002", "T003", "T004"]))
        self.assertEqual(why["edges"], [{"src": s, "dst": d, "kind": "depends_on"} for s, d in
                                        (("T002", "T001"), ("T003", "T002"), ("T004", "T003"))])

    def test_a_shared_file_taints_only_what_was_built_on_the_commit(self):
        g = chain(("T001", ["src/a.py"]), ("T002", ["src/b.py"]))
        g.record_task("T003", scope=["src/a.py"], base=sha(2))         # saw it, shares a file
        g.record_task("T004", scope=["docs"], base=sha(2))             # saw it, shares nothing
        g.record_task("T005", scope=["src/a.py"], base=sha(0))         # started before it landed
        g.record_task("T006", scope=["src/*.py"])                      # no base yet: it may see it, or its revert
        plan = plan_quarantine(g, sha(1))
        self.assertEqual(list(plan["quarantine"]), ["T003"])
        self.assertEqual(list(plan["warn"]), ["T006"])
        self.assertEqual(plan["unaffected"], ["T002", "T004", "T005"])
        why, = plan["quarantine"]["T003"]["reasons"]
        self.assertEqual(why["path"], [sha(1), "T001", "T003"])
        self.assertEqual(why["edges"], [{"src": "T003", "dst": "T001", "kind": "overlaps_scope", "commits": [sha(1)],
                                         "files": ["src/a.py"]}])
        self.assertIn(("T003", "T001", "overlaps_scope"), g.edges())
        self.assertNotIn(("T006", "T001", "overlaps_scope"), g.edges())

    def test_overlap_and_dependency_chain_across_landed_work(self):
        g = chain(("T001", ["a.py"]), ("T002", ["a.py", "b.py"]), ("T003", ["b.py"]), ("T004", ["z.py"]))
        g.record_task("T005", after=["T003"], scope=["c.py"], base=sha(4))
        plan = plan_quarantine(g, sha(1), {"T005": "checking"})
        self.assertEqual(paths(plan["quarantine"]["T005"]), [[sha(1), "T001", "T002", "T003", "T005"]])
        self.assertEqual(list(plan["recheck"]), ["T002", "T003"])
        self.assertEqual(plan["unaffected"], ["T004"])

    def test_an_entry_taints_who_cites_it_and_what_builds_on_them(self):
        g = chain(("T001", ["a.py"]), ("T002", ["b.py"]))
        g.record_citation("T001", "K013")
        g.record_task("T003", after=["T001"])
        g.record_task("T004", scope=["b.py"], base=sha(2))
        g.record_citation("T005", "K013")
        g.record_citation("T004", "K014")
        plan = plan_quarantine(g, "K013")
        self.assertEqual(list(plan["recheck"]), ["T001"])
        self.assertEqual({t: paths(x) for t, x in plan["quarantine"].items()},
                         {"T003": [["K013", "T001", "T003"]], "T005": [["K013", "T005"]]})
        self.assertEqual((plan["unaffected"], plan["faulted"]), (["T002", "T004"], []))
        self.assertEqual(plan_quarantine(g, "K999")["unaffected"], g.tasks)     # nobody cited it

    def test_healthy_branches_stay_out_of_a_multi_hop_revert(self):
        g = chain(("T001", ["core/a.py"]), ("T002", ["core/b.py"]), ("T010", ["web/x.js"]), ("T011", ["web/y.js"]))
        g.record_task("T002", after=["T001"])
        g.record_task("T003", after=["T002"], base=sha(4))
        g.record_task("T011", after=["T010"])
        g.record_task("T012", after=["T011"], scope=["web"], base=sha(4))
        g.record_citation("T012", "K001")
        states = {"T003": "working", "T012": "working"}
        plan = plan_quarantine(g, sha(1), states)
        self.assertEqual(plan["unaffected"], ["T010", "T011", "T012"])
        self.assertEqual((list(plan["quarantine"]), list(plan["recheck"])), (["T003"], ["T002"]))
        other = plan_quarantine(g, sha(3), states)
        self.assertEqual(other["unaffected"], ["T001", "T002", "T003"])
        self.assertEqual((list(other["quarantine"]), list(other["recheck"])), (["T012"], ["T011"]))

    def test_a_task_that_landed_twice_is_judged_on_each_commit(self):
        g = chain(("T001", ["a.py"]), ("T002", ["a.py"]), ("T001", ["c.py"]))
        g.record_task("T003", scope=["c.py"], base=sha(3))
        g.record_task("T004", scope=["c.py"], base=sha(2))
        self.assertEqual(g.commits_of("T001"), [sha(1), sha(3)])
        self.assertEqual(list(compute_blast_radius(g, sha(1))), ["T002"])
        self.assertEqual(list(compute_blast_radius(g, sha(3))), ["T003"])
        g.record_task("T002", scope=["c.py"], base=sha(3))              # sent back, now in another file
        self.assertEqual(list(compute_blast_radius(g, sha(3))), ["T002", "T003"])

    def test_a_commit_no_task_made_can_be_the_fault_or_a_link(self):
        g = chain((None, ["a.py"]), (None, None), ("T001", ["b.py"]))
        g.record_task("T002", scope=["a.py", "b.py"], base=sha(3))
        why, = compute_blast_radius(g, sha(1))["T002"]["reasons"]
        self.assertEqual((why["path"], why["edges"][0]["dst"]), ([sha(1), "T002"], sha(1)))
        g.record_land(None, "abcdef1" + "0" * 33, files=["b.py"], parents=[sha(3)])
        self.assertEqual(plan_quarantine(g, "abcdef1")["roots"],
                         [{"id": "abcdef1" + "0" * 33, "kind": "commit", "task": None}])

    def test_scopes_match_as_on_the_board(self):
        for pat, path, hit in (("src", "src/a/b.py", True), ("src", "srcs/a.py", False), ("src/*.py", "src/a.py", True),
                               ("src/*.py", "src/x/a.py", False), ("**/a.py", "a.py", True),
                               ("**/a.py", "x/y/a.py", True),
                               ("src/**", "src/x/y", True), ("s*", "src/x/y", True), ("p/[id].js", "p/[id].js", True),
                               ("a/**/z", "a/b/c/z/q", True), ("a/**/z", "a/b/c", False)):
            self.assertEqual(airlock._covers(pat, path), hit, (pat, path))
        g = chain(("T001", ["p/[id].js"]))                              # a file's name, never a pattern
        g.record_task("T002", scope=["p/i.js"], base=sha(1))
        self.assertEqual(compute_blast_radius(g, sha(1)), {})


class Policy(unittest.TestCase):
    def graph(self):
        g = chain(("T001", ["a.py"]))
        g.record_task("T002", scope=["a.py"], base=sha(1))
        g.record_task("T003", after=["T002"])
        g.record_task("T004", after=["T001"])
        g.record_task("T005", scope=["q.py"], base=sha(1))
        return g

    def test_overlap_can_warn_or_be_ignored(self):
        warn = plan_quarantine(self.graph(), "T001", policy={"overlaps_scope": "warn"})
        self.assertEqual((list(warn["quarantine"]), list(warn["warn"])), (["T004"], ["T002", "T003"]))
        self.assertEqual(paths(warn["warn"]["T003"]), [["T001", "T002", "T003"]])
        off = plan_quarantine(self.graph(), "T001", policy={"overlaps_scope": "ignore"})
        self.assertEqual((off["warn"], off["unaffected"]), ({}, ["T002", "T003", "T005"]))

    def test_a_base_alone_counts_only_when_asked(self):
        self.assertNotIn("T005", compute_blast_radius(self.graph(), sha(1)))
        got = compute_blast_radius(self.graph(), sha(1), policy={"based_on": "quarantine"})
        self.assertEqual([e["kind"] for e in got["T005"]["reasons"][0]["edges"]], ["based_on"])

    def test_past_max_depth_is_told_and_not_held(self):
        g = ProvenanceGraph()
        for n in range(2, 6):
            g.record_task(f"T00{n}", after=[f"T00{n - 1}"])
        plan = plan_quarantine(g, "T001", max_depth=2)
        self.assertEqual((list(plan["quarantine"]), list(plan["warn"])), (["T002", "T003"], ["T004", "T005"]))
        self.assertEqual(plan["unaffected"], [])

    def test_canceled_tasks_are_left_out_and_pass_nothing_on(self):
        g = ProvenanceGraph()
        g.record_task("T002", after=["T001"])
        g.record_task("T003", after=["T002"])
        states = {"T001": "completed", "T002": "canceled", "T003": "open"}
        plan = plan_quarantine(g, "T001", states)
        self.assertEqual((plan["excluded"], plan["quarantine"], plan["unaffected"]), (["T002"], {}, ["T003"]))
        plan = plan_quarantine(g, "T001", states, include_canceled=True)
        self.assertEqual((plan["excluded"], list(plan["warn"]), list(plan["quarantine"])), ([], ["T002"], ["T003"]))
        g.record_land("T002", sha(1))                                   # canceled as it landed: ham/main has it
        plan = plan_quarantine(g, "T001", states)
        self.assertEqual((plan["excluded"], list(plan["quarantine"])), (["T002"], ["T003"]))

    def test_bad_arguments(self):
        g = self.graph()
        for bad in ({"policy": {"near": "warn"}}, {"policy": {"based_on": "halt"}}, {"policy": ["warn"]},
                    {"max_depth": 0}, {"max_depth": True}, {"max_depth": 1.5}, {"states": {"T001": "lost"}},
                    {"states": {"T099": "open"}}, {"states": ["T001"]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                plan_quarantine(g, "T001", **bad)
        for roots in ([], ["T099"], sha(9), "x", [None], 7):
            with self.subTest(roots=roots), self.assertRaises(ValueError):
                plan_quarantine(g, roots)


class Resolve(unittest.TestCase):
    def test_diamond_tells_both_sides_and_frees_once(self):
        g = ProvenanceGraph()
        g.record_task("T002", after=["T001"])
        g.record_task("T003", after=["T001"])
        g.record_task("T004", after=["T002", "T003"])
        plan = plan_quarantine(g, "T001", {"T001": "completed"})
        self.assertEqual(paths(plan["quarantine"]["T004"]), [["T001", "T002", "T004"], ["T001", "T003", "T004"]])
        self.assertEqual(resolve_quarantine(plan, ["T001"])["release"], ["T002", "T003", "T004"])

    def test_a_task_waits_for_all_of_its_roots(self):
        g = chain(("T001", ["a.py"]), ("T002", ["b.py"]))
        g.record_task("T003", after=["T001"])
        g.record_task("T004", after=["T001", "T002"])
        g.record_task("T005", after=["T004"])
        g.record_citation("T005", "K007")
        plan = plan_quarantine(g, ["K007", sha(2), sha(1)])
        self.assertEqual(plan["quarantine"]["T005"]["roots"], [sha(1), sha(2), "K007"])
        before = copy.deepcopy(plan)
        got = resolve_quarantine(plan, [sha(1), "K500"])
        self.assertEqual((got["release"], list(got["held"])), (["T003"], ["T004", "T005"]))
        self.assertEqual((got["resolved"], got["unresolved"], got["unknown"]), ([sha(1)], [sha(2), "K007"], ["K500"]))
        self.assertEqual(got["held"]["T005"]["roots"], [sha(2), "K007"])
        self.assertEqual({r["root"] for r in got["held"]["T005"]["reasons"]}, {sha(2), "K007"})
        got = resolve_quarantine(json.loads(json.dumps(plan)), [sha(2), sha(1)])
        self.assertEqual((got["release"], list(got["held"])), (["T003", "T004"], ["T005"]))
        got = resolve_quarantine(plan, [sha(1), sha(2), "K007"])
        self.assertEqual((got["release"], got["held"]), (["T003", "T004", "T005"], {}))
        self.assertEqual(resolve_quarantine(plan, [])["release"], [])
        self.assertEqual(plan, before)

    def test_a_faulty_task_being_redone_waits_for_the_fault_under_it(self):
        g = ProvenanceGraph()
        g.record_task("T002", after=["T001"])
        g.record_task("T003", after=["T002"])
        plan = plan_quarantine(g, ["T001", "T002"], {"T001": "working", "T002": "open"})
        self.assertEqual(plan["faulted"], ["T001"])
        self.assertEqual(plan["quarantine"]["T002"]["roots"], ["T001"])
        self.assertEqual(plan["quarantine"]["T003"]["roots"], ["T001", "T002"])
        self.assertEqual(resolve_quarantine(plan, "T001")["release"], ["T002"])

    def test_a_plan_that_is_none(self):
        g = ProvenanceGraph()
        g.record_task("T002", after=["T001"])
        plan = plan_quarantine(g, "T001")
        rootless = copy.deepcopy(plan)
        rootless["quarantine"]["T002"]["roots"] = []                    # would be released by anything
        for bad in ({}, None, [], rootless, {"roots": [{"id": "T001"}], "quarantine": {"T002": {}}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_quarantine(bad, ["T001"])
        with self.assertRaises(ValueError):
            resolve_quarantine(plan, [None])


class Graph(unittest.TestCase):
    def full(self):
        g = chain(("T001", ["a.py"]), (None, None), ("T002", ["b.py", "a.py"]))
        g.record_task("T003", after=["T001", "T002"], scope=["./src/", "src//x.py"], base=sha(3))
        g.record_citation("T003", "K013")
        g.add_edge("T003", "T002", "overlaps_scope")
        return g

    def test_json_round_trip_is_lossless(self):
        g = self.full()
        doc = json.loads(json.dumps(g.to_dict()))
        back = ProvenanceGraph.from_dict(doc)
        self.assertEqual((back.to_dict(), back.edges(), back), (g.to_dict(), g.edges(), g))
        self.assertEqual(plan_quarantine(back, "T001"), plan_quarantine(g, "T001"))
        self.assertEqual(doc["commits"][sha(2)], {"task": None, "files": None})
        self.assertEqual(doc["tasks"]["T003"], {"scope": ["src", "src/x.py"]})
        self.assertEqual(ProvenanceGraph.from_dict(ProvenanceGraph().to_dict()), ProvenanceGraph())

    def test_malformed_documents_are_refused(self):
        def edge(**x):
            return lambda d: d["edges"].append({"src": "T001", "dst": "T002", "kind": "depends_on", **x})

        bad = {
            "version": lambda d: d.update(version=2), "bool version": lambda d: d.update(version=True),
            "extra key": lambda d: d.update(more=1), "missing key": lambda d: d.pop("entries"),
            "tasks list": lambda d: d.update(tasks=[]), "edges text": lambda d: d.update(edges="T001"),
            "task id": lambda d: d["tasks"].update({7: {"scope": []}}),
            "scope text": lambda d: d["tasks"].update(T009={"scope": "a.py"}),
            "scope outside": lambda d: d["tasks"].update(T009={"scope": ["../a.py"]}),
            "scope number": lambda d: d["tasks"].update(T009={"scope": [1]}),
            "commit id": lambda d: d["commits"].update(HEAD={"task": None, "files": None}),
            "unlisted lander": lambda d: d["commits"][sha(2)].update(task="T099"),
            "entry id": lambda d: d["entries"].append("T001"), "edge kind": edge(kind="near"),
            "edge kind list": edge(kind=["depends_on"]), "edge id": edge(dst=3), "edge ends": edge(dst="K013"),
            "unlisted node": edge(dst="T099"), "edge key": edge(weight=1),
            "edge text": lambda d: d["edges"].append("x"),
            "edge twice": lambda d: d["edges"].append(dict(d["edges"][0])), "self edge": edge(dst="T001"),
            "cycle": edge(dst="T003"), "commit cycle": edge(src=sha(1), dst=sha(3), kind="based_on"),
            "second base": edge(src="T003", dst=sha(1), kind="based_on"),
        }
        for name, spoil in bad.items():
            doc = copy.deepcopy(self.full().to_dict())
            spoil(doc)
            with self.subTest(name), self.assertRaises(ValueError):
                ProvenanceGraph.from_dict(doc)
        with self.assertRaises(ValueError):
            ProvenanceGraph.from_dict([])

    def test_a_refused_record_changes_nothing(self):
        g = self.full()
        before = g.to_dict()
        for call in (lambda: g.record_task("T001", after=["T003"], scope=["z"]),
                     lambda: g.record_task("T001", after=["T001"]),
                     lambda: g.record_task("T008", after="T001"), lambda: g.record_task("T008", after=[None]),
                     lambda: g.record_task(8), lambda: g.record_task("T008", base="main"),
                     lambda: g.record_land("T008", sha(1)), lambda: g.record_land("T001", sha(1), parents=[sha(3)]),
                     lambda: g.record_land("T001", sha(1), files=["/etc/x"]), lambda: g.record_citation("T001", "T002"),
                     lambda: g.record_citation(None, "K001"), lambda: g.add_edge("T001", "T002", "blames")):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(g.to_dict(), before)

    def test_recording_again_replaces_what_is_given(self):
        g = self.full()
        g.record_task("T003", after=["T001"])
        kept = {(d, k) for s, d, k in g.edges() if s == "T003"}
        self.assertEqual(kept, {("T001", "depends_on"), (sha(3), "based_on"), ("K013", "cited_entry"),
                                ("T002", "overlaps_scope")})
        g.record_task("T002", after=["T003"])                           # T003 no longer waits for it: no cycle

    def test_from_board_state(self):
        tasks = {
            "T001": {"deps": [], "scope": ["a.py"], "state": "completed", "base": sha(0), "main_at": sha(0),
                     "landed": sha(1), "title": "one"},
            "T002": {"deps": ["T001", "T009"], "waived": ["T009"], "scope": ["b.py"], "state": "open", "base": sha(1)},
            "T003": {"after": ["T002"]},
            "T004": {"state": "completed", "base": sha(0), "main_at": sha(1), "landed": sha(1), "scope": ["a.py"]},
        }
        commits = {sha(1): {"files": ["a.py"]}, sha(0): {}}
        g = ProvenanceGraph.from_board_state(tasks, commits, {"T003": ["K013"]})
        self.assertEqual(g.commits_of("T001"), [sha(1)])
        self.assertEqual(g.commits_of("T004"), [])                      # everything it changes was there already
        self.assertEqual(g.edges(), [
            ("T001", sha(0), "based_on"), ("T002", "T001", "depends_on"), ("T002", sha(1), "based_on"),
            ("T003", "T002", "depends_on"), ("T003", "K013", "cited_entry"), ("T004", sha(1), "based_on"),
            ("T004", "T001", "overlaps_scope"), (sha(1), sha(0), "based_on")])
        rows = [{"id": t, **r} for t, r in reversed(tasks.items())]
        self.assertEqual(ProvenanceGraph.from_board_state(rows, commits, {"T003": ["K013"]}), g)
        for bad in (({"T001": None},), ([{}],), (rows + rows,),
                    ({"T001": {"after": ["T002"]}, "T002": {"after": ["T001"]}},),
                    (tasks, {sha(1): {"author": "x"}}), (tasks, None, {"T003": "K013"}), (tasks, None, ["K013"])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ProvenanceGraph.from_board_state(*bad)

    def test_the_order_of_recording_changes_nothing(self):
        rng = random.Random(39)
        facts = [("record_land", (f"T{n:03d}", sha(n)), {"files": [f"f{n % 4}.py"], "parents": [sha(n - 1)]})
                 for n in range(1, 9)]
        for n in range(1, 16):
            after = sorted({f"T{rng.randrange(1, n):03d}" for _ in range(2)}) if n > 1 else []
            facts.append(("record_task", (f"T{n:03d}",), {"after": after, "scope": [f"f{n % 5}.py"]}))
            facts.append(("record_task", (f"T{n:03d}",), {"base": sha(min(n - 1, 8))}))
            facts.append(("record_citation", (f"T{n:03d}", f"K{n % 3:03d}"), {}))
        states = {f"T{n:03d}": "working" for n in range(9, 16)}
        seen = set()
        for _ in range(20):
            rng.shuffle(facts)
            g = ProvenanceGraph()
            for name, args, kw in facts:
                getattr(g, name)(*args, **kw)
            roots = [sha(2), "K001", "T003"]
            rng.shuffle(roots)
            states = dict(rng.sample(sorted(states.items()), len(states)))
            plan = plan_quarantine(g, roots, states)
            seen.add(json.dumps([g.to_dict(), g.edges(), plan, resolve_quarantine(plan, ["T003", sha(2)])]))
        self.assertEqual(len(seen), 1)

    def test_every_task_is_in_exactly_one_place(self):
        rng = random.Random(7)
        for _ in range(60):
            g, n = ProvenanceGraph(), 14
            for i in range(1, n):
                g.record_task(f"T{i:03d}", after=[f"T{j:03d}" for j in range(1, i) if rng.random() < .15],
                              scope=[f"f{rng.randrange(5)}"], base=sha(rng.randrange(i)) if rng.random() < .8 else None)
                g.record_land(f"T{i:03d}" if rng.random() < .6 else None, sha(i), parents=[sha(i - 1)])
            states = {t: rng.choice(airlock.STATES) for t in g.tasks if rng.random() < .7}
            plan = plan_quarantine(g, [f"T{rng.randrange(1, n):03d}", sha(rng.randrange(1, n))], states,
                                   max_depth=rng.choice([None, 1, 2]), include_canceled=rng.random() < .5)
            placed = [t for k in ("quarantine", "recheck", "warn", "unaffected", "faulted", "excluded")
                      for t in plan[k]]
            self.assertEqual(sorted(placed), g.tasks)
            for t, x in {**plan["quarantine"], **plan["recheck"], **plan["warn"]}.items():
                for r in x["reasons"]:
                    self.assertEqual((r["path"][0], r["path"][-1], len(r["edges"])), (r["root"], t, r["depth"]))
                    self.assertTrue(all(a["src"] == b["dst"] for a, b in zip(r["edges"], r["edges"][1:])))

    def test_only_the_standard_library(self):
        tree = ast.parse(Path(airlock.__file__).read_text())
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
                {"." * n.level + (n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual({n for n in names if n.split(".")[0] not in sys.stdlib_module_names}, set())


if __name__ == "__main__":
    unittest.main()
