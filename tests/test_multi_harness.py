"""A node that runs several agent programs, routes tasks to them, or scales itself: `ham agent --harnesses` and
`--autoscale`, and "harnesses", "routing", "harness_budgets" and "autoscale" in .ham-node/node.json.

Nothing here needs an agent program or a network: every program is one scripted stand-in (PROGRAM), started as the real
ones are, and the hub, where there is one, runs in this process."""
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fake_agent  # noqa: E402
from hamstercule import autoscale, board, cli, drive, egress, engine, hub as hubmod, node as nodemod, service  # noqa: E402
from hamstercule.node import Crew, Fleet, Handoff, Node, Pool  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import SETTLED, BoardTeam, sh, until  # noqa: E402

# Run as `python3 program.py NAME ARGS...`, for the program NAME. It adds a line to ran.jsonl beside it, then does what
# how.json there has for NAME ("NAME copy" when it is a worker's copy): "limit", "login", "quit", a list of the programs
# to ask copies of (null: none named), or, with nothing there, its task.
PROGRAM = """
import contextlib, io, json, re, sys
from pathlib import Path
sys.path[:0] = [%r, %r]
here, name, args = Path(__file__).parent, sys.argv[1], sys.argv[2:]
piped = "--input-format" in args                # as Claude Code streams: its prompt comes on stdin
prompt = json.loads(sys.stdin.readline())["message"]["content"] if piped else \\
    args.pop(args.index("-p") + 1 if "-p" in args else -1)
copy, md = prompt.startswith("You are a copy"), re.search("also in `([^`]+[.]md)`", prompt)
with open(here / "ran.jsonl", "a") as f:
    f.write(json.dumps({"program": name, "task": md and Path(md[1]).stem, "copy": copy, "args": args,
                        "told": re.findall("up to ([0-9]+) `ham copy`", prompt),
                        "others": re.findall("This node also runs ([a-z, ]+):", prompt)}) + "\\n")
how = json.loads((here / "how.json").read_text()).get(name + " copy" if copy else name)
say = lambda **ev: print(json.dumps(ev), flush=True)
if how == "quit":
    sys.exit(0)
if how in ("limit", "login"):
    say(type="turn.failed", error={"message": "You've hit your usage limit" if how == "limit" else
                                   "401 Unauthorized: OAuth token has expired"})
    sys.exit(1)
for other in how or []:
    from hamstercule import cli
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        code = cli.main(["copy", *(["--harness", other] if other else []), "--prompt", "part"])
    say(asked=other, code=code, said=out.getvalue())
if md and not how:
    import fake_agent
    fake_agent.act(md[1][:-3] + ".json")
say(type="result", subtype="success", is_error=False, result="done by " + name)
if piped:
    sys.stdin.read()
""" % (str(HERE), str(HERE.parent))
RULES = {"rules": [
    {"kind": "do", "difficulty": "hard", "harness": ["claude", "codex"], "model": "opus", "codex_model": "gpt-6",
     "effort": "high", "copies": 5},
    {"kind": "research", "harness": "antigravity", "agy_model": "flash", "effort": "low"},
    {"role": "verifier", "harness": "codex", "codex_model": "gpt-6"},
    {"difficulty": "easy", "model": "haiku", "copies": 0}]}
THREE = ("claude", "codex", "agy")
BIG = autoscale.HostResources(64 * 1024, 64)
LATER = 600


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.made = Path(tmp.name), 0
        self.patch(patch.dict(os.environ))
        for name in ("HAM_COPIES", "HAM_COPY_SOCKET", "HAM_HARNESS", "HAM_FAMILY", "HAM_AGENT", "HAM_PROBE", "HAM_ROOT",
                     *(v for n in egress.PROXIES for v in (n, n.lower()))):
            os.environ.pop(name, None)
        self.patch(patch.object(drive, "refuse_root", lambda *a: None))     # where the suite runs as root
        self.patch(patch.object(Fleet, "LOOK_EVERY", 0.05))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "program.py").write_text(PROGRAM)

    def patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def exe(self, name):
        return shlex.join([sys.executable, str(self.bin / "program.py"), name])

    def how(self, **how):
        (self.bin / "how.json").write_text(json.dumps({k.replace("_", " "): v for k, v in how.items()}))

    def ran(self):
        path = self.bin / "ran.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def joined(self, config="", **cfg):
        """A joined clone with no hub behind it. `cfg`: what its node.json says besides, `config`: the run's
        config.toml."""
        self.made += 1
        proj = self.tmp / f"node{self.made}"
        state = proj / ".ham-node" / "state" / ".hamstercule"
        state.mkdir(parents=True)
        (state / "config.toml").write_text(config)
        (proj / ".ham-node" / "node.json").write_text(json.dumps(
            {"name": "alice", "hub": "http://127.0.0.1:9999", "token": "t", "harness": "claude", **cfg}))
        n = Node(proj)
        n.sync = n.materialise = n.setup_here = n.register = lambda *a, **k: None
        n.http = lambda *a, **k: {"open": []}
        return n

    def fleet(self, harnesses=THREE, scale=None, parallel=4, copies=None, **cfg):
        """A joined clone with a Fleet, as `serve` and `ready` leave it."""
        n = self.joined(**cfg)
        n.use(harnesses=list(harnesses) if harnesses else None, scale=scale)
        n.fleet.pool, n.fleet.parallel, n.fleet.copies = Pool(parallel), parallel, copies
        return n

    def kept(self, n):
        return json.loads((n.dir / "node.json").read_text())


class Settings(Case):
    """What a member writes, and the Fleet it makes, or none."""

    def of(self, cfg=None, own="claude", names=None, scale=None, only=False):
        return Fleet.of(cfg or {}, drive.harness(own), names, scale, only)

    def test_a_node_whose_member_says_none_of_it_has_no_fleet(self):
        for cfg in ({}, {"harness": "claude", "copies": 4, "egress": "log"}, {"routing": {}},
                    {"routing": {"rules": []}}, {"harness_budgets": {}}, {"autoscale": False},
                    {"autoscale": {"enabled": False, "hold_seconds": 5}}, {"harnesses": ["claude-code"]},
                    {"harnesses": None, "routing": None, "autoscale": None}):
            with self.subTest(cfg=cfg):
                self.assertIsNone(self.of(cfg))
        self.assertIsNone(self.of(names=["claude"]))
        self.assertIsNone(self.of({"autoscale": True}, scale=False))
        n = self.joined()
        self.assertEqual((n.use().name, n.fleet, n.most(), n.most(5)), ("claude", None, 2, 5))

    def test_its_programs_and_their_order(self):
        kept = {"harnesses": ["codex", "claude"]}
        rules = {"routing": {"rules": [{"kind": "research", "harness": ["agy", "codex"]}]}}
        for want, got in ((["claude", "codex", "agy"], self.of(names=["claude", "Codex", "antigravity", "agy"])),
                          (["codex", "claude"], self.of(kept)),
                          (["agy"], self.of(kept, names=["agy"])),                  # the command line over node.json
                          # with --harness: that one first
                          (["codex", "agy"], self.of(own="codex", names=["agy", "codex"], only=True)),
                          (["claude", "agy", "codex"], self.of(rules)),             # its own, then those its rules name
                          (["claude", "codex"], self.of({"harness_budgets": {"codex": {"max_copies": 1}}})),
                          (["claude"], self.of(rules, only=True)),                  # `--harness claude`: that one alone
                          (["claude"], self.of(scale=True)), (["claude"], self.of({"autoscale": {"hold_seconds": 5}}))):
            self.assertEqual(list(got.programs), want)
        self.assertIsNone(self.of(kept, only=True))
        self.assertEqual(self.of(names=list(THREE), scale=True).describe(),
                         "claude, codex or agy (as many of each at once as the work, the budgets and this machine allow)")
        # a command of the clone's own stays known when another program is named for this process
        mine = {"agent_cmd": "mine {prompt}", "routing": {"rules": [{"kind": "do", "harness": ["custom", "codex"]}]}}
        self.assertEqual(list(self.of(mine, only=True).programs), ["claude"])
        own = drive.harness(None, mine["agent_cmd"])
        self.assertEqual(list(Fleet.of(mine, own).programs), ["custom", "codex"])
        capped = lambda n: self.of({"autoscale": {"max_total_workers": n}})
        for fleet, given, most in ((self.of(names=["claude", "codex"]), None, 2), (self.of(kept), 5, 5),
                                   (self.of(scale=True), None, 8), (self.of(scale=True), 3, 3),
                                   (self.of(scale=True), 12, 12), (capped(12), None, 12), (capped(12), 5, 5),
                                   (capped(3), 8, 3)):          # lowered under a service that was given --parallel 8
            self.assertEqual(fleet.most(given), most)

    def test_what_makes_no_sense_is_refused_before_any_work_naming_the_setting(self):
        budget = lambda **b: {"harness_budgets": {"codex": b}}
        rule = lambda **r: {"routing": {"rules": [{"kind": "do"}, r]}}
        for cfg, said in (({"harnesses": "claude"}, "harnesses must be a list"),
                          ({"harnesses": []}, "harnesses must be a list"),
                          ({"harnesses": ["claude", 3]}, "harnesses: 3 is not the name"),
                          ({"harnesses": ["clod"]}, "harnesses: unknown agent program 'clod'"),
                          ({"routing": []}, "routing must be a table"),
                          (rule(harness="clod"), r"routing\.rules\[1\]: unknown agent program 'clod'"),
                          (rule(clod_model="x"), r"routing\.rules\[1\]: unknown agent program 'clod'"),
                          (rule(effort="huge"), r"routing\.rules\[1\]: effort must be one of"),
                          (rule(colour="red"), r"routing\.rules\[1\]: unknown key 'colour'"),
                          ({"harness_budgets": ["codex"]}, "harness_budgets must be a table"),
                          ({"harness_budgets": {"codex": 2}}, r"harness_budgets\.codex must be a table"),
                          ({"harness_budgets": {"clod": {}}}, r"harness_budgets\.clod: unknown agent program"),
                          ({"harness_budgets": {"agy": {}, "antigravity": {}}}, "agy has a budget there already"),
                          (budget(max_worker=1), r"harness_budgets\.codex: unknown key 'max_worker'"),
                          (budget(max_workers=True), "codex: max_workers"),
                          (budget(quota_mode="free"), "codex: quota_mode"),
                          (budget(min_workers=3, max_workers=2), "codex: max_workers"),
                          ({"harness_budgets": {"claude": {"max_workers": 0}}}, "max_workers is 0 for claude, so"),
                          (budget(max_copies=33), "codex: max_copies"),
                          ({"autoscale": "yes"}, "autoscale .* must be a table"),
                          ({"autoscale": {"enabled": "yes"}}, "enabled must be true or false"),
                          ({"autoscale": {"max_workers": 3}}, "unknown key 'max_workers'"),
                          ({"autoscale": {"max_total_workers": 0}}, "max_total_workers must be at least 1"),
                          ({"autoscale": {"hold_seconds": -1}}, "hold_seconds")):
            with self.subTest(cfg=cfg), self.assertRaisesRegex(HamError, f"node.json: .*{said}"):
                self.of(cfg)
        with self.assertRaisesRegex(HamError, "--harnesses: unknown agent program 'clod'"):
            self.of(names=["claude", "clod"])
        with self.assertRaisesRegex(HamError, "--harnesses codex leaves out claude"):
            self.of(names=["codex"], only=True)


