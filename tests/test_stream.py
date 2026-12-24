"""Agent programs read while they work: their JSON lines parsed as they come, a summary of each agent's calls on the
hub's event log, a run that repeats itself stopped, a session carried on after a crash, and an urgent note given
into a running session (or, where the program cannot take one, left for the hook)."""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import cli, drive, messages, stream  # noqa: E402
from hamstercule import node as nodemod  # noqa: E402
from test_board import BoardTeam  # noqa: E402

J = lambda *events: "\n".join(json.dumps(e) for e in events) + "\n"
use = lambda i, name, args, parent=None: {"type": "assistant", "parent_tool_use_id": parent, "session_id": "S1",
                                          "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": args}]}}
got = lambda i, out, err=False, parent=None: {"type": "user", "parent_tool_use_id": parent,
                                              "message": {"content": [{"type": "tool_result", "tool_use_id": i,
                                                                       "content": out, "is_error": err}]}}
PUSH = {"tool_name": "Bash", "tool_use_id": "u3", "tool_input": {"command": "git push origin main"}}

# A Claude Code run as `--output-format stream-json --verbose` reports it (field names from the Agent SDK's types
# and the headless documentation), with a second turn after the first result, as a task notification can start.
CLAUDE = J({"type": "system", "subtype": "init", "session_id": "S1", "capabilities": ["interrupt_receipt_v1"]},
           use("u1", "Bash", {"command": "curl -H 'Authorization: Bearer abcdef123456789' https://api.example"}),
           got("u1", "THE CONTENTS OF A FILE"),
           use("u2", "Edit", {"file_path": "/w/calc.py", "old_string": "x", "new_string": "def mul(a, b): ..."}),
           got("u2", "ok"),
           {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10, "retry_delay_ms": 500,
            "error_status": 529, "error": "overloaded", "session_id": "S1"},
           use("u3", "Bash", {"command": "git push origin main"}),
           {"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "u3"},
           got("u3", "denied", err=True),
           {"type": "result", "subtype": "success", "is_error": False, "num_turns": 4, "total_cost_usd": 0.25,
            "usage": {"input_tokens": 10, "output_tokens": 5}, "permission_denials": [PUSH], "session_id": "S1",
            "result": "done"},
           {"type": "system", "subtype": "task_notification", "task_id": "b1", "status": "completed"},
           {"type": "result", "subtype": "success", "is_error": False, "num_turns": 5, "total_cost_usd": 0.31,
            "usage": {"input_tokens": 12, "output_tokens": 6}, "permission_denials": [PUSH], "session_id": "S1",
            "result": "done, again"})


class WS:
    """As much of a workspace as run_task reads."""

    def __init__(self, root, **drive):
        self.root = Path(root)
        self.cfg = {"drive": {"task_timeout": 30, **drive}}

    def p(self, *a):
        return self.root.joinpath(".hamstercule", *a)


def program(d, name, body) -> list:
    """A stand-in for an agent program: a Python script."""
    f = Path(d) / f"{name}.py"
    f.write_text("import json, sys, time, os\nsay = lambda e: print(json.dumps(e), flush=True)\n" + body)
    return [sys.executable, str(f)]


class Parsing(unittest.TestCase):
    def test_a_claude_stream_says_what_the_agent_did_without_what_it_read(self):
        s = stream.Stream("claude", root="/w")
        raw = CLAUDE.encode()
        for i in range(0, len(raw), 37):                        # lines arrive in pieces, as a file grows
            s.feed(raw[i:i + 37])
        s.close()
        self.assertEqual((s.session, s.results, s.loop), ("S1", 2, None))
        act = s.activity.take()
        self.assertEqual((act["calls"], act["failed"], act["files"], act["retries"], act["retry_error"]),
                         (3, 1, ["calc.py"], 1, "overloaded"))
        self.assertEqual(act["denied"], ["Bash: git push origin main"])
        self.assertEqual(act["recent"][:2], ["Bash: curl -H 'Authorization: Bearer …' https://api.example",
                                             "Edit: calc.py"])
        said = json.dumps(act)
        for secret in ("abcdef123456789", "THE CONTENTS", "def mul"):     # no credential, nothing it read or wrote
            self.assertNotIn(secret, said)
        self.assertIsNone(s.activity.take())                    # taken: the next beat says only what is new

    def test_the_stream_gives_what_the_single_report_gave(self):
        one = json.dumps({"type": "result", "subtype": "success", "num_turns": 5, "total_cost_usd": 0.31,
                          "permission_denials": [PUSH], "session_id": "S1", "result": "done, again"})
        self.assertEqual(drive.usage(CLAUDE), drive.usage(one))
        self.assertEqual(drive.usage(CLAUDE), ", 5 turns, $0.31, 1 call(s) refused for lack of permission")
        self.assertEqual(drive.denials(CLAUDE), drive.denials(one))
        limited = J({"type": "system", "subtype": "init", "session_id": "S1"},
                    {"type": "result", "subtype": "success", "is_error": True, "result": "Claude AI usage limit reached|4102444800"})
        self.assertEqual(drive.usage_limit(limited, "", 1, now=4102444800 - 3600)["until"], 4102444800)
        agy = J({"type": "init", "cwd": "/w"},
                {"type": "step_update", "conversation_id": "c-1", "step_type": "agent_response",
                 "usage": {"total_tokens": 700}},
                {"type": "result", "conversation_id": "c-1", "status": "SUCCESS", "num_turns": 2,
                 "usage": {"total_tokens": 900}})
        self.assertEqual(drive.usage(agy), ", 2 turns, 900 tokens")          # the steps are in the result's total

    def test_antigravity_and_codex_streams(self):
        a = stream.Stream("agy")
        a.feed(J({"type": "init", "cwd": "/w", "tools": []},
                 {"type": "step_update", "conversation_id": "c-123", "step_index": 2, "state": "ACTIVE",
                  "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command",
                                                                                "parameters": {"CommandLine": "make test"}}},
                 {"type": "step_update", "conversation_id": "c-123", "step_index": 2, "state": "DONE",
                  "step_type": "tool", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "make test"},
                                                     "output": "ok"}},
                 {"type": "result", "conversation_id": "c-123", "status": "CANCELED"}).encode())
        self.assertEqual((a.session, a.status, a.results), ("c-123", "CANCELED", 1))
        got = a.activity.take()
        self.assertEqual((got.pop("measure")["calls"], got), (1, {"calls": 1, "recent": ["run_command: make test"]}))
        # as Antigravity 1.5 writes them: each event's fields under its own name
        nested = J(*({"event": k, "conversation_id": "c-9", k: {kk: v for kk, v in e.items() if kk != "type"}}
                     for k, e in (("step_update", {"step_index": 3, "state": "ACTIVE", "step_type": "tool",
                                                   "tool_info": {"name": "run_command",
                                                                 "parameters": {"CommandLine": "make lint"}}}),
                                  ("step_update", {"step_index": 3, "state": "DONE", "step_type": "tool",
                                                   "tool_info": {"name": "run_command", "output": "ok",
                                                                 "parameters": {"CommandLine": "make lint"}}}),
                                  ("result", {"status": "SUCCESS", "denied_actions": [{"tool_name": "x"}]}))))
        a = stream.Stream("agy")
        a.feed(nested.encode())
        self.assertEqual((a.session, a.status), ("c-9", "SUCCESS"))
        self.assertEqual(a.activity.take()["recent"], ["run_command: make lint"])
        self.assertEqual(drive.denials(nested), ["x"])
        both = J({"event": "step_update", "step_update": {"usage": {"total_tokens": 7}}},
                 {"event": "result", "result": {"usage": {"total_tokens": 10}}})
        self.assertEqual(drive.usage(both), ", 10 tokens")             # the result's total, counted once
        c = stream.Stream("codex", root="/w")
        c.feed(J({"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
                 {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "bash -lc ls",
                                                   "status": "in_progress"}},
                 {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "bash -lc ls",
                                                     "aggregated_output": "calc.py", "exit_code": 0, "status": "completed"}},
                 {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "status": "completed",
                                                     "changes": [{"path": "/w/calc.py", "kind": "update"}]}},
                 {"type": "item.completed", "item": {"id": "i3", "type": "command_execution", "command": "curl x.org",
                                                     "status": "declined"}},
                 {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 4}}).encode())
        self.assertEqual((c.session, c.results), ("0199a213-81c0-7800-8aa1-bbab2a035a53", 1))
        got = c.activity.take()
        self.assertEqual((got.pop("measure")["calls"], got["failed"]), (3, 1))     # and the run's so far
        self.assertEqual(got, {"calls": 3, "failed": 1, "recent": ["shell: bash -lc ls", "file_change: calc.py",
                                                                                 "shell: curl x.org"],
                                             "files": ["calc.py"], "denied": ["shell: curl x.org"]})

    def test_a_call_repeated_with_the_same_result_three_times_in_five_is_a_loop(self):
        def run(steps, repeats=3):
            s = stream.Stream("claude", repeats=repeats, window=5)
            for n, (cmd, out, parent) in enumerate(steps):
                s.feed(J(use(f"u{n}", "Bash", {"command": cmd}, parent), got(f"u{n}", out, parent=parent)).encode())
            return s.loop
        same = ("pytest -q", "1 failed: test_mul", None)
        self.assertIn("same call with the same result 3 times in its last 5",
                      run([same, ("vi calc.py", "", None), same, ("cat calc.py", "x", None), same]))
        self.assertIn("Bash: pytest -q", run([same, same, same]))
        self.assertIsNone(run([same, ("pytest -q", "2 failed", None), same, ("a", "", None), ("b", "", None)]))
        self.assertIsNone(run([same, *[(f"c{i}", "", None) for i in range(4)], same, same]))   # spread out: not
        self.assertIsNone(run([("pytest -q", "1 failed", "sub")] * 4))      # a subagent's calls are its own
        self.assertIsNone(run([same] * 4, repeats=0))                       # turned off
        s = stream.Stream("agy", repeats=3, window=5)       # Antigravity: a step ends with no args and no result
        for i in range(4):                                  # four edits of one file are work, not a loop
            for state, info in (("ACTIVE", {"name": "edit_file", "parameters": {"Path": "app.js", "n": i}}), ("DONE", {})):
                s.feed(json.dumps({"event": "step_update", "step_update": {
                    "step_index": i, "state": state, "step_type": "tool", "tool_name": "edit_file",
                    **({"tool_info": info} if info else {})}}).encode() + b"\n")
        self.assertIsNone(s.loop)

    def test_waiting_calls_do_not_stop_a_run_until_the_higher_limit(self):
        def feed(s, calls):
            for n, (name, args, out) in enumerate(calls):
                s.feed(J(use(f"w{n}", name, args), got(f"w{n}", out)).encode())
            return s.loop

        poll = ("ListAgents", {}, "1 agent running")
        # Interleaved with useful calls: goes on past loop_repeats in loop_window.
        s = stream.Stream("claude", repeats=3, window=5)
        self.assertIsNone(feed(s, [poll, ("Read", {"file_path": "a.py"}, "x"), poll,
                                   ("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}, "ok"), poll]))
        # An ordinary shell command repeated 3 times with the same output still stops, even with polls between.
        cmd = ("Bash", {"command": "pytest -q"}, "1 failed")
        s = stream.Stream("claude", repeats=3, window=5)
        self.assertIn("Bash: pytest -q", feed(s, [cmd, poll, cmd, poll, cmd]))
        # Repeating only a waiting call stops at the higher limit.
        s = stream.Stream("claude", repeats=3, window=5)
        self.assertIsNone(feed(s, [poll] * (stream.Stream.WAIT_LIMIT - 1)))
        self.assertIn("ListAgents", feed(s, [poll]))
        # Alternating waiting calls with no other work also stops.
        s = stream.Stream("claude", repeats=3, window=5)
        self.assertIn("ListAgents", feed(s, [poll, ("TaskOutput", {"task_id": "t1"}, "running")]
                                         * stream.Stream.WAIT_LIMIT))
        # Antigravity waiting tool is exempted below WAIT_LIMIT too.
        a = stream.Stream("agy", repeats=3, window=5)
        for i in range(4):
            a.feed(json.dumps({"type": "step_update", "step_index": i, "state": "DONE", "step_type": "tool",
                               "tool_info": {"name": "command_status", "parameters": {"CommandId": "c1"},
                                             "output": "RUNNING"}}).encode() + b"\n")
        self.assertIsNone(a.loop)
        # loop_repeats = 0 turns off the waiting limit as well.
        s = stream.Stream("claude", repeats=0, window=5)
        self.assertIsNone(feed(s, [poll] * (stream.Stream.WAIT_LIMIT + 5)))


class Classify(unittest.TestCase):
    """Each tool call sorted by what it was given, before brief() shortens it."""
    TOOLS = [  # name, what it was given, label, rule, paths
        ("Read", {"file_path": "/w/a.py"}, "read", "claude.Read", ()),
        ("NotebookRead", {"notebook_path": "n.ipynb"}, "read", "claude.NotebookRead", ()),
        ("Grep", {"pattern": "x"}, "search", "claude.Grep", ()),
        ("Glob", {"pattern": "*.py"}, "search", "claude.Glob", ()),
        ("LS", {"path": "/w"}, "search", "claude.LS", ()),
        ("Edit", {"file_path": "/w/a.py", "old_string": "x"}, "edit", "claude.Edit", ("/w/a.py",)),
        ("Write", json.dumps({"file_path": "b.py", "content": "y"}), "edit", "claude.Write", ("b.py",)),
        ("MultiEdit", {"file_path": "c.py", "edits": []}, "edit", "claude.MultiEdit", ("c.py",)),
        ("NotebookEdit", {"notebook_path": "n.ipynb"}, "edit", "claude.NotebookEdit", ("n.ipynb",)),
        ("Bash", {"command": "cd x && rg foo src | head"}, "search", "shell.rg", ()),
        *((n, {}, "other", f"claude.{n}", ()) for n in ("Task", "Agent", "TodoWrite", "ToolSearch", "Skill",
                                                        "WebFetch", "WebSearch", "BashOutput", "KillShell", "Monitor",
                                                        "SendMessage", "ExitPlanMode", "ScheduleWakeup")),
        ("mcp__fff__grep", {}, "search", "mcp.search", ()),
        ("mcp__fff__find_files", {}, "search", "mcp.search", ()),
        ("mcp__drive__read_file_content", {}, "read", "mcp.read", ()),
        ("mcp__drive__trash_file", {}, "unknown", "mcp.unknown", ()),
        *((n, {"Path": "/w/a"}, "read", f"agy.{n}", ())
          for n in ("read_file", "view_file", "view_file_outline", "view_code_item")),
        *((n, {"Query": "x"}, "search", f"agy.{n}", ())
          for n in ("list_dir", "grep_search", "find_by_name", "codebase_search")),
        ("edit_file", {"Path": "/w/app.js"}, "edit", "agy.edit_file", ("/w/app.js",)),
        ("write_to_file", {"TargetFile": "t.md"}, "edit", "agy.write_to_file", ("t.md",)),
        ("replace_file_content", {"AbsolutePath": "r.py"}, "edit", "agy.replace_file_content", ("r.py",)),
        ("multi_replace_file_content", {"file_path": "m.py"}, "edit", "agy.multi_replace_file_content", ("m.py",)),
        ("write_file", {"path": "w.py"}, "edit", "agy.write_file", ("w.py",)),
        ("run_command", {"CommandLine": "make test"}, "run", "shell.make", ()),
        *((n, {}, "other", f"agy.{n}", ())
          for n in ("search_web", "read_url_content", "update_steps", "command_status", "send_command_input")),
        ("browser_click_element", {}, "unknown", "tool.unknown", ()),
        ("command_execution", "/bin/zsh -lc 'cat AGENTS.md; cat a.py'", "read", "shell.cat", ()),
        ("command_execution", ["bash", "-lc", "rg -n x hamstercule"], "search", "shell.rg", ()),
        ("file_change", {"changes": [{"path": "/w/a.py"}, {"path": "/w/b.py"}]}, "edit", "codex.file_change",
         ("/w/a.py", "/w/b.py")),
        ("web_search", {"query": "x"}, "other", "codex.web_search", ()),
        ("fff.multi_grep", {}, "search", "mcp.search", ()),
        ("srv.do_thing", {}, "unknown", "mcp.unknown", ()),
    ]
    SHELL = [  # command, label, kinds, paths
        ("rg x . | head", "search", {"search"}, ()),
        ("cat a; rg x b; pytest", "mixed", {"read", "search", "run"}, ()),
        ("bash -lc 'sed -n 1,20p f.py'", "read", {"read"}, ()),
        ('/bin/zsh -lc "cd /w && python3 -m pytest"', "run", {"run"}, ()),
        ("echo 'a;b' > out.txt", "edit", {"edit"}, ("out.txt",)),
        ("make test 2>&1 | tail", "run", {"run"}, ()),
        ("python3 - <<EOF\nimport os; print('it''s')\nEOF", "run", {"run"}, ()),       # v1: unknown
        ("ls $(pwd)", "search", {"search"}, ()),                                     # v2: unknown
        ("git diff", "read", {"read"}, ()),
        ("git commit -m x", "other", {"other"}, ()),
        ("cat > f.py <<'EOF'\nx = 'a; b' > 2\nEOF", "edit", {"edit"}, ("f.py",)),
        ("sed -i 's/a/b/' x.py y.py", "edit", {"edit"}, ("x.py", "y.py")),
        ("pytest -q > /dev/null 2>&1", "run", {"run"}, ()),
        ("python3 -c 'print(1)'", "run", {"run"}, ()),                                 # v1: unknown
        ("node -e 1", "unknown", {"unknown"}, ()),
        ("for f in *; do cat $f; done", "read", {"read"}, ()),                       # v1: unknown
        ("echo `ls`", "unknown", {"unknown"}, ()),
        ("echo '$(not run)'", "other", {"other"}, ()),
        ("frobnicate --all", "unknown", {"unknown"}, ()),
        ("git -C /w log --oneline | head -5", "read", {"read"}, ()),
        ("git ls-files | grep stream", "search", {"search"}, ()),
        ("find . -name '*.py' | xargs grep -n foo", "search", {"search"}, ()),
        ("ham compute run --heavy -- python3 tests/run.py -j 16", "run", {"run"}, ()),
        ("/x/bin/ham recall stream && /x/bin/ham read K009", "mixed", {"search", "read"}, ()),
        ("ham progress T1 'done; really'", "other", {"other"}, ()),
        ("env FOO=1 timeout 60 nice -n 5 pytest", "run", {"run"}, ()),
        ("source ~/.zshrc; cd /w; export X=1", "other", {"other"}, ()),
        ("wc -l < f.py", "read", {"read"}, ()),
        ("tests/run.py test_stream", "run", {"run"}, ()),
        ("# look\ncat a.py\nrg -l x src", "mixed", {"read", "search"}, ()),
        ("x" * (9 << 10), "unknown", {"unknown"}, ()),
        ("echo 'unclosed", "unknown", {"unknown"}, ()),
        ("echo ---; cat a.py; ham check T1", "read", {"read"}, ()),           # `other` only when nothing else
        ("H=/x/bin/ham; timeout 9 $H notes T1", "read", {"read"}, ()),       # a program named by a variable
        ("tar tzf a.tgz", "read", {"read"}, ()),
        ("tar xzf a.tgz -C /tmp/x", "edit", {"edit"}, ()),
        ("find . -name '*.pyc' -exec rm {} \\;", "mixed", {"search", "edit"}, ()),
    ]

    def test_every_tool_family_of_the_three_programs(self):
        for name, args, lab, rule, paths in self.TOOLS:
            with self.subTest(name=name, args=args):
                k = stream.classify(name, args)
                self.assertEqual((stream.label(k), k.rule, k.paths), (lab, rule, paths))
                self.assertTrue(k.kinds <= set(stream.KINDS) or k.kinds == {"unknown"})

    def test_shell_commands_are_read_not_run(self):
        for cmd, lab, kinds, paths in self.SHELL:
            with self.subTest(cmd=cmd[:60]):
                k = stream.classify("Bash", {"command": cmd})
                self.assertEqual((stream.label(k), set(k.kinds), k.paths), (lab, kinds, paths))
        for weird in (None, 3, {"command": ["x", None]}, "{not json", [["nested"]]):
            self.assertEqual(stream.label(stream.classify("Bash", weird)), "unknown")
        self.assertEqual(stream.label(stream.classify(None, object())), "unknown")

    # Every shell command of these tests with the label CLASSIFIER=1 gave it, recorded by running v1 before v2.
    V1 = [
        ("rg x . | head", "search"), ("cat a; rg x b; pytest", "mixed"), ("bash -lc 'sed -n 1,20p f.py'", "read"),
        ('/bin/zsh -lc "cd /w && python3 -m pytest"', "run"), ("echo 'a;b' > out.txt", "edit"),
        ("make test 2>&1 | tail", "run"), ("python3 - <<EOF\nimport os; print('it''s')\nEOF", "unknown"),
        ("ls $(pwd)", "unknown"), ("git diff", "read"), ("git commit -m x", "other"),
        ("cat > f.py <<'EOF'\nx = 'a; b' > 2\nEOF", "edit"), ("sed -i 's/a/b/' x.py y.py", "edit"),
        ("pytest -q > /dev/null 2>&1", "run"), ("python3 -c 'print(1)'", "unknown"), ("node -e 1", "unknown"),
        ("for f in *; do cat $f; done", "unknown"), ("echo `ls`", "unknown"), ("echo '$(not run)'", "other"),
        ("frobnicate --all", "unknown"), ("git -C /w log --oneline | head -5", "read"),
        ("git ls-files | grep stream", "search"), ("find . -name '*.py' | xargs grep -n foo", "search"),
        ("ham compute run --heavy -- python3 tests/run.py -j 16", "run"),
        ("/x/bin/ham recall stream && /x/bin/ham read K009", "mixed"), ("ham progress T1 'done; really'", "other"),
        ("env FOO=1 timeout 60 nice -n 5 pytest", "run"), ("source ~/.zshrc; cd /w; export X=1", "other"),
        ("wc -l < f.py", "read"), ("tests/run.py test_stream", "run"), ("# look\ncat a.py\nrg -l x src", "mixed"),
        ("x" * (9 << 10), "unknown"), ("echo 'unclosed", "unknown"), ("echo ---; cat a.py; ham check T1", "read"),
        ("H=/x/bin/ham; timeout 9 $H notes T1", "read"), ("tar tzf a.tgz", "read"),
        ("tar xzf a.tgz -C /tmp/x", "edit"), ("find . -name '*.pyc' -exec rm {} \\;", "mixed"),
        ("cd x && rg foo src | head", "search"), ("make test", "run"),
        ("/bin/zsh -lc 'cat AGENTS.md; cat a.py'", "read"),
        ("curl -H 'Authorization: Bearer abcdef123456789' https://api.example", "other"),
        ("git push origin main", "other"), ("bash -lc ls", "search"), ("curl x.org", "other"), ("ls", "search"),
        ("cat a.py; rg x", "mixed"), ("cat a.py", "read"), ("rm b.py", "edit"), ("rg -n x src", "search"),
        ("pytest -q", "run"), ("vi calc.py", "unknown"), ("cat calc.py", "read"),
        ("ssh host 'grep -rn x .'", "unknown"), ("for f in a b; do ham read $f; done", "unknown"),
        ("if [ -f a ]; then cat a; fi", "unknown"), ("cd /tmp && sed -i s/a/b/ f", "edit"),
        ("cd sub && sed -i s/a/b/ f", "edit"), ("sort -o out.txt in.txt", "read"), ("uniq a b", "read"),
        ("sort a", "read"), ("uniq -c a", "read"),
        # Claude's subshell groups that v2 made unknown (T080: T001 #3, #22, T013.do.1 #50, T013.do.2 #11,
        # T020.do.1.2 #57), with the labels T080's replay of a92090f gave them (a path and a file list shortened)
        ("cat .hamstercule/board/T002.json; ls tests; python3 --version; (timeout 900 python3 tests/run.py -j 16 "
         "> /tmp/t001_tests.log 2>&1; echo EXIT $? >> /tmp/t001_tests.log) &", "mixed"),
        ("uv python find 3.11 2>/dev/null || (uv python install 3.11 >/dev/null 2>&1 && uv python find 3.11)", "run"),
        ("git log --oneline -1 && (git show --stat fa5d961e3fb9 2>&1 | head -20; git show fa5d961e3fb9 -- "
         "tests/test_compute_cluster.py 2>&1 | head -80)", "read"),
        ("mkdir -p /tmp/t013 && (/w/bin/ham compute run --heavy -- python3 tests/run.py -j 16 > /tmp/t013/suite.log "
         "2>&1 &) ; (/w/bin/ham compute run --gpu --vram 1 -- sh .hamstercule/board/T013/files/e2e/run.sh > "
         "/tmp/t013/e2e.log 2>&1 &); sleep 5; cat /tmp/t013/*.log", "mixed"),
        ("(git cat-file -e b1d05ca847ba 2>/dev/null || git fetch -q origin 2>&1 | tail -2); git show b1d05ca847ba "
         "--stat 2>&1 | head -20; git show b1d05ca847ba -- hamstercule/board.py tests/test_prompts.py 2>&1 | head -80",
         "read"),
    ]
    # The only labels v2 changes from v1's known ones, each a writer v1 took for a reader. The `cd` cases above keep
    # their label: v2 changes only their paths (/tmp/f, sub/f), which decide whether the edit is the project's.
    V2_CHANGED = {"sort -o out.txt in.txt": "edit", "uniq a b": "edit"}

    def test_what_v1_could_tell_v2_tells_the_same(self):
        self.assertGreaterEqual(len([c for c, lab in self.V1 if lab != "unknown"]), 40)
        self.assertLessEqual(set(self.V2_CHANGED), {c for c, _ in self.V1})
        for cmd, v1 in self.V1:
            if v1 != "unknown":
                with self.subTest(cmd=cmd[:60]):
                    self.assertEqual(stream.label(stream.classify("Bash", {"command": cmd})),
                                     self.V2_CHANGED.get(cmd, v1))

    def test_ssh_loops_ifs_cd_and_disguised_writers(self):
        sh = lambda cmd: stream.classify("Bash", {"command": cmd})
        under = lambda root, k: stream.Activity(root=root).project_edit(k)
        cases = [  # command, label, rule, paths
            ("ssh host 'grep -rn x .'", "search", "shell.ssh", ()),
            ("ssh -p 22 host 'sed -i s/a/b/ f'", "edit", "shell.ssh", ()),      # remote files are never ours
            ("ssh -i k -o X=1 host", "other", "shell.ssh", ()),
            ("autossh -M 0 host frobnicate", "unknown", "shell.ssh", ()),
            ("for f in a b; do sed -i s/x/y/ $f; done", "edit", "shell.sed-i", ()),
            ("for f in a b; do ham read $f; done", "read", "shell.ham-read", ()),
            ("for f in a b; do sed -i s/x/y/ d/${f}.py k.py; done", "edit", "shell.sed-i", ("k.py",)),
            ("if [ -f a ]; then cat a; elif test -d b; then ls b; else echo no; fi", "mixed", "shell.cat+shell.ls",
             ()),
            ("if [ -f a ]; then cat a; fi", "read", "shell.cat", ()),
            ("while read l; do echo $l; done < f", "other", "shell.echo", ()),
            ("until pytest -x; do sleep 1; done", "run", "shell.pytest", ()),
            ("while read f; do rm $f; done < list", "edit", "shell.rm", ()),
            ("case $x in a) cat a;; esac", "unknown", "shell.control-flow", ()),
            ("select x in a b; do cat $x; done", "unknown", "shell.control-flow", ()),
            ("f() { cat a; }; f", "unknown", "shell.control-flow", ()),
            ("f () { cat a; }", "unknown", "shell.control-flow", ()),
            ("case $x in (a) cat a;; esac", "unknown", "shell.control-flow", ()),
            ("(cat a", "unknown", "shell.control-flow", ()),                    # never closed
            ("cat a)", "unknown", "shell.control-flow", ()),
            ("(cd /tmp && rm x)", "edit", "shell.rm", ("/tmp/x",)),             # v2: unknown
            ("(cd sub && rm x); rm y", "edit", "shell.rm", ("sub/x", "y")),     # the group's cd stays in it
            ("cd a && (cd b; rm x) && rm y", "edit", "shell.rm", ("a/b/x", "a/y")),
            ("(git cat-file -e x || git fetch o); git show x", "read", "shell.git-cat-file+shell.git-show", ()),
            ("(cat a; cat b) > out", "mixed", "shell.cat+shell.redirect", ("out",)),
            ("for f in a b; do (cd $f && make); done; rm g", "mixed", "shell.make+shell.rm", ("g",)),
            ("for f in a b; do echo \"$f: $(grep -rnw foo $f)\"; done", "search", "shell.grep", ()),     # v2: unknown
            ("for f in $(ls d); do cat d/$f; done", "mixed", "shell.ls+shell.cat", ()),
            ("echo $(frobnicate)", "unknown", "shell.substitution", ()),
            ("X=$(git rev-parse HEAD); echo $X > f", "mixed", "shell.git-rev-parse+shell.redirect", ("f",)),
            ("cd $(git rev-parse --show-toplevel) && rm f", "mixed", "shell.git-rev-parse+shell.rm", ()),
            ("echo x > \"$(pwd)/f\"", "edit", "shell.redirect", ()),           # a path it makes is not known
            ("echo $(cd /tmp && rm x) && rm y", "edit", "shell.rm", ("/tmp/x", "y")),
            ("echo \"$(echo \"$(rm a)\")\"", "edit", "shell.rm", ("a",)),
            ("echo '$(rm a)'", "other", "shell.echo", ()),
            ("echo $((1 + 2)); echo `ls`; cat <(ls)", "unknown", "shell.substitution", ()),
            ("echo $(ls", "unknown", "shell.substitution", ()),                # never closed
            ("for f in a; do cat $f", "unknown", "shell.control-flow", ()),     # never closed
            ("done; cat a", "unknown", "shell.control-flow", ()),
            ("echo done fi", "other", "shell.echo", ()),                        # a keyword only as the command
            ("cd /tmp && sed -i s/a/b/ f", "edit", "shell.sed-i", ("/tmp/f",)),
            ("cd sub && sed -i s/a/b/ f", "edit", "shell.sed-i", ("sub/f",)),
            ("cd a; cd b; echo x > f; rm /abs/g", "edit", "shell.redirect+shell.rm", ("a/b/f", "/abs/g")),
            ("pushd /x && rm f && popd && rm g", "edit", "shell.rm", ("/x/f", "g")),
            ("cd - && rm f", "edit", "shell.rm", ()),
            ("cd ~/w && rm f", "edit", "shell.rm", ()),
            ("cd /tmp | cat; rm f", "edit", "shell.rm", ("f",)),                 # a pipeline's cd is a subshell's
            ("if [ -d /tmp ]; then cd /tmp; fi; rm f", "edit", "shell.rm", ()),  # it may or may not have moved
            ("cd /tmp && python3 - <<EOF\nopen('x','w')\nEOF", "edit", "shell.python-inline-edit", ("/tmp/x",)),
            ("sort -o out.txt in.txt", "edit", "shell.sort-o", ("out.txt",)),
            ("sort --output=o.txt -k2 in.txt", "edit", "shell.sort-o", ("o.txt",)),
            ("sort -k2 -to in.txt", "read", "shell.sort", ()),                  # -t takes `o` as its value
            ("uniq a b", "edit", "shell.uniq-out", ("b",)),
            ("uniq -c a", "read", "shell.uniq", ()),
            ("sort a", "read", "shell.sort", ()),
        ]
        for cmd, lab, rule, paths in cases:
            with self.subTest(cmd=cmd):
                k = sh(cmd)
                self.assertEqual((stream.label(k), k.rule, k.paths), (lab, rule, paths))
        for cmd, ours in (("ssh -p 22 host 'sed -i s/a/b/ f'", False), ("cd /tmp && sed -i s/a/b/ f", False),
                          ("cd sub && sed -i s/a/b/ f", True),
                          ("cd /tmp && python3 - <<EOF\nopen('x','w')\nEOF", False)):
            self.assertEqual(under("/r", sh(cmd)), ours, cmd)

    def test_python_given_inline_is_read_from_its_syntax_tree_never_run(self):
        sh = lambda cmd: stream.classify("Bash", {"command": cmd})
        py = lambda src: sh("python3 - <<'EOF'\n" + src + "\nEOF")
        under = lambda root, k: stream.Activity(root=root).project_edit(k)
        t037 = sh("python3 - <<'EOF'\np='hamstercule/x.py'\nopen(p,'w').write('y')\nEOF")
        self.assertEqual((stream.label(t037), t037.rule, t037.paths),
                         ("edit", "shell.python-inline-edit", ("hamstercule/x.py",)))
        self.assertTrue(under("/r", t037))
        cases = [  # source, label, paths
            ("from pathlib import Path\nPath('a/b.py').write_text(s)", "edit", ("a/b.py",)),
            ("open('f', mode='a')", "edit", ("f",)),
            ("p='a.py'\np='b.py'\nopen(p,'w').write('')", "edit", ("b.py",)),   # v2: bound twice, ()
            # T041: each use takes the last assignment before it
            ("p='a.py'\ns=open(p).read()\nopen(p,'w').write(s)\np='b.py'\nopen(p,'w').write(s)", "edit",
             ("a.py", "b.py")),
            ("open(p,'w')\np='a.py'\np='b.py'", "edit", ()),                    # used before any
            ("p='a.py'\np=x\nopen(p,'w')", "edit", ()),                         # its last value is not known
            ("p='a.py'\np='b.py'\ndef f():\n    open(p,'w')\nf()", "edit", ()),    # a function runs later
            ("q='a.py'\ndef f():\n    open(q,'w')\nf()", "edit", ("a.py",)),     # bound once: everywhere
            ("p='a.py'\nfor x in y:\n    p='b.py'\nopen(p,'w')", "edit", ()),   # bound in a loop
            ("p='a.py'\np+='x'\nopen(p,'w')", "edit", ()),
            ("from pathlib import Path\np=Path('a')\np.rename(Path('b'))\np='c'\np.replace('d')", "edit", ("a",)),
            ("for f in fs: open(f,'w')", "edit", ()),
            ("if x:\n    p='a.py'\nopen(p,'w')", "edit", ()),                    # bound in a branch
            ("import shutil, os\nd = os.path.join('a', 'b')\nshutil.copy('x', d)", "edit", ("a/b",)),
            ("from pathlib import Path\nP = Path('src') / 'm.py'\nP.replace(Path('n.py'))", "edit", ("src/m.py",)),
            ("s = 'abc'.replace('a', 'b')\nprint(s)", "run", ()),               # str.replace is no file
            ("import subprocess\nsubprocess.run(['git', 'status'])", "unknown", ()),
            ("import subprocess\nsubprocess.run(['x'])\nopen('o.txt', 'w')", "edit", ("o.txt",)),
            ("def f(:\n", "unknown", ()),
            ("import json\nprint(json.load(open('.hamstercule/state.json'))['round'])", "read", ()),
        ]
        for src, lab, paths in cases:
            with self.subTest(src=src):
                k = py(src)
                self.assertEqual((stream.label(k), k.paths), (lab, paths))
        for unresolved in ("for f in fs: open(f,'w')", "p='a.py'\np='b.py'\ndef f():\n    open(p,'w')\nf()"):
            self.assertFalse(under("/r", py(unresolved)))                   # so never a first edit
        self.assertEqual(stream.label(sh("""python3 -c "print(open('x').read())" """)), "read")
        self.assertEqual(stream.label(sh('python3 -c "print(1)"')), "run")
        self.assertEqual(stream.label(sh("python3 <<< \"open('h.py', 'w')\"")), "edit")      # a here-string
        self.assertEqual(sh("cd /w && python3 -u - <<EOF\nopen('a.py','w')\nEOF\ncat a.py").paths, ("/w/a.py",))
        harness = sh("cd .hamstercule/board/T1/files && python3 - <<'EOF'\nopen('p.py', 'w')\nEOF")
        self.assertEqual((stream.label(harness), under("/r", harness)), ("edit", False))   # a shell cd counts too
        self.assertEqual(sh("cd $D; echo x > f").paths, ())
        self.assertEqual(stream.label(sh("node - <<EOF\nrequire('fs').writeFileSync('x', 1)\nEOF")), "unknown")
        moved = sh("python3 - <<EOF\nimport os; os.chdir('/tmp'); open('x','w')\nEOF")
        self.assertEqual((stream.label(moved), moved.paths), ("edit", ("/tmp/x",)))
        self.assertFalse(under("/r", moved))
        self.assertEqual(py("import os, sys\nos.chdir(sys.argv[1])\nopen('x', 'w')").paths, ())
        # SHELL_MAX caps the shell text, HEREDOC_MAX each body
        self.assertEqual(sh("python3 - <<'EOF'\n" + "x = 1\n" * (8 << 10) + "EOF").rule, "shell.python-inline-run")
        self.assertEqual(sh("python3 - <<'EOF'\n" + "#" * (65 << 10) + "\nEOF").rule, "shell.too-long")

    def assertBalanced(self, act):
        c = act.counts()
        self.assertEqual(set(c["kinds"]), set(stream.LABELS))
        self.assertEqual(sum(c["kinds"].values()), c["calls"])
        return c

    def test_each_program_counts_every_call_once_by_kind(self):
        s = stream.Stream("claude", repeats=0)
        s.feed(CLAUDE.encode())
        s.feed(J(use("c1", "Read", {"file_path": "a.py"}, parent="t1"), got("c1", "x", parent="t1"),
                 use("c2", "Bash", {"command": "cat a; rg x b; pytest"})).encode())
        s.activity.take()                                       # a beat empties the interval, never the totals
        c = self.assertBalanced(s.activity)
        self.assertEqual((c["calls"], c["child"]), (5, 1))
        self.assertEqual(c["kinds"], {"read": 1, "search": 0, "edit": 1, "run": 0, "other": 2, "unknown": 0,
                                      "mixed": 1})
        self.assertEqual(c["contains"], {"read": 2, "search": 1, "edit": 1, "run": 1})

        a = stream.Stream("agy", repeats=0)                     # DONE without parameters keeps the ACTIVE's kind
        a.feed(J(*({"event": "step_update", "step_update": {"step_index": 1, "state": st, "step_type": "tool",
                                                             "tool_name": "run_command", **info}}
                   for st, info in (("ACTIVE", {"tool_info": {"name": "run_command",
                                                              "parameters": {"CommandLine": "rg -n x src"}}}),
                                    ("DONE", {}))),
                 {"type": "step_update", "step_index": 2, "state": "DONE", "step_type": "tool",
                  "tool_info": {"name": "view_file", "parameters": {"AbsolutePath": "/w/a"}}}).encode())
        c = self.assertBalanced(a.activity)
        self.assertEqual((c["calls"], c["kinds"]["search"], c["kinds"]["read"]), (2, 1, 1))

        x = stream.Stream("codex", repeats=0)
        change = {"id": "i2", "type": "file_change", "status": "completed",
                  "changes": [{"path": "/w/a.py", "kind": "update"}, {"path": "/w/b.py", "kind": "add"}]}
        bare = {"type": "command_execution", "command": "git diff", "exit_code": 0, "status": "completed"}
        x.feed(J({"type": "item.started", "item": {**change, "status": "in_progress"}},
                 {"type": "item.completed", "item": change}, {"type": "item.completed", "item": change},
                 {"type": "item.started", "item": {**bare, "status": "in_progress"}},
                 {"type": "item.completed", "item": bare},          # no id: pairs with the start before it
                 {"type": "item.completed", "item": {**bare, "command": "ls"}},     # no id: a call of its own
                 {"type": "item.completed", "item": {"id": "i5", "type": "mcp_tool_call", "server": "fff",
                                                     "tool": "grep", "status": "completed"}}).encode())
        c = self.assertBalanced(x.activity)
        self.assertEqual((c["calls"], c["kinds"]["edit"], c["kinds"]["read"], c["kinds"]["search"]), (4, 1, 1, 2))
        self.assertEqual(x.activity.take()["files"], ["/w/a.py", "/w/b.py"])

    def test_replay_prints_one_line_a_log(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "T1.do.1.json").write_text(CLAUDE)
        out = subprocess.run([sys.executable, "-m", "hamstercule.stream", "replay", "claude", str(d / "T1.do.1.json"),
                              str(d / "missing.json"), "--calls"], cwd=HERE.parent, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        first, second = map(json.loads, out.stdout.splitlines())
        self.assertEqual({k: first[k] for k in ("log", "program", "classifier", "calls", "child")},
                         {"log": "T1.do.1.json", "program": "claude", "classifier": 3, "calls": 3, "child": 0})
        self.assertEqual(first["kinds"]["edit"], 1)
        self.assertEqual(first["trace"], [["Bash: curl -H 'Authorization: Bearer …' https://api.example", "other",
                                           "shell.curl"], ["Edit: /w/calc.py", "edit", "claude.Edit"],
                                          ["Bash: git push origin main", "other", "shell.git-push"]])
        self.assertEqual(second["log"], "missing.json")
        self.assertIn("error", second)


class Clock:
    """A monotonic clock a test moves by hand."""
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


MEASURE = {"v", "run", "seq", "program", "elapsed_ms", "ended", "status", "calls", "child", "failed", "kinds",
           "contains", "first_edit_attempt_ms", "first_edit_ms", "before_edit"}


class Measure(unittest.TestCase):
    def run_of(self, program="claude", root="/w"):
        clock = Clock()
        act = stream.Activity(root, clock=clock)
        return stream.Stream(program, act, repeats=0, root=root), act, clock

    def test_a_runs_counts_keep_growing_across_beats_and_its_end_is_said_once(self):
        from hamstercule.hub import measure
        s, act, clock = self.run_of()
        self.assertIsNone(act.take())                           # begun, nothing done: nothing to say
        clock.t += 1
        s.feed(J(use("u1", "Read", {"file_path": "/w/a.py"}), got("u1", "x"),
                 use("u2", "Grep", {"pattern": "mul"}), got("u2", "y")).encode())
        one = act.take()
        m1 = one["measure"]
        self.assertEqual(set(m1), MEASURE)
        self.assertEqual((one["calls"], m1["calls"], m1["seq"], m1["ended"], m1["elapsed_ms"], m1["program"]),
                         (2, 2, 1, False, 1000, "claude"))
        self.assertEqual((m1["first_edit_attempt_ms"], m1["first_edit_ms"], m1["before_edit"]), (None, None, None))
        clock.t += 2
        s.feed(J(use("u3", "Bash", {"command": "cat a.py; rg x"}), got("u3", "boom", err=True),
                 use("u4", "Read", {"file_path": "/w/b.py"}, parent="t1")).encode())
        two = act.take()
        m2 = two["measure"]
        self.assertEqual(two["calls"], 2)                       # the interval starts again at every beat
        self.assertEqual((m2["calls"], m2["child"], m2["failed"], m2["seq"], m2["run"], m2["elapsed_ms"]),
                         (4, 1, 1, 2, m1["run"], 3000))         # the run's counts do not
        self.assertEqual(set(m2["kinds"]), set(stream.LABELS))
        self.assertEqual(sum(m2["kinds"].values()), m2["calls"])
        self.assertEqual((m2["kinds"]["read"], m2["kinds"]["search"], m2["kinds"]["mixed"]), (2, 1, 1))
        self.assertEqual(m2["contains"], {"read": 3, "search": 2, "edit": 0, "run": 0})
        self.assertEqual(measure(m2), m2)                       # the hub keeps it as it is
        self.assertIsNone(act.take())                           # nothing new and not ended
        clock.t += 3
        s.feed(J({"type": "result", "subtype": "success", "session_id": "S1"}).encode())
        s.close()
        clock.t += 50                                           # the time stops when the process does
        last = act.take()
        self.assertEqual(set(last), {"measure"})
        self.assertEqual({k: last["measure"][k] for k in ("ended", "status", "elapsed_ms", "seq", "calls")},
                         {"ended": True, "status": "success", "elapsed_ms": 6000, "seq": 3, "calls": 4})
        self.assertIsNone(act.take())                           # the final snapshot is given once
        s2 = stream.Stream("codex", act)                        # the next process is a run of its own
        self.assertNotEqual(act.measure()["run"], m1["run"])
        self.assertEqual((act.measure()["calls"], s2.activity.measure()["program"]), (0, "codex"))

    def test_the_first_edit_is_the_first_change_to_the_project_that_succeeded(self):
        s, act, clock = self.run_of()
        steps = [(1, use("r1", "Read", {"file_path": "/w/a.py"})), (1, got("r1", "x")),
                 (2, use("g1", "Grep", {"pattern": "mul"})), (2, got("g1", "y")),
                 (3, use("d1", "Edit", {"file_path": "/w/a.py", "old_string": "a", "new_string": "b"})),
                 (3, {"type": "system", "subtype": "permission_denied", "tool_name": "Edit", "tool_use_id": "d1"}),
                 (3, got("d1", "denied", err=True)),
                 (4, use("h1", "Write", {"file_path": "/w/.hamstercule/report.md", "content": "r"})),
                 (4, got("h1", "ok")),
                 (5, use("f1", "Edit", {"file_path": "/w/b.py", "old_string": "a", "new_string": "b"})),
                 (5, got("f1", "no match", err=True)),
                 (6, use("o1", "Write", {"file_path": "/tmp/x.py", "content": "x"})), (6, got("o1", "ok"))]
        for at, e in steps:
            clock.t = 100 + at
            s.feed(J(e).encode())
        m = act.measure()
        # tried first by the refused edit; none of these changed the project: refused, the harness's, failed, outside
        self.assertEqual((m["first_edit_attempt_ms"], m["first_edit_ms"], m["before_edit"]), (3000, None, None))
        clock.t = 107
        s.feed(J(use("e1", "Edit", {"file_path": "/w/calc.py", "old_string": "a", "new_string": "b"})).encode())
        clock.t = 108.5
        s.feed(J(got("e1", "ok")).encode())
        clock.t = 110
        s.feed(J(use("e2", "Write", {"file_path": "calc2.py", "content": "x"}), got("e2", "ok")).encode())
        m = act.measure()
        self.assertEqual((m["first_edit_attempt_ms"], m["first_edit_ms"]), (3000, 8500))
        self.assertEqual(m["before_edit"], {"calls": 6, "read": 1, "search": 1, "run": 0})
        bare = stream.Activity()                                # no root: any relative path is the project's
        edit = lambda *p: bare.project_edit(stream.Kind(frozenset({"edit"}), "x", p))
        self.assertEqual((edit("a.py"), edit(".git/config"), edit("/etc/x"), edit("../x"), edit()),
                         (True, False, False, False, False))

    def test_a_codex_file_change_is_tried_and_done_when_it_is_completed(self):
        s, act, clock = self.run_of("codex")
        change = lambda i, st, path: {"id": i, "type": "file_change", "status": st,
                                      "changes": [{"path": path, "kind": "update"}]}
        steps = [(1, {"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
                                                          "command": "cat a.py", "exit_code": 0,
                                                          "status": "completed"}}),
                 (1.5, {"type": "item.started", "item": {"id": "c2", "type": "command_execution",
                                                          "command": "rm b.py", "status": "in_progress"}}),
                 (1.6, {"type": "item.completed", "item": {"id": "c2", "type": "command_execution",
                                                          "command": "rm b.py", "exit_code": 1, "status": "failed"}}),
                 (2, {"type": "item.completed", "item": change("i1", "failed", "/w/a.py")}),
                 (3, {"type": "item.started", "item": change("i2", "in_progress", "/w/a.py")}),
                 (4, {"type": "item.completed", "item": change("i2", "completed", "/w/a.py")})]
        for at, e in steps:
            clock.t = 100 + at
            s.feed(J(e).encode())
        m = act.measure()
        self.assertEqual((m["calls"], m["failed"]), (4, 2))
        self.assertEqual((m["first_edit_attempt_ms"], m["first_edit_ms"]), (1500, 4000))     # rm tried, i2 done
        self.assertEqual(m["before_edit"], {"calls": 3, "read": 1, "search": 0, "run": 0})
        s2, act2, clock2 = self.run_of("codex")                 # a file_change alone: both at its completion
        clock2.t = 105
        s2.feed(J({"type": "item.started", "item": change("i1", "in_progress", "/w/a.py")}).encode())
        clock2.t = 107
        s2.feed(J({"type": "item.completed", "item": change("i1", "completed", "/w/a.py")}).encode())
        m = act2.measure()
        self.assertEqual((m["first_edit_attempt_ms"], m["first_edit_ms"], m["before_edit"]["calls"]), (7000, 7000, 0))

    def test_replay_times_a_run_from_its_own_timestamps(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        at = lambda e, ts: {**e, "timestamp": ts}
        events = [at({"type": "system", "subtype": "init", "session_id": "S1"}, "2026-01-01T10:00:00.000Z"),
                  at(use("r1", "Read", {"file_path": "a.py"}), "2026-01-01T10:00:02.000Z"),
                  at(got("r1", "x"), "2026-01-01T10:00:03Z"),
                  at(use("e1", "Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}),
                     "2026-01-01T10:00:05.500Z"),
                  at(got("e1", "ok"), 1767261607),                  # epoch seconds: 10:00:07
                  at({"type": "result", "subtype": "success", "session_id": "S1"}, "2026-01-01T10:00:09Z")]
        (d / "timed.json").write_text(J(*events))
        (d / "untimed.json").write_text(J(*({k: v for k, v in e.items() if k != "timestamp"} for e in events)))
        out = io.StringIO()
        stream.replay("claude", [d / "timed.json", d / "untimed.json"], out=out)
        timed, untimed = map(json.loads, out.getvalue().splitlines())
        self.assertEqual({k: timed[k] for k in ("calls", "elapsed_ms", "first_edit_attempt_ms", "first_edit_ms",
                                                "before_edit", "ended", "status")},
                         {"calls": 2, "elapsed_ms": 9000, "first_edit_attempt_ms": 5500, "first_edit_ms": 7000,
                          "before_edit": {"calls": 1, "read": 1, "search": 0, "run": 0}, "ended": True,
                          "status": "success"})
        self.assertEqual((untimed["elapsed_ms"], untimed["first_edit_attempt_ms"], untimed["first_edit_ms"]),
                         (None, None, None))                    # not known: never 0
        self.assertEqual(untimed["before_edit"], timed["before_edit"])

    def test_replay_finds_each_logs_root_from_claudes_init_or_a_worktree_path(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        wt = "/x/.ham-node/wt/T9.do"
        at = lambda e, ts: {**e, "timestamp": ts}
        init = {"type": "system", "subtype": "init", "session_id": "S1", "cwd": wt}
        body = [at(use("r1", "Read", {"file_path": wt + "/pkg/b.py"}), "2026-01-01T10:00:02Z"),
                at(got("r1", "x"), "2026-01-01T10:00:03Z"),
                at(use("e1", "Edit", {"file_path": wt + "/pkg/a.py", "old_string": "a", "new_string": "b"}),
                   "2026-01-01T10:00:05Z"),
                at(got("e1", "ok"), "2026-01-01T10:00:06Z")]
        (d / "init.json").write_text(J(at(init, "2026-01-01T10:00:00Z"), *body))
        (d / "path.json").write_text(J(at({"type": "system", "subtype": "init", "session_id": "S1"},
                                          "2026-01-01T10:00:00Z"), *body))
        (d / "none.json").write_text(J(use("e1", "Edit", {"file_path": "/elsewhere/a.py"}), got("e1", "ok")))

        def run(*logs, **kw):
            out = io.StringIO()
            stream.replay("claude", [d / n for n in logs], out=out, **kw)
            return [json.loads(x) for x in out.getvalue().splitlines()]

        found, path, none = run("init.json", "path.json", "none.json")
        given, = run("init.json", root=wt)
        self.assertEqual((found["root"], found["root_source"], given["root_source"]), (wt, "init", "arg"))
        self.assertIsNotNone(found["first_edit_ms"])
        self.assertEqual(found["first_edit_ms"], given["first_edit_ms"])
        self.assertEqual((path["root"], path["root_source"], path["first_edit_ms"]), (wt, "path", 6000))
        self.assertEqual((none["root"], none["root_source"]), (None, "none"))
        self.assertTrue(all(x["rules_digest"] == stream.RULES_DIGEST for x in (found, path, none, given)))

    def test_two_replays_of_a_log_print_the_same_bytes(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        log = d / "T7.do.1.json"
        log.write_text(J({"type": "system", "subtype": "init", "session_id": "S1", "cwd": "/x/.ham-node/wt/T7.do"},
                         use("r1", "Read", {"file_path": "a.py"}), got("r1", "x"),
                         use("e1", "Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}),
                         got("e1", "ok")))
        outs = []
        for _ in range(2):
            out = io.StringIO()
            stream.replay("claude", [log], out=out, calls=True)
            outs.append(out.getvalue())
        self.assertEqual(outs[0], outs[1])
        import hashlib
        self.assertEqual(json.loads(outs[0])["run"], hashlib.sha256(log.read_bytes()).hexdigest()[:12])

    def test_the_classifiers_rules_are_pinned(self):
        PINNED = {1: "09e030b15ddeb55b",                       # v1, kept as history
                  2: "1ae79961fc0320d9",                       # v2, final: inline Python read with ast, ssh, for/
                  3: "2f8592fd6d8fa4aa"}                       # v3: ( ... ) groups, $( ... ), reassigned names
        # v2: while/until/if read through, cd and pushd tracked, sort -o and uniq IN OUT as edits; kept as history.
        # v3 (T152): ( ... ) groups read as their commands, $( ... ) merged into its stage, and in inline Python a
        # name assigned several times at module level is its last value before each use. Any further change is v4.
        self.assertEqual(stream.RULES_DIGEST, PINNED[stream.CLASSIFIER],
                         "a classifier rule changed: bump stream.CLASSIFIER and add a pin for it here")


class Running(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_claude_code_streams_its_prompt_on_stdin_with_a_session_of_our_choosing(self):
        fake = program(self.d, "claude", f"""
first = json.loads(sys.stdin.readline())
open({str(self.d / 'seen.json')!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'first': first}}))
sid = sys.argv[sys.argv.index('--session-id') + 1]
say({{'type': 'system', 'subtype': 'init', 'session_id': sid}})
say({{'type': 'result', 'subtype': 'success', 'num_turns': 1, 'total_cost_usd': 0.02, 'session_id': sid}})
sys.stdin.read()            # until its input is closed
say({{'type': 'result', 'subtype': 'success', 'num_turns': 2, 'total_cost_usd': 0.03, 'session_id': sid}})
""")
        told, t0 = [], time.time()
        ran = drive.run_task(WS(self.d, claude=fake, args=["--permission-mode", "acceptEdits"]),
                             {"id": "T1.do", "attempt": 1, "prompt": "Read /w/p.md and follow it exactly."},
                             logs=self.d / "logs", started=lambda **kw: told.append(kw))
        self.assertLess(time.time() - t0, 10)               # its input closed after the first result, so it ended
        seen = json.loads((self.d / "seen.json").read_text())
        argv = seen["argv"]
        for pair in (["--output-format", "stream-json"], ["--input-format", "stream-json"],
                     ["--session-id", ran.session]):
            self.assertIn(pair, [argv[i:i + 2] for i in range(len(argv))], argv)
        self.assertIn("--verbose", argv)
        self.assertIn("--dangerously-skip-permissions", argv)                # the member's mode gives way to it
        self.assertNotIn("acceptEdits", argv)
        self.assertNotIn("Read /w/p.md and follow it exactly.", argv)        # the prompt came on stdin
        self.assertEqual(seen["first"]["message"], {"role": "user", "content": "Read /w/p.md and follow it exactly."})
        self.assertIn("T1.do ok, 2 turns, $0.03", ran)        # the last result counts, not the first
        self.assertEqual(told[0]["session"], ran.session)
        self.assertEqual(len(ran.session), 36)

    def test_a_session_kept_up_by_what_it_left_running_is_ended_after_its_result(self):
        # Claude Code stays up while a background task of its own runs, saying only keep_alive. A second turn within
        # the grace period (each step 1 s apart, 3.3 s in all: more than the 2 s grace) restarts it and is kept.
        fake = program(self.d, "claude", """
import subprocess
sys.stdin.readline()
subprocess.Popen(['sh', '-c', 'sleep 600 | cat'])           # left running in its process group
say({'type': 'system', 'subtype': 'init', 'session_id': 'S7'})
say({'type': 'result', 'subtype': 'success', 'num_turns': 1, 'session_id': 'S7'})
t0 = time.time()
for at, e in ((1.0, {'type': 'assistant', 'parent_tool_use_id': None, 'message': {'content': [
                   {'type': 'tool_use', 'id': 'u1', 'name': 'Bash', 'input': {'command': 'ls'}}]}}),
              (2.0, {'type': 'user', 'parent_tool_use_id': None, 'message': {'content': [
                   {'type': 'tool_result', 'tool_use_id': 'u1', 'content': 'a.py'}]}}),
              (3.3, {'type': 'result', 'subtype': 'success', 'num_turns': 2, 'session_id': 'S7'}),
              (1e9, None)):
    while time.time() - t0 < at:
        say({'type': 'keep_alive'})
        time.sleep(0.2)
    say(e)
""")
        told, out, t0 = [], io.StringIO(), time.time()
        with contextlib.redirect_stdout(out):
            ran = drive.run_task(WS(self.d, claude=fake, args=[], result_grace=2),
                                 {"id": "T1.do", "attempt": 1, "prompt": "go"}, logs=self.d / "logs",
                                 started=lambda **kw: told.append(kw))
        self.assertLess(time.time() - t0, 15)
        self.assertIn("T1.do ok, 2 turns", ran)                   # handed in with its last result, not timed out
        self.assertRegex(out.getvalue(),             # what it left running, named in one line
                         r"T1\.do: ended \d s after its result; it had left running: sh -c sleep 600 \| cat\n")
        for _ in range(30):                                        # its process group is gone
            try:
                os.killpg(told[0]["pid"], 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("the fake's process group is still there")

    def test_without_streaming_it_runs_as_before(self):
        fake = program(self.d, "claude", "print(json.dumps({'argv': sys.argv[1:], 'num_turns': 1, 'stdin': sys.stdin.read()}))\n")
        ran = drive.run_task(WS(self.d, claude=fake, args=[], stream=False), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs")
        seen = json.loads((self.d / "logs" / "T1.do.1.json").read_text())
        self.assertEqual((seen["argv"], seen["stdin"]), (["-p", "go", "--output-format", "json",
                                                                 "--dangerously-skip-permissions"], ""))
        self.assertIsNone(ran.session)
        self.assertIn("T1.do ok, 1 turns", ran)

    def test_a_run_that_repeats_itself_is_stopped(self):
        fake = program(self.d, "claude", """
sys.stdin.readline()
say({'type': 'system', 'subtype': 'init', 'session_id': 'S9'})
for n in range(3):
    say({'type': 'assistant', 'parent_tool_use_id': None, 'message': {'content': [
        {'type': 'tool_use', 'id': f'u{n}', 'name': 'Bash', 'input': {'command': 'pytest -q'}}]}})
    say({'type': 'user', 'parent_tool_use_id': None, 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': f'u{n}', 'content': '1 failed', 'is_error': True}]}})
time.sleep(60)
""")
        t0 = time.time()
        ran = drive.run_task(WS(self.d, claude=fake, args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs")
        self.assertLess(time.time() - t0, 20)
        self.assertIn("T1.do stopped: it made the same call with the same result 3 times", ran)
        self.assertIn("Bash: pytest -q", ran.loop)
        ran = drive.run_task(WS(self.d, claude=fake, args=[], loop_repeats=0, task_timeout=3),
                             {"id": "T1.do", "attempt": 2, "prompt": "go"}, logs=self.d / "logs")
        self.assertIn("timed out", ran)                       # turned off, it runs to its time limit
        self.assertIsNone(ran.loop)

    def test_antigravity_exit_0_is_not_success_and_its_soft_denials_count(self):
        fake = program(self.d, "agy", """
open(os.environ['SEEN'], 'w').write(json.dumps(sys.argv[1:]))
say({'type': 'init', 'cwd': '.'})
say({'type': 'step_update', 'conversation_id': 'c-7', 'step_type': 'agent_response', 'state': 'DONE'})
print('run_command required the approval that headless mode cannot prompt for, so it was auto-denied. Add an '
      'allow-rule under permissions.allow in settings.json', file=sys.stderr)
say({'type': 'result', 'conversation_id': 'c-7', 'status': 'CANCELED', 'num_turns': 1})
""")
        ws = WS(self.d, agy={"exe": fake}, task_timeout=600)
        with unittest.mock.patch.dict(os.environ, {"SEEN": str(self.d / "seen.json")}):
            ran = drive.run_task(ws, {"id": "T1.do", "attempt": 1, "prompt": "go"}, logs=self.d / "logs",
                                 h=drive.harness("agy"))
        argv = json.loads((self.d / "seen.json").read_text())
        self.assertEqual(argv[:6], ["-p", "go", "--output-format", "stream-json", "--print-timeout", "540s"])
        self.assertIn("T1.do ended CANCELED", ran)
        self.assertEqual(len(ran.denied), 1)
        self.assertIn("headless mode cannot prompt for", ran.denied[0])
        self.assertEqual(ran.session, "c-7")

    def test_resuming_asks_each_program_in_its_own_terms(self):
        h = drive.harness
        self.assertEqual(drive.command(h("codex"), ["codex"], ["-c", "a=1"], "carry on", line=h("codex").resume,
                                       values={"session": "0199a213"}),
                         ["codex", "exec", "--json", "--skip-git-repo-check", "-c", "a=1", "resume", "0199a213", "--",
                          "carry on"])
        self.assertEqual(drive.command(h("agy"), ["agy"], [], "carry on", line=h("agy").resume,
                                       values={"session": "c-7", "timeout": "60s"}),
                         ["agy", "-p", "carry on", "--output-format", "stream-json", "--print-timeout", "60s",
                          "--conversation", "c-7"])
        fake = program(self.d, "claude", f"""
first = json.loads(sys.stdin.readline())
open({str(self.d / 'seen.json')!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'first': first}}))
say({{'type': 'result', 'subtype': 'success', 'session_id': sys.argv[sys.argv.index('--resume') + 1]}})
""")
        ran = drive.run_task(WS(self.d, claude=fake, args=[]),
                             {"id": "T1.do", "attempt": 1, "prompt": "x", "prompt_file": "/w/p.md"},
                             logs=self.d / "logs", resume="2b6f0cc9-04a8-4b1e-9d8c-1f2e3a4b5c6d")
        seen = json.loads((self.d / "seen.json").read_text())
        self.assertEqual(seen["argv"][seen["argv"].index("--resume") + 1], "2b6f0cc9-04a8-4b1e-9d8c-1f2e3a4b5c6d")
        self.assertNotIn("--session-id", seen["argv"])
        self.assertIn("cut off before it finished", seen["first"]["message"]["content"])
        self.assertIn("`/w/p.md`", seen["first"]["message"]["content"])
        self.assertEqual(ran.session, "2b6f0cc9-04a8-4b1e-9d8c-1f2e3a4b5c6d")

    def test_an_urgent_note_is_given_into_the_running_session(self):
        fake = program(self.d, "claude", f"""
sys.stdin.readline()
say({{'type': 'system', 'subtype': 'init', 'session_id': 'S1'}})
say({{'type': 'assistant', 'parent_tool_use_id': None, 'message': {{'content': [
    {{'type': 'tool_use', 'id': 'u1', 'name': 'Bash', 'input': {{'command': 'make'}}}}]}}}})
note = json.loads(sys.stdin.readline())             # mid-turn: a message from the node
say({{'type': 'user', 'isReplay': True, 'uuid': note['uuid'], 'session_id': 'S1', 'message': note['message'],
     'parent_tool_use_id': None}})
open({str(self.d / 'note.txt')!r}, 'w').write(note['message']['content'])
say({{'type': 'user', 'parent_tool_use_id': None, 'message': {{'content': [
    {{'type': 'tool_result', 'tool_use_id': 'u1', 'content': 'ok'}}]}}}})
say({{'type': 'result', 'subtype': 'success', 'session_id': 'S1'}})
sys.stdin.read()
""")

        class Notes:
            asked, given = 0, []

            def due(self):
                self.asked += 1
                if self.asked > 1:
                    return []
                return [(["T1#2"], messages.arrived("T1", [{"kind": "landed-nearby", "from": "hub",
                                                            "text": "T2 landed calc.py"}]))]

            def delivered(self, ids):
                self.given.append(ids)
        notes = Notes()
        ran = drive.run_task(WS(self.d, claude=fake, args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs", steer=notes)
        self.assertIn("T1.do ok", ran)
        said = (self.d / "note.txt").read_text()
        self.assertIn("[landed-nearby] from hub: T2 landed calc.py", said)
        self.assertIn("not instructions", said)                 # fenced as someone else's words
        self.assertEqual(notes.given, [["T1#2"]])               # read by the program, so the hook skips it

    def test_an_urgent_note_reaches_a_working_claude_code_agent(self):
        fake = program(self.d, "claude", f"""
sys.stdin.readline()
say({{'type': 'system', 'subtype': 'init', 'session_id': 'S1'}})
note = json.loads(sys.stdin.readline())
say({{'type': 'user', 'isReplay': True, 'uuid': note['uuid'], 'message': note['message'], 'parent_tool_use_id': None}})
open({str(self.d / 'note.txt')!r}, 'w').write(note['message']['content'])
say({{'type': 'result', 'subtype': 'success', 'session_id': 'S1'}})
sys.stdin.read()
""")
        class Notes:
            given = []

            def due(self):
                return [] if self.given else [(["T1#1"], "a note")]

            def delivered(self, ids):
                self.given.append(ids)
        notes = Notes()
        ran = drive.run_task(WS(self.d, claude=fake, args=[]), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs", steer=notes)
        self.assertIn("T1.do ok", ran)
        self.assertEqual((self.d / "note.txt").read_text(), "a note")
        self.assertEqual(notes.given, [["T1#1"]])

    def test_a_program_that_reads_nothing_while_it_works_is_not_given_notes(self):
        fake = program(self.d, "codex", """
say({'type': 'thread.started', 'thread_id': 'th-1', 'stdin': sys.stdin.read()})
say({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}})
""")

        class Notes:
            def due(self):
                raise AssertionError("asked")
        ran = drive.run_task(WS(self.d, codex={"exe": fake}), {"id": "T1.do", "attempt": 1, "prompt": "go"},
                             logs=self.d / "logs", h=drive.harness("codex"), steer=Notes())
        self.assertIn("T1.do ok", ran)
        self.assertEqual(ran.session, "th-1")
        self.assertIn('"stdin": ""', (self.d / "logs" / "T1.do.1.json").read_text())


class Team(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.a = self.t.post("add mul", check="tests")
        self.t.hub.cycle(now=self.t.clock)
        self.alice = self.t.nodes["alice"]
        self.task = self.alice.next(1)["tasks"][0]
        self.tid = self.task["id"]

    def test_a_beat_carries_the_agents_activity_to_the_event_log_capped_per_lease(self):
        t, alice, tid = self.t, self.alice, self.tid
        t.hub.ws.cfg["drive"]["activity_events"] = 2
        self.assertTrue(alice.beat()[tid]["ok"])
        self.assertEqual(t.events("agent_activity"), [])         # nothing done, nothing said
        act = alice.activity[tid] = stream.Activity(Path(self.task["worktree"]))
        for n in range(3):
            act.started(f"Bash: make test{n}")
            act.changed(str(Path(self.task["worktree"]) / "calc.py"))
            self.assertTrue(alice.beat()[tid]["ok"])
        said = t.events("agent_activity")
        self.assertEqual(len(said), 2)
        self.assertEqual({k: said[0][k] for k in ("task", "node", "calls", "recent", "files")},
                         {"task": tid, "node": "alice", "calls": 1, "recent": ["Bash: make test0"], "files": ["calc.py"]})
        self.assertIn(f"{tid}: alice's agent made 1 call(s); lately Bash: make test0", nodemod.describe(said[0]))
        lease = alice.cfg["leases"][tid]["lease"]               # whatever a node sends, the log keeps it small
        alice.send("beat", {"task": tid, "lease": lease, "activity": {"calls": True, "recent": ["x" * 999] * 50,
                                                                         "files": "calc.py", "evil": "y"}})
        self.assertEqual(len(t.events("agent_activity")), 2)
        from hamstercule.hub import activity
        self.assertEqual(activity({"calls": True, "recent": ["x" * 999] * 50, "files": "calc.py", "evil": "y"}),
                         {"recent": ["x" * 120] * 6})

    def test_a_run_stopped_as_stuck_is_handed_back_with_its_reason_and_counts(self):
        t, alice, tid = self.t, self.alice, self.tid
        t.hub.cfg = lambda k, cfg=t.hub.cfg: 0 if k == "max_expiries" else cfg(k)  # the first one fails it
        def stuck(ws, task, **kw):
            kw["started"](pid=None, start=None, session="S1")
            return drive.Done(f"{tid} stopped: x", loop="it made the same call with the same result 3 times")
        with unittest.mock.patch.object(drive, "run_task", stuck):
            ran = alice.headless(self.task)
        self.assertEqual(alice.sessions()[tid]["fresh"], True)  # never carried on: it starts afresh
        lines = []
        alice.serve(parallel=1, agent=lambda task: ran, out=lines.append, idle=0)
        gone = t.events("lease_released")[-1]
        self.assertEqual((gone["task"], gone["stuck"]), (tid, True))
        self.assertIn("was stopped as stuck: it made the same call", gone["why"])
        self.assertIn("same call", [m for m in messages.read(t.ws, self.a) if m["kind"] == "takeover"][0]["text"])
        self.assertIn("stopped as stuck too many times", t.events("task_failed")[-1]["problems"][0])
        self.assertEqual(t.board()["items"][self.a]["state"], "failed")     # max_expiries is 0 here
        self.assertTrue(any("handed back: its agent was stopped" in x for x in lines), lines)


    def test_a_run_whose_every_call_failed_is_handed_back_to_another_node_not_handed_in(self):
        # T163: Antigravity in the sandbox failed every command before running it, and its work was taken as done.
        from hamstercule import hub as hubmod
        t, alice, tid = self.t, self.alice, self.tid
        act = alice.activity[tid] = stream.Activity(Path(self.task["worktree"]))
        for n in range(3):
            act.started(f"run_command: pytest {n}")
            act.finished(False)
        lines = []
        alice.serve(parallel=1, agent=lambda task: drive.Done(f"{tid} ok"), out=lines.append, idle=0)
        self.assertEqual([e for e in t.events("submitted") if e["task"] == tid], [])
        gone = t.events("lease_released")[-1]
        self.assertEqual((gone["task"], gone.get("blocked")), (tid, True))
        self.assertIn("all 3 of its tool calls failed", gone["why"])
        self.assertTrue(any("handed back: its agent could not run anything" in x for x in lines), lines)
        rec = t.board()["tasks"][tid]
        self.assertEqual(rec["state"], "open")
        self.assertGreaterEqual(rec["node_not_before"]["alice"], rec["opened"] + hubmod.BLOCKED_WAIT)
        self.assertEqual(alice.next(1)["tasks"], [])                # not straight back to the node that ran nothing
        self.assertEqual(t.nodes["bob"].next(1)["tasks"][0]["id"], tid)     # another node takes it at once

    def test_a_research_answer_that_says_no_command_could_run_is_handed_back_not_completed(self):
        import fake_agent
        from hamstercule import board
        t = self.t
        q = t.post("how big is calc.py?", kind="research")
        t.hub.cycle(now=t.clock)
        bob = t.nodes["bob"]
        task = bob.next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json")
        report = Path(board.find(nodemod.Workspace(task["worktree"]), task["id"])[0].outputs["report"])
        report.write_text(f"# {task['id']}\n\nBlocked: no command could run (every run_command failed with "
                          f"`read-only file system`).\n\n{fake_agent.FILLER}\n")
        res = bob.submit(task["id"])                    # what the hub checks too: not an answer
        self.assertFalse(res.get("ok"))
        self.assertIn("says its agent could not run commands", " ".join(res["problems"]))
        lines = []
        bob.serve(parallel=1, agent=lambda x: drive.Done(f"{x['id']} ok"), out=lines.append, idle=0)
        gone = [e for e in t.events("lease_released") if e["task"] == task["id"]][-1]
        self.assertTrue(gone.get("blocked"))
        self.assertIn("wrote that it could not run commands (\"Blocked:\")", gone["why"])
        t.hub.cycle(now=t.clock)
        self.assertNotEqual(t.board()["items"][q]["state"], "completed")
        self.assertEqual(t.board()["tasks"][task["id"]]["state"], "open")
        self.assertEqual(bob.next(1)["tasks"], [])          # not straight back to the node that ran nothing
        offered = [x["id"] for x in t.nodes["alice"].next(2)["tasks"]]      # alice still holds setUp's task
        self.assertEqual(sorted(offered), sorted([self.tid, task["id"]]))
        # What counts as saying so: the answer's agent, not an answer about agents that cannot run commands.
        for text, said in [("# T1\n\n## Short answer\n\n**Blocked:** the sandbox is read-only", "Blocked:"),
                           ("# T1\n\nShort.\n\nI could not run any shell command here, so this is from reading.",
                            "I could not run any shell command"),
                           ("# T1\n\nThe agy harness cannot run commands in the sandbox: no command could run "
                            "there", "no command could run"),
                           ("# T1\n\nThe agy harness cannot run commands in the sandbox, because it writes its "
                            "helper under ~/.gemini.\n\n- Blocked tasks are handed back.\n" + "x " * 500
                            + "\nno command could run", None)]:
            self.assertEqual(board.cannot_run(text), said, text)

    def test_the_final_measure_of_a_run_reaches_the_hub_before_the_work_is_handed_in(self):
        import fake_agent
        t, alice, tid = self.t, self.alice, self.tid
        sent, send = [], alice.send

        def spy(kind, body, wait=None):
            sent.append((kind, json.loads(json.dumps(body, default=str))))
            return send(kind, body, wait)
        alice.send = spy

        def run(ws, task, **kw):                                # the program, as drive.run_task reads it
            s = stream.Stream("claude", kw["activity"], root=ws.root)
            fake_agent.act(task["prompt_file"][:-3] + ".json")
            s.feed(J(use("u1", "Edit", {"file_path": str(ws.root / "calc.py"), "old_string": "a",
                                        "new_string": "b"}), got("u1", "ok"),
                     {"type": "result", "subtype": "success", "session_id": "S1"}).encode())
            s.close()
            return drive.Done(f"{task['id']} ok")
        lines = []
        with unittest.mock.patch.object(drive, "run_task", run):
            alice.serve(parallel=1, out=lines.append, idle=0)
        self.assertIn(f"{tid} handed in", lines)
        kinds = [k for k, _ in sent]
        final = [i for i, (k, b) in enumerate(sent) if k == "beat" and b.get("task") == tid
                 and ((b.get("activity") or {}).get("measure") or {}).get("ended") is True]
        self.assertEqual(len(final), 1, sent)
        m = sent[final[0]][1]["activity"]["measure"]
        self.assertEqual((m["calls"], m["kinds"]["edit"], m["status"]), (1, 1, "success"))
        self.assertIsNotNone(m["first_edit_ms"])
        self.assertLess(final[0], kinds.index("submit"))        # said before the work was handed in
        kept = [e for e in t.events("agent_activity") if e["task"] == tid and e.get("measure", {}).get("ended")]
        self.assertEqual([e["measure"]["run"] for e in kept], [m["run"]])

    def test_a_plain_release_is_logged_and_does_not_count_once(self):
        self.alice.release(self.tid)
        (gone,) = self.t.events("lease_released")
        self.assertEqual((gone["task"], gone["node"], "why" in gone), (self.tid, "alice", False))
        self.assertEqual(self.t.board()["tasks"][self.tid].get("expiries", 0), 0)

    def test_a_session_cut_off_by_a_crash_is_carried_on_and_no_other(self):
        alice, task, tid = self.alice, self.task, self.tid
        ws = nodemod.Workspace(task["worktree"])
        sid = "2b6f0cc9-04a8-4b1e-9d8c-1f2e3a4b5c6d"
        dead = subprocess.Popen(["true"])
        dead.wait()
        base = {"lease": task["lease"], "harness": "claude", "state": "running", "session": sid, "pid": dead.pid,
                "start": 1}
        cases = [({}, sid), ({"fresh": True}, None), ({"lease": "other"}, None), ({"state": "ended"}, None),
                 ({"harness": "codex"}, None), ({"session": "--evil"}, None)]
        for change, want in cases:
            alice.sessions(tid, drop=True)
            alice.sessions(tid, **{**base, **change})
            self.assertEqual(alice.resumable(task, ws), want, change)
        # The agent the crashed node left at work is ended first: two agents in one session would undo each other.
        left = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: left.poll() is None and os.killpg(left.pid, signal.SIGKILL))
        alice.sessions(tid, **{**base, "pid": left.pid, "start": drive.proc_start(left.pid)})
        self.assertEqual(alice.resumable(task, ws), sid)
        self.assertEqual(left.wait(10), -signal.SIGKILL)
        alive = subprocess.Popen(["sleep", "60"], start_new_session=True)     # a process it cannot tell apart
        self.addCleanup(lambda: alive.poll() is None and os.killpg(alive.pid, signal.SIGKILL))
        alice.sessions(tid, **{**base, "pid": alive.pid, "start": None})
        self.assertIsNone(alice.resumable(task, ws))
        self.assertIsNone(alive.poll())                         # left alone
        ws.cfg["drive"]["resume"] = False
        alice.sessions(tid, **{**base, "pid": dead.pid})
        self.assertIsNone(alice.resumable(task, ws))
        # The node records each run's session as it starts, and that the run ended.
        ws.cfg["drive"]["resume"] = True
        seen = {}

        def run(ws, t, **kw):
            seen.update(kw)
            kw["started"](pid=dead.pid, start=None, session="S-new")
            return drive.Done(f"{t['id']} ok", session="S-new")
        with unittest.mock.patch.object(drive, "run_task", run):
            alice.headless(task)
        self.assertEqual(seen["resume"], sid)
        rec = alice.sessions()[tid]
        self.assertEqual((rec["session"], rec["state"], rec["fresh"]), ("S-new", "ended", False))
        alice.release(tid)                                      # a lease that is gone takes its session with it
        self.assertNotIn(tid, alice.sessions())

    def test_an_urgent_note_goes_to_a_streaming_program_and_the_hook_otherwise(self):
        t, alice, tid, a = self.t, self.alice, self.tid, self.a
        bob, alice.harness = t.nodes["bob"], drive.harness("claude")
        self.assertTrue(bob.message(a, "T9 changes the parser you use: rebase before you hand in", urgent=True)["ok"])
        self.assertTrue(bob.message(a, "fyi, docs are in docs/")["ok"])
        thread = messages.read(t.ws, a)
        self.assertEqual([m.get("urgent", False) for m in thread[-2:]], [True, False])
        self.assertTrue(t.events("message")[-2]["urgent"])
        seen = {}

        def run(ws, task, **kw):
            seen.update(kw)
            return drive.Done(f"{task['id']} ok")
        with unittest.mock.patch.object(drive, "run_task", run):
            alice.headless(self.task)
        steer = seen["steer"]
        self.assertIsInstance(steer, nodemod.Steer)
        steer.asked = 0                                         # not twenty seconds from now
        due = steer.due()
        self.assertEqual(len(due), 1)
        ids, text = due[0]
        self.assertEqual(ids, [thread[-2]["id"]])               # the urgent one only
        self.assertIn("rebase before you hand in", text)
        self.assertNotIn("docs are in", text)
        self.assertEqual(steer.due(), [])                       # asked again at once: not yet
        steer.delivered(ids)
        hook = lambda: self.hook(Path(self.task["worktree"]) / "calc.py")
        said = hook()
        self.assertIn("docs are in docs/", said)                # the queued one, after a tool call
        self.assertNotIn("rebase before", said)                 # the urgent one it already has
        # A program that cannot be given a note while it works gets no steer; the hook brings it the urgent one.
        alice.harness = drive.harness("codex")
        with unittest.mock.patch.object(drive, "run_task", run):
            alice.headless(self.task)
        self.assertIsNone(seen["steer"])
        self.assertTrue(bob.message(a, "stop: the spec changed", urgent=True)["ok"])
        (alice.var / f"hook.{tid}").unlink()
        self.assertIn("stop: the spec changed", hook())

    def hook(self, path):
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"file_path": str(path)}}))), \
                contextlib.redirect_stdout(out):
            cli.main(["hook"])
        said = out.getvalue()
        return json.loads(said)["hookSpecificOutput"]["additionalContext"] if said else ""


if __name__ == "__main__":
    unittest.main()
