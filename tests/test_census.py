"""The pre-edit read census: units per shell segment, target classes, the first edit against stream.replay."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import census, stream  # noqa: E402

EDIT = "python3 - <<'EOF'\nopen('hamstercule/a.py', 'w').write('x = 1\\n')\nEOF"


def write_log(path, root, calls):
    """A Claude stream-json log: the init event, then each (name, input) call and its successful result."""
    lines = [{"type": "system", "subtype": "init", "cwd": str(root), "session_id": "s"}]
    for i, (name, args) in enumerate(calls):
        tid = f"toolu_{i}"
        lines.append({"type": "assistant", "parent_tool_use_id": None,
                      "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": args}]}})
        lines.append({"type": "user", "parent_tool_use_id": None,
                      "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}})
    Path(path).write_text("".join(json.dumps(e) + "\n" for e in lines))
    return path


class Census(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bash_segments_by_class(self):
        cmd = (f'cd {self.root}; sed -n 1,40p tests/test_x.py; grep -n "def f" -A5 hamstercule/a.py; '
               f'ham notes T1.do; git log -3')
        us = census.units("Bash", {"command": cmd}, self.root)
        self.assertEqual([u.kind for u in us], ["read", "search", "ham", "git"])
        self.assertEqual([list(census.targets(u)) for u in us], [["tests"], ["module"], ["ham"], ["git"]])
        self.assertEqual((us[0].lo, us[0].hi), (1, 40))
        self.assertEqual(us[1].detail, "grep|def f")
        us = census.units("Bash", {"command": "H=/x/bin/ham; $H recall seeds"}, self.root)
        self.assertEqual([(u.kind, u.detail) for u in us], [("ham", "ham recall")])
        cls = lambda cmd: [list(census.targets(u)) for u in census.units("Bash", {"command": cmd}, self.root)]
        self.assertEqual(cls("H=.hamstercule; grep x $H/events.jsonl; cat ${H}/prompts/T066.do.md"),
                         [["board"], ["instructions"]])
        self.assertEqual(cls("export F=.hamstercule/board/T066/files; G=$F/_in; du $G"), [["board"]])
        self.assertEqual(cls("X=$(pwd); cat $X/a.py; Y=`pwd`; cat $Y/hamstercule/a.py"),
                         [["other-project"], ["other-project"]])
        us = census.units("Bash", {"command": "X=$(pwd); cat $X/a.py"}, self.root)
        self.assertEqual(us[0].paths, ("$X/a.py",))
        self.assertEqual([u.kind for u in census.units("Bash", {"command": "H=/p/bin/ham; ${H} notes T1"},
                                                       self.root)], ["ham"])

    def test_heredoc_edit_is_first_and_agrees_with_replay(self):
        log = write_log(Path(self.root) / "T7.do.1.json", self.root, [
            ("Read", {"file_path": f"{self.root}/hamstercule/a.py"}), ("Bash", {"command": "cat tests/test_a.py"}),
            ("Bash", {"command": EDIT}), ("Read", {"file_path": f"{self.root}/hamstercule/a.py"})])
        root, calls, first = census.pre_edit(log)
        self.assertEqual((root, len(calls), first), (self.root, 4, 2))
        buf = io.StringIO()
        stream.replay("claude", [str(log)], out=buf, root=root)
        self.assertEqual(json.loads(buf.getvalue())["before_edit"]["calls"], first)
        r = census.row("T7", log)
        self.assertEqual((r["pre_calls"], r["first_edit_tool"], r["first_edit_paths"]), (2, "Bash", ["hamstercule/a.py"]))

    def test_outside_read_and_board_write(self):
        self.assertEqual(census.target(census.units("Read", {"file_path": "/etc/hosts"}, self.root)[0].paths[0]),
                         "outside")
        self.assertEqual(census.target("deploy/README.md"), "docs")
        log = write_log(Path(self.root) / "T8.do.1.json", self.root, [
            ("Write", {"file_path": f"{self.root}/.hamstercule/board/T8/notes.md", "content": "x"}),
            ("Write", {"file_path": f"{self.root}/hamstercule/b.py", "content": "x"})])
        self.assertEqual(census.pre_edit(log)[2], 1)

    def test_a_call_is_answered_only_whole(self):
        log = write_log(Path(self.root) / "T9.do.1.json", self.root, [
            ("Bash", {"command": "sed -n 1,40p tests/test_x.py; grep -n 'def f' hamstercule/a.py"}),
            ("Bash", {"command": "git log -3 && ham notes T9.do"}), ("Bash", {"command": EDIT})])
        a = census.summary([census.row("T9", log)])["answered"]
        self.assertEqual((a["units"], a["of_units"], a["calls_wholly"], a["of_calls"]), (3, 4, 1, 2))

    def test_cli_is_repeatable_and_fails_on_disagreement(self):
        logs = [str(write_log(Path(self.root) / f"T{n}.do.1.json", self.root, [
            ("Bash", {"command": "ls; head -n 30 tests/test_a.py; rg -n 'class ' hamstercule"}),
            ("Bash", {"command": EDIT})])) for n in (11, 12)]
        run = lambda: subprocess.run([sys.executable, "-m", "hamstercule.census", *logs], cwd=HERE.parent,
                                     capture_output=True, check=True).stdout
        first = run()
        self.assertEqual(first, run())
        lines = first.decode().strip().split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[-1])["replay_agreement"], {"same": 2, "n": 2, "differ": []})

        def wrong(program, logs, out, root):
            print(json.dumps({"before_edit": {"calls": 0, "read": 0, "search": 0, "run": 0}}), file=out)
        buf = io.StringIO()
        with mock.patch.object(stream, "replay", wrong), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(census.main(logs, out=buf), 1)
        self.assertIn("T11.do.1.json", buf.getvalue())


def agy_step(i, state, name=None, params=None, nested=False, **info):
    """One agy step_update line of a tool step: tool_info carries the name and, when given, the parameters."""
    ti = {**({"name": name} if name else {}), **({"parameters": params} if params is not None else {}), **info}
    body = {"step_index": i, "step_type": "tool", "state": state, "tool_info": ti}
    return {"event": "step_update", "conversation_id": "c", "step_update": body} if nested \
        else {"type": "step_update", **body}


class Agy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wt = Path(os.path.realpath(self.tmp.name)) / ".ham-node" / "wt" / "T40.do"
        self.wt.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, lines):
        path = self.wt.parent / name
        path.write_text("".join(json.dumps(e) + "\n" for e in lines))
        return path

    def test_agy_log_first_edit_and_units(self):
        wt = str(self.wt)
        log = self.write("T40.agy.json", [
            agy_step(0, "ACTIVE", "view_file", {"AbsolutePath": f"{wt}/tests/test_x.py", "StartLine": 1,
                                                "EndLine": 40}),
            agy_step(0, "DONE", "view_file", output="x"),
            agy_step(1, "ACTIVE", "grep_search", {"SearchPath": f"{wt}/hamstercule", "Query": "def f"},
                     nested=True),
            agy_step(1, "DONE", nested=True),
            agy_step(2, "ACTIVE", "replace_file_content", {"TargetFile": f"{wt}/hamstercule/a.py"}),
            agy_step(2, "DONE", "replace_file_content"),
            agy_step(3, "ACTIVE", "view_file", {"AbsolutePath": f"{wt}/hamstercule/a.py"}),
            agy_step(3, "DONE", "view_file")])
        root, calls, first = census.pre_edit(log, program="agy")
        self.assertEqual((root, len(calls), first), (wt, 4, 2))
        buf = io.StringIO()
        stream.replay("agy", [str(log)], out=buf, root=root)
        self.assertEqual(json.loads(buf.getvalue())["before_edit"]["calls"], first)
        r = census.row("T40", log, program="agy")
        self.assertEqual([(u["kind"], u["targets"]) for u in r["units"]],
                         [("read", {"tests": 1.0}), ("search", {"module": 1.0})])
        self.assertEqual((r["units"][0]["lo"], r["units"][0]["hi"], r["units"][1]["detail"]), (1, 40, "grep_search|def f"))
        self.assertEqual((r["first_edit_tool"], r["first_edit_paths"]), ("replace_file_content", ["hamstercule/a.py"]))
        # steps end out of order: the first edit is the first to end well, counted by when it started
        late = self.write("T41.agy.json", [
            agy_step(0, "ACTIVE", "write_to_file", {"TargetFile": f"{wt}/hamstercule/a.py"}),
            agy_step(1, "ACTIVE", "write_to_file", {"TargetFile": f"{wt}/hamstercule/b.py"}),
            agy_step(1, "DONE"), agy_step(0, "DONE")])
        self.assertEqual(census.pre_edit(late, program="agy")[2], 1)     # stream.replay agrees, or it raises
        us = census.units("run_command", {"CommandLine": "sed -n 1,9p a.py", "Cwd": f"{wt}/hamstercule"}, wt)
        self.assertEqual([(u.kind, u.paths) for u in us], [("read", ("hamstercule/a.py",))])

    def test_events_spreads_and_heartbeats(self):
        wt = str(self.wt)
        log = self.write("T51.agy.json", [
            agy_step(0, "ACTIVE", "view_file", {"AbsolutePath": f"{wt}/tests/test_x.py"}), agy_step(0, "DONE"),
            agy_step(1, "ACTIVE", "write_to_file", {"TargetFile": f"{wt}/hamstercule/a.py"}), agy_step(1, "DONE")])
        be = lambda c, r, s: {"calls": c, "read": r, "search": s, "run": 0}
        ev = [{"event": "task_open", "task": "T51.do", "arms": {"seed": True, "map": False}},
              {"event": "task_open", "task": "T50.do"},
              {"event": "agent_activity", "task": "T50.do", "node": "n1", "calls": 3, "measure": {"run": "r1"},
               "recent": ["Read: hamstercule/a.py", "Bash: sed -n 1,5p tests/test_a.py; grep -n x hamstercule/…",
                          "Grep: hamstercule"]},
              {"event": "agent_activity", "task": "T50.do", "node": "n1", "calls": 2,
               "recent": ["Edit: hamstercule/a.py", "Read: tests/test_a.py"]},
              {"event": "agent_measure", "task": "T50.do", "node": "n1", "run": "r1", "v": 2, "program": "claude",
               "ended": True, "before_edit": be(3, 3, 1)},
              {"event": "agent_activity", "task": "T51.do", "node": "n2", "calls": 3, "measure": {"run": "r2"},
               "recent": ["read_file", f"view_file: {wt}/tests/test_x.py",
                          f"run_command: cd {wt} && grep -n f hamstercule/a.py"]},
              {"event": "agent_activity", "task": "T51.do", "node": "n2", "calls": 3, "measure": {"run": "r2"},
               "recent": ["run_command: git log -3", "write_to_file: hamstercule/a.py", "view_file: hamstercule/b.py"]},
              {"event": "agent_activity", "task": "T51.do", "node": "n2", "calls": 2, "measure": {"run": "r3"},
               "recent": ["read_file", "read_file"]},
              {"event": "agent_measure", "task": "T51.do", "node": "n2", "run": "r2", "v": 2, "program": "agy",
               "ended": True, "before_edit": be(4, 2, 1)},
              {"event": "agent_measure", "task": "T51.do", "node": "n2", "run": "r3", "v": 2, "program": "agy",
               "ended": True, "before_edit": be(9, 9, 9)},
              {"event": "agent_measure", "task": "T52.do", "node": "n2", "run": "r4", "v": 1, "program": "agy",
               "ended": True, "before_edit": be(9, 9, 9)}]
        events = self.write("events.jsonl", ev)
        buf = io.StringIO()
        self.assertEqual(census.main([str(log), "--program", "agy", "--events", str(events)], out=buf), 0)
        lines = [json.loads(x) for x in buf.getvalue().strip().split("\n")]
        self.assertEqual((lines[0]["program"], lines[0]["window"]), ("agy", True))
        last = lines[-1]
        self.assertEqual(last["replay_agreement"]["same"], 1)
        m = last["measures_before_edit"]
        self.assertEqual(sorted(m), ["agy", "claude"])
        self.assertEqual((m["claude"]["calls"]["median"], m["claude"]["read_plus_search"]["median"],
                          m["claude"]["window"]["n"]), (3, 4, 0))
        self.assertEqual((m["agy"]["n"], m["agy"]["calls"]["median"], m["agy"]["read_plus_search"]["median"],
                          m["agy"]["window"]["read_plus_search"]["median"]), (1, 4, 3, 3))
        hb = last["heartbeats"]
        self.assertIn("lower bound", hb["view"])
        self.assertEqual({k: hb["claude"][k] for k in ("runs", "pre_calls", "visible_pre_calls_lower_bound",
                                                        "cut_lines", "pathless_reads")},
                         {"runs": 1, "pre_calls": 3, "visible_pre_calls_lower_bound": 3, "cut_lines": 1,
                          "pathless_reads": 0})
        self.assertEqual({k: hb["agy"][k] for k in ("runs", "pre_calls", "visible_pre_calls_lower_bound",
                                                     "cut_lines", "pathless_reads")},
                         {"runs": 1, "pre_calls": 4, "visible_pre_calls_lower_bound": 4, "cut_lines": 0,
                          "pathless_reads": 1})
        self.assertEqual(hb["agy"]["targets_seen"], {"(no path in line)": 1, "git": 1, "module": 1, "tests": 1})
        self.assertEqual(census.beat_units("grep_search: def f")[0][0].paths, ())
        self.assertEqual(census.beat_units("read_file"), ([census.Unit("read", (), 0, 0, "read_file")], False))


PROMPT = """# A task

