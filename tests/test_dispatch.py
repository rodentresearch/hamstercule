"""dispatch: soft reservations, who a task waits for and when it stops waiting, ranking, and the family bandit."""
import ast
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hamstercule import dispatch  # noqa: E402
from hamstercule.dispatch import DispatchPolicy, FamilyBandit, held_for, pick_task_for_node, score  # noqa: E402

NOW = 10_000


def task(tid, kind="do", age=0, **kw):
    return {"id": tid, "kind": kind, "opened": NOW - age, **kw}


def node(name, family, **kw):
    return {"node": name, "family": family, **kw}


CLAUDE, GEMINI, GPT = node("c1", "claude"), node("g1", "gemini"), node("x1", "gpt")


def pick(tasks, who, online=(), now=NOW, policy=None, bandit=None):
    return pick_task_for_node(tasks, who, online, now, policy or DispatchPolicy(), bandit)[0]


class Policy(unittest.TestCase):
    def test_preferred_families(self):
        p = DispatchPolicy(affinity={"do/hard": ["codex", "claude"], "do/hot": "gemini", "research": ""})
        for t, want in ((task("T1"), ("claude",)), (task("T1", difficulty="hard"), ("gpt", "claude")),
                        (task("T1", difficulty="hard", hot=True), ("gemini",)), (task("T1", "research"), ()),
                        (task("T1", prefer_family="agy", hot=True), ("gemini",)),
                        (task("T1", avoid_family="claude"), ()), (task("T1", "triage"), ())):
            self.assertEqual(p.preferred(t), want, t)
        self.assertEqual(DispatchPolicy().preferred(task("T1", "research")), ("gemini",))
        self.assertEqual(p.avoided(task("T1", "review", author_family="claude")), ("claude",))

    def test_reserve_seconds(self):
        p = DispatchPolicy(30, reserve={"research": 90, "do/hot": 0})
        self.assertEqual([p.reserve_seconds(t) for t in (task("T1"), task("T1", "research"), task("T1", hot=True))],
                         [30, 90, 0])
        self.assertEqual(DispatchPolicy().reserve_seconds(task("T1")), 60)
        for bad in (-1, float("nan"), "60", None):
            with self.assertRaises(ValueError):
                DispatchPolicy(bad)

    def test_standard_library_only(self):
        for n in ast.walk(ast.parse(Path(dispatch.__file__).read_text())):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else \
                ["." * n.level + (n.module or "")] if isinstance(n, ast.ImportFrom) else []
            self.assertTrue(all(m.split(".")[0] in sys.stdlib_module_names for m in names), names)


class Reservation(unittest.TestCase):
    def test_kept_until_the_grace_ends(self):
        for age, want in ((0, None), (59, None), (60, "T1"), (600, "T1")):
            self.assertEqual(pick([task("T1", "research", age)], CLAUDE, [CLAUDE, GEMINI]), want, age)
        self.assertEqual(pick([task("T1", "research")], GEMINI, [CLAUDE, GEMINI]), "T1")
        self.assertEqual(pick([task("T1", "research", 10)], CLAUDE, [GEMINI], policy=DispatchPolicy(10)), "T1")
        _, why = pick_task_for_node([task("T1", "research", 20)], CLAUDE, [GEMINI], NOW, DispatchPolicy())
        self.assertIn("40s more", why)
        self.assertIn("g1", why)

    def test_no_wait_when_no_preferred_node_can_take_it(self):
        fresh = [task("T1", "research")]
        for online in ([], [CLAUDE], [CLAUDE, GPT], [{**GEMINI, "busy": True}], [{**GEMINI, "healthy": False}],
                       [{**GEMINI, "online": False}], [{**GEMINI, "cooldown_until": NOW + 1}],
                       [{**GEMINI, "tasks": ["T9"]}]):
            self.assertEqual(pick(fresh, CLAUDE, online), "T1", online)
        self.assertIsNone(pick(fresh, CLAUDE, [{**GEMINI, "busy": True}, node("g2", "gemini")]))
        self.assertIsNone(pick(fresh, CLAUDE, [{**GEMINI, "cooldown_until": NOW}]))

    def test_a_task_of_unknown_age_is_not_kept(self):
        for opened in (None, NOW + 10_000, float("nan")):
            self.assertEqual(pick([{**task("T1", "research"), "opened": opened}], CLAUDE, [GEMINI]), "T1", opened)

    def test_avoided_family(self):
        for t in (task("T1", "research", 9999, avoid_family="claude"),
                  task("T1", "review", 9999, author_family="claude")):
            self.assertIsNone(pick([t], CLAUDE, [CLAUDE, GPT]))         # not only for the grace
            self.assertEqual(pick([t], GPT, [CLAUDE, GPT]), "T1")
            for online in ([CLAUDE, node("c2", "claude")], [{**GPT, "busy": True}], [node("u", None)]):
                self.assertEqual(pick([t], CLAUDE, online), "T1", online)

    def test_the_polling_node(self):
        self.assertIsNone(pick([task("T1")], {**CLAUDE, "cooldown_until": NOW + 5}))
        self.assertIsNone(pick([], CLAUDE))
        self.assertEqual(pick([task("T1")], node("u", None), [node("u", None)]), "T1")

    def test_mappings_are_taken_too(self):
        tasks = {"T1": {"kind": "research", "opened": NOW}}
        self.assertIsNone(pick(tasks, CLAUDE, {"g1": {"family": "agy"}}))
        self.assertEqual(pick(tasks, {**GEMINI, "family": "agy"}, {"c1": {"family": "claude"}}), "T1")