class Placing(Case):
    """Which program, model, effort and copies a task gets when it comes, and when it gets none."""

    def placed(self, n, look=None, **task):
        """(program, model, effort, copies), as drive.run_task would have them; or why it got none. With a `look` it
        stays at work, else it ends at once."""
        using = n.fleet.pool.using
        self.task = t = {"id": f"T{len(using) + 1}.do", "lease": "l", "role": "worker", "model": "sonnet",
                         "effort": "medium", **task}
        why = (look or n.fleet.look(n, set())).place(n, t)
        if not look:
            using.clear()
        return why or (n.program(t).name, *drive.task_model(n.program(t), t), t["copies"])

    def test_a_rule_gives_a_task_its_program_model_effort_and_copies(self):
        n = self.fleet(copies=3, routing=RULES)
        for task, want in (({"kind": "do", "difficulty": "hard"}, ("claude", "opus", "high", 5)),
                           ({"kind": "research", "difficulty": "hard"}, ("agy", "flash", "low", 3)),
                           ({"role": "verifier"}, ("codex", "gpt-6", "medium", 3)),
                           ({"kind": "do", "difficulty": "easy"}, ("claude", "haiku", "medium", 0)),
                           # no rule: the first program, with what the run's [models] and the member's --copies say
                           ({"kind": "do", "difficulty": "medium"}, ("claude", "sonnet", "medium", 3)),
                           ({"kind": "A kind no rule can name"}, ("claude", "sonnet", "medium", 3))):
            with self.subTest(task=task):
                self.assertEqual(self.placed(n, **task), want)
        self.placed(n, kind="do", difficulty="hard", codex_model="gpt-5", agy_model="pro")
        self.assertEqual([self.task[k] for k in ("model", "codex_model", "agy_model")], ["opus", "gpt-6", "pro"])
        first = self.fleet(["codex", "claude"])         # no rules: in order, each with its own model of the run's
        self.assertEqual(self.placed(first, codex_model="gpt-5"), ("codex", "gpt-5", "medium", None))
        self.assertEqual(self.placed(first), ("codex", None, "medium", None))       # Claude's model is not for Codex

    def test_a_task_goes_past_a_program_that_rests_is_full_or_wrote_what_it_checks(self):
        n = self.fleet(routing=RULES, harness_budgets={"agy": {"max_workers": 1}, "codex": {"max_workers": 2}})
        n.fleet.pool.cool("claude", time.time() + LATER)
        self.assertEqual(self.placed(n, kind="do", difficulty="hard"), ("codex", "gpt-6", "high", 5))
        self.assertRegex(self.task["by"], r"^codex, gpt-6, effort high \(claude is out of usage until [\d:]{8}\)$")
        look = n.fleet.look(n, set())
        self.assertEqual(look.n, 3)
        got = [self.placed(n, look, kind="research") for _ in range(4)]
        self.assertEqual([g[0] for g in got[:3]], ["agy", "codex", "codex"])
        self.assertRegex(got[3], "^claude is out of usage until .*; codex has the 2 tasks it may have at once; agy has "
                                 "the 1 task it may have at once$")
        n = self.fleet()
        self.assertEqual(self.placed(n, role="verifier", avoid_family="claude")[0], "codex")
        n.fleet.pool.off.update(codex="is not logged in", agy="is not logged in")
        self.assertEqual(self.placed(n, role="verifier", avoid_family="claude")[0], "claude")       # nobody else can
        n = self.fleet()
        os.environ["HAM_FAMILY"] = "gpt"                # what the hub is told of the first program, whatever it is
        self.assertEqual(self.placed(n, role="verifier", avoid_family="gpt")[0], "agy")
        self.assertEqual(self.placed(n, role="verifier", avoid_family="claude")[0], "claude")

    def test_a_node_that_scales_itself_plans_for_no_more_tasks_than_the_hub_lets_it_have(self):
        with patch.object(autoscale, "probe_resources", lambda **k: autoscale.HostResources(64 * 1024, 16)):
            n = self.fleet(["claude"], scale=True, parallel=8,
                           harness_budgets={"claude": {"quota_mode": "unlimited", "max_copies": 8}})
            n.http = lambda *a, **k: {"open": [f"T{i}.do" for i in range(2, 12)]}       # all that are open are listed
            look = n.fleet.look(n, set())
            # `team.max_leases` is 4: with room kept for 8 tasks each of the 4 it gets would have no copy
            self.assertEqual((look.n, look.plan.target_workers), (4, {"claude": 4}))
            self.assertEqual(look.plan.recommended_copies("claude", "hard"), 2)
            self.assertEqual((self.placed(n, look)[0], n.fleet.queue), ("claude", {None: 3}))   # it waits no more
            n.cfg["leases"] = {f"T{i}.do": {} for i in range(2, 5)}
            waits = lambda: n.fleet.queued(n, {"T2.do", "T3.do"})
            self.assertEqual(waits(), {None: 2})                    # one cut off, and one it may get
            config = n.dir / "state" / ".hamstercule" / "config.toml"
            config.write_text("[team]\nmax_leases = 6\n")
            self.assertEqual(waits(), {None: 4})
            for spoil in (lambda: config.write_text("max_leases = ["), lambda: shutil.rmtree(n.dir / "state")):
                spoil()                                             # comes anew with its next tasks: it goes on
                self.assertEqual(waits(), {None: 4})

    def test_tasks_are_shared_out_among_the_programs_as_the_plan_has_it(self):
        self.patch(patch.object(autoscale, "probe_resources", lambda **k: BIG))
        for budgets, want in (({}, ["claude", "claude", "codex", "codex"]),     # alike: evenly, not in order
                              ({"codex": {"quota_mode": "unlimited", "max_workers": 3}}, ["codex"] * 3 + ["claude"]),
                              ({"codex": {"max_workers": 1}}, ["claude", "codex", "claude", "claude"])):
            n = self.fleet(["claude", "codex"], scale=True, harness_budgets=budgets)
            n.http = lambda *a, **k: {"open": [f"T{i}.do" for i in range(2, 6)]}
            look = n.fleet.look(n, set())
            self.assertEqual(look.n, 4)
            self.assertEqual(sorted(self.placed(n, look)[0] for _ in range(4)), sorted(want))

    def test_a_node_whose_programs_all_rest_asks_for_nothing(self):
        n = self.fleet(["claude", "codex"])
        n.fleet.pool.cool("claude", time.time() + 20)
        n.fleet.pool.cool("codex", time.time() + 40)
        look = n.fleet.look(n, set())
        self.assertEqual((look.n, look.rests, look.over), (0, True, False))
        self.assertTrue(15 < look.wait <= 20, look.wait)            # until the first may go on
        n.fleet.pool.off.update(claude="is not logged in")
        self.assertTrue(35 < n.fleet.look(n, set()).wait <= 40)
        n.fleet.pool.off.update(codex="is not logged in")
        self.assertTrue(n.fleet.look(n, set()).over)
        n = self.fleet(["claude", "codex"], harness_budgets={"codex": {"max_workers": 0}})      # there for copies only
        n.fleet.pool.cool("claude", time.time() + 20)
        look = n.fleet.look(n, set())
        self.assertEqual((look.n, look.rests, look.over), (0, True, False))
        n.fleet.pool.off.update(claude="is not logged in")
        self.assertTrue(n.fleet.look(n, set()).over)

    def test_runs_that_quit_together_rest_their_program_once(self):
        f = self.fleet(["codex", "claude"]).fleet
        self.assertEqual([f.quit("codex") for _ in range(5)], [0, 0, 60, None, None])
        f.pool.cooling.clear()                  # a minute later
        self.assertEqual([f.quit("codex") for _ in range(2)], [120, None])
        f.pool.cooling.clear()
        f.worked("codex")
        self.assertEqual(f.quit("codex"), 0)

    def test_a_node_that_scales_itself_asks_for_nothing_the_machine_has_no_room_for(self):
        for machine, asks, got in ((BIG, 1, "claude"),          # nothing is listed: the hub may have one all the same
                                   (autoscale.HostResources(2048 + 500, 64), 0,
                                    "claude needs 512 MB of memory and 500 are left"),
                                   (autoscale.HostResources(64 * 1024, 1), 0,
                                    "this machine's CPUs carry no more agents")):
            with patch.object(autoscale, "probe_resources", lambda **k: machine):
                n, said = self.fleet(["claude"], scale=True), []
                look = [n.fleet.look(n, set(), said.append) for _ in range(3)][-1]
                placed = self.placed(n, look)
            self.assertEqual((look.n, placed if isinstance(placed, str) else placed[0]), (asks, got))
            self.assertEqual(said, [] if asks else [f"no task can start on this node now: {got}"])      # said once

    def test_a_task_cut_off_when_the_node_stopped_goes_back_to_the_program_it_began_with(self):
        n = self.fleet(routing=RULES)
        n.sessions("T1.do", lease="l", harness="codex", state="running", session="s" * 8)
        self.assertEqual(self.placed(n, kind="do", difficulty="hard")[0], "codex")
        self.assertEqual(self.placed(n, kind="do", difficulty="hard", lease="another")[0], "claude")
        n.fleet.pool.cool("codex", time.time() + LATER)
        self.assertEqual(self.placed(n, kind="do", difficulty="hard")[0], "claude")

    def test_tasks_of_earlier_processes_of_the_same_agent_count_for_their_program(self):
        d = self.tmp / "handoff"
        Handoff(d, me="earlier").write({("p", "T1.do"), ("p", "T2.do")}, using={("p", "T1.do"): "codex"})
        n = self.fleet(["codex", "claude"], harness_budgets={"codex": {"max_workers": 1}})
        n.fleet.pool.handoff = Handoff(d, me="now")
        self.assertEqual(n.fleet.pool.by_program(), {"codex": 1, "": 1})
        self.assertEqual(self.placed(n)[0], "claude")


