"""Checks side by side on one repository, results found again by commit, and the merge queue that checks several of
its prefixes at once.

`python3 tests/test_parallel_queue.py --measure --slots 4` times that queue instead of testing it (see `measure`). The
file also runs that way when copied over an older checkout, so at import and in `measure` it uses only what `board` and
the test helpers had at commit d6a9900."""
import argparse
import copy
import json
import random
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board  # noqa: E402
from hamstercule.gitio import IDENT  # noqa: E402
from hamstercule.ws import DEFAULTS  # noqa: E402
import test_board  # noqa: E402
from test_team import sh  # noqa: E402

LATER = {"GIT_AUTHOR_DATE": "2040-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2040-01-01T00:00:00Z"}


class SideBySide(unittest.TestCase):
    def test_many_checks_at_once_are_right_and_their_worktree_commands_take_turns(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, commits = Path(tmp.name), []
        sh(root, "init", "-q")
        for i in range(4):
            (root / "n").write_text(f"{i}\n")
            sh(root, "add", "n")
            subprocess.run(["git", "commit", "-qm", str(i)], cwd=root, check=True, env={**board.os.environ, **IDENT})
            commits.append(sh(root, "rev-parse", "HEAD"))
        cfg = copy.deepcopy(DEFAULTS)
        cfg["board"]["checks"] = {"c": "cat n; git rev-parse HEAD"}
        hub = types.SimpleNamespace(root=root, ws=types.SimpleNamespace(cfg=cfg))
        real, guard, inside, most, seen = board.git, threading.Lock(), [0], [0], []

        def git(cwd, *args, **kw):
            if args[0] != "worktree":
                return real(cwd, *args, **kw)
            with guard:
                seen.append(args[1])
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            try:
                return real(cwd, *args, **kw)
            finally:
                with guard:
                    inside[0] -= 1

        with unittest.mock.patch.object(board, "git", git), ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda j: board.run_check(hub, "c", commits[j % 4]), range(40)))
        for j, res in enumerate(got):
            self.assertEqual((res["ok"], res["tail"].split()), (True, [str(j % 4), commits[j % 4]]))
        self.assertEqual((most[0], sorted(set(seen)), len(seen)), (1, ["add", "prune", "remove"], 120))
        self.assertEqual(len(sh(root, "worktree", "list").splitlines()), 1)


class Reuse(unittest.TestCase):
    setUp = test_board.Repairs.setUp
    changes = test_board.Repairs.changes
    scripted = test_board.Repairs.scripted

    def events(self):
        return [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "check_ran"]

    def commit(self, parent, message):
        return board.git(self.ws.root, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message, env=IDENT)

    def test_the_same_merge_gives_the_same_commit_and_its_pass_is_not_run_again(self):
        ws = self.ws
        a, hub = self.scripted(("NOTES.md", "notes\n"))
        item, d = board.load(ws)["items"][a], board.descriptor(ws, a)
        base, index = sh(ws.root, "rev-parse", board.MAIN), ws.p("local", "index.board")
        index.parent.mkdir(parents=True, exist_ok=True)
        scans = []
        hub.scan = lambda *x, **k: scans.append(x) or ([], [])

        def merge(parent=base, **more):
            return board.merge(hub, a, {**item, **more}, d, parent, index)[0]

        first = merge()
        self.assertTrue(board.checked(hub, "tests", first)["ok"])
        with unittest.mock.patch.dict("os.environ", LATER):         # git's clock, years on
            self.assertEqual(merge(), first)
            self.assertNotEqual(merge(attempt=2), first)
            self.assertNotEqual(merge(parent=self.commit(base, "moved")), first)
        self.assertEqual(len(scans), 4)
        board.work(hub, 100)                    # the landing makes the same commit, which has passed
        self.assertEqual((board.load(ws)["items"][a]["state"], hub.runs), ("completed", [first]))
        self.assertEqual([(e["name"], e["commit"], e["ok"], e["reused"], "seconds" in e) for e in self.events()],
                         [("tests", first, True, False, True), ("tests", first, True, True, True)])

    def test_a_pass_holds_for_its_commit_and_command_only(self):
        _, hub = self.scripted(("NOTES.md", "notes\n"))
        hub.said = [{"log": "long", "seconds": 3, "tail": "fine"}]
        one = sh(self.ws.root, "rev-parse", board.MAIN)
        twin = self.commit(one, "same tree")
        self.assertNotIn("reused", board.checked(hub, "tests", one))
        again = board.checked(hub, "tests", one)
        self.assertEqual((again["reused"], again["seconds"], again["tail"], "log" in again), (True, 3, "fine", False))
        self.assertNotIn("reused", board.checked(hub, "tests", twin))
        self.ws.cfg["board"]["checks"]["tests"] = "another command"
        self.assertNotIn("reused", board.checked(hub, "tests", one))
        self.assertEqual(hub.runs, [one, twin, one])

    def test_a_failure_holds_for_one_landing_pass(self):
        ws = self.ws
        a, hub = self.scripted(("BROKEN", "x\n"))
        waiting = board.load(ws)["items"][a]
        board.work(hub, 100)
        cand = hub.runs[0]
        self.assertTrue(board.checked(hub, "tests", cand)["reused"])        # still the same pass
        self.assertEqual(hub.runs.count(cand), 1)
        with ws.lock():                         # the same attempt waits again
            st = board.load(ws)
            st["items"][a] = waiting
            board.save(ws, st)
        board.work(hub, 200)
        self.assertEqual(hub.runs.count(cand), 2)
        self.assertEqual([e["reused"] for e in self.events() if e["commit"] == cand], [False, True, False])

    def test_what_is_no_verdict_is_never_reused(self):
        _, hub = self.scripted(("NOTES.md", "notes\n"))
        commit, lost = sh(self.ws.root, "rev-parse", board.MAIN), test_board.Repairs.LOST
        hub.said = [{"ok": None}, {"ok": None, "interrupted": True}, lost, lost, lost]      # the last: then a pass
        got = [board.checked(hub, "tests", commit) for _ in range(5)]
        self.assertEqual([r["ok"] for r in got], [None, None, None, True, True])
        self.assertEqual([bool(r.get("reused")) for r in got], [False] * 4 + [True])
        self.assertEqual((len(hub.runs), len(self.events())), (6, 7))       # each infra rerun really ran