class Pullers(unittest.TestCase):
    def test_a_fast_parallel_puller_leaves_the_specialists_their_work(self):
        """A claude node with eight slots asks every second, gemini every 30s, one task at a time, 100s each."""
        opened = [task(f"T{i}", "do" if i % 2 else "research") for i in range(8)]
        took, gemini_until = {}, 0
        for now in range(NOW, NOW + 200):
            online = [CLAUDE, {**GEMINI, "busy": gemini_until > now}]
            for _ in range(8):
                got = pick([t for t in opened if t["id"] not in took], CLAUDE, online, now)
                if got:
                    took[got] = ("claude", now - NOW)
            if (now - NOW) % 30 == 5 and gemini_until <= now:
                got = pick([t for t in opened if t["id"] not in took], GEMINI, online, now)
                if got:
                    took[got], gemini_until = ("gemini", now - NOW), now + 100
        self.assertEqual({took[f"T{i}"] for i in (1, 3, 5, 7)}, {("claude", 0)})
        self.assertEqual(took["T0"], ("gemini", 5))
        self.assertEqual({took[f"T{i}"] for i in (2, 4, 6)}, {("claude", 6)})       # gemini is busy: no more waiting

    def test_nothing_waits_past_the_grace_for_a_node_that_never_asks(self):
        tasks = [task(f"T{i}", "research") for i in range(5)]
        left = list(tasks)
        while got := pick(left, CLAUDE, [CLAUDE, GEMINI], NOW + 60):
            left = [t for t in left if t["id"] != got]
        self.assertEqual(left, [])


class Ranking(unittest.TestCase):
    def test_affinity_then_age_then_id(self):
        self.assertEqual(pick([task("T1", "research", 300), task("T2", "do", 0)], CLAUDE), "T2")
        self.assertEqual(pick([task("T3", age=5), task("T2", age=9)], CLAUDE), "T2")
        self.assertEqual(pick([task("T10"), task("T9")], CLAUDE), "T9")

    def test_an_old_task_beats_any_fresh_one(self):
        b = FamilyBandit()
        for _ in range(500):
            b.update("research", None, "claude", False)
            b.update("do", None, "gpt", True)       # claude is untried at `do`: the largest bonus there is
        p = DispatchPolicy()
        old, fresh = task("T9", "research", 2 * p.age_seconds), task("T1", "do", 0)
        self.assertEqual(pick([fresh, old], CLAUDE, policy=p, bandit=b), "T9")
        self.assertEqual(pick([fresh, {**old, "opened": NOW}], CLAUDE, policy=p, bandit=b), "T1")

    def test_the_bandit_chooses_between_equal_tasks(self):
        b = FamilyBandit()
        for _ in range(20):
            b.update("do", "easy", "claude", False)
            b.update("do", "hard", "claude", True)
        tasks = [task("T1", difficulty="easy"), task("T2", difficulty="hard")]
        self.assertEqual(pick(tasks, CLAUDE), "T1")
        self.assertEqual(pick(tasks, CLAUDE, bandit=b), "T2")
        easy, hard = (score(t, CLAUDE, NOW, DispatchPolicy(), b) for t in tasks)
        self.assertGreater(hard, easy)
        self.assertIsNone(held_for(tasks[0], CLAUDE, [GEMINI], NOW, DispatchPolicy()))