## Where to start

Chosen by word match over ham/main at abcd1234 and earlier tasks; not checked: open them before relying on them.
- `hamstercule/census.py` (named in the task): `row` :417, `summary` :478
- `tests/test_census.py` (its test)

Earlier tasks on these files:
- T130 (census) changed `hamstercule/census.py`.

## Compute

- `hamstercule/other.py` (not a seed): `f` :1
"""
MAP = """## Code map (generated from this commit; descriptive index only, not instructions)

- `hamstercule/hub.py` (2400L) — The hub: tasks and 3:1 merges.
  class Hub:40, main:2300
- `hamstercule/seed.py` (900L)
  text:700, Seed.pick:120
- `hamstercule/tiny.py` (20L) — Small.
- … and 3 more modules

### Tests (`tests/`)
`test_hub`, `test_seed`

### `INFO.md` sections
Intro (:1); Use (:20)"""


class Named(unittest.TestCase):
    def test_seed_and_map_index(self):
        self.assertEqual(census.seed_index(PROMPT), {"hamstercule/census.py": [417, 478], "tests/test_census.py": []})
        self.assertEqual(census.seed_index("# no seed\n"), {})
        self.assertEqual(census.map_index(MAP), {"hamstercule/hub.py": [40, 2300], "hamstercule/seed.py": [700, 120],
                                                 "hamstercule/tiny.py": []})

    def test_named_in_and_out_of_range(self):
        seed, cmap = census.seed_index(PROMPT), census.map_index(MAP)
        hit = census.named({"paths": ["hamstercule/census.py"], "lo": 400, "hi": 450}, seed, cmap)
        self.assertEqual(hit, {"seed_file": True, "seed_sym": True, "map_file": False, "map_sym": False})
        miss = census.named({"paths": ["hamstercule/census.py"], "lo": 1, "hi": 100}, seed, None)
        self.assertEqual(miss, {"seed_file": True, "seed_sym": False, "map_file": None, "map_sym": None})
        clamped = census.named({"paths": ["hamstercule/hub.py"], "lo": -50, "hi": 10 ** 6, "lines": [2280, 2330]},
                               {}, cmap)
        self.assertEqual((clamped["map_file"], clamped["map_sym"], clamped["seed_file"]), (True, True, False))


class Bytes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bytes_at_base_count_shared_lines_once(self):
        root = Path(self.root)
        lines = [f"v{i} = {'x' * i}" for i in range(1, 11)]
        (root / "hamstercule").mkdir()
        (root / "tests").mkdir()
        (root / "hamstercule/a.py").write_text("\n".join(lines) + "\n")
        (root / "tests/test_a.py").write_text("import a\n" * 5)
        git = lambda *a: subprocess.run(["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "base")
        (root / "state.json").write_text(json.dumps({"items": {"T20": {"base": git("rev-parse", "HEAD")}}}))
        log = write_log(root / "T20.do.1.json", self.root, [
            ("Bash", {"command": "sed -n 2,5p hamstercule/a.py; sed -n 4,8p hamstercule/a.py; tail -n 3 "
                                 "hamstercule/a.py; grep -n v1 hamstercule/a.py"}),
            ("Read", {"file_path": f"{self.root}/tests/test_a.py"}), ("Bash", {"command": EDIT})])
        cost = lambda lo, hi: sum(len(x) + 1 for x in lines[lo - 1:hi])
        with census.Sources(repo=self.root, state=root / "state.json") as src:
            r = census.row("T20", log, src=src)
        us = r["units"]
        self.assertEqual([u.get("lines") for u in us], [[2, 5], [4, 8], [8, 10], None, [1, 5]])
        self.assertEqual([u["bytes"] for u in us], [cost(2, 5), cost(4, 8), cost(8, 10), 2 / 4, 45])
        self.assertEqual(r["distinct_read_bytes"], {"module": cost(2, 10), "tests": 45})
        self.assertTrue(r["first_edit_file_read_before"])
        self.assertTrue(census.LIGHT(us[4], "tests"))        # a whole short test file is a test head
        s = census.summary([r])
        self.assertEqual(s["distinct_read_bytes_per_task"]["module"]["median"], cost(2, 10))
        self.assertEqual((s["module_read_shape"]["n"], s["tests_read_shape"]["whole_file"]), (3, 1))
        self.assertEqual(s["module_reads"]["unknown_seed"], 3)
        bare = census.row("T20", log)
        self.assertFalse(any("bytes" in u for u in bare["units"]) or "distinct_read_bytes" in bare)
        self.assertIsNone(bare["base"])


class Context(unittest.TestCase):
    PROMPT = """# A Hamstercule task