class Hub:
    """A hub whose checks take `seconds` and fail on a tree that holds a file `ok(name, files)` refuses. `during` is
    called inside each check with (name, commit, files), and what it returns goes over the result."""

    def __init__(self, ws, ok=lambda name, files: not any(f.startswith("BAD") for f in files), seconds=0.0,
                 where="github", during=None, fail=None):
        self.ws, self.root, self.ok, self.seconds, self.during = ws, ws.root, ok, seconds, during
        self.fail = {"exit": 1, "tail": "FAILED test_x"} if fail is None else fail
        self.scan = lambda *a, **k: ([], [])
        self.team = lambda: {"check_on": where}
        self.guard, self.runs, self.inside, self.peak, self.threads = threading.Lock(), [], 0, 0, set()

    def check_runner(self, hub, name, commit):
        with self.guard:
            self.runs.append((name, commit))
            self.threads.add(threading.current_thread())
            self.inside += 1
            self.peak = max(self.peak, self.inside)
        try:
            files = set(sh(self.root, "ls-tree", "--name-only", commit).split())
            time.sleep(self.seconds)
            ok = self.ok(name, files)
            return {"name": name, "cmd": name, "commit": commit, "ok": ok, **({"exit": 0} if ok else self.fail),
                    **(self.during and self.during(name, commit, files) or {})}
        finally:
            with self.guard:
                self.inside -= 1


class Waiting(unittest.TestCase):
    """A repository with a queue of changes, each adding one file, F<i> or BAD<i>."""
    setUp = test_board.Repairs.setUp
    changes = test_board.Repairs.changes

    def queue(self, names, checks=()):
        ws = self.ws
        base, subs = self.changes(*[(name, f"{name}\n") for name in names])
        with ws.lock():
            st = board.load(ws)
            ids = [board.post(ws, st, f"change {i}", "x", "do", check, (), "human", True, 0)
                   for i, check in enumerate(checks or ["tests"] * len(names))]
            for item_id, sub in zip(ids, subs):
                st["items"][item_id].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
            board.save(ws, st)
        return ids

    def numbered(self, n, bad=()):
        return self.queue([f"BAD{i}" if i in bad else f"F{i}" for i in range(n)])

    def states(self, ids):
        items = board.load(self.ws)["items"]
        return [items[i]["state"] for i in ids]


