"""Is Linux as it was? What drive.py before the change (old_drive.py: `git show 3c9a5f3:hamstercule/drive.py`, laid next to this
file) and after it answer to the same calls on Linux: every message, and the whole bubblewrap command for each agent
program. Run from the repository's root."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

assert sys.platform.startswith("linux")
sys.path.insert(0, os.getcwd())
shutil.copyfile(Path(__file__).resolve().parent / "old_drive.py", "hamstercule/_old_drive.py")
from hamstercule import _old_drive as old, drive as new  # noqa: E402
os.remove("hamstercule/_old_drive.py")

for name in [n for n in os.environ if n.endswith(("_CONFIG_DIR", "_HOME"))]:
    del os.environ[name]
top = Path(tempfile.mkdtemp()).resolve()
home, proj = top / "home", top / "home/proj"
os.environ["HOME"] = str(home)
wt, long = proj / ".ham-node/wt/T1.do", proj / ("d" * 200)
count = 0


def fresh():
    """The same home directory for each call: `sandbox` makes what is missing in it."""
    shutil.rmtree(home, ignore_errors=True)
    files = [wt / ".git", long / ".git", proj / ".ham-node/var/x", proj / ".ham-node/host/x", home / ".ssh/id",
             home / ".claude.json", home / ".claude/projects/-other/memory/x", home / ".local/bin/tool",
             home / ".gemini/antigravity-cli/bin/agentapi"]
    for h in new.HARNESSES.values():
        for state in (p for spec in h.state for p in new.expand(spec)):
            files += [state / "history.jsonl", state / "mine/run.sh", state / "deep/a/b/tool.py"]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}")


def same(what, call):
    global count
    got = []
    for d in (old, new):
        fresh()
        try:
            got.append(call(d))
        except d.HamError as e:
            got.append(f"HamError: {e}")
    assert got[0] == got[1], f"{what}:\n  before {got[0]}\n  after  {got[1]}"
    count += 1
    print("same", what, "|", str(got[1])[:110])


def told(d, probe=(), netns=None, ask=None):
    d._probed[:] = [d.Probe(*probe)] if probe else []
    d._netns[:] = [] if netns is None else [netns]
    return ask(d)


same("HOW_TO_SANDBOX", lambda d: d.HOW_TO_SANDBOX)
same("a fresh probe", lambda d: (lambda p: (p.level, p.drop, p.error))(d.probe_sandbox(fresh=True)))
same("no sandbox", lambda d: told(d, ("", (), "why not"), ask=lambda d: d.need_sandbox()))
same("no network namespace", lambda d: told(d, ("full",), "why not", lambda d: d.need_netns()))
for way in (None, {"mode": "log"}, {"mode": "closed"}, {"mode": "x"}):
    same(f"egress {way}", lambda d: told(d, ("full",), "why not", lambda d: d.egress_mode({"egress": way})))
for name in new.HARNESSES:
    for cwd in (wt, long):
        for closed in (False, True):
            same(f"{name} {cwd.name[:5]} closed={closed}", lambda d: told(d, ("full",), "", lambda d: d.sandbox(
                cwd, [proj, home / "missing"], [proj / ".ham-node/var"], [cwd / ".git"], proj / ".ham-node/host/c.json",
                d.HARNESSES[name], proj / ".ham-node/host/cache", scratch=proj / ".ham-node/host/s", closed=closed)))
print(f"OK: {count} answers the same")
shutil.rmtree(top)