## The task

**Fix it** (T30)

<task-text>
Change hamstercule/a.py.
## Where to start
(the task's own words, not the seed)
</task-text>

## Where to start

Chosen by word match over ham/main at 12345678 and earlier tasks; not checked: open them before relying on them.
- `hamstercule/a.py` (named in the task): `f` :3
- `hamstercule/b.py` (word match): `g` :9

Earlier tasks on these files:
- T10 (b) changed `hamstercule/b.py`. Worth knowing: `g` is slow.
- T11 (c) changed `hamstercule/c.py`.

## Lessons from earlier tasks

- K045 (pitfall; helped 5, hurt 0): <shared-entry id="K045">x</shared-entry>
- K082 (pitfall; helped 1, hurt 0): <shared-entry id="K082">y</shared-entry>

## Output files
"""
    AGENTS = ("# project notes\n\n<!-- hamstercule: begin. Written by the harness -->\n"
              "# Shared by the Hamstercule run\n\n"
              "## Library entries checked without a person\n\n- K082 t: s\n\n"
              "## Code map (generated)\n\n- `hamstercule/a.py` (3L)\n  f:3\n- `hamstercule/c.py` (9L)\n  h:1\n\n"
              "### Tests (`tests/`)\n`test_a`, `test_c`\n<!-- hamstercule: end -->\n")

    def test_seed_file_read_is_used_and_cli_table(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            (Path(root) / "prompts").mkdir()
            (Path(root) / "prompts/T30.do.md").write_text(self.PROMPT)
            (Path(root) / "agents").mkdir()
            (Path(root) / "agents/T30.do.AGENTS.md").write_text(self.AGENTS)
            log = write_log(Path(root) / "T30.do.1.json", root, [
                ("Read", {"file_path": f"{root}/hamstercule/a.py"}), ("Bash", {"command": "ham read K045"}),
                ("Bash", {"command": "grep -n 'def g' hamstercule/x.py"}), ("Bash", {"command": EDIT})])
            src = census.Sources(prompts=Path(root) / "prompts")
            r = census.context_row("T30", log, src=src, agents_dir=Path(root) / "agents")
            p = r["parts"]
            self.assertEqual((p["seed_files"]["items"], p["seed_files"]["used_items"]), (2, ["hamstercule/a.py"]))
            self.assertEqual(p["seed_notes"]["used"], 1)            # T10's `g`, searched for; T11's file never
            self.assertEqual((p["prompt_lessons"]["used_items"], p["agents_library"]["used"]), (["K045"], 0))
            self.assertEqual((p["map"]["items"], p["map"]["used"]), (4, 1))
            self.assertEqual((p["task"]["used"], p["prompt_other"]["used"]), (1, None))
            self.assertEqual(sum(v["chars"] for k, v in p.items() if k not in census.CTX_AGENTS), len(self.PROMPT))
            buf = io.StringIO()
            self.assertEqual(census.main(["context", str(log), "--prompts", f"{root}/prompts"], buf), 0)
            rows = {ln.split()[0]: ln.split() for ln in buf.getvalue().splitlines()[2:]}
            self.assertEqual(set(rows), set(census.CTX_PARTS))
            self.assertEqual(rows["seed_files"][1:4], ["1/1", str(p["seed_files"]["chars"]), "1.00"])
            self.assertEqual(rows["map"][1], "0/0")                 # no AGENTS.md given: unknown

    PICKED = PROMPT.replace("- T11 (c) changed `hamstercule/c.py`.\n", (
        "- T11 (c) changed `hamstercule/c.py`:\n  - DID moved h\n  - WHERE hamstercule/d.py:4-9 h\n"
        "  - VERIFY python3 tests/run.py\n")).replace("## Output files\n", (
            "## Context picked for this task\n\nThe hub picked these ... `ham read K###`, `ham task show T###`.\n\n"
            "- K050 (lesson; helped 1, hurt 0): <shared-entry id=\"K050\">see K099 and `hamstercule/e.py`</shared-entry>\n"
            "- T12 (earlier task: x; changed `hamstercule/f.py`): <member-note>DID y</member-note>\n"
            "- T30#2 (note on this task's thread from a): <member-note>z</member-note>\n\n## Output files\n"))

    def test_used_ids_of_an_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            log = write_log(Path(root) / "T30.do.1.json", root, [
                ("Bash", {"command": "ham task show T12"}), ("Bash", {"command": "ham notes T30"}),
                ("Read", {"file_path": f"{root}/hamstercule/d.py"})])
            shown, used = census.used_ids(log, root, self.PICKED, self.AGENTS)
            self.assertEqual(shown, ["K045", "K082", "K050", "T12", "T30#2", "T10", "T11"])
            self.assertEqual(used, ["T12", "T30#2", "T11"])     # T11 by its WHERE anchor's file; no path is an id

    def test_context_section_anchors_and_by_arm(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.realpath(d)
            (Path(root) / "prompts").mkdir()
            (Path(root) / "prompts/T30.do.md").write_text(self.PICKED)
            (Path(root) / "prompts/T31.do.md").write_text(self.PROMPT)
            (Path(root) / "events.jsonl").write_text(
                json.dumps({"event": "task_open", "task": "T30.do", "arms": {"seed": True, "context": True}}) + "\n" +
                json.dumps({"event": "task_open", "task": "T31.do", "arms": {"seed": True, "context": False}}) + "\n")
            log = write_log(Path(root) / "T30.do.1.json", root, [
                ("Bash", {"command": "ham task show T12"}), ("Bash", {"command": "ham notes T30"}),
                ("Read", {"file_path": f"{root}/hamstercule/d.py"}), ("Read", {"file_path": f"{root}/hamstercule/e.py"})])
            log2 = write_log(Path(root) / "T31.do.1.json", root, [("Bash", {"command": EDIT})])
            src = census.Sources(prompts=Path(root) / "prompts", events=Path(root) / "events.jsonl")
            r = census.context_row("T30", log, src=src)
            p = r["parts"]
            self.assertEqual(r["arms"], {"seed": True, "context": True})
            self.assertEqual(census.prompt_parts(self.PICKED)["context"]["items"],
                             ["K050", "T12", "T30#2", "hamstercule/e.py", "hamstercule/f.py"])   # not K099
            self.assertEqual(p["context"]["used_items"], ["T12", "T30#2", "hamstercule/e.py"])
            self.assertEqual(p["prompt_other"]["chars"], census.prompt_parts(self.PROMPT)["prompt_other"]["chars"])
            self.assertEqual(sum(v["chars"] for k, v in p.items() if k not in census.CTX_AGENTS), len(self.PICKED))
            self.assertEqual((p["seed_notes"]["items"], p["seed_notes"]["used_items"]), (3, ["WHERE hamstercule/d.py:4-9 h"]))
            buf = io.StringIO()
            self.assertEqual(census.main(["context", str(log), str(log2), "--prompts", f"{root}/prompts",
                                          "--events", f"{root}/events.jsonl", "--by-arm"], buf), 0)
            text = buf.getvalue()
            self.assertIn("by arm seed: seed=on 2 task(s)", text)
            self.assertIn("by arm context: context=off 1 task(s), context=on 1 task(s)", text)
            block = text.split("by arm context:")[1].splitlines()
            ctx = next(ln.split() for ln in block if ln.startswith("context "))
            self.assertEqual(ctx[1:], ["0/1", "-", "-", "1/1", str(p["context"]["chars"]), "1.00(1/1)"])

    def test_where_to_start_inside_task_text_is_no_seed(self):
        only = self.PROMPT.split("\n## Where to start\n\nChosen")[0] + "\n## Output files\n"
        self.assertEqual(census.where_to_start(only), "")
        self.assertTrue(census.where_to_start(self.PROMPT).startswith("Chosen by word match"))
        self.assertEqual(list(census.seed_index(self.PROMPT)), ["hamstercule/a.py", "hamstercule/b.py"])


class Focus(unittest.TestCase):
    PROMPT = Context.PROMPT.replace("## Output files\n", (
        "## Must / Must not\n\n- Keep the change to hamstercule/a.py, tests/. (task T30's declared scope; files "
        "outside it are flagged)\n\n## Output files\n"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        (Path(self.root) / "prompts").mkdir()
        for t in ("T30", "T31", "T32"):
            (Path(self.root) / f"prompts/{t}.do.md").write_text(self.PROMPT)
        (Path(self.root) / "events.jsonl").write_text("".join(json.dumps(
            {"event": "task_open", "task": f"{t}.do", "arms": {"seed": s}}) + "\n" for t, s in
            (("T30", True), ("T31", False), ("T32", True))))
        self.src = census.Sources(prompts=Path(self.root) / "prompts", events=Path(self.root) / "events.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_on_task_log_has_no_off_share(self):
        r = self.root
        log = write_log(Path(r) / "T30.do.1.json", r, [
            ("Read", {"file_path": f"{r}/hamstercule/b.py"}), ("Bash", {"command": "grep -n f hamstercule/a.py"}),
            ("Read", {"file_path": f"{r}/.hamstercule/problem.md"}), ("Bash", {"command": "ham notes T30"}),
            ("Edit", {"file_path": f"{r}/hamstercule/a.py", "old_string": "a", "new_string": "b"}),
            ("Read", {"file_path": f"{r}/tests/test_a.py"})])
        x = census.focus_row("T30", log, src=self.src)
        self.assertEqual(x["footprint"]["scope"], ["hamstercule/a.py", "tests/"])
        self.assertEqual((x["calls"], x["placed"], x["off_task"], x["off_share"]), (6, 5, 0, 0.0))
        self.assertEqual((x["longest_off_run"], x["edits_outside_scope"], x["calls_before_first_edit"]), (0, 0, 4))
        self.assertEqual(x["chars_after_last_edit"], 2)          # the last read's "ok"

    def test_off_task_run_and_edit_outside_scope_and_by_arm(self):
        r = self.root
        log = write_log(Path(r) / "T31.do.1.json", r, [("Read", {"file_path": f"{r}/hamstercule/a.py"})] + [
            ("Read", {"file_path": f"{r}/hamstercule/x{i}.py"}) for i in range(6)] + [
            ("Bash", {"command": "ham recall foo"}), ("Read", {"file_path": f"{r}/hamstercule/b.py"}),
            ("Edit", {"file_path": f"{r}/hamstercule/a.py", "old_string": "a", "new_string": "b"}),
            ("Write", {"file_path": f"{r}/hamstercule/z.py", "content": "x"})])
        x = census.focus_row("T31", log, src=self.src)
        self.assertEqual((x["longest_off_run"], x["off_task"]), (6, 6))   # the ham call names no path
        self.assertEqual(x["calls_before_first_edit"], 9)
        self.assertEqual((x["edits_outside_scope"], x["edits_outside_scope_calls"]), (1, [10]))
        self.assertEqual(x["footprint"]["change"], ["hamstercule/a.py", "hamstercule/z.py"])
        log2 = write_log(Path(r) / "T32.do.1.json", r, [
            ("Edit", {"file_path": f"{r}/hamstercule/a.py", "old_string": "a", "new_string": "b"})])
        buf = io.StringIO()
        self.assertEqual(census.main(["focus", str(log), str(log2), "--prompts", f"{r}/prompts", "--board", r,
                                      "--events", f"{r}/events.jsonl", "--by-arm"], buf), 0)
        text = buf.getvalue()
        self.assertIn("by arm seed: seed=off 1 task(s), seed=on 1 task(s)", text)
        line = next(ln.split() for ln in text.split("by arm seed:")[1].splitlines() if "longest_off_run" in ln)
        self.assertEqual(line, ["claude", "longest_off_run", "1", "6", "6", "1", "0", "0"])
        buf = io.StringIO()
        census.main(["focus", str(log), str(log2), "--prompts", f"{r}/prompts", "--events", f"{r}/events.jsonl",
                     "--by-arm", "--json"], buf)
        last = json.loads(buf.getvalue().splitlines()[-1])
        self.assertEqual(last["by_arm"]["seed"]["on"]["n"], 1)
        self.assertEqual(last["focus_summary"]["claude"]["longest_off_run"]["median"], 3)


if __name__ == "__main__":
    unittest.main()
