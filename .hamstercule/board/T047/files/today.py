# What the board does after a landed task is reverted on ham/main: T1 lands, T2 waits for T1, T3 is unrelated, then
# `git revert` of T1. Run from the repository root; the first argument is what goes into [board] of config.toml.
import json
import sys
import tempfile
from pathlib import Path

sys.path[:0] = [".", "tests"]
from hamstercule import board, messages  # noqa: E402
from test_board import MUL, BoardTeam, sh  # noqa: E402

GIT = ("-c", "user.name=owner", "-c", "user.email=owner@localhost")


def revert(t, commit):
    """`git revert` on ham/main, as the owner would: in a worktree of their own on the hub machine."""
    with tempfile.TemporaryDirectory() as d:
        sh(t.ws.root, "worktree", "add", "-q", d + "/w", "ham/main")
        sh(d + "/w", *GIT, "revert", "--no-edit", commit)
        sh(t.ws.root, "worktree", "remove", "--force", d + "/w")
    return sh(t.ws.root, "rev-parse", "ham/main")


settings = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
with tempfile.TemporaryDirectory() as tmp:
    t = BoardTeam(tmp, names=("alice", "bob"), board={"triage": False, **settings})
    a = t.post("add mul", check="tests", scope=["calc.py"])
    b = t.post("use mul", check="tests", deps=[a], scope=["use.py"])
    c = t.post("write notes", check="tests", scope=["NOTES.md"])
    landed = lambda st: st["items"][a]["state"] == "completed"
    t.go({"worker": {a: {"append": {"calc.py": MUL}}}}, until=landed, nodes=[t.nodes["alice"]])
    x = t.board()["items"][a]
    print("landed", a, x["landed"][:10], "| revert", revert(t, x["landed"])[:10])
    t.hub.cycle(now=t.clock)
    print("mul on ham/main after the revert:", "def mul" in sh(t.ws.root, "show", "ham/main:calc.py"))
    print("counted by board.reverted():", x["landed"] in board.reverted(t.ws))
    for who in ("alice", "bob"):
        print(who, "is given", [k["id"] for k in t.nodes[who].next(1)["tasks"]])
    print(board.text(t.ws, t.board()))
    for i in (a, b, c):
        print(i, "notes:", [m["text"] for m in messages.read(t.ws, i)])
    t.close()
