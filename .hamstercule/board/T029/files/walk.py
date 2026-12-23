"""Random walks through the review gate: changes made, reviews taken, given back, lost and judged, nodes that are silent
or change family, a blocked board, a hub that was off, the gate turned off and on, a clock that jumps. The rules in
`look` and `watch` must hold all the way, and in the end nothing waits.
From the repository root: python3 walk.py [<seconds> [<first seed>]]"""
import collections
import multiprocessing
import os
import random
import sys
import tempfile
import time
import traceback

sys.path[:0] = ["tests", "."]
os.environ.pop("HAM_ROOT", None)
from hamstercule import board  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_orchestration_integration import DISPATCH, GATE, Orchestra  # noqa: E402

NODES = {"claude": "claude", "codex": "gpt", "codex2": "gpt", "agy": "gemini"}
STEPS = {"post": 3, "take": 14, "hand_in": 10, "give_back": 2.5, "wait": 6, "heard": 4, "family": 0.7, "block": 0.5,
         "off": 0.7, "cancel": 0.4, "toggle": 0.3}
SKIPS = ("is online", "had time for it", "handed in no verdict", "no verdict on it came", "cannot be used",
         "accepted it, but")


class Walk:
    def __init__(self, seed):
        self.rnd = rnd = random.Random(seed)
        self.wait = rnd.choice([0, 120, 120, 1200, 3600])
        self.most = max(self.wait, 1800)
        self.path, self.did, self.read = [], collections.Counter(), 0
        self.held = {}              # (node, task id) -> the task, as the node was given it
        self.turns = {}             # (item, attempt, node) that was given a review -> the family of the change's author
        self.clear = set()          # the items whose change may land: accepted, or let through with a reason
        self.family = dict(NODES)
        self.t = Orchestra(tempfile.mkdtemp(), GATE + f"wait_alternate_seconds = {self.wait}\n"
                           + rnd.choice(["", DISPATCH]), (), hot=["calc.py"], batch=rnd.choice([1, 8]))
        for name, family in NODES.items():
            self.t.joins(name, family)
        self.t.hub.ws.cfg["team"]["max_expiries"] = rnd.choice([0, 1, 3])

    def step(self):
        """Something happens, then the hub makes a pass."""
        t, rnd = self.t, self.rnd
        does, node = rnd.choices(list(STEPS), list(STEPS.values()))[0], rnd.choice(list(NODES))
        if self.held and does in ("hand_in", "give_back"):
            node = rnd.choice(sorted(self.held))[0]
        mine = sorted(tid for n, tid in self.held if n == node)
        self.path.append((does, node, t.clock))
        if does == "post" and sum(x["state"] not in board.SETTLED for x in t.board()["items"].values()) < 4:
            t.post(f"add function {len(self.path)}", check="tests")
        elif does == "take":
            self.held.update({(node, tid): task for tid, task in t.take(node).items()})
        elif does == "hand_in" and mine:
            tid = rnd.choice(mine)
            item, part = tid.split(".")
            change = {"append": {"calc.py": f"\n\ndef f{len(self.path)}(a, b):\n    return a * b\n"}}
            if rnd.random() < 0.2:
                change["write"] = {"BROKEN": "\n"}
            says = {"worker": {item: change}, "reviewer": {item: rnd.choice(["accept", "accept", "it adds"])}}
            try:
                ok = t.hand_in(node, self.held.pop((node, tid)), says).get("ok")
            except (HamError, FileNotFoundError):
                ok = False
            self.did[f"handed in {part}: {'taken' if ok else 'refused (its lease was lost)'}"] += 1
        elif does == "give_back" and mine:
            tid = rnd.choice(mine)
            self.held.pop((node, tid))
            t.nodes[node].release(tid, **rnd.choice([{}, {"why": "cannot"}, {"stuck": True}, {"refused": True},
                                                     {"why": "no command runs here", "blocked": True}]))
        elif does == "wait":
            t.clock += rnd.choice([1, 5, 31, 31, 60, 60, 119, 121, 181, 700, 1801, 3700])
            for n in NODES if rnd.random() < 0.6 else ():       # they asked for work all the while
                t.hub.seen(n, t.clock)
        elif does == "heard":
            for n in rnd.sample(list(NODES), rnd.randint(1, 4)):
                t.hub.seen(n, t.clock)
        elif does == "family":
            self.family[node] = rnd.choice(["claude", "gpt", "gemini", "mistral", ""])
            t.says(node, family=self.family[node])
        elif does == "block":
            path = t.ws.root / "check.py"
            text = path.read_text()
            path.write_text(text + "# edited\n")
            for seconds in (0, rnd.choice([10, 300, 9000])):
                t.clock += seconds
                t.hub.cycle(now=t.clock)
                assert t.board()["blocked"]
            path.write_text(text)
        elif does == "off":
            t.clock += rnd.choice([5, 170, 400, 9000])
            t.hub_starts()
        elif does == "cancel":
            live = [i for i, x in sorted(t.board()["items"].items()) if x["state"] not in board.SETTLED]
            if live:
                t.human(board.cancel, rnd.choice(live))
        elif does == "toggle":
            for on in (False, True):
                t.hub.ws.cfg["board"]["review_gate"]["enabled"] = on
                t.hub.cycle(now=t.clock)
                self.clear.update(t.board()["items"])       # off for a pass: what waited may land
        self.events()
        t.hub.cycle(now=t.clock)
        self.events()
        self.look()

    def free(self, item_id, item) -> list:
        """The nodes that could still review a change: online, of another known family, and not asked before."""
        seen, team, now = self.t.hub.seen(), self.t.hub.team(), self.t.clock
        return [n for n in NODES if self.family[n] not in ("", item["gate"]["family"]) and n != item["by"]
                and (item_id, item["attempt"], n) not in self.turns and now - (seen.get(n) or 0) <= 180
                and team["members"][n].get("release_until", 0) <= now]

    def events(self):
        """What the hub did since the last call was right."""
        t, st = self.t, self.t.board()
        log = t.ws.read_jsonl(t.ws.p("events.jsonl"))
        new, self.read = log[self.read:], len(log)
        for e in new:
            kind, tid = e["event"], str(e.get("task"))
            item_id = tid.split(".")[0]
            item = st["items"].get(item_id)
            assert kind != "step_failed", e
            if kind == "leased" and tid.endswith(".review"):
                node, gate, rec, turn = e["node"], item["gate"], st["tasks"][tid], (item_id, item["attempt"], e["node"])
                family, others = self.family[node], [n for n in self.free(item_id, item)
                                                     if n != node and self.family[n] not in gate["before"]]
                assert turn not in self.turns, f"{turn} is given the same review twice"
                assert node != item["by"] and family not in ("", gate["family"]), (turn, family, gate)
                if family in gate["before"] and others:
                    waited = t.clock - max([gate["since"], *rec["had"].values()])
                    assert waited >= min(self.wait, self.most / 2), f"{turn}: {family} made a part of it; {others}"
                self.turns[turn] = gate["family"]
                self.did["given a review" + ", its family made an earlier attempt" * (family in gate["before"])] += 1
            elif kind in ("review_asked", "task_sent_back"):
                self.clear.discard(item_id)
            elif kind == "task_reviewed":
                self.did[f"reviewed: {e['verdict']}"] += 1
                attempt = max(a for i, a, n in self.turns if (i, n) == (item_id, e["by"]))
                if e["verdict"] == "accept":
                    assert e["family"] not in ("", self.turns[item_id, attempt, e["by"]]), e
                    self.clear.add(item_id)
            elif kind == "review_skipped":
                self.did["goes on without: … " + next(s for s in SKIPS if s in e["why"])] += 1
                self.clear.add(item_id)
            elif kind == "task_completed":
                self.did["landed"] += 1
                assert item_id in self.clear, f"{item_id} landed, neither accepted nor let through"

    def look(self):
        """After a pass, a change that waits has a reason to."""
        st, now = self.t.board(), self.t.clock
        for tid in st["tasks"]:
            if tid.endswith(".review"):
                item = st["items"][tid.split(".")[0]]
                assert item["state"] == "review" and item.get("gate"), (tid, item["state"])
        for item_id, item in st["items"].items():
            if item["state"] != "review" or st.get("blocked"):
                continue
            rec = st["tasks"].get(f"{item_id}.review") or {}
            if "since" not in item["gate"]:     # the first pass after a block still takes the board for blocked
                assert self.path[-1][0] == "block", f"{item_id} waits, and its wait never began"
                continue
            since = item["gate"]["since"]
            assert now - since < 4 * self.most, f"{item_id} has waited {now - since} s"
            if rec.get("state") == "leased":
                continue
            last, some = max([since, *rec.get("had", {}).values()]), self.free(item_id, item)
            assert now - last < (self.most if some else self.wait), f"{item_id} waits for {some}, {now - last} s"
            assert rec.get("state") == "open" or not rec and not some, f"{some} could review {item_id}: {rec}"

    def watch(self, ws, st, item_id, item, why, now):
        """A change is about to go on without a review (board.unreviewed): was there nobody?"""
        some, had = self.free(item_id, item), (st["tasks"].get(f"{item_id}.review") or {}).get("had", {})
        waited = now - max([item["gate"].get("since", now), *had.values()])
        if "is online" in why or "handed in no verdict" in why:
            assert waited >= (self.most if some else self.wait), f"{item_id}: {why}, but {some} is; {waited} s"
            assert not some or "is online" not in why, f"{item_id}: {why}, but {some} is"
        elif "had time for it" in why:
            assert some and waited >= self.most, f"{item_id}: {why}; {some}, {waited} s"

    def walk(self, steps):
        real = board.unreviewed
        board.unreviewed = lambda *a: (self.watch(*a), real(*a))
        try:
            for _ in range(steps):
                self.step()
            for _ in range(8):                  # and then nobody does anything any more
                self.t.clock += 2000
                self.t.hub.cycle(now=self.t.clock)
                self.events()
                self.look()
            left = {i: x["state"] for i, x in self.t.board()["items"].items()}
            assert not {"review", "checking", "integrating"} & set(left.values()), left
        finally:
            board.unreviewed = real
            self.t.close()


def walks(job):
    until, seed, by = job
    did, n, bad = collections.Counter(), 0, []
    while time.time() < until:
        w = Walk(seed)
        try:
            w.walk(100)
        except Exception as e:
            bad.append(f"seed {seed} (wait {w.wait}): {type(e).__name__}: {e}\n  " + "\n  ".join(
                [*map(str, w.path[-14:]), *traceback.format_exc().splitlines()[-7:]]))
        did.update({**w.did, "steps": len(w.path)})
        n, seed = n + 1, seed + by
    return n, did, bad


if __name__ == "__main__":
    seconds, first = [int(x) for x in (sys.argv[1:] + ["45", "0"][len(sys.argv) - 1:])]
    with multiprocessing.Pool(6) as pool:
        done = pool.map(walks, [(time.time() + seconds, first + i, 6) for i in range(6)])
    total = sum((d for _, d, _ in done), collections.Counter())
    print(sum(n for n, _, _ in done), "walks")
    for k, v in sorted(total.items()):
        print(f"{v:6} {k}")
    bad = [x for *_, b in done for x in b]
    print("\n".join([f"{len(bad)} walks broke a rule", *bad[:6]]) if bad else "all the rules held")
    sys.exit(bool(bad))
