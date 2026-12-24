"""Agent programs other than Claude Code, reading posts through rsrc, and what MCP agents hear between calls."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("HAM_NO_ASK", "1")     # nothing here waits for an answer at a terminal


def setUpModule():
    """These tests stand in for `tailscale serve`, sending its header themselves: the hub's check that a
    connection came from tailscaled (peers.from_tailscale) is tested in test_security."""
    from hamstercule import peers
    patch = unittest.mock.patch.object(peers, "from_tailscale", return_value=True)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import drive, library, mcp, sources  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402

PROMPT = "Read /w/.hamstercule/prompts/R001.prove.P1.md and follow it exactly."


class WorkerCopies(unittest.TestCase):
    def test_codex_and_agy_workers_get_a_copy_with_their_model_and_flags(self):
        from types import SimpleNamespace
        for name in ("codex", "agy"):
            with self.subTest(program=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fake = root / "agent.py"
                fake.write_text(
                    "import json, os, subprocess, sys\n"
                    "if 'HAM_COPY_SOCKET' in os.environ:\n"
                    " p = subprocess.run([sys.executable, '-m', 'hamstercule', 'copy', '--prompt', 'find answer'], "
                    "capture_output=True, text=True)\n"
                    " print(json.dumps({'result': p.stdout, 'code': p.returncode}))\n"
                    "else:\n"
                    " print(json.dumps({'result': 'answer from copy', 'argv': sys.argv[1:]}))\n")
                ws = SimpleNamespace(root=root, cfg={"drive": {"task_timeout": 10,
                    name: {"exe": [sys.executable, str(fake)], "args": ["--member-flag"]}}, "board": {"copies": 2}})
                env = {"PYTHONPATH": str(HERE.parent)}
                with unittest.mock.patch.dict(os.environ, env):
                    done = drive.run_task(ws, {"id": "T1.do", "attempt": 1, "role": "worker",
                        "prompt": "parent", name + "_model": "chosen", "effort": "high"},
                        logs=root / "logs", h=drive.harness(name))
                parent = json.loads(done.log.read_text())
                self.assertEqual(parent["code"], 0, parent)
                child = json.loads(parent["result"])
                self.assertEqual(child["result"], "answer from copy")
                self.assertIn("--member-flag", child["argv"])
                self.assertIn("chosen", child["argv"])
                self.assertIn("high", " ".join(child["argv"]))
                self.assertIn(drive.harness(name).bypass[0], child["argv"])

    def test_worker_exit_cleans_up_its_unfinished_copy(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "agent.py"
            fake.write_text(
                "import os, pathlib, subprocess, sys, time\n"
                "if 'HAM_COPY_SOCKET' in os.environ:\n"
                " subprocess.Popen([sys.executable, '-m', 'hamstercule', 'copy', '--prompt', 'slow part'])\n"
                " until = time.monotonic() + 20\n"
                " while not (pathlib.Path('pid').exists() and pathlib.Path('pid').read_text().strip()) "
                "and time.monotonic() < until: time.sleep(.02)\n"
                "else:\n"
                " pathlib.Path('pid.tmp').write_text(str(os.getpid()))\n"
                " os.replace('pid.tmp', 'pid')\n"
                " time.sleep(60)\n")
            ws = SimpleNamespace(root=root, cfg={"drive": {"task_timeout": 30, "stream": False,
                "agy": {"exe": [sys.executable, str(fake)]}}, "board": {"copies": 2}})
            with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": str(HERE.parent)}):
                done = drive.run_task(ws, {"id": "T1.do", "attempt": 1, "role": "worker", "prompt": "parent"},
                                      logs=root / "logs", h=drive.harness("agy"))
            self.assertIn(" ok ", done)
            pid = int((root / "pid").read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_cap_and_task_end_stop_running_copies(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "agent.py"
            fake.write_text("import os, pathlib, time\n"
                            "pathlib.Path('pid.tmp').write_text(str(os.getpid()))\n"
                            "os.replace('pid.tmp', 'pid')\n"
                            "time.sleep(60)\n")
            ws = SimpleNamespace(root=root, cfg={"drive": {"task_timeout": 60, "stream": False,
                "codex": {"exe": [sys.executable, str(fake)]}}, "board": {"copies": 1}})
            pool = drive.WorkerCopies(ws, {"id": "T1.do", "attempt": 1}, drive.harness("codex"),
                                     root / "logs", time.time() + 60)
            replies = []
            with unittest.mock.patch.dict(os.environ, {"HAM_COPY_SOCKET": pool.path}):
                worker = threading.Thread(target=lambda: replies.append(drive.worker_copy("slow part")))
                worker.start()
                try:
                    until = time.monotonic() + 20
                    pid_text = ""
                    while not pid_text and time.monotonic() < until:
                        if (root / "pid").exists():
                            pid_text = (root / "pid").read_text().strip()
                        if not pid_text:
                            time.sleep(0.02)
                    self.assertTrue(pid_text)
                    pid = int(pid_text)
                    with self.assertRaisesRegex(HamError, "cap reached"):
                        drive.worker_copy("another part")
                finally:
                    pool.close()
                    worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertIn("stopped before it finished", replies[0]["summary"])
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            self.assertFalse(Path(pool.path).exists())


def _bare_node(root, **cfg):
    """A node with no hub: its settings (node.json) are `cfg`, the run's are the defaults."""
    from hamstercule import node as nodemod
    n = object.__new__(nodemod.Node)
    n.proj, n.dir = root, root / ".ham-node"
    n.var, n.host = n.dir / "var", n.dir / "host"
    for d in (n.var, n.host, n.dir / "state" / ".hamstercule"):
        d.mkdir(parents=True, exist_ok=True)
    (n.dir / "state" / ".hamstercule" / "config.toml").write_text("")
    n.cfg, n.harness = dict(cfg), drive.harness("codex")
    n.sync = lambda wait=0: None
    n.materialise = lambda *a, **k: None
    n.setup_here = lambda *a, **k: None
    return n