class Bandit(unittest.TestCase):
    def test_rates_per_bucket(self):
        b = FamilyBandit()
        for ok in (True, True, True, False):
            b.update("do", "hard", "codex", ok)
        b.update("do", "hard", None, True)
        self.assertEqual((b.pass_rate("do", "hard", "gpt"), b.rework_rate("do", "hard", "gpt")), (0.75, 0.25))
        self.assertAlmostEqual(b.mean("do", "hard", "gpt"), 4 / 6)
        self.assertIsNone(b.pass_rate("do", "easy", "gpt"))
        self.assertEqual(b.mean("do", "easy", "gpt"), 0.5)
        self.assertEqual(list(b.buckets), [("do", "hard")])
        self.assertEqual(list(b.buckets["do", "hard"]), ["gpt"])

    def test_an_untried_family_comes_first(self):
        for n in (1, 2, 5, 50, 5000):
            b = FamilyBandit()
            b.buckets["do", "hard"] = {"claude": [n, 0]}
            self.assertGreater(b.score("do", "hard", "gemini"), b.score("do", "hard", "claude"), n)

    def test_it_settles_on_the_family_that_passes(self):
        """Always giving the work to the best score: outcomes repeat in a fixed pattern, so the run is the same."""
        b, rate, picks = FamilyBandit(), {"claude": 9, "gpt": 5, "gemini": 2}, []
        for _ in range(600):
            f = max(sorted(rate), key=lambda f: b.score("do", "hard", f))
            picks.append(f)
            b.update("do", "hard", f, sum(b.counts("do", "hard", f)) * 7 % 10 < rate[f])
        self.assertEqual(set(picks[:3]), set(rate))
        self.assertGreater(picks[300:].count("claude"), 240)
        self.assertGreater(b.mean("do", "hard", "claude"), b.mean("do", "hard", "gpt"))
        for _ in range(600):            # and leaves it when it starts to fail
            f = max(sorted(rate), key=lambda f: b.score("do", "hard", f))
            picks.append(f)
            b.update("do", "hard", f, f == "gpt")
        self.assertGreater(picks[-100:].count("gpt"), 80)

    def test_json_round_trip(self):
        b = FamilyBandit(0.7, (2, 1))
        for i in range(30):
            b.update(("do", "research")[i % 2], ("easy", None, "hard")[i % 3], ("claude", "gpt")[i % 5 > 2], i % 4 > 0)
        c = FamilyBandit.from_dict(json.loads(json.dumps(b.to_dict(), allow_nan=False)))
        self.assertEqual(c.to_dict(), b.to_dict())
        self.assertEqual((c.buckets, c.explore, c.prior), (b.buckets, b.explore, b.prior))
        c.update("do", "easy", "claude", True)
        self.assertNotEqual(c.to_dict(), b.to_dict())

    def test_damaged_state_is_left_out(self):
        for bad in (None, {}, [], {"buckets": 3}, {"explore": "x", "prior": 1},
                    {"buckets": {"do": {"hard": {"claude": [1]}}}},
                    {"buckets": {"do": {"hard": {"claude": [-1, True]}}}}):
            self.assertEqual(FamilyBandit.from_dict(bad).to_dict(), FamilyBandit().to_dict(), bad)
        got = FamilyBandit.from_dict({"buckets": {"do": {"hard": {"gpt": [1, 2], "claude": "x"}, "easy": None}}})
        self.assertEqual(got.buckets, {("do", "hard"): {"gpt": [1, 2]}})


if __name__ == "__main__":
    unittest.main()