class Working(Case):
    """alice's node on a hub in this process, its programs run as they are for real."""

    def setUp(self):
        super().setUp()
        (self.tmp / "run").mkdir()
        self.t = BoardTeam(self.tmp / "run", names=("alice",))
        self.addCleanup(self.t.close)
        path = self.t.ws.p("config.toml")
        text = path.read_text()
        self.assertIn('claude = "claude"', text)
        path.write_text(text.replace('claude = "claude"', f"claude = {json.dumps(self.exe('claude'))}", 1) + "".join(
            f"\n[drive.{n}]\nexe = {json.dumps(self.exe(n))}\n" for n in ("codex", "agy", "gemini")))
        self.t.ws.freeze()

    def post(self, *kinds, **kw):
        ids = [self.t.post(f"explain thing {i}" if kind == "research" else f"note thing {i}", kind=kind, **kw)
               for i, kind in enumerate(kinds)]
        self.t.hub.cycle(now=self.t.clock)
        return [f"{i}.do" for i in ids]

    def node(self, harnesses=None, scale=None, **cfg):
        n = self.t.nodes["alice"]
        path = n.dir / "node.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "harness": "claude", **cfg}))
        n.load()
        n.use(harnesses=harnesses, scale=scale)
        n.ready(False)
        return n

    def serve(self, n, parallel=1, stop=None, **kw):
        """`ham agent` on the node `n` until nothing is left to do: (its log, its pool). One that goes round in circles
        is stopped, so that its test fails instead of never ending."""
        lines, pool, stop = [], Pool(parallel), stop or threading.Event()

        def out(line):
            lines.append(line)
            if len(lines) > 60:
                stop.set()
        late = threading.Timer(120, stop.set)
        self.addCleanup(late.cancel)
        late.start()
        with contextlib.redirect_stdout(io.StringIO()):
            n.serve(parallel=parallel, out=out, pool=pool, stop=stop, **{"idle": 0, **kw})
        late.cancel()
        return "\n".join(lines), pool

    def landed(self):
        """Every task done, and none counted as failed on the way."""
        for _ in range(10):
            self.t.hub.cycle(now=self.t.clock)
            st = self.t.board()
            if all(x["state"] in SETTLED for x in st["items"].values()):
                break
        self.assertEqual({x["state"] for x in st["items"].values()}, {"completed"})
        self.assertEqual([r.get("expiries", 0) for r in st["tasks"].values() if r.get("expiries")], [])

    def test_each_task_runs_with_the_program_model_effort_and_copies_it_was_given(self):
        self.how()
        hard, = self.post("do", difficulty="hard")
        look, = self.post("research", difficulty="medium")
        easy, = self.post("do", difficulty="easy")
        n = self.node(list(THREE), copies=4, routing={"rules": [
            {"kind": "do", "difficulty": "hard", "harness": ["codex", "claude"], "codex_model": "gpt-6",
             "effort": "xhigh", "copies": 6},
            {"kind": "research", "harness": "antigravity", "agy_model": "flash", "effort": "low"}]})
        said, pool = self.serve(n, 3)
        ran = {r["task"]: r for r in self.ran()}
        self.assertEqual({k: r["program"] for k, r in ran.items()}, {hard: "codex", look: "agy", easy: "claude"}, said)
        self.assertIn('-m gpt-6 -c model_reasoning_effort="xhigh"', " ".join(ran[hard]["args"]))
        self.assertIn("--model flash --effort low", " ".join(ran[look]["args"]))
        self.assertIn("--effort medium", " ".join(ran[easy]["args"]))       # the run's word for an easy task
        self.assertNotIn("--model", ran[easy]["args"])
        self.assertEqual([(ran[k]["told"], ran[k]["others"]) for k in (hard, look, easy)],
                         [(["6"], ["claude, agy"]), (["4"], ["claude, codex"]), ([], [])])
        self.assertRegex(said, f"{hard} .worker. started in .* by codex, gpt-6, effort xhigh")
        self.assertEqual((pool.using, pool.used), ({}, 0))
        self.landed()

    def test_a_program_out_of_usage_rests_alone_and_the_others_do_its_tasks(self):
        self.how(codex="limit")
        self.post("research", "research", "research")
        n = self.node(["codex", "claude"])
        said, pool = self.serve(n)
        self.assertEqual([r["program"] for r in self.ran()], ["codex", "claude", "claude", "claude"], said)
        self.assertGreater(pool.rests("codex"), time.time() + 1000)
        self.assertEqual((pool.rests("claude"), pool.paused, n.paused), (0, 0, 0))      # nothing else waits for it
        why = "this node's codex account is out of usage"
        self.assertRegex(said, f"{why}; codex takes no task until .*; claude goes on")
        self.assertEqual([e["why"] for e in self.t.events("lease_released")], [why])
        self.landed()

    def test_a_program_that_quits_at_once_rests_alone_and_the_hub_does_not_pause_the_node(self):
        self.how(codex="quit", gemini="quit")           # of Gemini's runs only the time is known: it streams nothing
        self.post("research", "research")
        n = self.node(["codex", "gemini", "claude"])
        said, pool = self.serve(n)
        self.assertEqual([r["program"] for r in self.ran()], ["codex"] * 3 + ["gemini"] * 3 + ["claude"] * 2, said)
        for name, others in (("codex", "gemini and claude go on"), ("gemini", "claude goes on")):
            self.assertTrue(0 < pool.rests(name) - time.time() <= 60)
            self.assertIn(f"{name} paused 60 seconds after consecutive runs under ten seconds with zero calls; {others}",
                          said)
        self.assertEqual((pool.paused, n.paused), (0, 0))
        back = self.t.events("lease_released")
        self.assertEqual([(e.get("quit"), e.get("unexplained")) for e in back], [(None, None)] * 4)
        self.assertTrue(all("quit at once" in e["why"] for e in back))
        self.assertEqual(self.t.events("node_backoff"), [])
        self.landed()

    def test_the_hub_is_told_of_no_quitting_program_while_the_others_only_rest(self):
        self.how(claude="limit", codex="quit")
        self.post("research")
        n, stop, cool = self.node(["claude", "codex"]), threading.Event(), Pool.cool
        with patch.object(Pool, "cool", lambda pool, name, *a: (cool(pool, name, *a), name == "codex" and stop.set())):
            said, pool = self.serve(n, stop=stop)       # until Codex rests as well
        self.assertEqual([r["program"] for r in self.ran()], ["claude"] + ["codex"] * 3, said)
        back = self.t.events("lease_released")
        self.assertEqual({(e.get("quit"), e.get("unexplained")) for e in back}, {(None, None)})

    def test_tasks_cut_off_when_the_node_stopped_wait_for_a_free_slot(self):
        self.how()
        self.post("research", "research")
        n = self.node(["claude", "codex"])
        for t in n.ask(2)["tasks"]:                     # both were at work with Codex, and one can go on at a time
            n.sessions(t["id"], lease=t["lease"], harness="codex", state="running")
        said, pool = self.serve(n)
        self.assertEqual([r["program"] for r in self.ran()], ["codex"] * 2, said)
        self.assertEqual(self.t.events("lease_released"), [], said)
        self.landed()

    def test_a_program_that_is_not_logged_in_takes_nothing_more_and_the_others_go_on(self):
        self.how(codex="login")
        self.post("research", "research")
        n = self.node(["codex", "claude"])
        said, pool = self.serve(n)
        self.assertEqual([r["program"] for r in self.ran()], ["codex", "claude", "claude"], said)
        self.assertRegex(said, "codex is not logged in where .*OAuth token has expired.*; claude goes on. Log codex in")
        self.landed()

    def test_a_node_none_of_whose_programs_is_logged_in_stops(self):
        self.how(codex="login", claude="login")
        self.post("research")
        n = self.node(["codex", "claude"])
        said, pool = self.serve(n, idle=None)        # it returns by itself
        self.assertEqual([r["program"] for r in self.ran()], ["codex", "claude"], said)
        self.assertIn("This node takes no more tasks", said)

    def test_a_node_without_the_settings_works_as_before(self):
        self.how()
        self.post("research", "do")
        n = self.node()
        self.assertIsNone(n.fleet)
        got, run = [], drive.run_task
        with patch.object(drive, "run_task", lambda ws, t, **kw: got.append((t, kw)) or run(ws, t, **kw)):
            said, pool = self.serve(n, 2)
        self.assertEqual([r["program"] for r in self.ran()], ["claude", "claude"], said)
        for t, kw in got:
            self.assertEqual({k for k in kw if k not in ("refocus", "watch")},
                             {"logs", "stop", "h", "activity", "steer", "resume", "started", "box"})
            self.assertFalse({"harness", "copies", "kind", "avoid_family", "by"} & set(t), t)
        self.assertNotIn(" by claude", said)
        self.assertEqual([(r["told"], r["others"]) for r in self.ran()], [([], [])] * 2)
        self.landed()

    def test_the_hub_is_told_of_the_first_program(self):
        for names, family in ((["codex", "claude"], "gpt"), (["claude", "codex"], "claude"), (None, "claude")):
            self.node(names)
            self.assertEqual(self.t.hub.team()["members"]["alice"]["family"], family)
        self.node(["claude", "codex"], harness_budgets={"claude": {"max_workers": 0}})         # Claude for copies only
        self.assertEqual(self.t.hub.team()["members"]["alice"]["family"], "gpt")

    def test_a_node_starts_while_its_hub_is_away_and_tells_it_later(self):
        n, family = self.node(), lambda: self.t.hub.team()["members"]["alice"]["family"]
        with patch.object(Node, "http", side_effect=HamError("away")):
            self.assertEqual(n.use(harnesses=["codex", "claude"]).name, "codex")
        self.assertEqual(family(), "claude")
        self.serve(n)
        self.assertEqual(family(), "gpt")
        with patch.object(Node, "http", side_effect=nodemod.Unauthorized("no")), self.assertRaises(HamError):
            n.use(harnesses=["claude", "codex"])                # but its no is a no

    # ---- as many at once as there is work and room for ----------------------
    def scaled(self, room, budgets, tasks, limited=()):
        """Serve `tasks` waiting tasks, each held until as many run as ever will, on a machine with memory for `room`
        workers. {program: the most it ran at once}, the most in all, and the log."""
        at, most, lines, gate, lock = {}, {}, [], threading.Event(), threading.Lock()
        path = self.t.ws.p("config.toml")               # the hub lets one person hold 8, and the node reads that
        path.write_text(path.read_text().replace("[team]\n", "[team]\nmax_leases = 8\n", 1))
        self.t.ws.freeze()
        self.t.hub.ws.cfg["team"]["max_leases"] = 8
        ids = self.post(*["research"] * tasks)
        n = self.node(["claude", "codex"], True, harness_budgets=budgets)
        held = lambda: sum(at.values())

        def agent(t):
            with lock:
                at[t["harness"]] = at.get(t["harness"], 0) + 1
                for k, v in {**at, "all": held()}.items():
                    most[k] = max(most.get(k, 0), v)
            try:
                if t["harness"] in limited:
                    return drive.Done("exit 1", {"until": time.time() + LATER, "say": "later"})
                gate.wait(120)
                fake_agent.act(t["prompt_file"][:-3] + ".json")
                return drive.Done("ok")
            finally:
                with lock:
                    at[t["harness"]] -= 1
        free = lambda **k: autoscale.HostResources(2048 + 512 * max(0, room - held()), 64)
        stop, pool, idle = threading.Event(), Pool(8), n.idle
        n.idle = lambda s: idle(min(s, 0.3))
        done = lambda: sum("handed in" in line for line in lines)
        with patch.object(autoscale, "probe_resources", free):
            th = threading.Thread(target=n.serve, daemon=True, kwargs={
                "parallel": 8, "agent": agent, "out": lines.append, "stop": stop, "pool": pool})
            th.start()
            try:
                want = min(room, tasks, sum(b["max_workers"] for k, b in budgets.items() if k not in limited))
                until(lambda: sum(v for k, v in list(at.items()) if k not in limited) == want, 90)
                time.sleep(0.5)                         # and no more than that
                gate.set()
                until(lambda: done() == len(ids), 90)
            finally:
                gate.set()
                stop.set()
                th.join(40)
        self.landed()
        return most, "\n".join(lines), pool

    def test_it_takes_as_many_tasks_as_wait_up_to_each_programs_budget(self):
        most, said, _ = self.scaled(20, {"claude": {"max_workers": 3, "quota_mode": "unlimited"},
                                         "codex": {"max_workers": 2}}, 6)
        self.assertEqual(most, {"claude": 3, "codex": 2, "all": 5}, said)
        self.assertIn("workers: claude: 0 -> 3 workers (unlimited, 6 queued, 0 running", said)

    def test_it_takes_no_more_tasks_than_the_machine_has_memory_for(self):
        most, said, _ = self.scaled(2, {"claude": {"max_workers": 4, "quota_mode": "unlimited"},
                                        "codex": {"max_workers": 4}}, 4)
        self.assertEqual(most, {"claude": 2, "all": 2}, said)           # the metered one gets what is left: nothing

    def test_when_a_program_is_out_of_usage_the_others_take_its_part_too(self):
        most, said, pool = self.scaled(20, {"codex": {"max_workers": 4, "quota_mode": "unlimited"},
                                            "claude": {"max_workers": 4}}, 5, limited=("codex",))
        self.assertEqual(most["claude"], 4, said)
        self.assertGreater(pool.rests("codex"), time.time())
        self.assertEqual((pool.rests("claude"), pool.paused), (0, 0))
        self.assertRegex(said, r"codex: \d -> 0 workers \(rate limited for \d+s more\)")