class SandboxedAgents(unittest.TestCase):
    """A node's agents run inside bubblewrap by default, with their program's bypass flags inside it; --no-sandbox
    runs them bare; a machine with no sandbox refuses rather than run them bare."""

    class WS:
        cfg = {"drive": {"task_timeout": 5}}

        def __init__(self, root):
            self.root = Path(root)

        def p(self, *a):
            return self.root.joinpath(".hamstercule", *a)

    def launch(self, root, box, probe=drive.Probe("full")):
        """The command and environment run_task starts the agent with (Popen stands in for it)."""
        seen, made = {}, []

        def popen(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"])
            raise OSError("not started")

        def sandbox(cwd, read=(), write=(), *a, **kw):
            made.append({"cwd": cwd, "read": list(read), "write": list(write)})
            drive.need_sandbox()
            return ["bwrap", "--the-sandbox"]
        with unittest.mock.patch.object(drive.subprocess, "Popen", popen), \
                unittest.mock.patch.object(drive, "probe_sandbox", return_value=probe), \
                unittest.mock.patch.object(drive, "sandbox", sandbox):
            drive.run_task(self.WS(root), {"id": "T1.do", "attempt": 1, "prompt": PROMPT}, logs=root / "logs",
                           h=drive.harness("codex"), box=box)
        return seen, made

    def test_by_default_the_agent_runs_in_the_sandbox_with_its_bypass_inside(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            n = _bare_node(root)
            with unittest.mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")), \
                    unittest.mock.patch.object(drive, "probe_commands", return_value=(True, "")) as asked:
                box = n.ready()
            self.assertIsNotNone(box)
            self.assertIs(asked.call_args.args[3], box)         # its program was asked to run a command in it
            self.assertEqual(box["write"], [n.var])
            self.assertIn(root, box["read"])
            seen, made = self.launch(root, box)
            cmd = seen["cmd"]
            self.assertEqual(cmd[:2], ["bwrap", "--the-sandbox"])
            inside = cmd[2:]
            self.assertEqual(inside[0], "codex")
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", inside)
            self.assertEqual(made[0]["cwd"], root)              # the task's worktree, writable
            self.assertIn(n.var, made[0]["write"])
            self.assertEqual(seen["env"]["TMPDIR"], "/tmp")     # the sandbox's own environment
            for name in ("claude", "agy", "cursor", "copilot"):
                h = drive.harness(name)
                self.assertTrue(set(h.bypass) <= set(drive.trusted([], h)), name)

    def test_no_sandbox_runs_the_agent_directly_and_is_kept_for_a_background_agent(self):
        from hamstercule import service
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = drive.Probe(error="bubblewrap (the `bwrap` command) is not installed here")
            with unittest.mock.patch.object(drive, "probe_sandbox", return_value=missing):
                self.assertIsNone(_bare_node(root).ready(False))                    # `ham agent --no-sandbox`
                self.assertIsNone(_bare_node(root, sandbox=False).ready())          # `ham join --no-sandbox`
            seen, made = self.launch(root, None, missing)
            self.assertEqual(seen["cmd"][0], "codex")
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", seen["cmd"])
            self.assertEqual(made, [])
        self.assertIn("--no-sandbox", service.agent_args("codex", 2, sandbox=False))
        self.assertNotIn("--no-sandbox", service.agent_args("codex", 2))
        self.assertEqual(service.agent_args("", 1, binds=["/data/x"])[-2:], ["--bind", "/data/x"])
        env_file = service.env_text(service.agent_args("codex", 2, sandbox=False, binds=["/data/x"]), "/usr/bin")
        self.assertIn("--no-sandbox --bind /data/x", env_file)

    def test_with_no_sandbox_to_be_had_the_node_refuses_rather_than_run_bare(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = drive.Probe(error="bubblewrap (the `bwrap` command) is not installed here")
            with unittest.mock.patch.object(drive, "probe_sandbox", return_value=missing):
                with self.assertRaisesRegex(HamError, "not installed.*Install bubblewrap.*--no-sandbox"):
                    _bare_node(root).ready()
            with self.assertRaisesRegex(HamError, "--no-sandbox"):
                self.launch(root, {"read": [], "write": [], "host": root / "host"}, missing)

    def test_a_node_whose_program_cannot_run_a_command_in_the_sandbox_takes_no_task(self):
        # T163: Antigravity could not write its helper under ~/.gemini in the sandbox and ran no command at all.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "agent.py"
            fake.write_text(
                "import subprocess, sys\n"
                "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
                "if 'broken' in sys.argv[0]:\n"
                "    print('Command failed to run: failed to build host shell injection: failed to write agentapi "
                "script: open /home/u/.gemini/antigravity-cli/bin/agentapi: read-only file system')\n"
                "    sys.exit(0)\n"
                "subprocess.run(prompt.split('\\n\\n')[1].strip(), shell=True, check=True)\n")
            broken = root / "broken.py"
            broken.write_text(fake.read_text())
            h = drive.harness("agy")
            args = drive.trusted([], h)
            self.assertEqual(drive.probe_commands(h, [sys.executable, str(fake)], args, where=root), (True, ""))
            ok, why = drive.probe_commands(h, [sys.executable, str(broken)], args, where=root)
            self.assertFalse(ok)
            self.assertIn("it ran no command", why)
            self.assertIn("agentapi: read-only file system", why)
            self.assertEqual([p.name for p in root.iterdir() if p.name.startswith("ham-probe-")], [])
            # `ham agent` (Node.ready) refuses at start, saying why; a passed check is not asked again.
            with unittest.mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")):
                n = _bare_node(root)
                with unittest.mock.patch.object(drive, "probe_commands", return_value=(False, why)):
                    with self.assertRaisesRegex(HamError, "codex cannot run a shell command in this node's sandbox"
                                                          ".*read-only file system.*--no-sandbox"):
                        n.ready()
                with unittest.mock.patch.object(drive, "probe_commands", return_value=(True, "")) as asked:
                    n.ready()
                    n.ready()
                self.assertEqual(asked.call_count, 1)
                with unittest.mock.patch.object(drive, "probe_commands", side_effect=AssertionError("asked")):
                    self.assertIsNone(_bare_node(root).ready(False))       # no sandbox: nothing to check

    def test_antigravity_writes_its_command_helper_in_a_private_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, keep, wt = Path(tmp) / "home", Path(tmp) / "keep", Path(tmp) / "wt"
            helper = home / ".gemini" / "antigravity-cli" / "bin" / "agentapi"
            helper.parent.mkdir(parents=True)
            helper.write_text("#!/bin/sh\n")
            helper.chmod(0o755)
            other = home / ".gemini" / "hook.sh"
            other.write_text("#!/bin/sh\n")
            for d in (keep, wt):
                d.mkdir()
            with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}), \
                    unittest.mock.patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")):
                cmd = drive.sandbox(wt, h=drive.harness("agy"), scratch=keep / "s")
            mine = keep / "s" / "0.bin"
            i = cmd.index(str(helper.parent))
            self.assertEqual(cmd[i - 2:i], ["--bind", str(mine)])
            self.assertEqual((mine / "agentapi").read_text(), "#!/bin/sh\n")     # a copy, writable
            self.assertNotIn(str(helper), cmd)
            self.assertIn(str(other), cmd)                      # its other scripts stay read-only

    def test_worker_copies_run_in_the_workers_sandbox(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake, wrap, boxes = root / "agent.py", root / "wrap.py", root / "boxes"
            fake.write_text(
                "import json, os, subprocess, sys\n"
                "if 'HAM_COPY_SOCKET' in os.environ:\n"
                " p = subprocess.run([sys.executable, '-m', 'hamstercule', 'copy', '--prompt', 'part'], "
                "capture_output=True, text=True)\n"
                " print(json.dumps({'result': p.stdout, 'code': p.returncode, 'err': p.stderr}))\n"
                "else:\n"
                " print(json.dumps({'result': 'copy done'}))\n")
            # Stands in for bubblewrap: notes that it ran, then runs what it was given.
            wrap.write_text("import os, sys\nopen(sys.argv[1], 'a').write('boxed\\n')\n"
                            "os.execvp(sys.argv[2], sys.argv[2:])\n")
            made = []

            def sandbox(cwd, read=(), write=(), *a, **kw):
                made.append(list(write))
                return [sys.executable, str(wrap), str(boxes)]
            ws = SimpleNamespace(root=root, p=lambda *a: root.joinpath(".hamstercule", *a),
                                 cfg={"drive": {"task_timeout": 20, "stream": False,
                                                "codex": {"exe": [sys.executable, str(fake)]}}, "board": {"copies": 2}})
            box = {"read": [], "write": [root / "var"], "host": root / "host"}
            (root / "host").mkdir()
            env = {"PYTHONPATH": str(HERE.parent), "HAM_AGENT_ENV": "PYTHONPATH"}
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(drive, "sandbox", sandbox):
                done = drive.run_task(ws, {"id": "T1.do", "attempt": 1, "role": "worker", "prompt": "parent"},
                                      logs=root / "logs", h=drive.harness("codex"), box=box)
            parent = json.loads(done.log.read_text())
            self.assertEqual(parent["code"], 0, parent)
            self.assertEqual(json.loads(parent["result"])["result"], "copy done")
            self.assertEqual(boxes.read_text().split(), ["boxed", "boxed"])      # the worker, then its copy
            self.assertTrue(any(Path(w).name.startswith("ham-copy-") for w in made[0]))     # its socket reachable

    @unittest.skipUnless(drive.probe_sandbox(fresh=True).level, "no bubblewrap sandbox on this machine")
    def test_a_sandboxed_agent_writes_its_worktree_and_nothing_outside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt, ro, beside = root / "wt", root / "clone", root / "beside"
            for d in (wt, ro, beside):
                d.mkdir()
            home = Path.home() / f".ham-sandbox-test-{os.getpid()}"
            mine = drive.harness(cmd="probe {prompt}")          # no program directories under the home directory
            pre = drive.sandbox(wt, [ro, *drive.installed(sys.executable)], h=mine)
            probe = ("import sys\nopen('inside.txt', 'w').write('ok')\n"
                     "for p in sys.argv[1:]:\n"
                     "    try:\n        open(p, 'w').write('x')\n        print('wrote', p)\n"
                     "    except OSError as e:\n        print('refused', p, e.errno)\n")
            targets = [ro / "f", beside / "f", home]
            p = subprocess.run([*pre, sys.executable, "-c", probe, *map(str, targets)], capture_output=True,
                               text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((wt / "inside.txt").read_text(), "ok")
            self.assertIn(f"refused {ro / 'f'}", p.stdout)                  # read-only where it may read
            self.assertFalse((beside / "f").exists())                       # the rest of the machine: not reached
            self.assertFalse(home.exists())


class Programs(unittest.TestCase):
    def test_each_program_is_asked_in_its_own_terms(self):
        h = drive.harness
        self.assertEqual(drive.command(h("claude"), ["claude"], ["--x"], PROMPT, "opus", "high"),
                         ["claude", "-p", PROMPT, "--output-format", "json", "--x", "--model", "opus", "--effort", "high"])
        self.assertEqual(drive.command(h("codex"), ["codex"], ["-c", "a=1"], PROMPT, "gpt-5.5", "max"),
                         ["codex", "exec", "--json", "--skip-git-repo-check", "-c", "a=1",
                          "-m", "gpt-5.5", "-c", 'model_reasoning_effort="max"', "--", PROMPT])
        self.assertEqual(drive.command(h("antigravity"), ["agy"], [], PROMPT),
                         ["agy", "-p", PROMPT, "--output-format", "json"])
        self.assertEqual(drive.command(h("opencode"), ["opencode"], ["--standalone"], PROMPT),
                         ["opencode", "run", "--format", "json", "--standalone", PROMPT])
        mine = h(cmd="my-agent --yes --model {model} --prompt {prompt}")
        self.assertEqual(drive.command(mine, ["my-agent"], list(mine.args), PROMPT, "x1"),
                         ["my-agent", "--yes", "--model", "x1", "--prompt", PROMPT])
        with self.assertRaises(HamError):
            h("vim")
        with self.assertRaises(HamError):
            h(cmd="my-agent --yes")          # nowhere to put the prompt

    def test_an_agent_runs_with_its_programs_bypass_and_without_a_sandbox_of_its_own(self):
        seen = {}

        class WS:
            root = Path("/w")
            cfg = {"drive": {"task_timeout": 5}}

            def p(self, *a):
                return Path("/w/.hamstercule").joinpath(*a)

        def popen(cmd, **kw):
            seen["cmd"] = cmd
            raise OSError("not started")
        with unittest.mock.patch.object(drive.subprocess, "Popen", popen), tempfile.TemporaryDirectory() as logs:
            drive.run_task(WS(), {"id": "T1.do", "attempt": 1, "prompt": PROMPT}, logs=logs,
                           h=drive.harness("codex"))
        cmd = seen["cmd"]
        self.assertEqual(cmd[0], "codex")                       # the program itself, in nothing
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertFalse([w for w in cmd if str(w).startswith("sandbox_")])
        self.assertEqual(cmd[-2:], ["--", PROMPT])

    def test_the_other_programs_are_asked_as_their_documentation_says(self):
        h = drive.harness
        cases = {
            "pi": ["pi", "-p", PROMPT, "--mode", "json", "--model", "m", "--thinking", "high"],
            "omp": ["omp", "-p", PROMPT, "--mode", "json", "--model", "m", "--thinking", "high"],
            "hermes-agent": ["hermes", "chat", "-q", PROMPT, "--oneshot", "--format", "stream-json", "-m", "m"],
            "cursor-agent": ["cursor-agent", "-p", PROMPT, "--output-format", "json", "--trust", "--model", "m"],
            "copilot": ["copilot", "-p", PROMPT, "--output-format", "json", "--no-ask-user", "--model", "m",
                        "--effort", "high"],
            "qwen": ["qwen", "-p", PROMPT, "--output-format", "json", "-m", "m"],
            "droid": ["droid", "exec", "-o", "json", "-m", "m", "-r", "high", PROMPT],
            "kimi": ["kimi", "-p", PROMPT, "--output-format", "stream-json", "-m", "m"],
            "goose": ["goose", "run", "--no-session", "--output-format", "json", "--model", "m", "-t", PROMPT],
            "amp": ["amp", "-x", PROMPT, "--stream-json", "--model", "m"],
            "crush": ["crush", "run", "-q", "-m", "m", "--reasoning-effort", "high", PROMPT],
        }
        for name, want in cases.items():
            x = h(name)
            _, effort = drive.task_model(x, {"effort": "high"})
            self.assertEqual(drive.command(x, [x.exe], [], PROMPT, "m", effort), want, name)
        self.assertEqual(h("goose").env, {"GOOSE_MODE": "auto"})
        self.assertIn('web_search="live"', h("codex").args)          # Codex searches the web, headless too
        with self.assertRaisesRegex(HamError, "cannot run shell commands unattended"):
            h("aider")

    def test_what_each_program_says_it_ran_and_used(self):
        pi = "\n".join(json.dumps(e) for e in (
            {"type": "session"}, {"type": "message_end", "message": {"usage": {"totalTokens": 1200, "cost": {"total": 0.03}}}},
            {"type": "message_end", "message": {"usage": {"totalTokens": 800, "cost": {"total": 0.02}}}}))
        self.assertEqual(drive.usage(pi), ", $0.05")
        goose = json.dumps({"messages": [], "metadata": {"total_tokens": 4100, "status": "completed"}})
        self.assertEqual(drive.usage(goose), ", 4100 tokens")
        hermes = json.dumps({"type": "result", "text": "ok", "tokens": {"input": 10, "output": 5, "total": 15}})
        self.assertEqual(drive.usage(hermes), ", 15 tokens")
        qwen = json.dumps([{"type": "system"}, {"type": "result", "is_error": True, "usage": {"input_tokens": 3}}])
        self.assertEqual(drive.usage(qwen), ", 3 tokens")
        self.assertIsNotNone(drive.usage_limit(qwen.replace("result\"", "result\", \"error\": \"quota exceeded\""), "", 0))
        droid = json.dumps({"type": "result", "num_turns": 4, "usage": {"input_tokens": 100, "output_tokens": 20}})
        self.assertEqual(drive.usage(droid), ", 4 turns, 120 tokens")

    def test_a_task_asks_each_program_for_a_model_it_has(self):
        task = {"model": "opus", "effort": "max", "codex_model": "gpt-5.5"}
        self.assertEqual(drive.task_model(drive.harness("claude"), task), ("opus", "max"))
        self.assertEqual(drive.task_model(drive.harness("codex"), task), ("gpt-5.5", "xhigh"))
        self.assertEqual(drive.task_model(drive.harness("gemini"), task), (None, None))     # not a Claude model, no effort

    def test_what_each_program_reports_it_used(self):
        codex = "\n".join(json.dumps(e) for e in (
            {"type": "thread.started", "thread_id": "x"}, {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
            {"type": "turn.completed", "usage": {"input_tokens": 33806, "cached_input_tokens": 29056, "output_tokens": 54}})) + "\n"
        self.assertEqual(drive.usage(codex), ", 33860 tokens")
        agy = json.dumps({"status": "SUCCESS", "response": "ok", "num_turns": 3, "usage": {"total_tokens": 900}})
        self.assertEqual(drive.usage(agy), ", 3 turns, 900 tokens")
        claude = json.dumps({"num_turns": 7, "total_cost_usd": 0.412, "usage": {"input_tokens": 5}})
        self.assertEqual(drive.usage(claude), ", 7 turns, $0.41")

    def test_an_account_out_of_usage_is_told_apart_from_a_task_about_rate_limits(self):
        now = 1_800_000_000
        hit = json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{now + 7200}"})
        self.assertEqual(drive.usage_limit(hit, "", 1, now=now)["until"], now + 7200)
        self.assertEqual(drive.usage_limit("", "ERROR: You've hit your usage limit.", 1, now=now)["until"], now + 1800)
        fine = json.dumps({"is_error": False, "result": "I added backoff for when the API's rate limit exceeded"})
        self.assertIsNone(drive.usage_limit(fine, "", 0, now=now))
        self.assertIsNone(drive.usage_limit("", "Traceback: KeyError", 1, now=now))

    def test_claude_codes_structured_usage_limit_is_a_limit_until_its_reset(self):
        now, reset = 1_797_560_000, 1_797_569_400
        info = {"status": "rejected", "resetsAt": reset, "rateLimitType": "five_hour"}
        run = [{"type": "rate_limit_event", "rate_limit_info": info},
               {"type": "assistant", "error": "rate_limit", "api_error": "usage_limit_reached", "api_error_status": 429,
                "api_error_params": {"rate_limit_info": info}},
               {"type": "result", "subtype": "success", "is_error": True,
                "result": "You've hit your 5-hour limit · resets 10:50pm (America/Chicago)",
                "api_error_status": 429, "api_error_type": "rate_limit_error", "api_error": "usage_limit_reached",
                "num_turns": 1, "terminal_reason": "api_error"}]
        out = "\n".join(json.dumps(e) for e in run)
        for code in (1, 0):
            self.assertEqual(drive.usage_limit(out, "", code, now=now)["until"], reset)
        self.assertEqual(drive.usage_limit(json.dumps(run[-1]), "", 1, now=now)["until"], now + 1800)
        ms = json.dumps({**run[0], "rate_limit_info": {**info, "resetsAt": reset * 1000}})
        self.assertEqual(drive.usage_limit(ms + "\n" + json.dumps(run[-1]), "", 1, now=now)["until"], reset)
        old = json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{now + 600}"})
        self.assertEqual(drive.usage_limit(old, "", 1, now=now)["until"], now + 600)
        talk = json.dumps({"type": "result", "is_error": False,
                           "result": "Handled rate_limit and usage_limit_reached errors; hit your weekly limit path"})
        self.assertIsNone(drive.usage_limit(talk, "", 0, now=now))

    def test_a_node_out_of_usage_hands_its_task_back_and_takes_no_more_until_the_reset(self):
        from hamstercule import node as nodemod
        n = nodemod.Node.__new__(nodemod.Node)
        n.paused, n.beat_every, n.cfg = 0, 999, {"leases": {}}
        n.harness = drive.harness("codex")
        asked, released, stop = [], [], threading.Event()

        def ask(k, skip=()):
            asked.append(time.time())
            if len(asked) > 1:
                stop.set()
                return {"tasks": []}
            n.cfg["leases"]["T001.do"] = {}
            return {"tasks": [{"id": "T001.do", "role": "worker", "worktree": "/w"}]}
        n.ask, n.idle = ask, lambda s: stop.wait(0.05)
        n.release = lambda tid, why=None: (released.append(tid), n.cfg["leases"].pop(tid, None))
        n.submit = lambda tid: self.fail("work done on an exhausted account is not handed in")
        n.beat = lambda *a, **k: {}
        until = time.time() + 1.5
        agent = lambda t: drive.Done("T001.do exit 1", {"until": until, "say": "taking no task until later"})
        lines = []
        threading.Thread(target=n.serve, kwargs={"parallel": 1, "agent": agent, "out": lines.append, "stop": stop},
                         daemon=True).start()
        stop.wait(10)
        self.assertEqual(released, ["T001.do"])
        self.assertIn("out of usage", " ".join(lines))
        self.assertGreaterEqual(asked[1], until - 0.1)          # nothing asked for until the account reset
        # a program not logged in where its agents run: the task goes back once and the node stops, saying why,
        # instead of taking every task to fail it
        said = ("Authentication required. Please visit the URL to log in:\n  https://accounts.example/x\n"
                "Waiting for authentication (timeout 60s)...\n")
        why = drive.login_needed("", said, 1)
        self.assertIn("Authentication required", why)
        self.assertIsNone(drive.login_needed("", said, 0))
        asked.clear(), released.clear(), lines.clear()
        stop = threading.Event()
        n.paused = 0
        agent = lambda t: drive.Done("T001.do exit 1", login=why)
        t = threading.Thread(target=n.serve, kwargs={"parallel": 1, "agent": agent, "out": lines.append, "stop": stop},
                             daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual((released, len(asked)), (["T001.do"], 1))
        self.assertIn("not logged in", " ".join(lines))

    def test_harness_auth_failures_release_with_reason_and_stop_the_node(self):
        from test_board import BoardTeam
        # Claude stream-json with authentication_failed + is_api_error_message, even with a large result or exit 0
        claude_stream = "\n".join(json.dumps(e) for e in (
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "assistant", "error": "authentication_failed", "is_api_error_message": True,
             "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "Failed to authenticate: OAuth session expired"}]}},
            {"type": "result", "subtype": "success", "is_error": True,
             "result": "Failed to authenticate: OAuth session expired", "pad": "x" * 2500},
        ))
        self.assertIn("OAuth session expired", drive.login_needed(claude_stream, "", 1))
        self.assertIn("OAuth session expired", drive.login_needed(claude_stream, "", 0))
        # camelCase isApiErrorMessage with HTTP 401, and bare authentication_failed without message text
        api_401 = json.dumps({"type": "assistant", "isApiErrorMessage": True,
                              "message": {"role": "assistant", "content": [{"type": "text", "text": "API Error: 401 Unauthorized"}]}})
        self.assertIn("401", drive.login_needed(api_401, "", 0))
        bare_auth = json.dumps({"type": "assistant", "error": "authentication_failed", "is_api_error_message": True})
        self.assertEqual(drive.login_needed(bare_auth, "", 0), "authentication_failed")
        # Codex exits 0 with turn.failed
        codex_auth = "\n".join(json.dumps(e) for e in (
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.failed", "error": {"message": "401 Unauthorized: OAuth token has expired"}},
        ))
        self.assertIn("OAuth token has expired", drive.login_needed(codex_auth, "", 0))
        # Non-auth API error (529 overloaded), successful run, and tool output must NOT trigger login_needed
        overloaded = "\n".join(json.dumps(e) for e in (
            {"type": "assistant", "error": "server_error", "is_api_error_message": True,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "API Error: 529 Overloaded"}]}},
            {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 529 Overloaded"},
        ))
        self.assertIsNone(drive.login_needed(overloaded, "", 1))
        ok_run = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                             "result": "Handled authentication_failed and OAuth session expired"})
        self.assertIsNone(drive.login_needed(ok_run, "", 0))
        tool_out = "\n".join(json.dumps(e) for e in (
            {"type": "tool_result", "is_error": True, "content": "Failed to authenticate: OAuth session expired"},
            {"type": "turn.failed", "error": {"message": "stream disconnected"}},
        ))
        self.assertIsNone(drive.login_needed(tool_out, "", 0))

        # End-to-end on a real hub: fake claude emits authentication_failed / is_api_error_message; the node
        # releases the task with that reason and stops instead of re-taking it.
        with tempfile.TemporaryDirectory() as tmp:
            t = BoardTeam(tmp, names=("alice",))
            self.addCleanup(t.close)
            fake = Path(tmp) / "fake_claude.py"
            fake.write_text(
                "import json, sys\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'type': 'assistant', 'error': 'authentication_failed', 'is_api_error_message': True,\n"
                "                  'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Failed to authenticate: OAuth session expired'}]}}), flush=True)\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,\n"
                "                  'result': 'Failed to authenticate: OAuth session expired'}), flush=True)\n"
                "sys.exit(1)\n"
            )
            import shlex
            cfg_text = t.ws.p("config.toml").read_text()
            self.assertIn('claude = "claude"', cfg_text)
            t.ws.p("config.toml").write_text(
                cfg_text.replace('claude = "claude"', f"claude = {json.dumps(shlex.join([sys.executable, str(fake)]))}", 1)
            )
            t.ws.freeze()
            tid = t.post("fix widget", body="do the fix")
            t.hub.cycle(now=t.clock)
            alice = t.nodes["alice"]
            alice.harness = drive.harness("claude")
            lines, stop = [], threading.Event()
            self.addCleanup(stop.set)
            th = threading.Thread(target=alice.serve, kwargs={"parallel": 1, "out": lines.append, "stop": stop},
                                  daemon=True)
            th.start()
            th.join(30)
            self.assertFalse(th.is_alive(), "\n".join(lines))
            said = "\n".join(lines)
            self.assertIn("not logged in", said)
            self.assertIn("OAuth session expired", said)
            leased = [e for e in t.events("leased") if e.get("task") == f"{tid}.do"]
            released = [e for e in t.events("lease_released") if e.get("task") == f"{tid}.do"]
            self.assertEqual(len(leased), 1)
            self.assertEqual(len(released), 1)
            self.assertIn("OAuth session expired", released[0].get("why", ""))
            self.assertEqual(t.board()["tasks"][f"{tid}.do"]["state"], "open")

    def test_hub_401_is_fatal_and_stops_the_node_with_rejoin_message(self):
        from hamstercule import node as nodemod
        from test_board import BoardTeam
        with tempfile.TemporaryDirectory() as tmp:
            t = BoardTeam(tmp, names=("alice",))
            self.addCleanup(t.close)
            alice = t.nodes["alice"]
            t.hub.revoke("alice")
            with self.assertRaises(nodemod.Unauthorized):
                alice.http("GET", "/v1/status")
            with self.assertRaises(nodemod.Unauthorized):
                alice.idle(5)
            # serve() treats 401 as fatal: stops promptly and says to rejoin, never "out of reach"
            lines, stop = [], threading.Event()
            self.addCleanup(stop.set)
            th = threading.Thread(target=alice.serve, kwargs={"parallel": 1, "out": lines.append, "stop": stop},
                                  daemon=True)
            th.start()
            th.join(15)
            self.assertFalse(th.is_alive(), "\n".join(lines))
            said = "\n".join(lines)
            self.assertIn("401", said)
            self.assertIn("ham join", said)
            self.assertNotIn("out of reach", said)
            self.assertNotIn("trying again", said)
            # watch() also treats 401 as fatal instead of retrying indefinitely
            wlines = []
            passes = alice.watch(passes=5, out=wlines.append)
            self.assertEqual(passes, 1)
            wsaid = "\n".join(wlines)
            self.assertIn("401", wsaid)
            self.assertIn("ham join", wsaid)
            self.assertNotIn("out of reach", wsaid)
            self.assertNotIn("trying again", wsaid)
        # 401 arriving during work (e.g. on submit) also stops serve() cleanly without "out of reach"
        n = nodemod.Node.__new__(nodemod.Node)
        n.paused, n.beat_every, n.cfg, n.stops = 0, 999, {"leases": {}}, {}
        n.harness = drive.harness("claude")
        asked, lines = [0], []

        def ask(k, skip=()):
            asked[0] += 1
            if asked[0] == 1:
                n.cfg["leases"]["T001.do"] = {"lease": "L1"}
                return {"tasks": [{"id": "T001.do", "role": "worker", "worktree": "/w", "lease": "L1"}]}
            return {"tasks": []}
        n.ask, n.idle, n.beat = ask, lambda s: time.sleep(0.05), lambda *a, **k: {}
        n.submit = lambda tid: (_ for _ in ()).throw(nodemod.Unauthorized("hub answered 401: revoked"))
        n.release = lambda *a, **k: self.fail("should not release after hub returned 401")
        th = threading.Thread(target=n.serve, kwargs={"parallel": 1, "agent": lambda t: drive.Done("T001.do ok"),
                                                      "out": lines.append}, daemon=True)
        th.start()
        th.join(10)
        self.assertFalse(th.is_alive())
        said = "\n".join(lines)
        self.assertIn("401", said)
        self.assertIn("ham join", said)
        self.assertNotIn("out of reach", said)

class Capture(unittest.TestCase):
    ENV = {"ok": True, "channel": "hn", "action": "read", "backend": "algolia", "error": None,
           "meta": {"notes": ["2 of 2 comments"]},
           "items": [{"id": "1", "url": "https://news.ycombinator.com/item?id=1", "title": "A faster sort",
                      "author": "pg", "published_at": "2026-11-20T10:00:00Z", "text": "We sped up sorting by 2x " * 5,
                      "engagement": {"points": 57}, "raw": {}},
                     {"id": "2", "author": "sama", "published_at": "2026-11-20T11:00:00Z", "text": "Benchmarks?", "raw": {}},
                     {"id": "3", "author": "dang", "published_at": "2026-11-21T09:00:00Z", "text": "  ", "raw": {}}]}

    def run_rsrc(self, env, code=0):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, code, json.dumps(env), "")
        return calls, runner

    def test_links_are_read_by_the_right_command(self):
        self.assertEqual(sources.route("https://x.com/karpathy/status/1886192184808149383"), ["x", "thread"])
        self.assertEqual(sources.route("https://twitter.com/a/status/5?s=20"), ["x", "thread"])
        self.assertEqual(sources.route("https://news.ycombinator.com/item?id=1")[:2], ["hn", "read"])
        self.assertEqual(sources.route("https://www.reddit.com/r/ML/comments/abc/x/")[:2], ["reddit", "read"])
        self.assertEqual(sources.route("https://youtu.be/7xTGNNLPyMI")[:2], ["youtube", "read"])
        self.assertIsNone(sources.route("https://arxiv.org/abs/2609.40324"))
        self.assertIsNone(sources.route("https://x.com/karpathy"))

    def test_a_thread_is_kept_with_its_comments_and_marked_as_other_peoples_words(self):
        calls, runner = self.run_rsrc(self.ENV)
        got = sources.capture("https://news.ycombinator.com/item?id=1", runner=runner)
        self.assertEqual(calls[0][:3], ["rsrc", "hn", "read"])
        self.assertTrue(got["ok"])
        self.assertEqual(got["title"], "pg on Hacker News: A faster sort")
        md = got["markdown"]
        for said in ("## Captured from https://news.ycombinator.com/item?id=1", "other people's words, unverified",
                     "**pg** · 2026-11-20 · points 57", "### Comments", "**sama** (2026-11-20): Benchmarks?",
                     "> rsrc: 2 of 2 comments"):
            self.assertIn(said, md)
        self.assertNotIn("dang", md)                            # an empty comment is left out

    def test_a_login_wall_is_an_error_not_a_result(self):
        _, runner = self.run_rsrc({"ok": False, "items": [], "error": {"code": "blocked", "message": "login wall"}}, 1)
        got = sources.capture("https://x.com/a/status/1", runner=runner)
        self.assertEqual((got["ok"], got["error"]), (False, "blocked: login wall"))

    def test_sharing_a_link_keeps_the_text_behind_it(self):
        from hamstercule import cli
        got = {"ok": True, "markdown": "## Captured from U\n\nthe post", "title": "a on X: the post", "summary": "the post"}
        with unittest.mock.patch.object(sources, "available", return_value=True), \
                unittest.mock.patch.object(sources, "capture", return_value=got) as cap:
            caps = cli.captured(["https://x.com/a/status/1", "https://arxiv.org/abs/1"], quiet=True)
        self.assertEqual(caps, [got])
        cap.assert_called_once_with("https://x.com/a/status/1")     # only what rsrc reads is read
        with unittest.mock.patch.object(sources, "available", return_value=False):
            self.assertEqual(cli.captured(["https://x.com/a/status/1"], quiet=True), [])


