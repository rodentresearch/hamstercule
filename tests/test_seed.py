"""The task seed: files a task most likely needs, with defs and line numbers, and earlier tasks' notes on them."""
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import board, seed  # noqa: E402
from hamstercule.gitio import IDENT  # noqa: E402
from test_board import MUL, BoardTeam  # noqa: E402

A = '"""Alpha: reading the settings."""\n\n\ndef load_settings(path):\n    """Read the settings file."""\n' \
    '    return open(path).read()\n\n\nclass Store:\n    def keep(self, item):\n        return item\n'
B = '"""Bravo: the scheduler."""\nimport time\n\n\ndef frobnicate(jobs):\n    """Frobnicate the jobs quickly."""\n' \
    '    return sorted(jobs)\n\n\ndef frobnicate_all(queues):\n    return [frobnicate(q) for q in queues]\n'
C = '"""Charlie: parsing configuration."""\n\n\ndef parse_config(text):\n    return dict(line.split("=") ' \
    'for line in text.splitlines())\n'
README = "# Project\n\nIntro.\n\n## Config format\n\nKeys and values, one per line.\n"
BROKEN = "def oops(:\n    pass\n"
REPORT = "# T001\n\n## What changed\n\nRetries.\n\n## Worth knowing\n\n- The retry loop in c.py is capped at three " \
         "tries.\n- Second point.\n"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                          env={**os.environ, **IDENT}).stdout.strip()


def commit(repo, msg, files):
    for name, body in files.items():
        (repo / name).write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