class OneProcess(Case):
    """Several projects' nodes in one `ham agent`, on the same accounts and the same machine."""

    def node(self, name, fleet=None):
        n = Node.__new__(Node)
        n.paused, n.beat_every, n.cfg, n.asked, n.by = 0, 999, {"leases": {}}, 0, []
        n.harness, n.fleet = drive.harness("codex"), fleet

        def ask(k, skip=()):
            n.asked += 1
            tid = f"{name}{n.asked}.do"
            n.cfg["leases"][tid] = {}
            return {"tasks": [{"id": tid, "role": "worker", "worktree": "/w"}]}
        n.ask, n.idle, n.beat, n.sessions = ask, lambda s: time.sleep(0.01), lambda *a, **k: {}, lambda *a, **k: {}
        n.release = lambda tid, why=None: n.cfg["leases"].pop(tid, None)
        n.submit = lambda tid: (n.cfg["leases"].pop(tid, None), {"ok": True})[1]
        return n

    def several(self, name, **cfg):
        return self.node(name, Fleet.of(cfg, drive.harness("codex"), ["codex", "claude"]))

    def serve(self, nodes, pool, done, agent=lambda t: drive.Done("ok")):
        """Serve the `nodes` until `done(the nodes that ended by themselves)`: was the whole process stopped before?"""
        stop, ended = threading.Event(), []

        def run(n):
            def work(t):
                n.by.append(t.get("harness"))
                return agent(t)
            n.serve(parallel=1, agent=work, out=lambda *a: None, stop=stop, pool=pool)
            ended.append(n)
        threads = [threading.Thread(target=run, args=(n,), daemon=True) for n in nodes]
        for th in threads:
            th.start()
        try:
            until(lambda: stop.is_set() or done(ended), 60)
            return stop.is_set()
        finally:
            stop.set()
            for th in threads:
                th.join(10)

    def test_an_account_out_of_usage_holds_back_only_what_runs_on_it(self):
        for found_by_one_without in (False, True):
            pool, alone, both = Pool(2), self.node("a"), self.several("b")
            pool.cool("codex", time.time() + LATER)         # as `serve` says it on either kind of node
            if found_by_one_without:
                pool.pause(time.time() + LATER)
            self.serve([alone, both], pool, lambda ended: len(both.by) > 3)
            self.assertEqual((alone.asked, set(both.by)), (0, {"claude"}))

    def test_a_programs_budget_holds_for_all_projects_together(self):
        nodes = [self.several(name, harness_budgets={"codex": {"max_workers": 1}}) for name in "ab"]
        looked, at, most, lock = threading.Barrier(2), [], [], threading.Lock()
        for n in nodes:                         # both look, and then both ask for a task
            n.ask = lambda k, skip=(), n=n, ask=n.ask: (n.asked or looked.wait(30), ask(k, skip))[1]

        def agent(t):
            with lock:
                at.append(t["harness"])
                most.append(sorted(at))
            until(lambda: len(most) > 1)        # until each has begun one
            with lock:
                at.remove(t["harness"])
            return drive.Done("ok")
        self.serve(nodes, Pool(2), lambda ended: len(most) > 5, agent)
        self.assertEqual(most[1], ["claude", "codex"])
        self.assertLessEqual(max(x.count("codex") for x in most), 1, most)

    def test_a_program_that_is_not_logged_in_ends_no_other_projects_node(self):
        alone = self.node("a", Fleet.of({"harness_budgets": {"claude": {}}}, drive.harness("claude")))
        both = self.several("b")
        stopped = self.serve([alone, both], Pool(2), lambda ended: ended == [alone] and len(both.by) > 3,
                             lambda t: drive.Done("ran", login="401" if t["harness"] == "claude" else None))
        self.assertEqual((stopped, alone.by, set(both.by)), (False, ["claude"], {"codex"}))

    def test_new_code_is_known_to_work_while_earlier_tasks_fill_every_program(self):
        n = self.several("a", harness_budgets={name: {"max_workers": 1} for name in ("codex", "claude")})
        n.keep, n.clone_moved = SimpleNamespace(path="marker", d="clone", wants=lambda commit: False), lambda: None
        pool, stop, kept = Pool(4), threading.Event(), []
        pool.using = {("earlier", "T1.do"): "codex", ("earlier", "T2.do"): "claude"}
        n.http = lambda *a: {}                  # the hub is there, and has nothing this node could take
        late = threading.Timer(30, stop.set)
        self.addCleanup(late.cancel)
        late.start()
        with patch.object(nodemod.selfupdate, "healthy", lambda *a: (kept.append(a), stop.set())):
            n.serve(parallel=4, out=lambda *a: None, stop=stop, pool=pool)
        self.assertEqual((kept, n.asked), ([("marker", "clone")], 0))

    def test_a_node_ends_when_it_had_nothing_to_do_for_its_idle_time(self):
        n, at = self.several("a"), []
        ask, n.ask = n.ask, lambda k, skip=(): {"tasks": []} if n.asked else ask(k, skip)
        n.serve(parallel=1, idle=1, out=lambda *a: None,
                agent=lambda t: (time.sleep(1.5), at.append(time.time()), drive.Done("ok"))[2])
        self.assertGreater(time.time() - at[0], 0.9)        # counted from the end of its task, which took longer