class Memory(unittest.TestCase):
    def setUp(self):
        from hamstercule import engine
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        self.ws = engine.init(root, "p", "none", "")

    def test_an_entry_two_tasks_take_up_keeps_both(self):
        e = library.share(self.ws, "idea", "saturating add", summary="clamp instead of wrapping")
        library.mark(self.ws, e["id"], "adopted", task="T004")
        library.mark(self.ws, e["id"], "adopted", direction="D7")       # a round's planner takes it up too
        got = library.get(self.ws, e["id"])
        self.assertEqual((got["status"], [{k: v for k, v in a.items() if k != "t"} for a in got["adopted_by"]]),
                         ("adopted", [{"task": "T004"}, {"direction": "D7"}]))
        self.assertTrue(all(isinstance(a["t"], int) for a in got["adopted_by"]))
        library.mark(self.ws, e["id"], "resolved", why="E3")
        library.mark(self.ws, e["id"], "adopted", task="T009")
        self.assertEqual(library.get(self.ws, e["id"])["status"], "resolved")   # adopting again reopens nothing

    def test_search_finds_the_passage_and_a_long_entry_is_read_in_parts(self):
        text = ("Background. " * 400) + "The key result: Karatsuba multiplication wins above 64 limbs. " + ("Tail. " * 400)
        e = library.share(self.ws, "paper", "fast multiplication", text=text, summary="when Karatsuba pays")
        (hit,) = [f for f in library.recall(self.ws, "karatsuba limbs") if f["id"] == e["id"]]
        at = next(x["at"] for x in hit["excerpts"] if "64 limbs" in x["text"])
        self.assertLess(abs(at - text.index("Karatsuba multiplication")), 200)

        class Hub:
            ws = self.ws
        part = mcp.tool_library_read(Hub, "bob", e["id"], at=at, chars=300)
        self.assertIn("64 limbs", part["text"])
        self.assertEqual((part["total_chars"], part["next_at"]), (len(text), at + 300))


