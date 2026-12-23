"""Everything off: the same random run on the base commit (twice, to know what differs by itself) and on the changed code.
Written by the reviewer of the leasing code. It reads head.tar beside it: git archive HEAD > head.tar"""
import json, os, random, re, subprocess, sys, tarfile, tempfile

if len(sys.argv) == 1:
    here = os.path.dirname(os.path.abspath(__file__))
    changed, tmp = os.getcwd(), tempfile.mkdtemp()
    tarfile.open(os.path.join(here, "head.tar")).extractall(tmp + "/head-code", filter="data")
    runs = []
    for s in range(6):
        for i, root in enumerate((tmp + "/head-code", tmp + "/head-code", changed)):
            f = open(tmp + "/out.%d.%d" % (s, i), "w+")
            runs.append((s, i, f, subprocess.Popen([sys.executable, os.path.abspath(__file__), root, str(s)], stdout=f, stderr=subprocess.STDOUT)))
    [p.wait() for *_, p in runs]
    for s in range(6):
        a, b, new = [open(tmp + "/out.%d.%d" % (s, i)).read().splitlines() for i in range(3)]
        noise, bad = 0, []
        for i in range(max(len(a), len(b), len(new))):
            x, y, z = [q[i] if i < len(q) else "(no line)" for q in (a, b, new)]
            if x == y == z:
                continue
            xs, ys, zs = [re.split(r"(\W+)", q) for q in (x, y, z)]
            noise += x != y
            if len(xs) != len(zs) or any(p == q != r for p, q, r in zip(xs, ys, zs)) or x == y:
                k = next((j for j in range(min(len(x), len(z))) if x[j] != z[j]), 0)
                bad.append((i, x[max(0, k - 160):k + 160], z[max(0, k - 160):k + 160]))
        print("seed", s, "lines", len(a), "noisy between two HEAD runs", noise, "|", ("%d lines DIFFER" % len(bad) + "".join("\n   line %d\n   HEAD ...%s\n   NEW  ...%s" % q for q in bad[:3])) if bad else "every line same as HEAD", "|", new[-1][:330], flush=True)
    sys.exit()

root, seed = os.path.abspath(sys.argv[1]), int(sys.argv[2])
sys.path[:0] = [root, os.path.join(root, "tests")]
import secrets, time
from unittest import mock
import fake_agent
from hamstercule import board, hub as H
from test_board import BoardTeam
assert H.__file__.startswith(root + "/hamstercule"), H.__file__
rnd, ids = random.Random(seed), iter(range(10 ** 9))
fams = {"ann": "claude", "bob": "gpt", "cy": "gemini", "dee": "claude"}
t = BoardTeam(tempfile.mkdtemp(), names=(), board={"approval": False, "batch": rnd.choice([1, 4]), "hot": ["calc.py"] if seed % 2 else []})
for n in fams:
    with mock.patch.dict(os.environ, {"HAM_FAMILY": fams[n]}):
        t.add(n, owner="one" if n in ("ann", "dee") else n)
secrets.token_hex = lambda n=4: format(next(ids), "0%dx" % (2 * n))
tm = t.hub.team(); tm["members"]["bob"]["hardware"] = {"cpus": 32, "gpus": [{"name": "RTX", "vram_gb": 12, "arch": ""}]}; t.hub.save_team(tm)
clean = lambda x: re.sub(r"\"ham\": \"[^\"]*\"|/home/[^\s\"']+|[0-9a-f]{40}|\b[0-9a-f]{12}\b|/tmp/[^\s\"']+|\"(t|seconds|queued|uuid|gen|digest|elapsed_ms|bytes|posted_at|sha256|since|at|ts|joined|time)\": [^,}\]]+", "#", json.dumps(x, sort_keys=True, default=str))
seen = 0


def tell(what, x):
    global seen
    ev = t.ws.read_jsonl(t.ws.p("events.jsonl"))
    print(what, clean(x), clean(ev[seen:]), flush=True)
    seen = len(ev)


def hand(node, tid):
    try:
        return t.nodes[node].submit(tid)
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


held, count = {}, {"want": 0, "leased": 0, "release": 0, "hand-in": 0, "post": 0}
for step in range(60):
    t.clock += rnd.choice([1, 3, 8, 16, 40]); op = rnd.random(); node = rnd.choice(list(fams))
    if op < .2 or step < 3:
        kind = rnd.choice(["do", "do", "research"]); count["post"] += 1
        a = t.post("task %d" % step, kind=kind, check="tests" if kind == "do" and rnd.random() < .7 else None, compute=rnd.choice([None, None, "gpu", "cpu-heavy"]),
                   avoid_family=rnd.choice([None, None, "claude", "gemini"]), **({"scope": [rnd.choice(["calc.py", "a.txt", "b.txt"])]} if kind == "do" and rnd.random() < .5 else {}))
        t.hub.cycle(now=t.clock); tell("post", a)
    elif op < .65:
        r = t.hub.handle([{"proto": H.PROTO, "node": node, "seq": 0, "type": "want", "body": {"n": rnd.randint(1, 3), "inline": rnd.random() < .05}}], now=t.clock)[0]
        held.update({x["task"]: (node, x["lease"]) for x in r.get("leases", [])}); count["want"] += 1; tell("want " + node, r)
    elif op < .8 and held:
        tid = rnd.choice(sorted(held)); who, lease = held.pop(tid); count["release"] += 1
        body = {"task": tid, "lease": lease, **rnd.choice([{}, {"why": "disk full"}, {"stuck": True}, {"quit": True}, {"blocked": True}, {"why": "odd", "unexplained": True}])}
        tell("release", t.hub.handle([{"proto": H.PROTO, "node": who, "seq": 0, "type": "release", "body": body}], now=t.clock)[0])
    elif op < .97:
        mine = [k for k, (who, _) in held.items() if who == node]
        got = [x for x in t.nodes[node].next(max(1, len(mine)))["tasks"]]
        for x in got[:1]:
            fake_agent.act(x["prompt_file"][:-3] + ".json", None); held.pop(x["id"], None); count["hand-in"] += 1
            r = hand(node, x["id"]); t.hub.cycle(now=t.clock); tell("hand-in " + node + " " + x["id"], {k: r.get(k) for k in ("ok", "error", "problems")})
        for x in got[1:]:
            held.setdefault(x["id"], (node, board.load(t.ws)["tasks"][x["id"]]["lease"]))
        tell("next " + node, [x["id"] for x in got])
    else:
        t.clock += 4000; t.hub.cycle(now=t.clock); held = {k: v for k, v in held.items() if board.load(t.ws)["tasks"].get(k, {}).get("lease") == v[1]}; tell("much later", 0)
    st = board.load(t.ws)
    tell("board", [st["items"], {k: v for k, v in st["tasks"].items()}, t.hub.team()["members"]])
count["leased"] = sum(e["event"] == "leased" for e in t.ws.read_jsonl(t.ws.p("events.jsonl")))
print("end", count, {k: v["state"] for k, v in board.load(t.ws)["items"].items()}, "bandit.json", t.ws.p("local", "bandit.json").exists(), flush=True)
os._exit(0)