class Copies(Case):
    """`ham copy --harness`: a copy may run with any of its node's programs, and with no other."""

    def setUp(self):
        super().setUp()
        self.ws = SimpleNamespace(root=self.tmp, cfg={"board": {"copies": 2}, "drive": {
            "task_timeout": 60, "stream": False, "claude": self.exe("claude"), "args": [],
            **{n: {"exe": self.exe(n)} for n in ("codex", "agy", "goose")}}})

    def crew(self, difficulty="hard", harnesses=THREE, **cfg):
        """A worker's task as its node gives it out, and the Crew for its copies."""
        n = self.fleet(harnesses, **cfg)
        t = {"id": "T1.do", "attempt": 1, "role": "worker", "kind": "do", "prompt": "go", "difficulty": difficulty,
             "lease": "l"}
        self.assertEqual(n.fleet.look(n, set()).place(n, t), "")
        return n.fleet, t, Crew(n.fleet, t, 2)

    def asks(self, t, crew=None, program="claude"):
        """What the worker's `ham copy` calls (how.json) came to: [(exit code, what it printed)]."""
        done = drive.run_task(self.ws, t, logs=self.tmp / "logs", h=drive.harness(program),
                              **({"crew": crew, "copy_limit": crew.most()} if crew else {}))
        lines = [json.loads(line) for line in done.log.read_text().splitlines()]
        return [(x["code"], x["said"]) for x in lines if "asked" in x]

    def test_a_copy_runs_with_the_program_it_names_and_the_model_that_has(self):
        fleet, t, crew = self.crew(routing=RULES)
        self.how(claude=["codex", "Antigravity", None, "goose", "clod"])
        got = self.asks(t, crew)
        self.assertEqual([code for code, _ in got], [0, 0, 0, 2, 2], got)
        for (_, said), by in zip(got, ("codex", "agy", "claude")):
            self.assertIn(f"done by {by}", said)
        for (_, said), name in zip(got[3:], ("goose", "clod")):         # installed or not, it is not this node's
            self.assertIn(f"{name} is not set up on this node, which runs claude, codex, agy", said)
        worker, *copies = self.ran()
        self.assertEqual([(r["program"], r["copy"]) for r in (worker, *copies)],
                         [("claude", False), ("codex", True), ("agy", True), ("claude", True)])
        self.assertIn("-m gpt-6", " ".join(copies[0]["args"]))
        self.assertNotIn("--model", copies[1]["args"])                  # no rule names one for it
        self.assertIn("--model opus", " ".join(copies[2]["args"]))
        self.assertEqual((worker["told"], worker["others"]), (["5"], ["codex, agy"]))
        self.assertEqual(fleet.pool.copying, {"codex": 0, "agy": 0, "claude": 0})

    def test_on_a_node_without_the_settings_a_copy_runs_with_the_workers_program_only(self):
        t = {"id": "T1.do", "attempt": 1, "role": "worker", "prompt": "go", "difficulty": "hard"}
        self.how(codex=[None, "codex", "claude"])
        own, named, other = self.asks(t, program="codex")
        self.assertEqual((own[0], named[0], other[0]), (0, 0, 2))
        self.assertIn("claude is not set up on this node, which runs only codex", other[1])
        self.assertEqual([r["program"] for r in self.ran()], ["codex"] * 3)
        self.assertEqual((self.ran()[0]["told"], self.ran()[0]["others"]), ([], []))        # its prompt is as it was

    def service(self, t, crew, box=None):
        wc = drive.WorkerCopies(self.ws, t, drive.harness("claude"), self.tmp / "logs", time.time() + 60, box,
                                crew.most(), crew)
        self.addCleanup(wc.close)
        return wc

    def test_each_programs_limit_on_copies_holds_and_so_does_the_tasks(self):
        fleet, t, crew = self.crew(copies=3, harness_budgets={"codex": {"max_copies": 1}, "agy": {"max_copies": 0}})
        self.assertEqual(([crew.limit(n) for n in THREE], crew.most()), ([3, 1, 0], 3))
        wc = self.service(t, crew)
        wc.take("codex")
        with self.assertRaisesRegex(ValueError, "cap reached.*at most 1 by codex, 3 in all"):
            wc.take("codex")
        with self.assertRaisesRegex(ValueError, "allows this task no copy by agy"):
            wc.take("agy")
        wc.take("claude")
        wc.take("claude")
        self.assertEqual(fleet.pool.copying, {"codex": 1, "claude": 2})
        with self.assertRaisesRegex(ValueError, "cap reached"):
            wc.take("claude")
        wc.give("codex")
        wc.take("claude")
        self.assertEqual(fleet.pool.copying, {"codex": 0, "claude": 3})
        _, t, crew = self.crew("easy", copies=3, routing=RULES)         # the rule gives an easy task none
        self.assertEqual(crew.most(), 0)
        _, t, crew = self.crew()                                        # nobody says: as many as the run allows
        self.assertEqual([crew.limit(n) for n in THREE], [2, 2, 2])

    def test_a_copy_out_of_usage_rests_its_program_and_no_other(self):
        fleet, t, crew = self.crew()
        self.how(claude=["codex", "codex", "agy"], codex_copy="limit")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            first, again, other = self.asks(t, crew)
        self.assertEqual((first[0], again[0], other[0]), (0, 2, 0), (first, again, other))
        self.assertIn("usage limit reached", first[1])
        self.assertRegex(again[1], "codex is out of usage until .*(--harness claude)")
        self.assertIn("a copy could not be done: codex is out of usage", out.getvalue())
        self.assertGreater(fleet.pool.rests("codex"), time.time() + 1000)       # it takes no task either
        self.assertEqual((fleet.pool.rests("claude"), fleet.pool.paused), (0, 0))

    def test_a_copy_runs_in_the_sandbox_of_its_own_program(self):
        fleet, t, crew = self.crew()
        fleet.boxes = {n: {"read": [n]} for n in ("claude", "codex")}
        wc, got = self.service(t, crew, fleet.box("claude")), []

        def run(ws, sub, h=None, box=None, **kw):
            got.append((h.name, box))
            done = drive.Done("ok")
            done.log = self.tmp / "none"
            return done
        with patch.dict(os.environ, HAM_COPY_SOCKET=wc.path), patch.object(drive, "run_task", run):
            for name in ("codex", None):
                drive.worker_copy("part", name)
            with self.assertRaises(HamError):               # it has none: it never runs without for that
                drive.worker_copy("part", "agy")
        self.assertEqual(got, [("codex", {"read": ["codex"]}), ("claude", {"read": ["claude"]})])

    def test_a_node_that_scales_itself_gives_the_copies_its_machine_has_room_for(self):
        free = [64 * 1024]
        self.patch(patch.object(Fleet, "LOOK_EVERY", 0))
        self.patch(patch.object(autoscale, "probe_resources", lambda **k: autoscale.HostResources(free[0], 64)))
        budgets = {"claude": {"quota_mode": "unlimited", "max_copies": 8}, "codex": {"max_copies": 4}}
        for difficulty, want in (("hard", [8, 2]), ("medium", [4, 1]), ("easy", [0, 0])):
            fleet, t, crew = self.crew(difficulty, ("claude", "codex"), scale=True, harness_budgets=budgets)
            self.assertEqual([crew.limit("claude"), crew.limit("codex")], want, difficulty)
        fleet, t, crew = self.crew("hard", ("claude", "codex"), scale=True, harness_budgets=budgets, routing={"rules": [
            {"difficulty": "hard", "copies": 3}]})
        self.assertEqual(crew.limit("claude"), 3)               # never more than the task's rule gives it
        free[0] = 2048 + 512                                    # memory for one more agent
        self.assertEqual(crew.limit("claude"), 1)
        free[0] = 64 * 1024
        for unlimited, want in ((False, 3), (True, 6)):         # no budget says how many: the rule is not cut to 2
            fleet, t, crew = self.crew("hard", ("claude",), scale=True, routing={"rules": [{"kind": "do", "copies": 6}]},
                                       harness_budgets={"claude": {"quota_mode": "unlimited"} if unlimited else {}})
            self.assertEqual(crew.limit("claude"), want)        # a metered program gives half, as autoscale.py has it

    def test_the_copies_of_all_workers_together_stay_within_the_machine(self):
        budgets = {"claude": {"quota_mode": "unlimited", "max_copies": 4}, "codex": {"max_copies": 0}}
        self.patch(patch.object(Fleet, "LOOK_EVERY", 0))
        for machine, full in ((autoscale.HostResources(64 * 1024, 7), "CPUs carry no more agents"),     # room for 6
                              (autoscale.HostResources(2048 + 6 * 512, 64, ram_measured=False),
                               "free memory holds no more agents")):
            with patch.object(autoscale, "probe_resources", lambda **k: machine):
                fleet, t, crew = self.crew("hard", ("codex", "claude"), scale=True, harness_budgets=budgets)
                fleet.pool.using = {("p", "T1.do"): "codex", ("p", "T2.do"): "codex"}
                one, two = self.service(t, crew), self.service({**t, "id": "T2.do"}, crew)
                self.assertEqual(crew.limit("claude"), 3)       # each worker's; for both it would make 8 agents
                for wc in (one, one, one, two):
                    wc.take("claude")
                with self.assertRaisesRegex(HamError, full):
                    two.take("claude")
                self.assertEqual((fleet.pool.copying, two.running), ({"claude": 4}, {"claude": 1}))
                one.give("claude")
                two.take("claude")

    def test_a_worker_is_told_of_no_program_that_can_do_it_no_copy(self):
        fleet, t, crew = self.crew(copies=3, harness_budgets={"agy": {"max_copies": 0}})
        self.assertEqual((crew.others("claude"), crew.others("codex")), (["codex"], ["claude"]))
        with self.assertRaisesRegex(ValueError, r"no copy by agy now \(the limit is 0\): have .*`--harness claude`"):
            self.service(t, crew).take("agy")
        fleet.pool.cool("codex", time.time() + LATER)
        self.assertEqual(crew.others("claude"), [])
        self.how()
        self.asks(t, crew)
        self.assertEqual([(r["told"], r["others"]) for r in self.ran()], [(["3"], [])])

    def test_the_command_passes_the_program_on(self):
        got = []
        with patch.object(drive, "worker_copy", lambda *a: got.append(a) or {"output": "x", "summary": "y"}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for flags in ([], ["--harness", "codex"]):
                self.assertEqual(cli.main(["copy", "--prompt", "part", *flags]), 0)
        self.assertEqual(got, [("part", None), ("part", "codex")])


class Ready(Case):
    """What a node looks at before it takes tasks: each program by itself."""

    def setUp(self):
        super().setUp()
        self.patch(patch.object(drive, "probe_sandbox", return_value=drive.Probe("full")))
        self.patch(patch.object(drive, "no_netns", return_value=""))
        self.asked, self.broken = {}, ()
        self.patch(patch.object(drive, "probe_commands", self.probe))

    def probe(self, h, base, args, box, where):
        self.asked[h.name] = box
        return (False, "it ran no command") if h.name in self.broken else (True, "")

    def ready(self, harnesses=THREE, missing=(), **kw):
        exe = lambda n: json.dumps("/nowhere/" + n if n in missing else sys.executable)
        n = self.joined(f"[drive]\nclaude = {exe('claude')}\n"
                        + "".join(f"[drive.{x}]\nexe = {exe(x)}\n" for x in THREE[1:]))
        n.use(harnesses=list(harnesses))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.box = n.ready(**kw)
        self.said = out.getvalue()
        return n

    def test_each_program_gets_a_sandbox_of_its_own_and_is_tried_in_it(self):
        n = self.ready(("claude", "codex"), mode="closed")
        for name, host, other in (("claude", "api.anthropic.com", "api.openai.com"),
                                  ("codex", "api.openai.com", "api.anthropic.com")):
            box = n.fleet.box(name)
            self.assertIs(self.asked[name], box)
            self.assertIn(host, json.dumps(box["egress"]["allow"]))
            self.assertNotIn(other, json.dumps(box["egress"]["allow"]))
        self.assertIs(self.box, n.fleet.box("claude"))
        self.assertIsNone(self.ready(sandbox=False).fleet.box("codex"))         # --no-sandbox: for all of them
        with self.assertRaises(KeyError):               # on a node with sandboxes no program is ever without one
            n.fleet.box("agy")

    def runs(self, n, *programs):
        """What drive.run_task is given for the task T1.do with each of the `programs`."""
        n.fleet.pool, n.beat = Pool(2), lambda *a, **k: None
        wt, got = n.dir / "wt" / "T1.do", []
        (wt / ".hamstercule").mkdir(parents=True)
        (wt / ".hamstercule" / "config.toml").write_text("[board]\ncopies = 3\n")
        with patch.object(drive, "run_task", lambda ws, t, **kw: got.append(kw) or drive.Done("ok")), \
                contextlib.redirect_stdout(io.StringIO()):
            for name in programs:
                n.headless({"id": "T1.do", "attempt": 1, "role": "worker", "worktree": str(wt), "lease": "l",
                            "harness": name, "copies": None})
        return got

    @unittest.skipUnless(sys.platform.startswith("linux"), "only Linux says when a process started")
    def test_an_agent_left_at_a_task_is_ended_when_another_program_goes_on_with_it(self):
        n = self.ready(("claude", "codex"))
        left = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(left.kill)
        n.sessions("T1.do", lease="l", harness="codex", state="running", pid=left.pid, start=drive.proc_start(left.pid))
        self.assertEqual([kw["h"].name for kw in self.runs(n, "claude")], ["claude"])
        self.assertEqual(left.wait(10), -signal.SIGKILL)

    def test_a_task_runs_with_its_program_in_the_sandbox_of_that_program(self):
        n = self.ready(("claude", "codex"))
        got = self.runs(n, "codex", "claude")
        self.assertEqual([(kw["h"].name, kw["copy_limit"], kw["crew"].names) for kw in got],
                         [("codex", 3, ["claude", "codex"]), ("claude", 3, ["claude", "codex"])])
        self.assertIs(got[0]["box"], n.fleet.box("codex"))
        self.assertIs(got[1]["box"], n.fleet.box("claude"))
        self.assertIsNot(got[0]["box"], got[1]["box"])

    def test_a_program_that_cannot_run_here_is_left_out_and_the_others_work(self):
        for why, kw in (("agy is not installed here", {"missing": ["agy"]}), ("agy cannot run a shell command", {}),
                        ("which hosts agy needs is not known", {"mode": "closed"})):
            self.broken = () if kw else ("agy",)
            n = self.ready(**kw)
            self.assertEqual(list(n.fleet.programs), ["claude", "codex"])
            self.assertIn(f"WARNING: agy takes none of this node's tasks: {why}", self.said)
        n = self.ready(missing=["claude"])
        self.assertEqual((list(n.fleet.programs), n.harness.name), (["codex", "agy"], "codex"))     # the next leads
        self.assertIs(self.box, n.fleet.box("codex"))

    def test_a_node_none_of_whose_programs_can_run_takes_no_task(self):
        with self.assertRaisesRegex(HamError, r"(?s)none of this node's agent programs can run here:.*claude: claude is "
                                              r"not installed here.*codex: codex is not installed here"):
            self.ready(("claude", "codex"), missing=THREE)


class Commands(Case):
    """`ham agent`, in a terminal and in the background, and `ham join` again."""

    def background(self, n, *flags, code=0):
        """(--harness and --parallel of the service that `ham agent --background` starts, what it printed)"""
        got = []
        start = lambda proj, harness, parallel, *a, **k: got.append((harness, parallel)) or ""
        with patch.object(service, "start", start), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(["-C", str(n.proj), "agent", "--background", "--no-sandbox", *flags]), code,
                             out.getvalue())
        return got[0] if got else None, out.getvalue()

    def test_the_background_agent_reads_them_from_node_json(self):
        n = self.joined()
        before = self.kept(n)
        self.assertEqual(self.background(n)[0], ("", 2))
        self.assertEqual(self.background(n, "--harness", "codex", "--parallel", "3")[0], ("codex", 3))
        self.assertEqual(self.kept(n), before)                          # nothing asked for, nothing written
        start, said = self.background(n, "--harnesses", "claude, antigravity", "--autoscale")
        self.assertEqual(start, ("", 8))
        self.assertIn("kept in node.json: agent programs claude, agy; autoscale on", said)
        self.assertEqual(self.kept(n), {**before, "harnesses": ["claude", "agy"], "autoscale": True})
        self.assertEqual(self.background(n)[0], ("", 8))
        self.assertEqual(self.background(n, "--no-autoscale")[0], ("", 2))
        self.assertEqual(self.background(n, "--harness", "codex", "--harnesses", "claude,codex")[0], ("", 2))
        self.assertEqual(self.kept(n), {**before, "harnesses": ["codex", "claude"], "autoscale": False})
        n = self.joined(autoscale={"hold_seconds": 5, "max_total_workers": 6})
        self.assertEqual(self.background(n, "--no-autoscale")[0], ("", 2))
        self.assertEqual(self.background(n, "--autoscale")[0], ("", 6))
        self.assertEqual(self.kept(n)["autoscale"], {"hold_seconds": 5, "max_total_workers": 6, "enabled": True})

    def test_what_the_background_agent_could_not_start_with_is_refused_and_not_kept(self):
        n = self.joined()
        before = self.kept(n)
        self.assertIn("unknown agent program 'clod'", self.background(n, "--harnesses", "claude,clod", code=2)[1])
        self.assertEqual(self.kept(n), before)
        n = self.joined(harness_budgets={"codex": {"max_workers": -1}})
        start, said = self.background(n, code=2)
        self.assertIsNone(start)
        self.assertIn("max_workers", said)
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(["agent", "--harnesses", " , "])
        self.assertIn("name the agent programs", err.getvalue())
        n = self.joined()
        before = self.kept(n)
        said = self.background(n, "--harnesses", "claude,codex", "--parallel", "0", code=2)[1]
        self.assertIn("--parallel must be", said)
        self.assertEqual(self.kept(n), before)

    def terminal(self, *flags, **cfg):
        """(what `ham agent` printed, its node, its pool, the `parallel` it serves with)"""
        exe = json.dumps(sys.executable)
        n = self.joined(f"[drive]\nclaude = {exe}\n[drive.codex]\nexe = {exe}\n", **cfg)
        got, quiet = {}, lambda *a, **k: None

        def serve(nodes, run, stop, mark=None, out=print, pool=None):
            got.update(node=nodes[0], pool=pool)
            run(nodes[0])
        with patch.multiple(Node, sync=quiet, materialise=quiet, setup_here=quiet, register=quiet,
                            serve=lambda n, **kw: got.update(kw) or 0), \
                patch.object(cli, "_serve_nodes", serve), patch.object(cli, "_term_is_interrupt", quiet), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["-C", str(n.proj), "agent", "--no-sandbox", "--no-self-update", *flags]), 0)
        self.assertEqual(got["pool"].slots, got["parallel"])
        return out.getvalue(), got["node"], got["parallel"]

    def test_the_line_an_agent_starts_with_says_what_it_runs(self):
        for flags, cfg, by, parallel in (
                ((), {}, "claude", 2), (("--parallel", "3"), {}, "claude", 3),
                (("--harnesses", "claude,codex"), {}, "claude or codex (in this order of preference)", 2),
                ((), {"harnesses": ["claude", "codex"], "routing": {"rules": [{"kind": "do", "harness": "codex"}]}},
                 "claude or codex (by 1 routing rule)", 2),
                (("--autoscale",), {}, "claude (as many at once as the work, the budgets and this machine allow)", 8),
                (("--no-autoscale",), {"autoscale": True}, "claude", 2),
                (("--harness", "codex"), {"harnesses": ["claude", "codex"]}, "codex", 2)):
            with self.subTest(flags=flags, cfg=cfg):
                said, n, at_once = self.terminal(*flags, **cfg)
                self.assertIn(f"each task done by {by}, with no sandbox", said)
                self.assertIn(f"up to {parallel} task(s) at once", said)
                self.assertEqual((at_once, n.fleet is None), (parallel, by in ("claude", "codex")))
                self.assertNotIn("harnesses", {k: v for k, v in self.kept(n).items() if k not in cfg})      # not kept

    def test_joining_again_keeps_them(self):
        both = ["codex", "claude"]                      # the clone joined with claude: naming that again moves nothing
        mine = {"routing": RULES, "harness_budgets": {"codex": {"max_workers": 1}}, "autoscale": True}
        for given, first in (({}, both), ({"harness": "claude"}, both), ({"harness": "codex"}, both),
                             ({"harness": "agy"}, ["agy", *both])):
            n = self.joined(harnesses=both, **mine)
            sh(n.proj, "init", "-q")
            with patch.object(Node, "http", return_value={}), patch.object(Node, "register", return_value={"ok": True}), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                nodemod.join(n.proj, "alice", hub="http://127.0.0.1:9", token="k", **given)
            now = self.kept(n)
            self.assertEqual({k: now.get(k) for k in nodemod.FLEET}, {"harnesses": first, **mine})
            self.assertIn(f"kept from this clone's node.json: harnesses {', '.join(first)}; routing; harness_budgets; "
                          "autoscale", out.getvalue())
        n = self.joined()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(nodemod.fleet_again(n.dir / "node.json"), {})
            self.assertEqual(nodemod.fleet_again(self.tmp / "none.json"), {})
        self.assertEqual(out.getvalue(), "")

    def test_the_background_agent_that_joining_starts_has_them_too(self):
        args = SimpleNamespace(background=True, no_background=False, no_sandbox=True)
        for cfg, more in (({}, {}), ({"harnesses": ["claude", "codex"]}, {}), ({"autoscale": True}, {"parallel": 8}),
                          ({"autoscale": {"max_total_workers": 5}}, {"parallel": 5})):
            n, got = self.joined(**cfg), []
            with patch.object(service, "start", lambda proj, **kw: got.append(kw) or "started"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli._offer_background(n.proj, "claude", args), (0, True))
            self.assertEqual(got, [{"sandbox": False, "binds": (), **more}])
        n = self.joined(harness_budgets={"codex": {"max_workers": -1}})
        with patch.object(service, "start", side_effect=AssertionError), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli._offer_background(n.proj, "claude", args), (1, False))
        self.assertIn("not started in the background: node.json: codex: max_workers", out.getvalue())