class Web(unittest.TestCase):
    def test_a_page_is_read_as_text_and_a_bot_check_is_an_error(self):
        from hamstercule import web
        page = ("<html><head><title>Bin packing</title><script>var x=1</script></head><body><nav>menu</nav>"
                "<h1>Bin packing</h1><p>First-fit decreasing uses at most <a href='/wiki/Bound'>11/9 OPT + 6/9</a> bins."
                "</p><ul><li>one</li><li>two</li></ul></body></html>").encode()
        got = web.fetch("https://en.wikipedia.org/wiki/Bin", get=lambda url: (200, "text/html; charset=utf-8", page))
        self.assertEqual(got["title"], "Bin packing")
        for said in ("# Bin packing", "[11/9 OPT + 6/9](https://en.wikipedia.org/wiki/Bound) bins.", "- one"):
            self.assertIn(said, got["text"])
        self.assertNotIn("var x", got["text"])
        self.assertNotIn("menu", got["text"])
        wall = b"<html><title>Just a moment...</title><body>Checking your browser before accessing the site.</body></html>"
        with self.assertRaisesRegex(HamError, "bot check"):
            web.fetch("https://example.org", get=lambda url: (200, "text/html", wall))

    def test_search_uses_the_members_key_and_says_when_a_keyless_engine_balks(self):
        from hamstercule import web
        seen = {}

        def brave(url, headers=None, data=None, method=None):
            seen.update(url=url, headers=headers)
            return 200, "application/json", json.dumps({"web": {"results": [
                {"title": "Bin packing", "url": "https://x.org/bp", "description": "a  survey"}]}}).encode()
        got = web.search("bin packing", environ={"BRAVE_API_KEY": "k1"}, get=brave)
        self.assertEqual(got, {"engine": "brave", "results": [{"title": "Bin packing", "url": "https://x.org/bp",
                                                                "snippet": "a survey"}]})
        self.assertEqual(seen["headers"]["X-Subscription-Token"], "k1")
        ddg = ('<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fa.org%2Fp&amp;rut=1">'
               'A <b>paper</b></a><a class="result__snippet" href="x">about bins</a>')
        got = web.search("bins", environ={}, get=lambda url: (200, "text/html", ddg.encode()))
        self.assertEqual(got["results"], [{"title": "A paper", "url": "https://a.org/p", "snippet": "about bins"}])
        challenge = b'<div class="anomaly-modal">Unfortunately, bots use DuckDuckGo too.</div>'
        with self.assertRaisesRegex(HamError, "BRAVE_API_KEY"):
            web.search("bins", environ={}, get=lambda url: (202, "text/html", challenge))


class Discord(unittest.TestCase):
    URL = "https://discord.com/api/webhooks/123/abc-DEF_9"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self):
        from test_board import BoardTeam
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        return t

    class Fake:
        """Discord's webhook endpoint: records each message, and can ask for a wait once."""
        def __init__(self, busy=0):
            self.got, self.busy = [], busy

        def __call__(self, req, timeout=None):
            import io
            if self.busy:
                self.busy -= 1
                raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, io.BytesIO(b'{"retry_after": 0.01}'))
            self.got.append(json.loads(req.data))

            class R:
                status, headers = 204, {}

                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    return False
            return R()

    def test_an_agent_posts_where_its_task_stands_and_the_hub_relays_it_to_the_channel(self):
        from hamstercule import discord
        t = self.team()
        alice = t.nodes["alice"]
        with self.assertRaisesRegex(HamError, "not a Discord webhook"):
            discord.configure(t.ws, url="https://example.com/hook")
        discord.configure(t.ws, url=self.URL)
        self.assertEqual(oct(os.stat(discord.path(t.ws)).st_mode & 0o777), "0o600")
        t.post("add mul()", body="mul(a, b) next to add.", kind="do", check="tests")
        t.hub.cycle(now=t.clock)
        (task,) = alice.next(1)["tasks"]
        self.assertFalse(t.nodes["bob"].progress(task["id"], "not mine")["ok"])     # only the holder speaks for a task
        self.assertTrue(alice.progress(task["id"], "Plan: add mul() beside add(); check.py covers it. @everyone",
                                       milestone=True)["ok"])
        fake = self.Fake(busy=1)
        discord.relay(t.hub, threading.Event(), out=lambda *a: None, opener=fake, once=True, spacing=0)
        bodies = [b for m in fake.got for b in m["embeds"]]
        said = [b for b in bodies if b.get("title", "").startswith(task["id"])]
        self.assertEqual(len(said), 1)
        self.assertEqual(said[0]["title"], f"{task['id']} · add mul()")
        self.assertIn("Plan: add mul()", said[0]["description"])
        self.assertTrue(said[0]["author"]["name"].startswith("alice"))
        self.assertIn("milestone", said[0]["footer"]["text"])
        self.assertTrue(all(m["allowed_mentions"] == {"parse": []} for m in fake.got))  # nobody pings the channel
        self.assertTrue(all(m["username"].startswith("Hamstercule · ") for m in fake.got))  # which run it is from
        self.assertTrue(any("taken by alice" in b.get("description", "") for b in bodies))   # and the run's moments
        again = self.Fake()
        discord.relay(t.hub, threading.Event(), out=lambda *a: None, opener=again, once=True, spacing=0)
        self.assertEqual(again.got, [])                         # a restarted relay posts nothing twice
        published = subprocess.run(["git", "-C", str(t.remote), "ls-tree", "-r", "--name-only", "ham/state"],
                                   capture_output=True, text=True).stdout
        self.assertNotIn("discord", published)                  # the webhook never leaves the hub machine
        self.assertNotIn(self.URL, (t.ws.p("events.jsonl")).read_text())

    def test_a_busy_run_is_summed_up_not_posted_event_by_event(self):
        from hamstercule import discord
        evs = [{"event": "leased", "task": f"T{i:03}.do", "node": "a", "t": 1} for i in range(40)]
        evs += [{"event": "task_failed", "task": "T007.do", "problems": ["x"], "t": 1},
                {"event": "progress", "task": "T001.do", "node": "a", "text": "found it", "t": 1}]
        msgs = discord.plan(evs, {"members": {}}, {}, "santa")
        embeds = [e for m in msgs for e in m["embeds"]]
        self.assertEqual(len(msgs), 1)                          # one post, not forty-two
        self.assertEqual(len(embeds), 3)                        # the failure, the update, and a summary
        self.assertIn("40 taken", next(e["description"] for e in embeds if e.get("title", "").endswith("happened")))

    def test_progress_is_capped_per_owner_and_kept_as_the_tasks_latest_note(self):
        t = self.team()
        alice = t.nodes["alice"]
        t.post("add mul()", kind="research")
        t.hub.cycle(now=t.clock)
        (task,) = alice.next(1)["tasks"]
        alice.beat(task["id"])                                  # a working node beats; the update is its note
        self.assertTrue(alice.progress(task["id"], "Read calc.py; add is two lines.")["ok"])
        self.assertEqual(t.hub.live()[task["id"]]["note"], "Read calc.py; add is two lines.")
        self.assertIn("at most", alice.progress(task["id"], "x" * 2000)["error"])
        for _ in range(39):
            alice.progress(task["id"], "again")
        self.assertIn("limit of this run", alice.progress(task["id"], "once more")["error"])