class Seed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, "start", {"a.py": A, "b.py": B, "c.py": C, "README.md": README, "broken.py": BROKEN})
        t1 = commit(self.repo, "T001: frobnicate faster with a retry loop",
                    {"c.py": C + "\n\ndef retry(fn):\n    return fn()\n"})
        t2 = commit(self.repo, "T002: document the settings format", {"README.md": README + "\nMore.\n"})
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.board = self.root / "ws" / "board"
        (self.board / "T001").mkdir(parents=True)
        (self.board / "T001.json").write_text(json.dumps({"title": "frobnicate faster with a retry loop",
                                                          "body": "Jobs frobnicate slowly; retry them."}))
        (self.board / "T001" / "report.md").write_text(REPORT)
        (self.board / "T002.json").write_text(json.dumps({"title": "document the settings format", "body": ""}))
        self.st = {"items": {"T001": {"landed": t1, "done": 1}, "T002": {"landed": t2, "done": 2},
                             "T003": {"state": "open"}}}
        wsdir = self.root / "ws"
        self.ws = types.SimpleNamespace(root=self.repo, p=lambda *parts: wsdir.joinpath(*map(str, parts)),
                                        read_json=lambda p: json.loads(Path(p).read_text())
                                        if Path(p).exists() else None)

    def test_index_lines_and_broken_files(self):
        seed._TREES.clear()
        seed._BLOBS.clear()             # the same blobs may be memoized by another test: this one fills the cache
        files = seed.index(self.repo, self.head, cache=self.root / "cache")
        self.assertEqual({"a.py", "b.py", "c.py", "README.md", "broken.py"}, set(files))
        self.assertEqual(["<module>"], [s["q"] for s in files["broken.py"]])
        lines = B.splitlines()
        for s in files["b.py"]:
            if not s["q"].startswith("<"):
                self.assertTrue(lines[s["line"] - 1].startswith(f"def {s['q']}("), s)
        self.assertIn("Store.keep", [s["q"] for s in files["a.py"]])
        self.assertIn("Config format", [s["q"] for s in files["README.md"]])
        self.assertTrue(list((self.root / "cache").glob("*.json")))
        seed._TREES.clear()
        seed._BLOBS.clear()
        self.assertEqual(files, seed.index(self.repo, self.head, cache=self.root / "cache"))     # from the cache

    def test_choose_ranks_named_first_and_brings_history(self):
        git(self.repo, "update-ref", "refs/heads/ham/main", self.head)
        s = seed.choose(self.ws, self.st, "Make b.py frobnicate faster", "The jobs wait too long.", n_files=2)
        self.assertEqual(self.head, s["head"])
        self.assertEqual(["b.py", "c.py"], [f["path"] for f in s["files"]])
        self.assertEqual("named in the task", s["files"][0]["why"])
        self.assertEqual("changed by similar tasks", s["files"][1]["why"])
        self.assertEqual(["b.py"], s["named"])
        lines = B.splitlines()
        self.assertTrue(s["files"][0]["syms"])
        for q, line in s["files"][0]["syms"]:
            self.assertTrue(lines[line - 1].startswith(f"def {q}("))
        self.assertEqual("T001", s["notes"][0]["task"])
        self.assertIn("capped at three tries", s["notes"][0]["note"])
        out = seed.text(s)
        self.assertTrue(out.startswith("## Where to start\n\nChosen by word match over ham/main at " + self.head[:8]))
        self.assertIn("- `b.py` (named in the task): `frobnicate` :5", out)
        self.assertIn("Earlier tasks on these files:\n- T001 (frobnicate faster", out)
        self.assertLessEqual(len(out.encode()), 1500)
        small = seed.text(s, cap=300)
        self.assertLessEqual(len(small.encode()), 300)
        self.assertIn("`b.py`", small)
        self.assertNotIn("Earlier tasks", small)

    def test_anchors_shown_under_their_task_and_where_to_a_deleted_file_left_out(self):
        # T181: a report's ## Anchors replace its Worth knowing note; older reports still give their first bullet
        self.assertEqual([], seed.anchors(REPORT))
        self.assertIn("capped at three tries", seed.worth_knowing(REPORT))
        (self.board / "T001" / "report.md").write_text(
            "# T001\n\n## What changed\n\nRetries.\n\n## Worth knowing\n\n- Old free text.\n\n## Anchors\n\n"
            "- DID added a retry around the frobnicate calls\n"
            "WHERE `c.py:8-9` retry\n"
            "WHERE broken.py:1 oops\n"
            "VERIFY python3 -m unittest tests.test_c\n"
            "Something that is not an anchor\n"
            "DID second\nDID third\nDID fourth (past the five kept)\n")
        self.assertEqual(5, len(seed.anchors((self.board / "T001" / "report.md").read_text())))
        git(self.repo, "rm", "-q", "broken.py")
        git(self.repo, "commit", "-q", "-m", "drop broken.py")
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "update-ref", "refs/heads/ham/main", head)
        s = seed.choose(self.ws, self.st, "Make b.py frobnicate faster", "The jobs wait too long.", n_files=2)
        self.assertEqual(["T001"], [x["task"] for x in s["notes"]])
        n = s["notes"][0]
        self.assertEqual("T001", n["task"])
        self.assertEqual(["DID added a retry around the frobnicate calls", "WHERE `c.py:8-9` retry",
                          "VERIFY python3 -m unittest tests.test_c", "DID second"], n["anchors"])
        self.assertEqual("", n["note"])
        out = seed.text(s)
        self.assertIn("- T001 (frobnicate faster with a retry loop) changed `c.py`:\n"
                      "  - DID added a retry around the frobnicate calls\n  - WHERE `c.py:8-9` retry\n", out)
        self.assertNotIn("broken.py", out)
        self.assertNotIn("Worth knowing", out)
        self.assertLessEqual(len(out.encode()), 1500)
        small = seed.text(s, cap=len(out.encode()) - 1)            # over the cap: the last anchor lines go first
        self.assertIn("- T001", small)
        self.assertNotIn("DID second", small)
        # a WHERE whose file is still there at the base commit stays; with no anchors left, the note comes back
        r = seed.rank("frobnicate faster", "", {"c.py": [], "b.py": []},
                      [{"id": "T9", "title": "frobnicate faster", "changed": ["c.py"], "note": "old note",
                        "anchors": ["WHERE gone.py:3 f"]}])
        self.assertEqual(([], "old note"), (r["notes"][0]["anchors"], r["notes"][0]["note"]))
        self.assertIn("Worth knowing: old note", seed.text(r))

    def test_where_anchor_to_a_changed_file_is_rechecked_at_the_base(self):
        # T208: a WHERE line is checked only when its file changed since its task landed
        (self.board / "T001" / "report.md").write_text(
            "# T001\n\n## Anchors\n\n- DID added a retry\nWHERE a.py:4 load_settings\nWHERE `c.py:8-9` retry\n"
            "WHERE c.py:4 parse_config\nWHERE broken.py:1 oops\n")
        git(self.repo, "rm", "-q", "broken.py")
        head = commit(self.repo, "move retry down 20 lines, drop parse_config",
                      {"c.py": '"""Charlie: parsing configuration."""\n' + "# pad\n" * 24 +
                       "\n\ndef retry(fn):\n    return fn()\n"})
        git(self.repo, "update-ref", "refs/heads/ham/main", head)
        s = seed.choose(self.ws, self.st, "Make b.py frobnicate faster", "The jobs wait too long.", n_files=2)
        self.assertEqual(["DID added a retry", "WHERE a.py:4 load_settings", "WHERE `c.py:28-29` retry",
                          "WHERE c.py:4 parse_config (may have moved)"], s["notes"][0]["anchors"])
        # git failing (an unknown commit) passes the anchors on unchanged
        lines = ["WHERE c.py:8 retry"]
        self.assertEqual(lines, seed.recheck_anchors(self.repo, "0" * 40, head, lines))

    def test_nothing_to_give(self):
        self.assertEqual({}, seed.choose(self.ws, self.st, "b.py", "", n_files=0))
        self.assertEqual({}, seed.choose(self.ws, self.st, "b.py", ""))            # no ham/main
        self.assertEqual("", seed.text({}))
        self.assertEqual("", seed.text({"files": [], "head": "x"}))

    def test_replay(self):
        res = seed.replay(self.repo, self.board)
        self.assertEqual(["T001", "T002"], [r["id"] for r in res["tasks"]])
        self.assertEqual(["c.py"], res["tasks"][0]["gold"])
        self.assertEqual(2, res["n"])

    def test_a_file_the_title_names_stays_first_over_a_busy_body(self):
        # T061: the title named the file, the body named many others that word match and history favoured
        noisy = {f"x/o{i}.py": f'"""Board hub queue {i}: leases, nodes and the dashboard."""\n\n\n'
                 f'def lease_{i}(board, hub, queue):\n    """Lease board tasks from the hub queue."""\n'
                 f'    return [board, hub, queue, "lease board hub queue dashboard nodes"]\n' for i in range(10)}
        src = {"x/target.py": '"""Target: the prompt a node writes."""\n\n\ndef write(prompt):\n'
                              '    return prompt\n', **noisy}
        files = {p: seed.symbols(p, t) for p, t in src.items()}
        body = "The board, hub and queue lease nodes: " + ", ".join(noisy) + \
            ". Each of them leases board tasks from the hub queue and shows them on the dashboard."
        earlier = [{"id": f"T00{i}", "title": "lease board tasks from the hub queue", "body": "nodes, dashboard",
                    "changed": [f"x/o{i}.py", f"x/o{i + 1}.py"], "note": ""} for i in range(0, 9, 2)]
        s = seed.rank("Shorten the prompt in x/target.py", body, files, earlier)
        self.assertEqual("x/target.py", s["ranked"][0])
        self.assertEqual("x/target.py", s["named"][0])
        self.assertEqual(11, len(s["named"]))
        self.assertEqual("named in the task", s["files"][0]["why"])

    def test_a_task_naming_no_file_finds_the_module_its_docstring_and_history_match(self):
        # T049: prose only; word match and the most similar tasks favour short files that repeat the task's words,
        # while the right module is a long one whose docstring says what it is
        src = {f"n{i}.py": f'"""Store number {i}."""\n\n\ndef keep_{i}(items):\n'
                           + (f'    return ["remove badge queue dashboard"] * 3 + [items]\n' if i < 4 else
                              '    return sorted(items)\n') for i in range(10)}
        src["web.py"] = '"""The dashboard: the badge and the queue panel."""\n' + "".join(
            f'\n\ndef render_part_{i}(html, style, layout):\n    return html + style + "markup grid {i}"\n'
            for i in range(40))
        files = {p: seed.symbols(p, t) for p, t in src.items()}
        earlier = [{"id": "T001", "title": "add a badge to the dashboard", "body": "Show the queue on the page.",
                    "changed": ["web.py"], "note": ""}] + \
                  [{"id": f"T00{i + 2}", "title": "remove the queue badge from the dashboard store",
                    "body": "Remove badge items from the queue.", "changed": [f"n{i}.py"], "note": ""}
                   for i in range(3)]
        s = seed.rank("Remove the queue badge from the dashboard", "It clutters the view.", files, earlier)
        self.assertEqual([], s["named"])
        self.assertIn("web.py", s["ranked"][:3])