class Families(Case):
    """A finished task is recorded under the model family of the program that ran it, not the node's first one."""

    def test_a_draft_codex_wrote_is_gpt_and_a_codex_only_large_gain_is_held_back(self):
        from test_team import Team

        t = Team(self.tmp, names=("alice", "bob", "carol"), rounds=1)
        self.addCleanup(t.close)
        alice, bob, carol = (t.nodes[n] for n in ("alice", "bob", "carol"))
        team = t.hub.team()
        team["members"]["bob"]["family"] = "gpt"
        team["members"]["carol"]["family"] = "gemini"
        t.hub.save_team(team)
        alice.use(harnesses=["claude", "codex"])
        self.assertEqual(t.hub.team()["members"]["alice"]["family"], "claude")
        t.play(until=lambda v: v["phase"] == "prove", nodes=[alice])
        with t.ws.lock():
            st = t.ws.state()
            st["gains"] = [0.5, 1.0]
            t.ws.save_state(st)
        # alice runs every draft with codex, reporting no model in `ran`.
        for _ in range(20):
            if t.hub.cycle(now=t.clock)["phase"] == "verify":
                break
            got = alice.next(4)["tasks"]
            for task in got:
                tid = task["id"]
                fake_agent.act(str(alice.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
                alice.heard_model(task, None, "codex")
                self.assertTrue(alice.submit(tid)["ok"], tid)
            if not got:
                t.clock += t.hub.cfg("spread_seconds") + 1
        self.assertEqual(t.ws.state()["phase"], "verify")
        # `wrote` uses the recorded family (gpt), so bob (gpt) waits while carol (gemini) is around.
        t.hub.handle([{"proto": hubmod.PROTO, "node": "carol", "seq": 0, "type": "ping", "body": {}}], now=t.clock)
        self.assertEqual(bob.next(4)["tasks"], [])
        t.clock += 3600                                     # past spread and solo fallback; bob/carol stay on roster
        saw_verify = False
        for _ in range(20):
            if t.hub.cycle(now=t.clock)["done"]:
                break
            got = alice.next(4)["tasks"]
            saw_verify |= bool(got)
            for task in got:
                tid = task["id"]
                fake_agent.act(str(alice.dir / "wt" / tid / ".hamstercule" / "prompts" / f"{tid}.json"))
                alice.heard_model(task, None, "codex")
                self.assertTrue(alice.submit(tid)["ok"], tid)
            if not got:
                t.clock += 60
        self.assertTrue(saw_verify)
        rec = t.ws.record()
        self.assertTrue(rec)
        self.assertEqual({e.get("family") for e in rec}, {"gpt"})
        held = [e for e in rec if e.get("held_back")]
        self.assertTrue(held)
        self.assertTrue(all("own model family (gpt)" in e["held_back"] and "needs one of another family" in e["held_back"]
                            for e in held))
        # Direct check: an alias verifier ("codex"/"openai") does not satisfy another-family review, claude does.
        st = t.ws.state()
        st.update(gains=[0.5, 1.0], round=1)
        st["tasks"] = {"R001.prove.P1": {"node": "alice", "family": "gpt"}}
        for families, want in (({"codex"}, "rejected"), ({"openai"}, "rejected"), ({"claude"}, "accepted")):
            e = {"round": 1, "slot": "P1", "gate_score": -9.5, "status": "accepted", "objections": []}
            engine.hold(t.ws, st, e, families)
            self.assertEqual(e["status"], want, families)
        self.assertEqual(engine.who(t.ws, st, "R001.prove.P1")["family"], "gpt")

    def test_board_tasks_and_reviews_record_the_program_family_and_validate_it(self):
        t = BoardTeam(self.tmp, names=("alice", "bob", "carol"))
        self.addCleanup(t.close)
        cfg_path = t.ws.p("config.toml")
        text = cfg_path.read_text()
        text += "\n[board.dispatch]\nenabled = true\nbandit = true\n"
        text += "\n[board.review_gate]\nenabled = true\non_hard = true\n"
        cfg_path.write_text(text)
        t.ws.freeze()
        t.hub.ws.cfg["board"]["dispatch"].update(enabled=True, bandit=True)
        t.hub.ws.cfg["board"]["review_gate"].update(enabled=True, on_hard=True)
        team = t.hub.team()
        team["members"]["bob"]["family"] = "gpt"
        team["members"]["carol"]["family"] = "gemini"
        t.hub.save_team(team)
        alice, carol = t.nodes["alice"], t.nodes["carol"]
        alice.use(harnesses=["claude", "codex"])
        self.assertEqual(t.hub.team()["members"]["alice"]["family"], "claude")
        # Alice takes a hard board task, runs codex (no model reported), and submits via Fleet.
        tid = t.post("hard change", difficulty="hard", check="tests")
        t.hub.cycle(now=t.clock)
        task = alice.next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json",
                       {"worker": {tid: {"append": {"calc.py": "\ndef mul(a, b): return a * b\n"}}}})
        alice.ran_family[task["id"]] = alice.fleet.families()["codex"]
        self.assertTrue(alice.submit(task["id"])["ok"])
        t.hub.handle([{"proto": hubmod.PROTO, "node": "carol", "seq": 0, "type": "ping", "body": {}}], now=t.clock)
        for _ in range(5):
            t.hub.cycle(now=t.clock)
            if t.board()["items"][tid]["state"] == "review":
                break
        item = t.board()["items"][tid]
        self.assertEqual(item["state"], "review")
        self.assertEqual(item["brought"]["family"], "gpt")
        self.assertEqual(board.family_of(t.hub, item), "gpt")
        self.assertEqual(item["gate"]["family"], "gpt")
        # Bandit tally counts the finished attempt under gpt, not claude.
        board.came_to(t.hub, tid, item, True)
        self.assertEqual(board.bandit(t.ws).counts("do", "hard", "gpt"), (1, 0))
        self.assertEqual(board.bandit(t.ws).counts("do", "hard", "claude"), (0, 0))
        # A reviewer registered as claude who runs codex and accepts a gpt change is caught as same-family.
        rev_task = f"{tid}.review"
        st = t.board()
        rev_rec = st["tasks"][rev_task]
        rev_rec.update(state="submitted", node="alice", family="gpt")
        verdict = {"verdict": "accept", "summary": "ok", "objections": []}
        board.reviewed(t.hub, st, tid, item, rev_rec, verdict, t.clock)
        self.assertEqual(item["state"], "integrating")
        self.assertEqual(t.events("review_skipped")[-1]["task"], tid)
        # Rejected review by claude-registered alice running codex logs gpt.
        item.update(state="review", gate={"family": "claude", "before": []}, reviews=[])
        st["tasks"][rev_task] = {**rev_rec, "state": "submitted", "node": "alice", "family": "gpt"}
        bad = {"verdict": "reject", "summary": "bug", "objections": [{"severity": "major", "text": "bad"}]}
        board.reviewed(t.hub, st, tid, item, st["tasks"][rev_task], bad, t.clock)
        self.assertEqual(item["reviews"][-1]["family"], "gpt")
        self.assertEqual(t.events("task_reviewed")[-1]["family"], "gpt")
        self.assertIn("(alice, gpt)", item["why"][0])
        self.assertEqual(carol.cfg["leases"], {})

    def test_missing_or_invalid_sent_family_falls_back_and_aliases_canonicalize(self):
        t = BoardTeam(self.tmp, names=("alice",))
        self.addCleanup(t.close)
        alice = t.nodes["alice"]
        # Single-program node sends no `family` field on submit.
        sent = []
        send = alice.send
        alice.send = lambda kind, body: (sent.append((kind, body)), send(kind, body))[1]
        tid = t.post("note one")
        t.hub.cycle(now=t.clock)
        task = alice.next(1)["tasks"][0]
        fake_agent.act(task["prompt_file"][:-3] + ".json")
        self.assertTrue(alice.submit(task["id"])["ok"])
        t.hub.cycle(now=t.clock)
        sub_body = next(b for k, b in sent if k == "submit")
        self.assertNotIn("family", sub_body)
        self.assertEqual(board.family_of(t.hub, t.board()["items"][tid]), "claude")
        # Hub validates submitted `family`: invalid values are dropped, aliases canonicalize.
        for bad in ("<img src=x>", "a\nb", " gpt ", "gpt\n", "x" * 41, "", 123, ["gpt"], None):
            self.assertEqual(hubmod.submitted_family(bad), "", repr(bad))
        self.assertEqual(hubmod.submitted_family("codex"), "gpt")
        self.assertEqual(hubmod.submitted_family("GPT"), "gpt")
        self.assertEqual(hubmod.submitted_family("agy"), "gemini")
        # With HAM_FAMILY set on a Fleet node, only the first program uses it.
        alice.use(harnesses=["claude", "codex"])
        os.environ["HAM_FAMILY"] = "anthropic"
        self.assertEqual(alice.fleet.families(), {"claude": "anthropic", "codex": "gpt"})
        # Invalid family sent over submit leaves the registered family in place.
        tid2 = t.post("note two")
        t.hub.cycle(now=t.clock)
        task2 = alice.next(1)["tasks"][0]
        fake_agent.act(task2["prompt_file"][:-3] + ".json")
        alice.ran_family[task2["id"]] = "<img src=x>"
        self.assertTrue(alice.submit(task2["id"])["ok"])
        t.hub.cycle(now=t.clock)
        item2 = t.board()["items"][tid2]
        self.assertNotIn("family", item2["brought"])
        self.assertEqual(board.family_of(t.hub, item2), "claude")


if __name__ == "__main__":
    unittest.main()