class Prefixes(Waiting):
    def setUp(self):
        super().setUp()
        self.ws.cfg["board"]["parallel"] = 4

    def on_main(self):
        return {f for f in sh(self.ws.root, "ls-tree", "--name-only", board.MAIN).split() if f[0] in "FB"}

    def count(self, files):         # how many of the queue's changes a tree holds
        return len([f for f in files if f[0] in "FB"])

    def test_the_good_land_and_the_bad_go_back_with_any_number_of_slots(self):
        for slots, bad in ((1, {3, 10}), (2, {0, 5, 6}), (4, {3, 10}), (4, {0, 1, 7, 15}), (4, set(range(16)))):
            with self.subTest(slots=slots, bad=bad):
                self.doCleanups()
                self.setUp()
                self.ws.cfg["board"]["parallel"] = slots
                ids, hub = self.numbered(16, bad), Hub(self.ws, seconds=.01)
                board.work(hub, 100)
                self.assertEqual(self.states(ids), ["open" if i in bad else "completed" for i in range(16)])
                self.assertEqual(self.on_main(), {f"F{i}" for i in range(16) if i not in bad})
                self.assertEqual(len(hub.runs), len(set(hub.runs)))
                self.assertLessEqual(hub.peak, slots)
                if slots == 1:
                    self.assertEqual(hub.threads, {threading.current_thread()})
                for i in bad:
                    sh(self.ws.root, "rev-parse", f"refs/heads/ham/try/{ids[i]}.1")

    def test_four_prefixes_are_checked_at_once_and_the_longest_that_passes_lands(self):
        ids, together, sizes = self.numbered(16, {13}), threading.Barrier(4), []

        def during(name, commit, files):
            sizes.append(self.count(files))
            if len(sizes) <= 4:
                together.wait(20)           # passed only when four checks are running
        hub, landings, real = Hub(self.ws, during=during), [], board.land

        def land(hub, snaps, tip, main):
            landings.append((list(snaps), len(hub.runs)))
            return real(hub, snaps, tip, main)
        with unittest.mock.patch.object(board, "land", land):
            board.work(hub, 100)
        self.assertEqual((sorted(sizes[:4]), hub.peak), ([4, 8, 12, 16], 4))
        self.assertEqual(landings[0], (ids[:12], 4))
        self.assertEqual(self.states(ids), ["completed"] * 13 + ["open"] + ["completed"] * 2)
        got = self.ws.read_json(self.ws.p("board", ids[0], "check.1.json"))
        self.assertEqual((got["ok"], got["together_with"]), (True, ids[1:12]))

    def test_four_slots_are_much_faster_than_one(self):
        got = {}
        for slots in (1, 4):
            self.doCleanups()
            self.setUp()
            self.ws.cfg["board"]["parallel"] = slots
            self.numbered(16, {8, 15})          # 9 checks one after another, or 3 rounds of up to four
            rounds, bar, real_at_once = [], [None], board.at_once

            def during(name, commit, files):
                if bar[0] is not None:
                    bar[0].wait(10)             # passed only when every check in the round runs at once

            def at_once(calls):
                rounds.append(len(calls))
                bar[0] = threading.Barrier(len(calls)) if len(calls) > 1 else None
                try:
                    return real_at_once(calls)
                finally:
                    bar[0] = None

            hub = Hub(self.ws, during=during)
            with unittest.mock.patch.object(board, "at_once", at_once):
                board.work(hub, 100)
            got[slots] = (len(rounds) or len(hub.runs), hub.peak, rounds)
        self.assertEqual(got[1][1], 1, got)
        self.assertGreater(got[1][0], got[4][0], got)
        self.assertEqual(got[4][1], 4, got)
        self.assertEqual(got[4][0], 3, got)

    def test_checks_on_the_hubs_own_machine_run_one_at_a_time(self):
        ids, hub = self.numbered(8, {2}), Hub(self.ws, seconds=.02, where="hub")
        board.work(hub, 100)
        self.assertEqual((hub.peak, hub.threads), (1, {threading.current_thread()}))
        self.assertEqual(self.states(ids).count("completed"), 7)

    def test_slots_are_the_least_any_named_check_has_where_it_runs(self):
        cfg, hub = self.ws.cfg["board"], Hub(self.ws)
        cfg["checks"].update(train={"cmd": "x", "compute": "gpu"}, heavy={"cmd": "x", "compute": "cpu-heavy"})
        cfg["parallel"] = 9
        self.assertEqual(board.slots(hub, ["tests"]), 4)                        # GitHub Actions
        self.assertEqual(board.slots(hub, ["heavy"]), 4)                        # there is no cluster: it goes there too
        cfg["parallel"] = 3
        self.assertEqual(board.slots(hub, ["tests"]), 3)
        self.assertEqual(board.slots(Hub(self.ws, where="hub"), ["tests"]), 1)
        for low in (0, 1, -2):
            cfg["parallel"] = low
            self.assertEqual(board.slots(hub, ["tests"]), 1)
        del cfg["parallel"]
        self.assertEqual(board.slots(hub, ["tests"]), 1)
        cfg["parallel"] = 9

        def executor(slots, used, gpus=0, online=True, guest=False):
            return {"slots": slots, "slots_used": used, "gpus": [{}] * gpus, "online": online, "hub": guest}
        there = {"free": executor(4, 1, gpus=2), "busy": executor(2, 2, gpus=1), "over": executor(1, 3),
                 "off": executor(8, 0, gpus=8, online=False), "guest": executor(8, 0, gpus=8, guest=True)}
        hub.compute = types.SimpleNamespace(status=lambda: {"executors": there})
        with unittest.mock.patch("hamstercule.compute.inventory", lambda ws: {"executors": there}):
            self.assertEqual(board.slots(hub, ["heavy"]), 3)
            self.assertEqual(board.slots(hub, ["train"]), 3)                    # GPUs, whatever the slots
            there["free"].update(slots_used=2, gpus=[{}])
            self.assertEqual([board.slots(hub, x) for x in (["heavy"], ["train"], ["tests", "heavy"])], [2, 2, 2])
            there["free"]["online"] = False
            self.assertEqual(board.slots(hub, ["heavy"]), 1)                    # none is free: one waits for it
            there["free"].update(online=True, slots=9)
            self.assertEqual(board.slots(hub, ["tests", "heavy"]), 4)
            hub.team = lambda: {}
            self.assertEqual(board.slots(hub, ["heavy", "tests"]), 1)           # one of them is on the hub

    def test_main_moving_during_a_round_lands_nothing_on_the_old_one(self):
        ids, root, moved = self.numbered(8), self.ws.root, []

        def during(name, commit, files):
            with hub.guard:
                if not moved:
                    main = sh(root, "rev-parse", board.MAIN)
                    moved.append(board.git(root, "commit-tree", f"{main}^{{tree}}", "-p", main, "-m", "x", env=IDENT))
                    sh(root, "update-ref", board.MAIN, moved[0])
        hub = Hub(self.ws, during=during)
        board.work(hub, 100)
        self.assertEqual(self.states(ids), ["completed"] * 8)
        sh(root, "merge-base", "--is-ancestor", moved[0], board.MAIN)
        self.assertEqual(sh(root, "rev-list", "--count", f"{moved[0]}..{board.MAIN}"), "8")

    def test_a_task_canceled_during_a_round_stays_off_and_the_rest_land(self):
        ids, ws = self.numbered(8), self.ws

        def during(name, commit, files):
            with ws.lock():
                st = board.load(ws)
                if st["items"][ids[2]]["state"] == "checking":
                    board.cancel(ws, st, ids[2])
                    board.save(ws, st)
        board.work(Hub(ws, during=during), 100)
        self.assertEqual(self.states(ids), ["completed"] * 2 + ["canceled"] + ["completed"] * 5)
        self.assertEqual(self.on_main(), {f"F{i}" for i in range(8) if i != 2})

    def test_a_prefix_without_a_verdict_is_no_failure_while_others_answer(self):
        for what, times in ((test_board.Repairs.LOST, 2), ({"ok": None, "interrupted": True}, 1)):
            with self.subTest(what=what):
                self.doCleanups()
                self.setUp()
                ids, left, landed = self.numbered(8), [times], []

                def during(name, commit, files):
                    if self.count(files) == 8 and left[0]:      # the longest prefix, in the first round
                        left[0] -= 1
                        return what
                hub, real = Hub(self.ws, during=during), board.land
                with unittest.mock.patch.object(board, "land", lambda h, snaps, *a: landed.append(len(snaps))
                                                or real(h, snaps, *a)):
                    board.work(hub, 100)
                self.assertEqual((landed[0], left), (6, [0]))
                self.assertEqual(self.states(ids), ["completed"] * 8)
                self.assertFalse([i for i in ids if board.load(self.ws)["items"][i].get("infra")])

    def test_a_round_lost_whole_blames_nobody_and_all_wait(self):
        ids, down = self.numbered(8), [test_board.Repairs.LOST]
        main, hub = sh(self.ws.root, "rev-parse", board.MAIN), Hub(self.ws, during=lambda *a: down[0])
        board.work(hub, 100)
        items = board.load(self.ws)["items"]
        self.assertEqual([(items[i]["state"], items[i]["infra"], items[i].get("why") or []) for i in ids],
                         [("checking", 1, [])] * 8)
        self.assertEqual((len(hub.runs), sh(self.ws.root, "rev-parse", board.MAIN)), (8, main))    # each run twice
        down[0] = {"ok": None, "interrupted": True}         # stopped with the hub: nothing is even noted
        board.work(hub, 200)
        items = board.load(self.ws)["items"]
        self.assertEqual([(items[i]["state"], items[i]["infra"]) for i in ids], [("checking", 1)] * 8)
        down[0] = {}
        board.work(hub, 300)
        self.assertEqual(self.states(ids), ["completed"] * 8)

    def test_a_runner_that_raises_is_heard_after_the_round_and_what_the_others_found_is_kept(self):
        ids, ended, armed = self.numbered(8), [], [True]

        def during(name, commit, files):
            if armed[0] and self.count(files) == 4:
                raise RuntimeError("no disk")
            time.sleep(.2)
            ended.append(self.count(files))
        hub = Hub(self.ws, during=during)
        with self.assertRaisesRegex(RuntimeError, "no disk"):
            board.work(hub, 100)
        self.assertEqual((sorted(ended), hub.inside), ([2, 6, 8], 0))
        self.assertEqual(self.states(ids), ["checking"] * 8)
        armed[0] = False
        board.work(hub, 200)
        self.assertEqual((self.states(ids), len(hub.runs)), (["completed"] * 8, 4))     # the longest had passed

    def test_what_landed_first_keeps_its_check_for_all_that_follow_in_the_pass(self):
        def ok(name, files):        # lint refuses BAD files; tests, the first change's check, refuses F0 with F4
            return not ("BAD2" in files if name == "lint" else {"F0", "F4"} <= files)
        for parallel, size in ((1, 8), (4, 8), (4, 1)):
            with self.subTest(parallel=parallel, batch=size):
                self.doCleanups()
                self.setUp()
                self.ws.cfg["board"].update(parallel=parallel, batch=size)
                self.ws.cfg["board"]["checks"]["lint"] = "true"
                ids = self.queue(["F0", "F1", "BAD2", "F3", "F4"], ["tests"] + ["lint"] * 4)
                hub = Hub(self.ws, ok)
                board.work(hub, 100)
                self.assertEqual(self.states(ids), ["completed", "completed", "open", "completed", "open"])
                items = board.load(self.ws)["items"]
                self.assertEqual([items[i]["check"]["name"] for i in ids], ["tests", "lint", "lint", "lint", "tests"])
                self.assertEqual(len(hub.runs), len(set(hub.runs)))


