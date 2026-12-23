"""A live run with every opt-in table on: `ham hub serve` and two `ham agent` processes, of the families claude and gpt.
From the repository root: python3 live.py. The agents are tests/fake_agent.py; the first review rejects."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path[:0] = ["tests", "."]
os.environ.pop("HAM_ROOT", None)
from hamstercule import board, hub as hubmod  # noqa: E402
from hamstercule.ws import Workspace  # noqa: E402
from test_board import MUL, board_project  # noqa: E402
from test_orchestration_integration import DISPATCH, GATE, TOPOLOGY  # noqa: E402
from test_team import sh, stop  # noqa: E402

here, tmp = Path.cwd(), Path(tempfile.mkdtemp())
exe = str(here / "bin" / "ham")


def ham(cwd, *args, **env):
    p = subprocess.run([exe, *args], cwd=cwd, capture_output=True, text=True, timeout=120, env={**os.environ, **env})
    if p.returncode:
        raise SystemExit(f"ham {' '.join(args)}\n{p.stdout}\n{p.stderr}")
    return p.stdout


ws, remote = board_project(tmp, board={"hot": ["calc.py"]}, autonomy={"review_online_window_seconds": 30})
config = ws.p("config.toml")
config.write_text(config.read_text().replace("[team]\n", "[team]\nallow_unverified = true\n", 1)
                  + DISPATCH + "bandit = true\nsoft_reserve_seconds = 20\n" + GATE + "wait_alternate_seconds = 30\n" + TOPOLOGY)
ham(ws.root, "freeze")
sh(ws.root, "commit", "-qam", "tables")
sh(ws.root, "push", "-q", "origin", "main")
ham(ws.root, "hub", "init")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{s.getsockname()[1]}"
said = ham(ws.root, "hub", "password", "--url", url)
password = next(ln.split()[-1] for ln in said.splitlines() if ln.startswith("the run's password:"))
(tmp / "scenario.json").write_text(json.dumps({"worker": {"T001": {"append": {"calc.py": MUL}}},
                                               "reviewer": {"T001": ["mul has no test of its own", "accept"]}}))
procs, logs = [], {}


def start(name, cwd, *args, **env):
    logs[name] = tmp / f"{name}.log"
    procs.append(subprocess.Popen([exe, *args], cwd=cwd, stdout=logs[name].open("w"), stderr=subprocess.STDOUT,
                                  env={**os.environ, **env}))


def settled(want):
    end = time.time() + 240
    while time.time() < end:
        st = board.load(Workspace(ws.root))
        if len(st["items"]) == want and all(x["state"] == "completed" for x in st["items"].values()):
            return True
        time.sleep(0.5)
    return False


try:
    start("hub", ws.root, "hub", "serve", "--port", url.rsplit(":", 1)[1], "--every", "1")
    while url not in logs["hub"].read_text():
        time.sleep(0.1)
    for name, family in (("claude", "claude"), ("codex", "gpt")):
        sh(tmp, "clone", "-q", str(remote), str(tmp / name))
        env = {"HAM_FAMILY": family, "HAM_PASSWORD": password, "HAM_NO_ASK": "1", "FAKE_SCENARIO": str(tmp / "scenario.json")}
        ham(tmp / name, "join", "--hub", url, "--name", name, "--owner", name, "--no-setup", "--no-background",
            "--no-sandbox", "--agent-cmd", f"{sys.executable} {here / 'tests' / 'fake_agent.py'} -p {{prompt}}", **env)
        start(name, tmp / name, "agent", "--parallel", "1", "--no-sandbox", "--no-self-update", **env)
    time.sleep(3)                       # both agents are idle, and have asked for work
    ham(ws.root, "task", "add", "--title", "add mul", "--check", "tests")
    ham(ws.root, "task", "add", "--title", "note it", "--check", "tests")
    ok = settled(2)
    procs.pop().send_signal(2)          # codex stops: nobody of another family is left to ask
    time.sleep(3)
    ham(ws.root, "task", "add", "--title", "a comment on add", "--check", "tests")
    (tmp / "scenario.json").write_text(json.dumps({"worker": {"T003": {"append": {"calc.py": "\n# add\n"}}}}))
    ok = settled(3) and ok
finally:
    for p in procs:
        stop(p)
events = ws.read_jsonl(ws.p("events.jsonl"))
t0 = next(e["t"] for e in events if e["event"] == "task_posted")
for e in events:
    if e["t"] >= t0 and e["event"] in ("leased", "checked", "review_asked", "task_reviewed", "review_skipped", "task_completed",
                                       "task_sent_back", "step_failed", "lease_expired"):
        print(f"+{e['t'] - t0:>3}s  {hubmod.log_line(e)}" + (f"  [{e['dispatch']}]" if e.get("dispatch") else ""))
print("bandit:", json.dumps(ws.read_json(ws.p("local", "bandit.json"))["buckets"]))
print(board.text(ws, board.load(Workspace(ws.root))))
print("ham/main calc.py:", repr(sh(remote, "show", "ham/main:calc.py")))
if not ok:
    print(*(f"\n== {n}\n{p.read_text()[-3000:]}" for n, p in logs.items()))
sys.exit(0 if ok else 1)