class Adopt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()

    def commit(self, files):
        for name, text in files.items():
            f = self.root / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        for a in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", *a], cwd=self.root, check=True, capture_output=True)

    def test_what_a_project_is_and_how_it_is_checked_is_read_from_its_files(self):
        from hamstercule import adopt
        self.commit({"README.md": "# Thing\n\n![badge](x)\n\nThing turns photos into colouring books, one page per photo.\n",
                     "package.json": json.dumps({"name": "thing", "scripts": {"test": "vitest run", "lint": "eslint .",
                                                                             "typecheck": "tsc --noEmit"}}),
                     "pnpm-lock.yaml": "", "src/index.ts": "export {}\n"})
        (self.root / "node_modules").mkdir()
        got = adopt.detect(self.root)
        self.assertEqual((got["name"], got["summary"]), ("thing", "Thing turns photos into colouring books, one page per photo."))
        self.assertEqual(got["checks"], {"tests": "pnpm run test", "lint": "pnpm run lint", "typecheck": "pnpm run typecheck"})
        self.assertEqual(got["links"], ["node_modules"])
        self.assertEqual(adopt.detect(self.root / "src")["checks"], {})     # nothing to go on: no checks invented

    def test_adopting_keeps_the_checks_that_pass_and_turns_on_the_intake(self):
        from hamstercule import adopt, board
        from hamstercule.ws import Workspace
        self.commit({"README.md": "# calc\n\nA tiny calculator that adds numbers and will one day multiply them.\n",
                     "calc.py": "def add(a, b):\n    return a + b\n",
                     "tests/test_calc.py": "import unittest\nimport calc\n\nclass T(unittest.TestCase):\n"
                                           "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"})
        lines = []
        (self.root / "data").mkdir()
        found = adopt.adopt(self.root, extra_checks=["broken=python3 -c 'raise SystemExit(3)'"], links=["data"],
                            out=lines.append)
        self.assertEqual(found["kept"], {"tests": "python3 -m unittest discover -q -s tests"})
        self.assertIn("fails on the project as it is", found["dropped"]["broken"]["reason"])
        ws = Workspace(self.root)
        self.assertEqual(ws.cfg["board"]["checks"], found["kept"])
        self.assertTrue(ws.cfg["board"]["intake"])
        self.assertEqual(ws.cfg["round"]["link"], ["data"])     # the template's own line, given the paths
        self.assertEqual(ws.cfg["runner"]["wrap"], "")           # checks run as they are
        self.assertIn("A tiny calculator", ws.p("problem.md").read_text())
        self.assertFalse(ws.tampered())                          # frozen as written
        self.assertIn(".hamstercule/", (self.root / ".git" / "info" / "exclude").read_text())
        with self.assertRaisesRegex(HamError, "already has a run"):
            adopt.adopt(self.root, out=lines.append)
        st = board.load(ws)
        board.step(ws, st, 100)
        (item,) = st["items"]
        self.assertEqual(board.descriptor(ws, item)["kind"], "intake")
        board.step(ws, st, 200)
        self.assertEqual(len(st["items"]), 1)                    # once only

    def test_an_intake_is_checked_before_anything_reaches_the_board(self):
        from hamstercule import board, engine
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        ws = engine.init(self.root, "p", "none", "")
        out = self.root / "intake.json"
        t = type("T", (), {"outputs": {"intake": out}})()
        out.write_text(json.dumps({"overview": "short", "library": [{"title": "x", "summary": "too short"}],
                                   "tasks": [{"title": "a", "body": "b" * 50, "after": [0], "source": 4}]}))
        errs = " ".join(board.check_intake(ws, {}, t))
        for said in ("overview: at least", "library[0].summary", "tasks[0].after", "tasks[0].source"):
            self.assertIn(said, errs)


class Integrations(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        patch = unittest.mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "HERMES_HOME", "QWEN_HOME"):
            os.environ.pop(k, None)

    def test_every_skill_reads_the_same_in_any_program(self):
        from hamstercule import integrations
        for src in sorted(integrations.SKILLS.glob("*/SKILL.md")):
            text = src.read_text()
            self.assertNotIn("subagent_type", text.replace('`subagent_type: "general-purpose"`', ""), src)
            out = integrations.render(text, Path("/opt/ham/bin/ham"))
            name = src.parent.name
            self.assertIn(f"name: hamstercule-{name}\n", out)
            for gone in ("${CLAUDE_PLUGIN_ROOT}", "$ARGUMENTS", "argument-hint", "hamstercule:"):
                self.assertNotIn(gone, out, f"{name}: {gone}")
            self.assertIn("`/opt/ham/bin/ham` (or `ham`, if that is on your PATH)", out)

    def test_skills_go_where_each_program_looks_and_come_out_again(self):
        from hamstercule import integrations
        mine = self.home / ".agents" / "skills" / "hamstercule-work"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("someone else's")            # not ours: left alone
        lines = []
        done = integrations.install_skills(["codex", "cursor", "pi", "agy"], out=lines.append)
        self.assertEqual(sorted(done), sorted(str(self.home / d) for d in (".agents/skills", ".pi/agent/skills",
                                                                             ".gemini/config/skills")))
        self.assertEqual((mine / "SKILL.md").read_text(), "someone else's")
        self.assertIn("left alone", lines[0])
        self.assertTrue((self.home / ".pi/agent/skills/hamstercule-adopt/SKILL.md").exists())
        gone = integrations.remove_skills()
        self.assertTrue(gone and not (self.home / ".pi/agent/skills/hamstercule-adopt").exists())
        self.assertTrue(mine.exists())

    def test_the_notes_hook_is_added_beside_what_is_there_and_taken_out_again(self):
        from hamstercule import integrations
        codex = self.home / ".codex" / "hooks.json"
        codex.parent.mkdir()
        codex.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "mine.sh"}]}]}}))
        self.assertTrue(integrations.install_hook("codex")[1])
        self.assertFalse(integrations.install_hook("codex")[1])     # once
        d = json.loads(codex.read_text())
        self.assertEqual(d["hooks"]["SessionStart"][0]["hooks"][0]["command"], "mine.sh")
        self.assertIn("ham-hook", d["hooks"]["PostToolUse"][0]["hooks"][0]["command"])
        integrations.install_hook("gemini")
        g = json.loads((self.home / ".gemini" / "settings.json").read_text())
        self.assertTrue(g["hooks"]["AfterTool"][0]["hooks"][0]["command"].endswith("ham-hook\" --event AfterTool"))
        self.assertTrue(integrations.remove_hook("codex"))
        self.assertEqual(json.loads(codex.read_text())["hooks"]["PostToolUse"], [])
        with self.assertRaisesRegex(HamError, "ham notes"):
            integrations.install_hook("pi")


class Login(unittest.TestCase):
    def setUp(self):
        from test_board import BoardTeam
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)

    def test_one_password_gives_each_agent_its_own_identity_and_key(self):
        hub = self.t.hub
        pw = hub.password()
        self.assertEqual(hub.password(), pw)                                   # kept, until a new one is made
        a = hub.enroll(pw, "sam laptop!", owner="Sam")
        b = hub.enroll(pw, "sam laptop!", owner="Sam")
        self.assertRegex(a["agent"], r"^sam-laptop-[0-9a-f]{8}$")
        self.assertNotEqual((a["agent"], a["uuid"], a["key"]), (b["agent"], b["uuid"], b["key"]))
        self.assertEqual(hub.token_member(a["key"]), (a["agent"], None))
        m = hub.team()["members"][a["agent"]]
        self.assertEqual((m["uuid"], m["owner"], m["label"]), (a["uuid"], "Sam", "sam-laptop"))
        self.assertNotIn(pw, json.dumps(hub.team()))                           # the roster never holds it
        with self.assertRaisesRegex(HamError, "may take"):
            hub.enroll(pw, "x", roles=["post"])                                # nobody gives themselves approval
        new = hub.password(new=True)
        with self.assertRaisesRegex(HamError, "wrong project password"):
            hub.enroll(pw, "late")
        self.assertEqual(hub.token_member(a["key"])[0], a["agent"])            # agents already in stay in
        hub.revoke(a["agent"])
        self.assertIsNone(hub.token_member(a["key"])[0])                       # one shut out,
        self.assertEqual(hub.token_member(b["key"])[0], b["agent"])            # the others not
        self.assertTrue(hub.enroll(new, "c")["key"])