class BoardSeed(unittest.TestCase):
    """The seed the hub chooses at issue, shown in a do task's prompt and scored when the task lands."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, **cfg):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            ws.cfg["board"].update(cfg)
        return t

    def prompt(self, t):
        t.hub.cycle(now=t.clock)
        task = t.nodes["alice"].next(1)["tasks"][0]
        return task, Path(task["prompt_file"]).read_text()

    def test_a_do_task_starts_where_the_seed_points_and_is_scored_when_it_lands(self):
        t = self.team()
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        task, text = self.prompt(t)
        start = text.index("## Where to start")
        self.assertLess(text.index("## Must / Must not"), start)
        self.assertLess(start, text.index("## Lessons you leave"))
        self.assertIn("`calc.py`", text[start:text.index("## Lessons you leave")])
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {a: {"append": {"calc.py": MUL}}}})
        self.assertTrue(t.nodes["alice"].submit(task["id"]).get("ok"))
        st = t.go()
        self.assertEqual(st["items"][a]["state"], "completed")
        ev = [e for e in t.ws.read_jsonl(t.ws.p("events.jsonl")) if e["event"] == "seed_scored"]
        self.assertEqual([e["task"] for e in ev], [a])
        self.assertIn("calc.py", ev[0]["files"])
        self.assertEqual((ev[0]["changed"], ev[0]["recall5"], ev[0]["hit"], ev[0]["off"]), (["calc.py"], 1.0, True, False))

    def test_no_seed_when_seed_files_is_zero(self):
        t = self.team(seed_files=0)
        t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        self.assertNotIn("## Where to start", self.prompt(t)[1])

    def test_the_odd_half_has_a_seed_but_is_not_shown_it(self):
        t = self.team(seed_ab=True)
        a = t.post("add mul", body="Add mul(a, b) to calc.py.", check="tests")
        self.assertTrue(int(a[1:]) % 2)
        task, text = self.prompt(t)
        self.assertNotIn("## Where to start", text)
        rec = board.load(t.ws)["tasks"][task["id"]]
        self.assertTrue(rec["seed_off"])
        self.assertIn("calc.py", [f["path"] for f in rec["seed"]["files"]])


class ABSplit(unittest.TestCase):
    """The orthogonal 2x2 A/B split: bit 0 of a do task's number hides its seed, bit 1 its code map."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_four_do_tasks_land_in_the_four_cells_and_task_open_says_which(self):
        from hamstercule import metrics
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            ws.cfg["board"].update(seed_ab=True, codemap_ab=True)
        ids = [t.post(f"add mul {i}", body="Add mul(a, b) to calc.py.", check="tests") for i in range(4)]
        self.assertEqual(ids, ["T001", "T002", "T003", "T004"])
        t.hub.cycle(now=t.clock)
        tasks = board.load(t.ws)["tasks"]
        cells = {a: (not tasks[f"{a}.do"].get("seed_off"), not tasks[f"{a}.do"].get("codemap_off")) for a in ids}
        self.assertEqual(cells, {"T001": (False, True), "T002": (True, False), "T003": (False, False),
                                 "T004": (True, True)})
        self.assertTrue(all(tasks[f"{a}.do"]["seed"] for a in ids))        # an off task still has one to score
        ev = t.ws.read_jsonl(t.ws.p("events.jsonl"))
        opened = {}
        for i, e in enumerate(ev):
            if e["event"] == "task_open":
                opened.setdefault(e["task"], []).append((i, e.get("arms")))
        for a, (s, m) in cells.items():
            self.assertEqual(opened[f"{a}.do"][-1][1], {"seed": s, "map": m, "skill": True})
            self.assertEqual(metrics.arms_of(opened, {}, f"{a}.do", len(ev)),
                             {"seed": "on" if s else "off", "map": "on" if m else "off"})

    def test_a_map_off_task_gets_the_trusted_section_without_the_code_map(self):
        import unittest.mock
        from hamstercule import codemap, instructions
        from hamstercule.ws import Workspace
        from test_codemap import make, package

        class WS:
            protected = staticmethod(lambda rel: False)
            read_json = staticmethod(Workspace.read_json)

            def __init__(self, wt):
                self.dir = Path(wt) / ".hamstercule"

            def p(self, *parts):
                return self.dir.joinpath(*map(str, parts))

            def ledger(self):
                return [{"id": "E001", "kind": "fact", "statement": "a trusted fact"}]

            def rel(self, p):
                return str(p)

        for off in (True, False):
            wt = make(Path(self.tmp.name) / f"T002.do-{off}", package())
            state = wt / ".hamstercule" / "board" / "state.json"
            state.parent.mkdir(parents=True)
            rec = {"state": "open", **({"codemap_off": True} if off else {})}
            state.write_text(json.dumps({"version": 1, "items": {}, "tasks": {"T002.do": rec}}))
            with unittest.mock.patch.object(instructions.library, "entries", return_value=[]), \
                    unittest.mock.patch.object(instructions.skills, "approved", return_value=[]):
                self.assertIn("AGENTS.md", instructions.write(wt, WS(wt), tid="T002.do"))
            agents = (wt / "AGENTS.md").read_text()
            self.assertIn("E001", agents)
            (self.assertNotIn if off else self.assertIn)(codemap.HEADER, agents)

    def test_bit_2_puts_a_do_task_in_the_context_skill_off_arm_and_task_open_says_so(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            ws.cfg["board"].update(context_skill_ab=True)
        ids = [t.post(f"add mul {i}", body="Add mul(a, b) to calc.py.", check="tests") for i in range(5)]
        t.hub.cycle(now=t.clock)
        tasks = board.load(t.ws)["tasks"]
        self.assertEqual({a: bool(tasks[f"{a}.do"].get("context_skill_off")) for a in ids},
                         {"T001": False, "T002": False, "T003": False, "T004": True, "T005": True})
        arms = {e["task"]: e["arms"] for e in t.ws.read_jsonl(t.ws.p("events.jsonl")) if e["event"] == "task_open"}
        self.assertEqual({a: arms[f"{a}.do"]["skill"] for a in ids},
                         {"T001": True, "T002": True, "T003": True, "T004": False, "T005": False})

    def test_a_skill_off_task_gets_no_managing_your_context_section(self):
        import unittest.mock
        from hamstercule import instructions
        from hamstercule.ws import Workspace
        from test_codemap import make, package

        class WS:
            protected = staticmethod(lambda rel: False)
            read_json = staticmethod(Workspace.read_json)

            def __init__(self, wt):
                self.dir = Path(wt) / ".hamstercule"

            def p(self, *parts):
                return self.dir.joinpath(*map(str, parts))

            def ledger(self):
                return [{"id": "E001", "kind": "fact", "statement": "a trusted fact"}]

            def rel(self, p):
                return str(p)

        self.assertLess(len(instructions.CONTEXT_SKILL), 1200)
        for off in (True, False):
            wt = make(Path(self.tmp.name) / f"T004.do-{off}", package())
            state = wt / ".hamstercule" / "board" / "state.json"
            state.parent.mkdir(parents=True)
            rec = {"state": "open", **({"context_skill_off": True} if off else {})}
            state.write_text(json.dumps({"version": 1, "items": {}, "tasks": {"T004.do": rec}}))
            with unittest.mock.patch.object(instructions.library, "entries", return_value=[]), \
                    unittest.mock.patch.object(instructions.skills, "approved", return_value=[]):
                self.assertIn("AGENTS.md", instructions.write(wt, WS(wt), tid="T004.do"))
            agents = (wt / "AGENTS.md").read_text()
            self.assertIn("E001", agents)
            (self.assertNotIn if off else self.assertIn)("## Managing your context", agents)
            if not off:
                start = agents.index("## Managing your context")
                self.assertLess(start, agents.index("## Code map"))
                self.assertLess(len(agents[start:agents.index("## Code map")]), 1200)

    def test_a_do_task_on_the_hamstercule_tree_with_no_loop_records_all_four_arms(self):
        from hamstercule import context, library
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        for ws in {id(t.ws): t.ws, id(t.hub.ws): t.hub.ws}.values():
            for marker in ("hamstercule/hub.py", "bin/ham"):
                (ws.root / marker).parent.mkdir(parents=True, exist_ok=True)
                (ws.root / marker).touch()
        library.share(t.ws, library.LESSON, "Keep calc.py small", summary="add mul beside add in calc.py",
                      lesson=True, now=t.clock)
        ids = [t.post(f"add mul {i}", body="Add mul(a, b) to calc.py.", check="tests") for i in range(8)]
        t.hub.cycle(now=t.clock)
        st = board.load(t.ws)
        self.assertFalse(st.get("loop"))
        arms = {e["task"]: e["arms"] for e in t.ws.read_jsonl(t.ws.p("events.jsonl")) if e["event"] == "task_open"}
        for a in ids:
            self.assertEqual(set(arms[f"{a}.do"]), {"seed", "map", "skill", "context", "refocus"})
        num = {a: int(a[1:]) for a in ids}
        self.assertEqual({a: arms[f"{a}.do"]["seed"] for a in ids}, {a: not num[a] & 1 for a in ids})
        self.assertEqual({a: arms[f"{a}.do"]["map"] for a in ids}, {a: not num[a] >> 1 & 1 for a in ids})
        self.assertEqual({a: arms[f"{a}.do"]["skill"] for a in ids}, {a: not num[a] >> 2 & 1 for a in ids})
        self.assertEqual({a: arms[f"{a}.do"]["context"] for a in ids}, {a: a != "T008" for a in ids})
        self.assertEqual({a: arms[f"{a}.do"]["refocus"] for a in ids}, {a: True for a in ids})     # bit 4 unset
        self.assertNotIn("context", st["tasks"]["T008.do"])
        self.assertNotIn(context.SECTION, t.ws.p("prompts", "T008.do.md").read_text())
        self.assertIn(context.SECTION, t.ws.p("prompts", "T001.do.md").read_text())

    def test_ab_on_by_itself_on_the_hamstercule_tree_loop_or_not_and_an_explicit_false_wins(self):
        from hamstercule.ws import Workspace
        root = Path(self.tmp.name)
        ws = types.SimpleNamespace(cfg={"board": {}}, root=root, explicit_key=lambda sec, key: False)
        live = {"loop": {"phase": "build"}}
        self.assertFalse(board._ab_on(ws, live, "seed_ab"))                 # not Hamstercule: no markers
        for marker in ("hamstercule/hub.py", "bin/ham"):
            (root / marker).parent.mkdir(parents=True, exist_ok=True)
            (root / marker).write_text("")
        self.assertTrue(board._ab_on(ws, live, "seed_ab"))
        self.assertTrue(board._ab_on(ws, live, "codemap_ab"))
        self.assertTrue(board._ab_on(ws, {}, "seed_ab"))                    # no loop running: still split
        self.assertTrue(board._ab_on(ws, {"loop": {"phase": "done"}}, "seed_ab"))
        ws.explicit_key = lambda sec, key: (sec, key) == ("board", "codemap_ab")
        self.assertFalse(board._ab_on(ws, live, "codemap_ab"))              # config.toml said false
        self.assertTrue(board._ab_on(ws, live, "seed_ab"))
        ws.cfg["board"]["codemap_ab"] = True
        self.assertTrue(board._ab_on(ws, {}, "codemap_ab"))                 # said true: on anywhere
        (root / ".hamstercule").mkdir()
        (root / ".hamstercule" / "config.toml").write_text("[board]\ncodemap_ab = false\n")
        real = Workspace(root)
        self.assertTrue(real.explicit_key("board", "codemap_ab"))
        self.assertFalse(real.explicit_key("board", "seed_ab"))
        self.assertFalse(board._ab_on(real, live, "codemap_ab"))
        self.assertTrue(board._ab_on(real, live, "seed_ab"))


ENGINE = "pkg/engine.py"
SRC = ('"""Engine: jobs, queues and the big class."""\n\n\n'
       'def tiny_helper(a):\n    return a\n\n\n'
       'def busy_queue(jobs):\n    """Frobnicate the queue of jobs: wibble wobble zorp quux blarg flimflam snork grue plugh '
       'xyzzy."""\n'
       '    return [frobnicate(j) for j in jobs if queue(j)]  # queue jobs frobnicate\n\n\n'
       'def greet():\n    return "' + "✓" * 200 + '"\n\n\n'
       'def edge80(x):\n' + "".join(f"    x += {i}\n" for i in range(78)) + '    return x\n\n\n'
       'def long_fn(x):\n    """Long one."""\n' + "".join(f"    x = x + {i}\n" for i in range(90)) + '    return x\n\n\n'
       'class Big:\n    """Big things: ``` fenced, naïve café ✓."""\n\n'
       + "".join(f"    def m{i}(self, x):\n        return x + {i}\n\n" for i in range(30))
       + "    def last(self):\n        return '✓'\n\n\n"
       'class Small:\n    def keep(self, item):\n        return item\n\n    def drop(self, item):\n        return None\n')
OTHER = '"""Other: frobnicate queue jobs."""\n\n\ndef frob_jobs(queue):\n    """Frobnicate queue jobs."""\n' \
        '    return queue\n'
MOD = ('"""Tables: parse rows and render them."""\n\n\n'
       'def parse_rows(text):\n    """Split text into rows."""\n    rows = []\n'
       '    for line in text.splitlines():\n        rows.append(line.split(","))\n    return rows\n\n\n'
       'def render_table(rows):\n    """Render rows as text."""\n    out = []\n'
       '    for row in rows:\n        out.append(" | ".join(row))\n    return "\\n".join(out)\n\n\n'
       'def unrelated(x):\n    return x * 2\n')
TEST_OTHER = 'import mod\n\n\ndef test_parse():\n    assert mod.parse_rows("a,b") == [["a", "b"]]\n'


def ast_spans(src):
    import ast
    out = {}

    def visit(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out[prefix + ch.name] = (ch.lineno, ch.end_lineno)
                visit(ch, prefix + ch.name + ".")
    visit(ast.parse(src), "")
    return out


class EvidencePack(unittest.TestCase):
    """The off-by-default function-level pack: named symbols first, whole bodies up to 80 lines, else signatures."""

    def setUp(self):
        Seed.setUp(self)
        self.files = {ENGINE: seed.symbols(ENGINE, SRC), "pkg/other.py": seed.symbols("pkg/other.py", OTHER)}
        self.order = [[ENGINE, s["q"], s["line"], s["end"]] for s in self.files[ENGINE] if not s["q"].startswith("<")]

    def test_the_pack_and_its_section_stay_within_the_budget_in_bytes(self):
        tests = [(ENGINE, "tests/test_engine.py")]
        for budget in [0, 1, 50, 121, 122, 123, 124, 200, 500, 1500, 6000] + list(range(0, 4000, 41)):
            entries = seed.pack(self.order, {ENGINE: SRC}, budget, files=self.files, tests=tests)
            out = seed.pack_text({"head": "f" * 40, "pack": entries})
            self.assertLessEqual(len(out.encode("utf-8")), budget, budget)
            self.assertEqual(bool(entries), bool(out))
        self.assertEqual([], seed.pack(self.order, {ENGINE: SRC}, 0))
        entries = seed.pack(self.order, {ENGINE: SRC}, 6000, files=self.files, tests=tests)
        out = seed.pack_text({"head": "f" * 40, "pack": entries})
        self.assertTrue(out.startswith("## Code to start from\n\nCut from ham/main at ffffffff by word match"))
        self.assertTrue(out.endswith("```\n\n- Tests for `pkg/engine.py`: `tests/test_engine.py`"), out[-200:])
        self.assertIn("✓" * 200, out)
        self.assertGreater(len(out.encode()), 4000)         # the rest of the budget goes to code
        self.assertIn('````python\nclass Big:\n    """Big things: ``` fenced', out)    # a fence longer than ```

    def test_a_symbol_the_task_names_goes_first(self):
        paths, _, flat, sym_bm, _ = seed._indexes(self.files)
        texts = {ENGINE: SRC, "pkg/other.py": OTHER}
        for title, named in (("Make tiny_helper frobnicate the queue jobs", "tiny_helper"),
                             ("Fix `Small.keep` when frobnicate queue jobs pile up", "Small.keep"),
                             ("engine.tiny_helper drops frobnicate queue jobs", "tiny_helper")):
            with self.subTest(title=title):
                body = "Frobnicate the queue jobs: wibble wobble zorp quux blarg flimflam snork grue plugh xyzzy."
                r = seed.rank(title, body, self.files, [])
                ss = sym_bm.scores(seed.words(f"{title}\n{title}\n{body}"))
                score = {(f, s["q"]): ss[i] for i, (f, s) in enumerate(flat)}
                self.assertGreater(score[(ENGINE, "busy_queue")], score[(ENGINE, named)])
                self.assertEqual([ENGINE, named], r["order"][0][:2])
                self.assertEqual(1, sum(1 for x in r["order"] if x[:2] == [ENGINE, named]))
                self.assertIn([ENGINE, "busy_queue"], [x[:2] for x in r["order"][1:3]])
                self.assertEqual(named, seed.pack(r["order"], texts, 6000, files=self.files)[0]["q"])
                self.assertEqual({"files", "notes", "ranked", "named", "order"}, set(r))

    def test_the_ladder_follows_the_80_line_cap_and_the_ast(self):
        entries = seed.pack(self.order, {ENGINE: SRC}, 100_000, files=self.files)
        spans, lines = ast_spans(SRC), SRC.splitlines()
        by = {e["q"]: e for e in entries}
        for e in entries:
            self.assertEqual(spans[e["q"]], (e["line"], e["end"]), e["q"])
            self.assertTrue(e["text"].startswith(f"`{ENGINE}` `{e['q']}` :{e['line']}-{e['end']}"), e["text"][:80])
            if e["mode"] == "body":
                self.assertEqual(e["end"], e["shown_end"])
                self.assertLessEqual(e["end"] - e["line"] + 1, seed.PACK_CAP_LINES)
                self.assertIn("\n".join(lines[e["line"] - 1:e["end"]]), e["text"])
        self.assertEqual(("body", 80), (by["edge80"]["mode"], by["edge80"]["end"] - by["edge80"]["line"] + 1))
        lf = by["long_fn"]
        self.assertEqual("signature", lf["mode"])
        self.assertLess(lf["shown_end"], lf["end"])
        self.assertIn('def long_fn(x):\n    """Long one."""\n```', lf["text"])
        self.assertNotIn("x = x + 5", lf["text"])
        big = by["Big"]
        self.assertEqual(("signature", big["line"] + 1), (big["mode"], big["shown_end"]))
        self.assertIn('class Big:\n    """Big things: ``` fenced, naïve café ✓."""\n# methods: m0 :', big["text"])
        self.assertIn(f"m11 :{spans['Big.m11'][0]}", big["text"])
        self.assertNotIn("m12 :", big["text"])              # at most 12 methods
        for m in ("Big.m0", "Big.m29", "Big.last"):         # the class's signature does not hide its methods
            self.assertEqual("body", by[m]["mode"])
        self.assertEqual("body", by["Small"]["mode"])
        self.assertNotIn("Small.keep", by)                  # already shown inside the class's body
        self.assertNotIn("Small.drop", by)

    def test_a_test_file_is_linked_only_when_the_seed_lacks_it(self):
        files = {p: seed.symbols(p, "def f():\n    return 1\n") for p in
                 ("pkg/alpha.py", "pkg/beta.py", "tests/test_alpha.py", "tests/test_zeta.py", "README.md")}
        files["tests/test_misc.py"] = seed.symbols("tests/test_misc.py", "x = 1\n")
        texts = {"tests/test_misc.py": "from pkg import beta\n\n\ndef test_b():\n    assert beta.run()\n",
                 "tests/test_zeta.py": "import beta\n", "tests/test_alpha.py": "import alpha\n"}
        both = [("pkg/alpha.py", "tests/test_alpha.py"), ("pkg/beta.py", "tests/test_misc.py")]
        self.assertEqual(both, seed._missing_tests(files, ["pkg/alpha.py", "README.md", "pkg/beta.py"],
                                                   files_text=texts))
        self.assertEqual(both[1:], seed._missing_tests(files, ["pkg/alpha.py", "tests/test_alpha.py", "pkg/beta.py"],
                                                       files_text=texts))
        self.assertEqual([], seed._missing_tests(files, ["pkg/alpha.py", "pkg/beta.py", "tests/test_alpha.py",
                                                         "tests/test_misc.py"], files_text=texts))
        entries = seed.pack([["pkg/beta.py", "f", 1, 2]], {"pkg/beta.py": "def f():\n    return 1\n"}, 6000,
                            tests=both[1:])
        self.assertEqual(["body", "test"], [e["mode"] for e in entries])
        self.assertEqual("- Tests for `pkg/beta.py`: `tests/test_misc.py`", entries[-1]["text"])

    def test_off_by_default_and_on_with_seed_pack(self):
        git(self.repo, "update-ref", "refs/heads/ham/main", self.head)
        args = (self.st, "Make b.py frobnicate faster", "The jobs wait too long.")
        base = seed.choose(self.ws, *args, n_files=2)                   # no cfg at all: a fixture's namespace
        self.assertTrue(base["files"])
        self.assertNotIn("pack", base)
        self.assertNotIn("order", base)
        for off in (0, False, None, "x"):
            self.ws.cfg = {"board": {"seed_pack": off}}
            s = seed.choose(self.ws, *args, n_files=2)
            self.assertEqual(base, s)
            self.assertEqual(seed.text(base), seed.text(s))
        self.ws.cfg = {"board": {"seed_pack": 6000}}
        s = seed.choose(self.ws, *args, n_files=2)
        self.assertTrue(s["pack"])
        self.assertEqual(base, {k: v for k, v in s.items() if k != "pack"})
        out = seed.text(s)
        self.assertTrue(out.startswith(seed.text(base) + "\n\n## Code to start from\n\nCut from ham/main at "
                                       + self.head[:8]))
        self.assertIn("`b.py` `frobnicate` :5-7\n```python\ndef frobnicate(jobs):", out)
        self.assertLessEqual(len(seed.pack_text(s).encode()), 6000)
        self.assertEqual(seed.text(base), seed.text({**s, "pack": []}))

    def test_a_do_task_prompt_shows_the_pack_only_when_seed_pack_is_set(self):
        for budget in (None, 6000):
            with self.subTest(budget=budget):
                self.tmp = tempfile.TemporaryDirectory()
                self.addCleanup(self.tmp.cleanup)
                t = BoardSeed.team(self, **({"seed_pack": budget} if budget else {}))
                t.post("add mul", body="Add mul(a, b) to calc.py next to `add`.", check="tests")
                task, text = BoardSeed.prompt(self, t)
                rec = board.load(t.ws)["tasks"][task["id"]]
                self.assertIn("## Where to start", text)
                if budget:
                    self.assertTrue(rec["seed"]["pack"])
                    self.assertLess(text.index("## Where to start"), text.index("## Code to start from"))
                    self.assertIn("`calc.py` `add` :1-2\n```python\ndef add(a, b):\n    return a + b\n```", text)
                else:
                    self.assertNotIn("pack", rec["seed"])
                    self.assertNotIn("## Code to start from", text)

    def test_replay_scores_the_pack_on_landed_tasks(self):
        import contextlib
        import io
        repo, bd = self.root / "rp", self.root / "rb"
        repo.mkdir()
        (repo / "tests").mkdir()
        git(repo, "init", "-q", "-b", "main")
        start = commit(repo, "start", {"mod.py": MOD, "tests/test_other.py": TEST_OTHER})
        t1 = commit(repo, "T001: parse_rows drops empty lines", {"mod.py": MOD.replace(
            '        rows.append(line.split(","))\n',
            '        if line.strip():\n            rows.append(line.split(","))\n')})
        cur = (repo / "mod.py").read_text()
        commit(repo, "T075: render_table pads columns", {"mod.py": cur.replace(
            'out.append(" | ".join(row))', 'out.append(" | ".join(c.ljust(8) for c in row))')})
        bd.mkdir()
        (bd / "T001.json").write_text(json.dumps({"title": "parse_rows drops empty lines",
                                                  "body": "Fix parse_rows in mod.py so empty lines are skipped."}))
        (bd / "T075.json").write_text(json.dumps({"title": "render_table pads columns",
                                                  "body": "render_table in mod.py should pad each cell."}))
        self.assertEqual({"mod.py": [(8, 1)]}, seed._hunks(repo, start, t1))
        files = seed.index(repo, start)
        self.assertEqual([("mod.py", "tests/test_other.py")], seed._missing_tests(files, ["mod.py"], repo=repo,
                                                                                    head=start))
        plain = seed.replay(repo, bd)
        res = seed.replay(repo, bd, pack_budget=6000)
        self.assertNotIn("pack", plain)
        self.assertFalse(any("pack" in r for r in plain["tasks"]))
        self.assertEqual(plain, {**{k: v for k, v in res.items() if k != "pack"},
                                 "tasks": [{k: v for k, v in r.items() if k != "pack"} for r in res["tasks"]]})
        p = res["pack"]
        self.assertEqual(6000, p["budget"])
        self.assertEqual((2, 1, 0), (p["all"]["n"], p["held_out"]["n"], p["post_t089"]["n"]))
        for sl in ("all", "held_out"):
            self.assertGreater(p[sl]["pooled_hunk_coverage"], 0)
            self.assertEqual(p[sl]["n"], p[sl]["func_hit_at_1"])
            self.assertLessEqual(p[sl]["mean_pack_bytes"], 6000)
            self.assertLessEqual(p[sl]["max_pack_bytes"], 6000)
        self.assertEqual((0, None, None), (p["post_t089"]["hunks"], p["post_t089"]["pooled_hunk_coverage"],
                                           p["post_t089"]["func_hit_at_1_rate"]))
        row = res["tasks"][0]["pack"]
        self.assertEqual((1, 1, 1.0, True, True), (row["hunks"], row["hunks_covered"], row["hunk_coverage"],
                                                   row["func_hit_at_1"], row["func_hit_at_3"]))
        self.assertLessEqual(row["bytes"], 6000)
        self.assertEqual(["mod.py:parse_rows"], row["top"][:1])
        for argv, has in ((["--pack", "6000"], True), ([], False)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(0, seed.main(["replay", "--repo", str(repo), "--board", str(bd), *argv]))
            out = json.loads(buf.getvalue())
            self.assertEqual(has, "pack" in out)
            if has:
                self.assertEqual(p, out["pack"])

    def test_replay_slices_by_commit_with_after_and_pairs_a_selected_pack(self):
        import contextlib
        import io
        repo, bd = self.root / "rp", self.root / "rb"
        repo.mkdir()
        bd.mkdir()
        git(repo, "init", "-q", "-b", "main")
        commit(repo, "start", {"mod.py": MOD})
        steps = (("T001", "parse_rows drops empty lines", "Fix parse_rows in mod.py so empty lines are skipped.",
                  ('        rows.append(line.split(","))\n',
                   '        if line.strip():\n            rows.append(line.split(","))\n')),
                 ("T009", "render_table pads columns", "render_table in mod.py should pad each cell.",
                  ('out.append(" | ".join(row))', 'out.append(" | ".join(c.ljust(8) for c in row))')),
                 ("T005", "unrelated triples", "unrelated in mod.py should triple x.", ("x * 2", "x * 3")),
                 ("T012", "parse_rows strips cells", "parse_rows in mod.py should strip each cell.",
                  ('line.split(",")', '[c.strip() for c in line.split(",")]')))
        shas = {}
        for tid, title, body, (old, new) in steps:
            cur = (repo / "mod.py").read_text()
            shas[tid] = commit(repo, f"{tid}: {title}", {"mod.py": cur.replace(old, new)})
            (bd / f"{tid}.json").write_text(json.dumps({"title": title, "body": body}))

        def cli(*argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = seed.main(["replay", "--repo", str(repo), "--board", str(bd), *argv])
            return rc, buf.getvalue()

        # no new flag: the keys of before, nothing more, and main prints exactly the summary
        for budget in (0, 6000):
            res = seed.replay(repo, bd, pack_budget=budget)
            self.assertEqual(["n", "fused", "named", "max_text_bytes", "tasks"] + (["pack"] if budget else []),
                             list(res))
            self.assertEqual(["T001", "T009", "T005", "T012"], [r["id"] for r in res["tasks"]])
            for r in res["tasks"]:
                self.assertEqual(["id", "gold", "top5", "named", "fused", "baseline"] + (["pack"] if budget else []),
                                 list(r))
                if budget:
                    self.assertEqual(["bytes", "hunks", "hunks_covered", "hunk_coverage", "func_hit_at_1",
                                      "func_hit_at_3", "full", "sig", "tests", "top"], list(r["pack"]))
            if budget:
                self.assertEqual(["budget", "all", "held_out", "post_t089"], list(res["pack"]))
            rc, out = cli(*(["--pack", str(budget)] if budget else []))
            self.assertEqual(0, rc)
            self.assertEqual(json.dumps({k: v for k, v in res.items() if k != "tasks"}, indent=1) + "\n", out)

        # --after: by commit, not by number: T005 landed after T009
        res = seed.replay(repo, bd, pack_budget=6000, after=shas["T009"][:7])
        self.assertEqual(shas["T009"], res["after"])
        self.assertEqual(["T005", "T012"], res["eval_ids"])
        ev = [r for r in res["tasks"] if r["id"] in ("T005", "T012")]
        self.assertEqual(2, res["eval"]["n"])
        self.assertEqual(seed._mean([r["fused"] for r in ev], "MRR"), res["eval"]["fused"]["MRR"])
        self.assertEqual(seed._pack_slice(r["pack"] for r in ev), res["pack"]["eval"])
        self.assertEqual(2, res["pack"]["eval"]["n"])
        self.assertEqual(4, res["pack"]["all"]["n"])
        self.assertEqual(seed.replay(repo, bd, pack_budget=6000)["pack"],
                         {k: v for k, v in res["pack"].items() if k != "eval"})
        self.assertNotIn("pack", seed.replay(repo, bd, after=shas["T009"]))

        # --select bm25: the candidate is today's pack, and every paired delta is zero
        res = seed.replay(repo, bd, pack_budget=6000, after=shas["T009"], select="bm25")
        self.assertEqual("bm25", res["pack"]["select"])
        for r in res["tasks"]:
            self.assertEqual({k: v for k, v in r["pack"].items() if k != "cand"}, r["pack"]["cand"])
        self.assertEqual(["all", "held_out", "post_t089", "eval"], list(res["pack"]["paired"]))
        for s, pr in res["pack"]["paired"].items():
            self.assertEqual(res["pack"][s], res["pack"]["cand"][s])
            self.assertEqual((0, 0, 0, 0, 0), (pr["up"], pr["down"], pr["net_hunks"], pr["net_without_largest_gain"],
                                               pr["net_without_largest_task"]), s)
            self.assertEqual(pr["base_pooled_without_largest_task"], pr["cand_pooled_without_largest_task"])
        self.assertEqual("T005", res["pack"]["paired"]["eval"]["largest_gain_task"])     # first on ties
        rc, out = cli("--pack", "6000", "--after", shas["T009"], "--select", "bm25")
        self.assertEqual(0, rc)
        self.assertEqual(res["pack"], json.loads(out)["pack"])

        # the paired summary of a candidate that differs
        rows = [{"id": "T1", "pack": {"hunks": 2, "hunks_covered": 0, "cand": {"hunks": 2, "hunks_covered": 2}}},
                {"id": "T2", "pack": {"hunks": 5, "hunks_covered": 3, "cand": {"hunks": 5, "hunks_covered": 2}}},
                {"id": "T3", "pack": {"hunks": 0, "hunks_covered": 0, "cand": {"hunks": 0, "hunks_covered": 0}}},
                {"id": "T4", "pack": {"hunks": 3, "hunks_covered": 1, "cand": {"hunks": 3, "hunks_covered": 3}}}]
        self.assertEqual({"n": 3, "up": 2, "down": 1, "net_hunks": 3, "largest_gain_task": "T1",
                          "net_without_largest_gain": 1, "largest_task": "T2", "net_without_largest_task": 4,
                          "base_pooled_without_largest_task": 0.2, "cand_pooled_without_largest_task": 1.0},
                         seed._paired(rows))

        # what fails
        with self.assertRaises(ValueError):
            seed.replay(repo, bd, select="bm25")
        with self.assertRaises(ValueError):
            seed.replay(repo, bd, after="0123456789abcdef0123456789abcdef01234567")
        for argv in (["--select", "bm25"], ["--after", "nosuchcommit"], ["--pack", "6000", "--select", "nope"]):
            with self.assertRaises(SystemExit) as cm:
                cli(*argv)
            self.assertNotEqual(0, cm.exception.code, argv)

    def _simtask_repo(self):
        """rep.py: export_report, eight word-matched fillers, the short zz_fill (one word in common with the task
        text) and Box.put. T001 and T003 (the same text) change zz_fill, export_report, f_delta and f_hotel;
        T002 changes LIMIT and Box.put; T004, today's task, is like T001 and T003."""
        fillers = ["f_alpha", "f_bravo", "f_charlie", "f_delta", "f_echo", "f_golf", "f_hotel", "f_india"]
        src = ('"""Reports: export them."""\nLIMIT = 3\n\n\n'
               'def export_report(rows):\n    """Export the report rows as cells."""\n    return [str(r) for r in rows]\n'
               + "".join(f'\n\ndef {n}(rows):\n    """Report export cells wider pads, {n}."""\n    return rows\n'
                         for n in fillers)
               + '\n\nclass Box:\n    """A box."""\n\n    def put(self, x):\n        y = x + 1\n        return y\n'
               '\n\ndef zz_fill(s):\n    """Fill one report value."""\n    return s.ljust(8)\n')
        repo, bd = self.root / "sp", self.root / "sb"
        repo.mkdir()
        bd.mkdir()
        git(repo, "init", "-q", "-b", "main")
        commit(repo, "start", {"rep.py": src})
        same = ("report export pads cells", "The report export should pad cells, see `export_report`.")
        steps = (("T001", *same, (("ljust(8)", "ljust(10)"), ("str(r)", "repr(r)"))),
                 ("T002", "box limit", "Raise the box limit, frobnicate gizmo.", (("LIMIT = 3", "LIMIT = 4"),
                                                                                  ("x + 1", "x + 2"))),
                 ("T003", *same, (("pads, f_delta.", "pads, f_delta!"), ("pads, f_hotel.", "pads, f_hotel!"))),
                 ("T004", "report export pads cells wider", "Make `export_report` and the report export pad cells "
                  "wider.", (("ljust(10)", "ljust(12)"),)))
        shas = {}
        for tid, title, body, subs in steps:
            cur = (repo / "rep.py").read_text()
            for old, new in subs:
                self.assertIn(old, cur)
                cur = cur.replace(old, new)
            shas[tid] = commit(repo, f"{tid}: {title}", {"rep.py": cur})
            (bd / f"{tid}.json").write_text(json.dumps({"title": title, "body": body}))
        return repo, bd, shas

    def test_changed_syms_maps_each_changed_line_to_its_innermost_def(self):
        repo, _, shas = self._simtask_repo()
        parent = git(repo, "rev-parse", shas["T002"] + "^")
        files = seed.index(repo, parent)
        self.assertEqual([("rep.py", "<module>"), ("rep.py", "Box.put")],
                         seed._changed_syms(repo, parent, shas["T002"], files))
        p1 = git(repo, "rev-parse", shas["T001"] + "^")
        self.assertEqual([("rep.py", "export_report"), ("rep.py", "zz_fill")],
                         seed._changed_syms(repo, p1, shas["T001"], seed.index(repo, p1)))
        self.assertIs(seed._CHANGED[(str(repo), shas["T002"])], seed._changed_syms(repo, parent, shas["T002"], {}))

    def test_simtask_moves_what_similar_tasks_changed_up_after_the_named_symbols(self):
        repo, bd, shas = self._simtask_repo()
        tasks = seed.landed_tasks(repo, bd)
        t = tasks[-1]
        files = seed.index(repo, t["parent"])
        sd = seed.rank(t["title"], t["body"], files, tasks[:-1])
        chosen = [f["path"] for f in sd["files"]]
        texts = seed._read_texts(repo, t["parent"], chosen)
        named = seed._named_first(f"{t['title']}\n{t['title']}\n{t['body']}", chosen, files)
        self.assertEqual([["rep.py", "export_report"]], [x[:2] for x in named])
        ctx = {"repo": repo, "task": t, "earlier": tasks[:-1], "seed": sd, "files": files, "texts": texts,
               "named": named}
        base, order = sd["order"], seed.SELECTORS["simtask"](ctx)
        self.assertEqual(named, order[:len(named)])
        keys = [tuple(x[:2]) for x in order]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual({tuple(x[:2]) for x in base}, set(keys))
        at = {k: i for i, k in enumerate(keys)}
        low = [tuple(x[:2]) for x in base].index(("rep.py", "zz_fill"))
        self.assertGreater(low, len(named) + 4)                 # today's order ranks it low
        self.assertLess(at[("rep.py", "zz_fill")], low)
        self.assertEqual({("rep.py", "f_delta"), ("rep.py", "f_hotel"), ("rep.py", "zz_fill")},
                         set(keys[len(named):len(named) + 3]))
        self.assertEqual(base, seed._sel_simtask({**ctx, "earlier": tasks[1:2]}))     # no similar task: today's

        res = seed.replay(repo, bd, pack_budget=6000, select="simtask")
        self.assertEqual(seed.replay(repo, bd, pack_budget=6000)["pack"],
                         {k: v for k, v in res["pack"].items() if k not in ("select", "cand", "paired")})
        self.assertLessEqual(res["pack"]["cand"]["all"]["max_pack_bytes"], 6000)
        row = res["tasks"][-1]["pack"]
        self.assertLessEqual(row["cand"]["bytes"], 6000)
        self.assertEqual("rep.py:export_report", row["cand"]["top"][0])

        outs = []
        for hs in ("1", "2"):
            out = self.root / f"simtask{hs}.json"
            p = subprocess.run([sys.executable, "-m", "hamstercule.seed", "replay", "--repo", str(repo), "--board",
                                str(bd), "--select", "simtask", "--pack", "6000", "--out", str(out)],
                               cwd=HERE.parent, capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": hs})
            self.assertEqual(0, p.returncode, p.stderr)
            outs.append((p.stdout, out.read_text()))
        self.assertEqual(outs[0], outs[1])
        printed = json.loads(outs[0][0])
        self.assertEqual("simtask", printed["pack"]["select"])
        self.assertEqual(res["pack"], printed["pack"])


if __name__ == "__main__":
    unittest.main()
