"""Break the change in one way at a time, in a copy, and see whether the new tests notice.
From the repository root: python3 mutants.py <part> <of how many>"""
import os
import shutil
import subprocess
import sys
import tempfile

H, B = "hamstercule/hub.py", "hamstercule/board.py"
M = [       # what is broken, the tests that should notice, the file, the code, what it becomes
    ("a task is kept for a silent node", "Affinity", H, "places > 0 and abs(now - asked) < ASKED and", "places > 0 and"),
    ("and not for a session that waits", "Affinity", H, "self.asking[node] = (now, (self.asking.get(node) or (0, 0))[1])", "pass"),
    ("and for a full one", "Affinity", H, "places = min(want - leased.count(n),", "places = min(want,"),
    ("and more of them than it has places for", "Affinity", H, 'if len(n["tasks"]) < n["places"]', "if True"),
    ("and one that it gave back", "Affinity", H, 'if "leased_at" in rec:', "if False:"),
    ("and for a node behind the hub's code", "Affinity", H, "and not self.node_stale(n, now=now)[0]:\n                free", "and True:\n                free"),
    ("and such a node takes what is kept for its family", "Affinity", H, ' or self.node_stale(n, now=now)[0] and leaves(row, "")', ""),
    ("and for the wrong machine", "Affinity", H, "if fit(n) == best and suited(n)]", "if suited(n)]"),
    ("and not for a family named by its program", "Affinity", B, "return dispatch.ALIASES.get(name, name)", "return name"),
    ("it is left to a node that would leave it", "Affinity", H, "and (takes is None or takes(n))", ""),
    ("the bandit ranks though it is off", "Bandit", H, 'board.bandit(self.ws) if conf["bandit"] else None', "board.bandit(self.ws)"),
    ("any family name is copied", "Bandit", H, 'board.family_name(turn.team["members"][node].get("family"))    # prog', 'str(turn.team["members"][node].get("family"))    # prog'),
    ("a failed check is not counted", "Bandit", B, "                came_to(hub, item_id, item, False)\n            bounce", "                pass\n            bounce"),
    ("a conflict is", "Bandit", B, 'if res.get("merge") != "conflict":', "if True:"),
    ("counted for what the node runs today", "Bandit", B, 'if came.get("sub") == item.get("sub") and "family" in came:', "if False:"),
    ("the author's family may review", "Gate", H, 'in ("", rec.get("avoid_family"), *rec', 'in ("", *rec'),
    ("and the author's node", "Gate", H, '(rec.get("author"), rec.get("last_node"), *', '(rec.get("last_node"), *'),
    ("and a node that handed it back", "Gate", H, '(rec.get("author"), rec.get("last_node"), *rec.get("had", ()))', '(rec.get("author"),)'),
    ("and one of a family with a part in the change", "Gate", H, 'rec.get("avoid_family"), *rec.get("before", ())', 'rec.get("avoid_family")'),
    ("which is not asked when nobody else comes", "Gate", B, 'and not over(since, min(wait, most / 2))', ""),
    ("nor when nobody else is there", "Gate", B, 'apart = others - set(asked["before"]) and not', "apart = not"),
    ("the author's family may accept it", "Gate", B, 'if ok and family in ("", item["gate"]["family"]):', "if False:"),
    ("a review is not offered first", "Gate", H, "key=lambda t: (not review(t), ", "key=lambda t: ("),
    ("nothing is reviewed", "Gate", B, '"review" if gated(ws, item_id, item) else "integrating"', '"integrating"'),
    ("a batch lands what is to be reviewed", "Gate", B, "or required(ws)) and not gated(ws, i, x)]\n        results", "or required(ws))]\n        results"),
    ("a rejected change lands", "Gate", B, '    if ok:\n        item["state"] = "integrating"', '    if True:\n        item["state"] = "integrating"'),
    ("it waits for ever", "Gate", B, "or over(since, most if plan.spec else wait):", "or False:"),
    ("a busy reviewer gets no more time than nobody", "Gate", B, "over(since, most if plan.spec else wait)", "over(since, wait)"),
    ("the wait begins before the check", "Gate", B, 'item["gate"] = {"family": family,', 'item["gate"] = {"since": now, "family": family,'),
    ("a pass with an older clock ends it", "Gate", B, "not -limit <= now - start < limit", "not 0 <= now - start < limit"),
    ("it does not begin anew for the next reviewer", "Gate", B, "since = max([since, *had.values()])", "since = since"),
    ("nor when the hub was off", "Gate", H, "if board.wait_anew(st):", "if False:"),
    ("nor when the board was blocked", "Gate", B, "        wait_anew(st)\n        return", "        return"),
    ("and does so at each quick restart", "Gate", H, " and self.clock() - max(self.seen().values(), default=0) > window:", ":"),
    ("too many give-backs end it though another node is there", "Gate", B, 'if rec and rec["state"] == "failed":', "if False:"),
    ("a family with a part in it is asked too late to answer", "Gate", B, "over(since, min(wait, most / 2))", "over(since, wait)"),
    ("a review in hand is cut short", "Gate", B, 'if rec and rec["state"] == "leased" and not late:', "if False:"),
    ("or never", "Gate", B, 'if rec and rec["state"] == "leased" and not late:', 'if rec and rec["state"] == "leased":'),
    ("text that no file can hold is kept", "Gate", B, '.encode("utf-8", "backslashreplace").decode()', ""),
    ("a setting turned off mid-wait is not seen", "Gate", B, 'item.get("gate") and gated(ws, item_id, item):', 'item.get("gate") and opted(ws, "review_gate"):'),
]
part, of = int(sys.argv[1]), int(sys.argv[2])
top = tempfile.mkdtemp() + "/r"
os.mkdir(top)
for d in ("hamstercule", "tests", "bin"):
    shutil.copytree(d, f"{top}/{d}")
os.chdir(top)
os.chmod(H, 0o644), os.chmod(B, 0o644)
missed = 0
for name, tests, path, old, new in M[part::of]:
    text = open(path).read()
    assert text.count(old) == 1, (name, text.count(old))
    open(path, "w").write(text.replace(old, new))
    try:
        p = subprocess.run([sys.executable, "tests/run.py", "-j", "6", f"test_orchestration_integration.{tests}"],
                           capture_output=True, text=True)
    finally:
        open(path, "w").write(text)
    hit = [ln.rsplit(".", 1)[-1] for ln in p.stdout.splitlines() if ln.startswith("==== FAILED")]
    missed += not hit
    print(f"{'NOTICED' if hit else 'MISSED '} {name}: {', '.join(hit)[:170]}", flush=True)
sys.exit(bool(missed))