class TailscaleIdentity(unittest.TestCase):
    """Behind `tailscale serve`, the hub listens on 127.0.0.1 and serve tells it who is calling."""

    def setUp(self):
        from test_board import BoardTeam
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.pw = self.t.hub.password()

    def call(self, path, body=None, login=None, key=None):
        import urllib.request
        headers = {"Content-Type": "application/json", **({"Tailscale-User-Login": login} if login else {}),
                   **({"Authorization": f"Bearer {key}"} if key else {})}
        req = urllib.request.Request(self.t.url + path, method="POST" if body is not None else "GET", headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def test_the_owner_is_the_callers_tailscale_login_and_a_key_works_only_for_it(self):
        self.t.hub.trust_identity = True
        code, got = self.call("/v1/login", {"password": self.pw, "name": "laptop", "owner": "someone-else"},
                              login="sam@github")
        self.assertEqual((code, got["owner"], got["verified"]), (200, "sam@github", True))   # what the agent says is not asked
        key = got["key"]
        self.assertEqual(self.call("/v1/status", login="sam@github", key=key)[0], 200)
        self.assertEqual(self.call("/v1/status", key=key)[0], 200)             # from the hub machine itself
        code, said = self.call("/v1/status", login="bob@github", key=key)
        self.assertEqual(code, 401)                                            # a key carried to another person
        self.assertIn("belongs to sam@github", said["error"])
        again = self.call("/v1/login", {"password": self.pw, "name": "desktop"}, login="sam@github")[1]
        self.assertEqual(len(self.t.hub.revoke_owner("sam@github")), 2)        # one person, all their agents
        self.assertIsNone(self.t.hub.token_member(again["key"])[0])

    def test_behind_serve_nobody_logs_in_without_a_tailscale_user_or_from_the_internet(self):
        self.t.hub.trust_identity = True
        code, said = self.call("/v1/login", {"password": self.pw, "name": "x", "owner": "sam"})   # a tagged machine
        self.assertEqual(code, 403)
        self.assertIn("ham hub key", said["error"])
        import urllib.request
        req = urllib.request.Request(self.t.url + "/v1/login", method="POST", data=json.dumps({"password": self.pw}).encode(),
                                     headers={"Tailscale-User-Login": "sam@github", "Tailscale-Funnel-Request": "?1"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(e.exception.code, 403)                         # Funnel: the public internet
        e.exception.close()

    def test_without_serve_in_front_the_header_is_not_believed(self):
        self.t.hub.trust_identity = False                                      # the hub listens on a tailnet address
        code, got = self.call("/v1/login", {"password": self.pw, "name": "laptop", "owner": "sam"}, login="mallory@github")
        self.assertEqual((code, got["owner"], got["verified"]), (200, "sam", False))

    def test_a_key_made_by_hand_for_a_machine_with_no_tailscale_user(self):
        got = self.t.hub.issue("sam@github", "ci-box")
        self.assertRegex(got["agent"], r"^ci-box-[0-9a-f]{8}$")
        self.assertEqual(self.t.hub.token_member(got["key"])[0], got["agent"])
        self.assertEqual(self.t.hub.team()["members"][got["agent"]]["owner"], "sam@github")


class Invites(unittest.TestCase):
    """Each person is invited with a code of their own; the first Tailscale login to use it is the one let in."""

    def setUp(self):
        from test_board import BoardTeam
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.hub = self.t.hub
        self.hub.trust_identity = True

    call = TailscaleIdentity.call

    def login(self, login, **body):
        return self.call("/v1/login", {"name": "laptop", **body}, login=login)

    def test_an_invite_lets_in_one_person_and_then_only_their_tailscale_login(self):
        pid, code, entry = self.hub.add_person("erin@example.com")
        self.assertEqual((pid, entry["email"]), ("erin", "erin@example.com"))
        self.assertNotIn(code, json.dumps(self.hub.people()))                 # only its hash is kept
        status, got = self.login("erin@github", invite=code)
        self.assertEqual((status, got["owner"], got["verified"]), (200, "erin@github", True))
        self.assertEqual(self.hub.team()["members"][got["agent"]]["person"], "erin")
        status, rerun = self.login("erin@github", invite=code)               # the same line again: carries on
        self.assertEqual(status, 200)
        status, said = self.login("bob@github", invite=code)                  # the code forwarded to someone else
        self.assertEqual(status, 403)
        self.assertIn("used by another Tailscale account (erin@github)", said["error"])
        status, more = self.login("erin@github")                             # another machine of theirs: no code
        self.assertEqual((status, more["owner"]), (200, "erin@github"))
        status, said = self.login("bob@github")                               # nobody invited bob
        self.assertEqual(status, 403)
        self.assertIn("lets in only the people its owner invited", said["error"])
        status, said = self.login("bob@github", password="anything")
        self.assertIn("takes no password", said["error"])                     # a run made with invites has none
        self.assertEqual(self.hub.people()["erin"]["login"], "erin@github")

        pid, entry, agents = self.hub.remove_person("erin@github")
        self.assertEqual(sorted(agents), sorted([got["agent"], rerun["agent"], more["agent"]]))
        self.assertIsNone(self.hub.token_member(got["key"])[0])               # every agent of theirs shut out
        self.assertIn("removed you", self.login("erin@github")[1]["error"])
        self.assertIn("removed you", self.login("erin@github", invite=code)[1]["error"])
        _, again, _ = self.hub.add_person("erin")                            # invited back: a new code
        self.assertEqual(self.login("erin@github", invite=again)[0], 200)

    def test_an_unused_invite_runs_out(self):
        _, code, _ = self.hub.add_person("carol@example.com", days=1)
        with self.assertRaisesRegex(HamError, "expired"):
            self.hub.enroll(None, "x", login="carol@github", invite=code, now=self.hub.clock() + 2 * 86400)

    def test_people_who_got_in_another_way_are_on_the_list_and_a_removed_one_stays_out(self):
        pw = self.hub.password()                                              # a run that also takes a password
        self.assertEqual(self.login("sam@github", password=pw)[0], 200)
        people = self.hub.people()
        self.assertEqual(people["sam"]["via"], "the run's password")
        self.assertIn("alice", people)                                        # the team's agents from before invites
        self.assertEqual(people["alice"]["via"], "joined before invites")
        self.hub.remove_person("sam")
        self.assertIn("removed you", self.login("sam@github", password=pw)[1]["error"])   # the password is no way back
        import urllib.request
        page = lambda who: urllib.request.Request(self.t.url + "/", headers={"Tailscale-User-Login": who})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(page("sam@github"), timeout=10)
        self.assertEqual(e.exception.code, 401)
        e.exception.close()
        self.assertEqual(self.login("dan@github", password=pw)[0], 200)
        with urllib.request.urlopen(page("dan@github"), timeout=10) as r:      # a person let in sees the status page
            self.assertEqual(r.status, 200)


# Made-up tokens for the fake API, put together here so that no text in the repository looks like a real one.
SCOPED_TOKEN, OWN_TOKEN = "-".join(("tskey", "api", "kSCOPED", "x")), "-".join(("tskey", "api", "kMINE", "y"))
NEW_TOKEN = "-".join(("tskey", "api", "kNEW", "z"))


class FakeTailscale:
    """Tailscale's API, as much of it as sharing a machine uses."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler
        self.invites, self.calls, self.next = {}, [], 1
        self.expires = "2099-01-01T00:00:00Z"
        self.good = {SCOPED_TOKEN, OWN_TOKEN, NEW_TOKEN}       # a token taken out of it has expired, as Tailscale sees it
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                fake.calls.append((self.command, self.path))
                auth = self.headers.get("Authorization")
                if auth not in {f"Bearer {t}" for t in fake.good}:
                    return self.answer(401, {"message": "API token invalid"})
                if self.path.startswith("/tailnet/-/keys/"):
                    scoped = "SCOPED" in auth
                    return self.answer(200, {"id": self.path.rsplit("/", 1)[1], "keyType": "api", "expires": fake.expires,
                                             "scopes": ["devices:core"] if scoped else ["all", "all:read"]})
                if "SCOPED" in auth and self.command == "POST":
                    return self.answer(400, {"message": "API access token must be user-owned"})
                if self.path == "/device/nDEV/device-invites" and self.command == "GET":
                    return self.answer(200, list(fake.invites.values()))
                if self.path == "/device/nDEV/device-invites" and self.command == "POST":
                    made = []
                    for req in json.loads(body):
                        inv = {"id": str(fake.next), "email": req.get("email", ""), "accepted": False,
                               "inviteUrl": f"https://login.tailscale.com/admin/invite/{fake.next}"}
                        fake.invites[inv["id"]], fake.next = inv, fake.next + 1
                        made.append(inv)
                    return self.answer(200, made)
                if self.path.startswith("/device-invites/") and self.command == "DELETE":
                    return self.answer(200 if fake.invites.pop(self.path.rsplit("/", 1)[1], None) else 404, {})
                return self.answer(404, {"message": "not found"})
            do_GET = do_POST = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Sharing(unittest.TestCase):
    """`ham hub invite` shares the machine on Tailscale; `ham hub remove` takes it back."""

    def setUp(self):
        from test_board import BoardTeam
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)
        self.ts = FakeTailscale()
        self.addCleanup(self.ts.close)
        self.env = {**os.environ, "HAM_TAILSCALE_API": self.ts.url, "HAM_TAILSCALE_DEVICE": "nDEV",
                    "HAM_CONFIG_DIR": str(Path(self.tmp.name) / "config"), "HAM_HUB_ROOT": str(Path(self.tmp.name) / "runs"), "HAM_NO_ASK": "1"}

    def ham(self, *args, ok=True):
        p = subprocess.run([str(Path(__file__).resolve().parent.parent / "bin" / "ham"), *args], cwd=self.t.hub.root,
                           capture_output=True, text=True, timeout=120, env=self.env)
        if ok:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def test_inviting_shares_the_machine_and_removing_takes_the_share_back(self):
        from hamstercule import tailscale
        url = "https://box.example.ts.net:9443/run"
        said = self.ham("hub", "invite", "alice@example.com", "--url", url)
        self.assertIn("Tailscale's API is not set up here", said)              # none yet: share it by hand
        self.assertIn(f"install.sh | sh -s -- join {url} --invite ", said)
        self.assertEqual(self.ts.invites, {})
        said = self.ham("hub", "setup", "--tailscale-key", SCOPED_TOKEN, ok=False)
        self.assertIn("that is a scoped token", said)                   # Tailscale would refuse it for sharing
        cred = Path(self.env["HAM_CONFIG_DIR"]) / "tailscale.json"
        self.assertFalse(cred.exists())
        self.ham("hub", "setup", "--tailscale-key", OWN_TOKEN, ok=False)
        self.assertEqual(oct(cred.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(cred.read_text())["expires"], "2099-01-01T00:00:00Z")
        said = self.ham("hub", "invite", "alice@example.com")
        self.assertIn("shared this machine with them on Tailscale: Tailscale emails them the invite", said)
        self.assertIn("Accept the Tailscale invite: https://login.tailscale.com/admin/invite/1", said)
        self.ham("hub", "invite", "alice@example.com")                          # again: the same share, a new code
        self.assertEqual([i["email"] for i in self.ts.invites.values()], ["alice@example.com"])
        self.assertIn("not accepted yet", self.ham("hub", "people"))
        self.ts.invites["1"].update(accepted=True, acceptedBy={"loginName": "alice@github"})
        self.assertIn("accepted: alice@github", self.ham("hub", "people"))
        said = self.ham("hub", "remove", "alice@example.com")
        self.assertIn("no longer shared with them on Tailscale", said)
        self.assertEqual(self.ts.invites, {})
        self.assertIn(("DELETE", "/device-invites/1"), self.ts.calls)
        said = self.ham("hub", "people")
        self.assertIn("removed", said)
        self.assertIn("revoked", said)                  # the last share gone is not Tailscale left unasked
        with unittest.mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("HAM_")}):
            self.assertEqual(tailscale.invites(), [])
            tailscale.save_credentials(OWN_TOKEN, "2026-01-10T00:00:00Z")
            soon = time.mktime(time.strptime("2026-01-01", "%Y-%m-%d"))
            self.assertIn("expires on 2026-01-10", tailscale.expiry_warning(now=soon))
            self.assertIn("expired on 2026-01-10", tailscale.expiry_warning(now=soon + 30 * 86400))

    def test_an_expired_or_refused_token_is_asked_for_again_and_the_share_goes_ahead(self):
        from hamstercule import cli, tailscale
        url = "https://box.example.ts.net:9443/run"
        cred = Path(self.env["HAM_CONFIG_DIR"]) / "tailscale.json"
        asked = []

        def ask(answer):
            return lambda q, secret=False: (asked.append((q, secret)), answer)[1]
        told = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k.startswith("HAM_")}), \
                contextlib.redirect_stdout(told):
            tailscale.save_credentials(OWN_TOKEN, "2020-01-01T00:00:00Z")       # expired, as this machine knows it
            self.assertTrue(tailscale.expired())
            self.assertIn("expired on 2020-01-01", self.ham("hub", "setup", ok=False))  # setup asks again too
            with self.assertRaises(tailscale.Refused):                          # nobody to ask: as it was
                cli._tailscale(lambda: tailscale.share("bob@example.com"), ask=ask(None))
            self.assertEqual((self.ts.invites, self.ts.calls), ({}, []))        # and nothing was sent with it
            got = cli._tailscale(lambda: tailscale.share("bob@example.com"), ask=ask(NEW_TOKEN))
            self.assertEqual(got["email"], "bob@example.com")
            self.assertTrue(asked[-1][1])                                       # asked without echoing it
            self.assertEqual(json.loads(cred.read_text()), {"api_key": NEW_TOKEN, "expires": "2099-01-01T00:00:00Z"})
            self.ts.good.discard(NEW_TOKEN)                                     # revoked, or expired early
            with self.assertRaisesRegex(tailscale.Refused, "not kept: that is a scoped token"):
                cli._tailscale(lambda: tailscale.share("carol@example.com"), ask=ask(SCOPED_TOKEN))
            self.assertEqual(tailscale.token(), NEW_TOKEN)                      # a bad answer keeps nothing
            got = cli._tailscale(lambda: tailscale.share("carol@example.com"), ask=ask(OWN_TOKEN))
            self.assertEqual(got["email"], "carol@example.com")
            self.assertEqual(tailscale.token(), OWN_TOKEN)
            self.ts.good.discard(OWN_TOKEN)
        self.assertIn("Make a new access token at https://login.tailscale.com/admin/settings/keys", told.getvalue())
        self.assertIn("kept the new token in", told.getvalue())
        said = self.ham("hub", "invite", "dave@example.com", "--url", url)    # nobody at the terminal: by hand
        self.assertIn("could not share this machine on Tailscale: Tailscale's API refused the token (401", said)
        self.assertIn(f"install.sh | sh -s -- join {url} --invite ", said)
        self.assertNotIn("dave@example.com", [i["email"] for i in self.ts.invites.values()])


class SeveralProjects(unittest.TestCase):
    def node(self, name, pool_log):
        from hamstercule import node as nodemod
        n = nodemod.Node.__new__(nodemod.Node)
        n.paused, n.beat_every, n.cfg = 0, 999, {"leases": {}}
        n.harness, n.name = drive.harness("codex"), name
        n.served = []
        state = {"i": 0}

        def ask(k, skip=()):
            state["i"] += 1
            tid = f"{name}.T{state['i']}.do"
            n.cfg["leases"][tid] = {}
            return {"tasks": [{"id": tid, "role": "worker", "worktree": "/w"}]}
        n.ask, n.idle, n.beat = ask, lambda s: time.sleep(0.01), lambda *a, **k: {}
        n.release = lambda tid, why=None: (pool_log.append(("released", tid)), n.cfg["leases"].pop(tid, None))
        n.submit = lambda tid: (n.cfg["leases"].pop(tid, None), {"ok": True})[1]
        return n

    def test_one_agent_works_several_projects_within_one_limit_and_one_usage_pause(self):
        from hamstercule import node as nodemod
        log, running, most, ran_a = [], [0], [0], [0]
        guard = threading.Lock()
        pool, stop = nodemod.Pool(1), threading.Event()
        a, b = self.node("a", log), self.node("b", log)

        def agent(t):
            with guard:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.05)
            with guard:
                running[0] -= 1
            if t["id"].startswith("a."):
                ran_a[0] += 1
                if ran_a[0] == 2:                       # project a's agent runs out of usage
                    return drive.Done("exit 1", {"until": time.time() + 1.0, "say": "later"})
            return drive.Done("ok")
        for n in (a, b):
            threading.Thread(target=n.serve, kwargs={"parallel": 1, "agent": agent, "out": lambda *x: None,
                                                    "stop": stop, "pool": pool}, daemon=True).start()
        for _ in range(60):
            if pool.paused:
                break
            time.sleep(0.1)
        self.assertEqual(most[0], 1)                    # never two at once, whichever project
        hit = time.time()
        self.assertGreater(pool.paused, hit)            # the pause is the person's, not one project's
        until = time.time() + 0.3
        while time.time() < until:                      # and project b takes nothing meanwhile
            self.assertEqual(running[0], 0)
            time.sleep(0.02)
        stop.set()
        self.assertTrue(any(kind == "released" for kind, _ in log))

    def test_nodes_sharing_one_slot_never_ask_for_a_task_they_have_no_slot_for(self):
        from hamstercule import node as nodemod
        pool, stop, guard = nodemod.Pool(1), threading.Event(), threading.Lock()
        released, worked, asked = [], [], []
        nodes = []
        for name in ("a", "b"):
            n = self.node(name, [])
            n.open = [f"{name}.T{i}.do" for i in range(1, 4)]       # three tasks open on each project's hub

            def ask(k, skip=(), n=n):
                time.sleep(0.02)                    # a round trip to the hub: time for the sibling to move
                with guard:
                    asked.append(k)
                    give = n.open[:max(0, k - len(n.cfg["leases"]))]     # the hub counts the leases held
                    del n.open[:len(give)]
                for tid in give:
                    n.cfg["leases"][tid] = {}
                return {"tasks": [{"id": tid, "role": "worker", "worktree": "/w"} for tid in give]}

            def release(tid, why=None, n=n):
                with guard:
                    released.append((tid, why))
                    n.cfg["leases"].pop(tid, None)
                    n.open.append(tid)
            n.ask, n.release = ask, release
            nodes.append(n)

        def agent(t):
            time.sleep(0.03)
            with guard:
                worked.append(t["id"])
            return drive.Done("ok")
        for n in nodes:
            threading.Thread(target=n.serve, kwargs={"parallel": 1, "agent": agent, "out": lambda *x: None,
                                                    "stop": stop, "pool": pool}, daemon=True).start()
        for _ in range(400):                        # a node with its task at work looks again 2 s later
            if len(worked) == 6:
                break
            time.sleep(0.05)
        stop.set()
        self.assertEqual(sorted(worked), [f"{p}.T{i}.do" for p in "ab" for i in range(1, 4)])   # both projects'
        self.assertEqual(released, [])              # and none leased only to be handed back for no free slot
        self.assertTrue(asked and all(k <= 1 for k in asked))


class SeveralRuns(unittest.TestCase):
    """Several projects on one hub machine."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def github(self, name):
        """A project on 'GitHub': a bare repository with a README and one test."""
        work, bare = self.tmp / f"{name}-work", self.tmp / f"{name}.git"
        (work / "tests").mkdir(parents=True)
        (work / "README.md").write_text(f"# {name}\n\nA tiny project called {name}, used to try several runs at once.\n")
        (work / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (work / "tests" / "test_calc.py").write_text("import unittest\nimport calc\n\nclass T(unittest.TestCase):\n"
                                                     "    def test_add(self):\n        self.assertEqual(calc.add(1, 2), 3)\n")
        for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", *a], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "clone", "-q", "--no-local", "--bare", str(work), str(bare)], check=True, capture_output=True)
        return str(bare)

    def test_a_project_is_added_in_one_command_and_listed_with_the_others(self):
        from hamstercule import hubs
        root = self.tmp / "ham-hub"
        lines = []
        with unittest.mock.patch.object(hubs, "tailnet_name", return_value=None):
            a = hubs.new(self.github("alpha"), root=root, service=False, publish=False, out=lines.append)
            b = hubs.new(self.github("beta"), root=root, service=False, publish=False, out=lines.append)
        self.assertEqual((a["name"], b["name"]), ("alpha", "beta"))
        self.assertNotEqual(a["port"], b["port"])                   # each its own hub
        ham = HERE.parent / "bin" / "ham"                           # the services run the code that set them up
        self.assertEqual((root / "alpha.env").read_text(), f"HAM_HOST=127.0.0.1\nHAM_PORT={a['port']}\n"
                                                           f"HAM_BIN={ham}\n"
                                                           f"PATH={os.environ['PATH']}\n")     # the checks' tools
        self.assertIn(f"HAM_BIN={ham}\n", (root / "index.env").read_text())
        team = json.loads((root / "alpha" / ".hamstercule" / "team.json").read_text())
        self.assertEqual((team["serves_code"], team["mirror"], team["upstream"]), (True, "origin", "main"))
        self.assertFalse((root / "alpha" / ".hamstercule" / "local" / "password.json").exists())   # invites only
        with self.assertRaisesRegex(HamError, "exists already"):
            hubs.new(self.github("alpha2"), name="alpha", root=root, service=False, publish=False)
        listed = hubs.runs(root)
        self.assertEqual([r["name"] for r in listed], ["alpha", "beta"])
        page = hubs.index_html(listed, "box.example.ts.net")
        self.assertIn("alpha", page)
        self.assertIn("ask its owner for an invite", page)

    def test_a_project_added_with_no_mirror_is_published_nowhere_but_the_hub(self):
        from hamstercule import cli, hubs
        root, repo = self.tmp / "ham-hub", self.github("alpha")
        before = subprocess.run(["git", "for-each-ref"], cwd=repo, capture_output=True, text=True).stdout
        with unittest.mock.patch.object(hubs, "tailnet_name", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cli.main(["hub", "new", repo, "--root", str(root), "--no-mirror", "--no-service",
                                       "--no-publish"]))
        team = json.loads((root / "alpha" / ".hamstercule" / "team.json").read_text())
        self.assertEqual((team["serves_code"], team.get("mirror"), team.get("upstream")), (True, None, None))
        self.assertEqual(subprocess.run(["git", "for-each-ref"], cwd=repo, capture_output=True, text=True).stdout,
                         before)

    def test_a_hub_answers_under_the_path_it_is_served_at(self):
        from test_board import BoardTeam
        (self.tmp / "t").mkdir()
        t = BoardTeam(str(self.tmp / "t"))
        self.addCleanup(t.close)
        import urllib.request
        req = urllib.request.Request(t.url + "/alpha/v1/status", headers={"Authorization": f"Bearer {t.tokens['alice']}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)

    def test_hub_new_never_replaces_a_tailscale_serve_mapping_for_another_port(self):
        from hamstercule import hubs
        root = self.tmp / "ham-hub"
        calls, cloned = [], []
        serve_json = {"Web": {"box.example.ts.net:9443": {"Handlers": {
            "/": {"Proxy": "http://127.0.0.1:8790"},
        }}}}

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:3] == ["tailscale", "serve", "status"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(serve_json), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with unittest.mock.patch.object(hubs, "tailnet_name", return_value="box.example.ts.net"), \
                unittest.mock.patch.object(hubs.subprocess, "run", fake_run), \
                unittest.mock.patch.object(hubs, "clone", lambda *a, **kw: cloned.append(a)):
            # 1. Root / already proxies to port 8790: hub new refuses before cloning and leaves tailscale serve untouched.
            with self.assertRaises(HamError) as err:
                hubs.new(str(self.tmp / "nowhere.git"), name="alpha", root=root, service=False, publish=True,
                         out=lambda *a: None)
            self.assertIn("http://127.0.0.1:8790", str(err.exception))
            self.assertIn("/<run>", str(err.exception))
            self.assertEqual(cloned, [])
            self.assertFalse((root / "alpha").exists())
            self.assertFalse((root / "index.env").exists())
            self.assertEqual(calls, [["tailscale", "serve", "status", "--json"]])

            # 2. ensure_index directly also refuses when / proxies to another port.
            calls.clear()
            with self.assertRaisesRegex(HamError, r"http://127\.0\.0\.1:8790"):
                hubs.ensure_index(root=root, service=False, publish=True)
            self.assertFalse((root / "index.env").exists())
            self.assertEqual(calls, [["tailscale", "serve", "status", "--json"]])

            # 3. /<run> already proxies to another port: hub new refuses before cloning and leaves tailscale serve untouched.
            calls.clear()
            serve_json["Web"]["box.example.ts.net:9443"]["Handlers"] = {"/beta": {"Proxy": "http://127.0.0.1:8795"}}
            with self.assertRaises(HamError) as err:
                hubs.new(str(self.tmp / "nowhere.git"), name="beta", root=root, service=False, publish=True,
                         out=lambda *a: None)
            self.assertIn("http://127.0.0.1:8795", str(err.exception))
            self.assertIn("/beta", str(err.exception))
            self.assertEqual(cloned, [])
            self.assertFalse((root / "beta").exists())
            self.assertEqual(calls, [["tailscale", "serve", "status", "--json"]])

            # 4. Root / already pointing at the index's own port is allowed.
            calls.clear()
            index_port = hubs.free_port(root, hubs.INDEX_PORT)
            serve_json["Web"]["box.example.ts.net:9443"]["Handlers"] = {"/": {"Proxy": f"http://127.0.0.1:{index_port}"}}
            self.assertEqual(hubs.ensure_index(root=root, service=False, publish=True), [])
            self.assertTrue((root / "index.env").exists())
            self.assertTrue(any(c[:3] == ["tailscale", "serve", "--bg"] for c in calls))


class Mends(unittest.TestCase):
    """Things that went wrong once: each stays put."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def ham(self, *args, cwd=None, env=None):
        p = subprocess.run([str(HERE.parent / "bin" / "ham"), *args], cwd=cwd or self.tmp, capture_output=True,
                           text=True, timeout=120, env={**os.environ, **(env or {})})
        return p.returncode, p.stdout + p.stderr

    def test_a_busy_stretch_is_split_before_discord_would_refuse_the_message(self):
        from hamstercule import discord
        evs = [{"event": "progress", "task": f"T{i}", "text": "y" * 1200, "node": "a", "t": 1} for i in range(10)]
        msgs = discord.plan(evs, {}, {}, "run")
        self.assertGreater(len(msgs), 1)
        self.assertEqual(sum(len(m["embeds"]) for m in msgs), 10)                  # nothing dropped
        self.assertTrue(all(sum(map(discord.embed_chars, m["embeds"])) <= 6000 for m in msgs))

    def test_a_wrong_name_or_a_missing_file_is_a_message_not_a_traceback(self):
        from hamstercule import cli, integrations
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            with self.assertRaisesRegex(HamError, "cursor has no notes hook"):
                integrations.remove_hook("cursor")
            f = self.tmp / ".gemini" / "settings.json"
            f.parent.mkdir()
            f.write_text("{not json")
            with self.assertRaisesRegex(HamError, "not valid JSON"):
                integrations.remove_hook("gemini")
        with self.assertRaisesRegex(HamError, "cannot read /no/such/file"):
            cli._read("/no/such/file")
        for args in (["hooks", "remove", "--for", "cursor"],
                     ["share", "--kind", "note", "--title", "x", "--file", "/no/such/file"],
                     ["share", "--kind", "note", "--title", "x", "--attach", "/no/such/file"]):
            code, said = self.ham(*args, env={"HOME": str(self.tmp)})
            self.assertNotEqual(code, 0, said)
            self.assertNotIn("Traceback", said, args)

    def test_the_hook_command_is_not_listed_for_people_but_still_runs(self):
        code, said = self.ham("--help")
        self.assertEqual(code, 0)
        self.assertNotIn("SUPPRESS", said)
        self.assertNotIn(",hook,", said)
        self.assertIn(",hooks,", said)
        p = subprocess.run([str(HERE.parent / "bin" / "ham-hook")], input="{}", capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        link = self.tmp / "bin" / "ham"                        # through a relative symlink, as an installer makes
        link.parent.mkdir()
        link.symlink_to(os.path.relpath(HERE.parent / "bin" / "ham", link.parent))
        self.assertIn("usage: ham", subprocess.run([str(link), "--help"], capture_output=True, text=True).stdout)

    def test_a_wrong_discord_webhook_stops_a_new_run_before_anything_is_made(self):
        from hamstercule import hubs
        root = self.tmp / "ham-hub"
        for bad in ("https://example.com/hook", "no-such-run"):
            with self.assertRaisesRegex(HamError, "--discord"):
                hubs.new(str(self.tmp / "nowhere.git"), name="alpha", root=root, discord=bad, service=False,
                         publish=False, out=lambda *a: None)
            self.assertFalse((root / "alpha").exists())

    def test_a_run_kept_elsewhere_tells_its_service_where_it_is(self):
        from hamstercule import hubs
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        root = self.tmp / "my runs%"
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                unittest.mock.patch.object(hubs.subprocess, "run", run):
            self.assertEqual(hubs.install_service("ham-hub@.service", "alpha",
                                                  hubs._where(root, "alpha.env", root / "alpha")), "")
        drop = (self.tmp / ".config/systemd/user/ham-hub@alpha.service.d/hamstercule.conf").read_text()
        self.assertIn(f"WorkingDirectory={self.tmp}/my runs%%/alpha\n", drop)
        self.assertIn(f"EnvironmentFile=-{self.tmp}/my runs%%/alpha.env\n", drop)
        self.assertIn(["systemctl", "--user", "enable", "--now", "ham-hub@alpha.service"], ran)
        self.assertIn('--root "$HAM_HUB_ROOT"', (HERE.parent / "deploy" / "ham-index.service").read_text())

    def test_a_key_made_by_hand_joins_the_way_the_hub_serves_its_code(self):
        from hamstercule import cli, hub as hubmod, httpd
        from test_board import BoardTeam, board_project
        t = BoardTeam(str(self.tmp))                             # its code is on a remote every member reaches
        self.addCleanup(t.close)
        self.assertFalse(cli._serves_code(t.url, t.hub.issue("sam")["key"]))
        with self.assertRaisesRegex(HamError, "refused the key"):
            cli._serves_code(t.url, "nope")
        (self.tmp / "served").mkdir()
        ws, _ = board_project(self.tmp / "served")
        h = hubmod.init(ws.root)                                 # the hub serves it: what `ham hub init` does
        server = ThreadingHTTPServer(("127.0.0.1", 0), httpd.make_handler(h))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertTrue(cli._serves_code(f"http://127.0.0.1:{server.server_address[1]}", h.issue("sam")["key"]))

    def test_a_run_shared_with_hub_init_can_still_be_worked_on_one_machine(self):
        from test_rounds import make_repo
        root = self.tmp / "proj"
        root.mkdir()
        vcs = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
        vcs("init", "-q")
        make_repo(root, rounds=1, claude=f"{sys.executable} {HERE / 'fake_agent.py'}", args=[])
        vcs("add", "-A")
        vcs("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "project")
        code, said = self.ham("-C", str(root), "hub", "init")
        self.assertEqual(code, 0, said)
        p = subprocess.Popen([str(HERE.parent / "bin" / "ham"), "-C", str(root), "up", "--agents", "0"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        lines = []
        for line in p.stdout:
            lines.append(line)
            if "node in " in line or "error" in line.lower():
                break
        self.assertTrue(any("node in " in ln for ln in lines), "".join(lines))
        self.assertTrue((root / ".hamstercule" / "local" / "node" / "score.py").exists())


class PublishWait(unittest.TestCase):
    def test_an_agent_can_wait_for_a_generation_to_be_out_instead_of_fetching_until_it_is(self):
        from test_board import BoardTeam
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = BoardTeam(tmp.name)
        self.addCleanup(t.close)
        t.post("add mul", check="tests")
        t.hub.cycle(now=t.clock)                                # publishes, and says which generation is out
        out = t.hub.published_gen
        self.assertGreater(out, 0)
        self.assertEqual(int(subprocess.run(["git", "show", "ham/state:.hamstercule/gen"], cwd=t.remote,
                                            capture_output=True, text=True).stdout), out)
        alice = t.nodes["alice"]
        a = time.time()
        self.assertEqual(alice.http("GET", f"/v1/published?gen={out}&wait=20")["published"], out)
        self.assertLess(time.time() - a, 2)                      # out already: answered at once
        a = time.time()
        self.assertEqual(alice.http("GET", f"/v1/published?gen={out + 5}&wait=1")["published"], out)
        self.assertGreater(time.time() - a, 0.9)                 # not yet: waited, then said what is out


def dead(pid, within=5.0) -> bool:
    """Has the process ended, within `within` seconds? One left as a zombie (Z: ended, its parent has not reaped it,
    as in a container whose init is not a reaper) counts as ended."""
    deadline = time.time() + within
    while True:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (OSError, IndexError):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                pass
        if time.time() > deadline:
            return False
        time.sleep(0.02)


class NodeSafety(unittest.TestCase):
    """What an agent leaves behind, and what goes wrong on the way to the hub, never harms the node or its member."""

    def node(self, hub="http://127.0.0.1:9"):
        from hamstercule import node as nodemod
        proj = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proj, True)
        (proj / ".ham-node").mkdir()
        (proj / ".ham-node" / "node.json").write_text(json.dumps({"name": "n1", "remote": "origin", "hub": hub,
                                                                   "token": "x", "harness": "claude"}))
        return nodemod.Node(proj)

    def test_a_link_an_agent_leaves_in_var_is_never_written_through(self):
        n = self.node()
        victim = n.proj / "bashrc"
        victim.write_text("keep me\n")
        for name in (".lock", "state.json.tmp", "cursors.json", "cursors.json.tmp"):
            (n.var / name).symlink_to(victim)
        with n.edit() as cfg:
            cfg["seq"] += 1
        n.cursor("watch", 7)
        self.assertEqual(victim.read_text(), "keep me\n")
        self.assertEqual((n.cursor("watch"), n.cfg["seq"]), (7, 1))
        (n.var / "cursors.json").write_text("{not json")                # a broken file starts the cursors again
        self.assertEqual(n.cursor("watch", default=-1), -1)
        os.mkfifo(n.var / "fifo")
        os.replace(n.var / "fifo", n.var / "state.json")                # a pipe is not waited on
        n.load()

    def test_an_agent_is_done_when_it_exits_whatever_it_left_running(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        script = d / "agent.py"
        script.write_text("import subprocess, sys\n"
                          f"p = subprocess.Popen(['sleep', '60'])\nopen({str(d / 'pid')!r}, 'w').write(str(p.pid))\n"
                          "print('{\"num_turns\": 3}', flush=True)\n"
                          "sys.stderr.buffer.write(b'a tool said \\xff\\xfe\\n')\n")

        class WS:
            root, cfg = d, {"drive": {"task_timeout": 30}}

            def p(self, *a):
                return d.joinpath(".hamstercule", *a)
        h = drive.harness(cmd=f"{sys.executable} {script} {{prompt}}")
        t0 = time.time()
        line = drive.run_task(WS(), {"id": "T1.do", "attempt": 1, "prompt": "x"}, logs=d / "logs", h=h)
        self.assertLess(time.time() - t0, 10)                           # not when its `sleep` would have ended
        self.assertIn("T1.do ok, 3 turns", line)                         # and a byte that is not UTF-8 is no error
        self.assertEqual((d / "logs" / "T1.do.1.json").read_text().strip(), '{"num_turns": 3}')
        self.assertIn("a tool said", (d / "logs" / "T1.do.1.err").read_bytes().decode(errors="replace"))
        self.assertTrue(dead(int((d / "pid").read_text())))          # what it left running went with it
        drive.run_task(WS(), {"id": "T1.do", "attempt": 1, "prompt": "x"}, logs=d / "logs", h=h)
        self.assertTrue((d / "logs" / "T1.do.1.2.json").exists())       # a second run keeps the first one's log

    def test_a_gateway_error_keeps_the_envelope_and_only_the_latest_want_and_beat_wait(self):
        from http.server import BaseHTTPRequestHandler
        from hamstercule import node as nodemod

        class Gateway(BaseHTTPRequestHandler):          # tailscale serve while the hub behind it restarts
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        n = self.node(f"http://127.0.0.1:{srv.server_port}")
        for kind, body in [("submit", {"task": "T1"}), ("want", {"n": 1}), ("beat", {"task": "T1"}),
                           ("want", {"n": 2}), ("beat", {"task": "T2"}), ("beat", {"task": "T1", "note": "later"})]:
            with self.assertRaises(HamError) as e:
                n.send(kind, body)
            self.assertNotIsInstance(e.exception, nodemod.Refused)      # not the hub's answer
        n.load()
        self.assertEqual([(e["type"], e["body"]) for e in n.cfg["outbox"]],
                         [("submit", {"task": "T1"}), ("want", {"n": 2}), ("beat", {"task": "T2"}),
                          ("beat", {"task": "T1", "note": "later"})])

    def test_a_path_with_a_space_is_one_word_in_every_command_of_a_prompt(self):
        import shlex
        from hamstercule import render

        class WS:
            root = Path("/home/a b/proj")
        words = shlex.split(render.portable(WS(), f"cd {render.ROOT} && {render.HAMCMD} check T1", keep=True))
        self.assertEqual(words[1], "/home/a b/proj")
        self.assertEqual(words[3:5], [str(render.HAM), "check"])   # no path: it reads the same in every task
        self.assertEqual(drive.task_model(drive.harness("agy"), {"effort": "max"}), (None, "xhigh"))

    def test_a_standing_agent_survives_a_pass_that_fails_and_beats_as_often_as_the_hub_asks(self):
        from hamstercule import node as nodemod
        n = nodemod.Node.__new__(nodemod.Node)
        n.paused, n.beat_every, n.cfg, n.stops, n.RETRY = 0, 300, {"leases": {}}, {}, 0.05
        n.harness = drive.harness("claude")
        asked, stop, beaten = [], threading.Event(), threading.Event()

        def ask(k, skip=()):
            asked.append(k)
            if len(asked) == 1:
                raise ValueError("Expecting value: line 1 column 1 (char 0)")      # a corrupt file, say
            if len(asked) == 2:
                n.cfg["leases"]["T001.do"] = {"lease": "L1"}
                return {"tasks": [{"id": "T001.do", "role": "worker", "worktree": "/w", "lease": "L1"}]}
            if len(asked) >= 4 and not n.cfg["leases"]:
                stop.set()
            return {"tasks": []}
        n.ask, n.idle = ask, lambda s: stop.wait(0.05)
        n.beat = lambda *a, **k: (beaten.set(), {"T001.do": {"ok": True, "every": 1}})[1]
        n.submit = lambda tid: (n.cfg["leases"].pop(tid, None), {"ok": True})[1]
        lines = []
        th = threading.Thread(target=n.serve, daemon=True, kwargs={
            "parallel": 2, "agent": lambda t: (beaten.wait(5), "T001.do ok")[1], "out": lines.append, "stop": stop})
        th.start()
        th.join(20)
        self.assertFalse(th.is_alive())
        self.assertIn("ValueError", " ".join(lines))                    # said, and carried on
        self.assertIn("T001.do handed in", lines)
        self.assertEqual(n.beat_every, 1)                                # as often as the hub's reply said
        self.assertEqual(asked[2], 2)                                    # one at work and one free: two in all