def measure(args):
    """Empty a queue of `--changes` once per seed, with checks that take `--seconds`, and print what it took: a JSON
    line for each seed, then one of means. Change i is bad when the seed's i-th random number is below `--bad`."""
    rows = []
    for seed in range(args.seeds):
        rng, case = random.Random(seed), Waiting()
        bad = {i for i in range(args.changes) if rng.random() < args.bad}
        case.setUp()
        try:
            ids = case.numbered(args.changes, bad)
            case.ws.cfg["board"]["parallel"] = args.slots
            hub, now, t0 = Hub(case.ws, seconds=args.seconds, fail={}), 100, time.monotonic()
            while set(case.states(ids)) & {"checking", "integrating"}:
                if now > 100 + 10 * args.changes:
                    raise SystemExit(f"seed {seed}: the queue does not empty: {case.states(ids)}")
                board.work(hub, now)
                now += 1
            wall = time.monotonic() - t0
            rows.append({"seed": seed, "wall": round(wall, 2), "runs": len(hub.runs),
                         "runs_per_change": round(len(hub.runs) / args.changes, 3),
                         "landed": [n for n, state in enumerate(case.states(ids)) if state == "completed"],
                         "peak": hub.peak, "repeats": len(hub.runs) - len(set(hub.runs))})
        finally:
            case.doCleanups()
        print(json.dumps(rows[-1]), flush=True)
    print(json.dumps({"mean": True, "slots": args.slots, "changes": args.changes, "bad": args.bad,
                      "seeds": args.seeds, "seconds": args.seconds,
                      **{k: round(sum(r[k] for r in rows) / len(rows), 3)
                         for k in ("wall", "runs", "runs_per_change", "peak", "repeats")},
                      "landed": round(sum(len(r["landed"]) for r in rows) / len(rows), 3)}))


if __name__ == "__main__":
    if "--measure" not in sys.argv:
        unittest.main()
    ap = argparse.ArgumentParser()
    ap.add_argument("--measure", action="store_true")
    ap.add_argument("--slots", type=int, required=True)
    ap.add_argument("--changes", type=int, default=16)
    ap.add_argument("--bad", type=float, default=0.1)
    ap.add_argument("--seeds", type=int, default=12)
    ap.add_argument("--seconds", type=float, default=1.0)
    measure(ap.parse_args())
