"""`islands`: the MAP-Elites archive, the improvement bandit, slot plans with migration, and saving all of it."""
from __future__ import annotations

import ast
import copy
import json
import math
import random
import statistics
import sys
import unittest
from collections import Counter
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hamstercule import islands  # noqa: E402
from hamstercule.islands import ImprovementBandit, IslandArchive, normalized_gain, select_slot_plan  # noqa: E402

BAD = (math.nan, math.inf, -math.inf, True, "0.7", None, 10 ** 400)
SIGNS = (("max", 1), ("min", -1))


def fill(archive, n, seed=0, island=None):
    """`n` candidates with random scores and niches, on `island` or on a random one."""
    rng = random.Random(seed)
    for _ in range(n):
        archive.add(island or rng.choice(list(archive.islands)), f"c{archive.step + 1}", round(rng.gauss(0, 1), 1),
                    (rng.randrange(3), rng.choice("ab")))
    return archive


def ids(candidates):
    return [c.candidate_id for c in candidates]


class Module(unittest.TestCase):
    def test_imports_only_the_standard_library(self):
        for node in ast.walk(ast.parse(Path(islands.__file__).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                self.assertLessEqual({a.name.split(".")[0] for a in node.names}, sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)


class Archive(unittest.TestCase):
    def test_a_niche_keeps_its_best_however_good_the_others_are(self):
        a = IslandArchive(["x", "y"])
        a.add("x", "top", 9.0, (0, "dense"))
        low = a.add("x", "low", 1.0, (1, "sparse"))
        self.assertEqual(low[1:], (True, True, False, False, 0.0))
        self.assertEqual(a.add("x", "lower", 0.5, (1, "sparse"))[1:], (False, False, False, False, 0.0))
        self.assertEqual(a.add("x", "higher", 2.0, (1, "sparse"))[1:], (False, True, False, False, 0.0))
        self.assertEqual(ids(a.elites("x")), ["top", "higher"])
        self.assertEqual(ids(a.islands["x"].history), ["top", "low", "lower", "higher"])
        self.assertEqual((a.islands["x"].evaluations, a.islands["x"].stagnation), (4, 3))
        # The other island has its own niches and its own best, in the same descriptors.
        self.assertEqual(a.add("y", "own", 0.1, (0, "dense"))[1:], (True, True, True, False, 0.0))
        self.assertEqual((a.best("y").candidate_id, a.best().candidate_id), ("own", "top"))
        with self.assertRaises(FrozenInstanceError):
            a.best().score = 0.0

    def test_min_is_the_mirror_of_max(self):
        up, down = (IslandArchive(["x", "y", "z"], mode, 0.15, 0.2 * s) for mode, s in SIGNS)
        rng, b = random.Random(4), ImprovementBandit(["x", "y", "z"])
        for i in range(300):
            plan = select_slot_plan(up, b, migration_interval=2)
            self.assertEqual(plan, select_slot_plan(down, b, migration_interval=2))
            args, score, niche = (plan.island, f"c{i}"), rng.gauss(0, 1), (rng.randrange(4),)
            new = up.add(*args, score, niche, plan.parent_ids)
            self.assertEqual(new[1:], down.add(*args, -score, niche, plan.parent_ids)[1:])
            b.update(plan.island, new.gain)
        for name in up.islands:
            self.assertEqual(ids(up.elites(name)), ids(down.elites(name)))
        self.assertEqual(up.best().score, -down.best().score)
        self.assertEqual(up.champion_island, down.champion_island)

    def test_noise_changes_nothing_and_gains_nothing(self):
        for mode, scores in (("max", (1.0, 1.05, 1.1, 1.3)), ("min", (1.3, 1.25, 1.2, 1.0))):
            a = IslandArchive(["x"], mode, min_delta=0.1)
            for i, score in enumerate(scores):
                new = a.add("x", f"c{i}", score, (0,))
                # 1.1 - 1.0 is just above 0.1 as floats, and 1.0 + 0.1 is not below 1.1: archive and gain must agree.
                self.assertEqual((new.niche_best, new.island_best, new.gain > 0), (i in (0, 3), i in (0, 3), i == 3))

    def test_a_best_takes_the_places_below_it(self):
        """A niche can be up to min_delta ahead of its island, and an island of the best of all: 1.12 beats only 1.0."""
        for mode, s in SIGNS:
            a = IslandArchive(["x", "y"], mode, min_delta=0.1)
            a.add("x", "best", 1.0 * s, (0,))
            a.add("x", "ahead by noise", 1.09 * s, (1,))
            new = a.add("x", "better", 1.12 * s, (1,))
            self.assertEqual(new[1:5], (False, True, True, True))
            self.assertEqual(ids(a.elites("x")), ["better", "best"])
            a.add("y", "yes, by noise", 1.21 * s, (0,))
            new = a.add("y", "better still", 1.24 * s, (0,))
            self.assertEqual(new[1:5], (False, True, True, True))
            self.assertEqual((a.best(), a.best("y"), a.elites("y")), (new.candidate,) * 2 + ([new.candidate],))

    def test_the_best_can_always_be_drawn_and_no_other_is_clearly_better(self):
        for mode in ("max", "min"):
            a, rng = IslandArchive(["x", "y", "z"], mode, min_delta=0.5, max_history=2), random.Random(7)
            for i in range(400):
                best = a.best()
                new = a.add(rng.choice("xyz"), f"c{i}", rng.gauss(i / 100, 1), (rng.randrange(5),))
                self.assertEqual(new.global_best, a.best() is new.candidate)
                self.assertTrue(new.global_best or a.best() is best)
                self.assertIs(a.best(), a.best(a.champion_island))
                for name, here in a.islands.items():
                    if here.best:
                        self.assertIs(a.elites(name)[0], here.best)
                        self.assertIs(here.elites[here.best.descriptor], here.best)
                    for c in here.elites.values():
                        for b in (here.best, a.best()):
                            self.assertLessEqual((c.score - b.score) * (1 if mode == "max" else -1), 0.5 + 1e-12)

    def test_gain_is_a_share_of_the_best_of_all(self):
        # In min a score is worth best / score: the mirror of max is 1 / score here.
        for mode, power in (("max", 1), ("min", -1)):
            a = IslandArchive(["strong", "weak"], mode)
            a.add("strong", "s1", 100.0 ** power, (0,))
            a.add("weak", "w1", 1.0, (0,))
            self.assertAlmostEqual(a.add("strong", "s2", 110.0 ** power, (0,)).gain, 10 / 110)
            self.assertAlmostEqual(a.add("weak", "w2", 1.5 ** power, (0,)).gain, 0.5 / 110)

    def test_gain_counts_from_the_baseline_or_the_island_best(self):
        a = IslandArchive(["x"], "min", baseline=10.0)
        got = [a.add("x", f"c{i}", s, (0,)).gain for i, s in enumerate((12.0, 11.0, 8.0, 6.0))]
        for gain, want in zip(got, (0.0, 0.0, 2 / 10, 2 / 8)):
            self.assertAlmostEqual(gain, want)
        self.assertEqual(IslandArchive(["x"]).add("x", "first", 5.0, (0,)).gain, 0.0)

    def test_a_child_gains_only_what_it_adds_to_its_best_parent(self):
        for mode, s in SIGNS:
            a = IslandArchive(["far", "near"], mode)
            a.add("far", "f1", 50.0 * s, (0,))
            a.add("near", "n1", 10.0 * s, (0,))
            copied = a.add("near", "n2", 50.0 * s, (1,), ["n1", "f1"])          # what it was given, not what it found
            self.assertEqual((copied.island_best, copied.gain), (True, 0.0))
            self.assertAlmostEqual(a.add("near", "n3", 55.0 * s, (1,), ["n1", "f1", "gone"]).gain, 5 / 55)
            a.add("far", "f2", 60.0 * s, (0,))
            copied = a.add("near", "f2", 60.0 * s, (0,))                                # the same candidate again
            self.assertEqual((copied.island_best, copied.gain), (True, 0.0))

    def test_normalized_gain(self):
        for args, want in (((3.0, None), 0.0), ((3.0, 4.0), 0.0), ((3.0, 4.0, "min"), 0.25), ((0.0, 0.0), 0.0),
                           ((2.0, 4.0, "min", 0.0, 1.0), 0.25), ((-2.0, -4.0, "max", 0.0, -1.0), 0.25),
                           ((3.0, 4.0, "min", 0.0, -8.0), 0.125), ((0.0, 4.0, "min"), 1.0), ((1e308, -1e308), 2.0),
                           ((0.0, -4.0), 1.0), ((0.1, -0.5), 1.2)):
            with self.subTest(args=args):
                self.assertAlmostEqual(normalized_gain(*args), want)
        for bad in BAD:
            for args in ((bad, 1.0), (1.0, bad), (1.0, 0.5, "max", bad), (1.0, 0.5, "max", 0.0, bad)):
                if None not in args:
                    with self.subTest(args=args), self.assertRaises(ValueError):
                        normalized_gain(*args)
        with self.assertRaises(ValueError):
            normalized_gain(1.0, None, "up")

    def test_max_history_trims_the_history_alone(self):
        a = fill(IslandArchive(["x"], max_history=3), 20)
        self.assertEqual(ids(a.islands["x"].history), ["c18", "c19", "c20"])
        self.assertEqual(a.to_dict()["islands"][0]["elites"],
                         fill(IslandArchive(["x"]), 20).to_dict()["islands"][0]["elites"])

    def test_parents_are_drawn_by_rank(self):
        a = IslandArchive(["x"])
        for i in range(4):
            a.add("x", f"r{4 - i}", float(i), (i,))             # r1 is the best
        rng = random.Random(1)
        for kw, chances in (({"pressure": 0}, (1, 1, 1, 1)), ({}, (1, 1 / 2, 1 / 3, 1 / 4)),
                            ({"pressure": 2}, (1, 1 / 4, 1 / 9, 1 / 16))):
            got = Counter(c.candidate_id for _ in range(8000) for c in a.sample_parents("x", rng=rng, **kw))
            for i, chance in enumerate(chances):
                self.assertAlmostEqual(got[f"r{i + 1}"] / 8000, chance / sum(chances), delta=0.03)
        for pressure in (math.inf, 1e308):
            self.assertEqual(ids(a.sample_parents("x", 2, pressure)), ["r1", "r2"])
        self.assertEqual(sorted(ids(a.sample_parents("x", 9, 0))), ["r1", "r2", "r3", "r4"])
        self.assertEqual(a.sample_parents("x", 0), [])
        lowest = random.Random()
        lowest.random = lambda: 0.0                                     # as it may be, and it has no logarithm
        self.assertEqual(len(a.sample_parents("x", 2, rng=lowest)), 2)
        # Without an rng the draw follows from the state: the same for the same one, another as it goes on.
        drawn = []
        for i in range(20):
            drawn.append(ids(a.sample_parents("x", 1, 0)))
            self.assertEqual(ids(a.sample_parents("x", 1, 0)), drawn[-1])
            a.add("x", f"later{i}", -1.0, (0,))
        self.assertGreater(len(set(map(tuple, drawn))), 1)

    def test_an_id_names_one_candidate(self):
        a = IslandArchive(["x", "y"])
        a.add("x", "c1", 1.0, (0,), ["p"], "claude")
        before = a.to_dict()
        for args in (("x", "c1", 1.0, (0,), ["p"], "claude"), ("y", "c1", 1.1, (0,), ["p"], "claude"),
                     ("y", "c1", 1.0, (1,), ["p"], "claude"), ("y", "c1", 1.0, (0,), ["q"], "claude"),
                     ("y", "c1", 1.0, (0,), ["p"], "gemini")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "c1 is already on island x"):
                a.add(*args)
        self.assertEqual((a.to_dict(), a.step), (before, 1))
        self.assertTrue(a.add("y", "c1", 1.0, (0,), ["p"], "claude").island_best)           # a copy is welcome

    def test_bad_input_is_refused_and_changes_nothing(self):
        a = fill(IslandArchive(["x"]), 5)
        before = a.to_dict(), a.step
        good = {"island": "x", "candidate_id": "new", "score": 1.0, "descriptor": (0,)}
        half = "\ud83d"                                         # of a surrogate pair: JSON would join two of them
        for key, values in (("score", BAD), ("island", ("y", None, 1, [])), ("candidate_id", ("", " ", 3, half, "c1")),
                            ("descriptor", ((), "ab", None, 3, (True,), (1.0,), (None,), ((1,),), (half,))),
                            ("parent_ids", ("c1", None, ("",), (1,))), ("model_family", ("", 3, True))):
            for bad in values:
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    a.add(**{**good, key: bad})
        self.assertEqual((a.to_dict(), a.step), before)
        for kw in ({"mode": "satisfy"}, {"mode": True}, {"min_delta": -0.1}, {"min_delta": math.nan},
                   {"min_delta": True}, {"baseline": math.inf}, {"baseline": True}, {"max_history": 0},
                   {"max_history": 2.0}, {"islands": []}, {"islands": "x"}, {"islands": 3}, {"islands": ["x", "x"]},
                   {"islands": {"x", "y"}},                             # in another order in each process
                   {"islands": ["x", ""]}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                IslandArchive(**{"islands": ["x"], **kw})
        for args in (("x", -1), ("x", True), ("x", 1, -1), ("x", 1, math.nan), ("y",)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                a.sample_parents(*args)


class Bandit(unittest.TestCase):
    def test_velocity_is_a_moving_average_of_gains(self):
        b = ImprovementBandit(["a"], decay=0.5)
        self.assertEqual(b.velocity("a"), 0.0)
        for gain, want in ((0.4, 0.4), (0.0, 0.2 / 1.5), (-3.0, 0.1 / 1.75), (1.0, 1.05 / 1.875)):
            b.update("a", gain)
            self.assertAlmostEqual(b.velocity("a"), want)
        self.assertEqual(b.arms["a"].attempts, 4)

    def test_all_arms_fade_at_each_attempt(self):
        b = ImprovementBandit(["a", "b", "c"], decay=0.9 ** 3)      # 0.9 at each attempt, by any of the three
        for arm, gain in (("a", 0.2), ("b", 0.0), ("a", 0.4)):
            b.update(arm, gain)
        long = 0.9 ** 0.5
        for arm, want in (("a", (2, 1.81, 1.81, 0.2 * 0.81 + 0.4, 1.9, 1.9)), ("b", (1, 0.9, 0, 0, long, 0)),
                          ("c", (0,) * 6)):
            for got, x in zip(vars(b.arms[arm]).values(), want):
                self.assertAlmostEqual(got, x)

    def test_means_are_shares_of_the_fastest_and_fade(self):
        b = ImprovementBandit(["a", "b", "c"], decay=0.9 ** 3)
        self.assertEqual(b.means(), dict.fromkeys("abc", 0.0))
        for arm, gain in (("b", 0.25), ("a", 1.0), ("a", 0.0)):
            b.update(arm, gain)
        # b gained in every attempt; a in this share of its recent ones, which is less than over twice the time.
        fast, long = 0.9 / 1.9, 0.9 ** 0.5
        for arm, want in (("a", fast / (long / (1 + long))), ("b", 0.25 / fast), ("c", 0.0)):
            self.assertAlmostEqual(b.means()[arm], want)
        b = ImprovementBandit(["a"])
        for gain in (*[0.0] * 20, 1.0, 0.0, 0.0):
            b.update("a", gain)
        # It gained less than once in 10 over the longer time too, and is measured by that.
        self.assertAlmostEqual(b.means()["a"], 0.81 / sum(0.9 ** i for i in range(23)) / 0.1)

    def test_an_easy_start_is_forgotten(self):
        """a gained at every attempt before b joined. Since then both gain at every tenth, and a four times as much."""
        for easy in (1, 10):
            b = ImprovementBandit(["a"])
            for i in range(100):
                b.update("a", 0.04 * (i % easy == 0))
            b.add_arm("b")
            for i in range(200):
                b.update("ab"[i % 2], (0.04, 0.01)[i % 2] * (i // 2 % 10 == 9))
            self.assertAlmostEqual(b.means()["a"], 1.0, delta=0.05)
            self.assertAlmostEqual(b.means()["b"], 0.25, delta=0.05)

    def test_ucb1_scores(self):
        for kw, explore in (({}, 0.7), ({"exploration": 2.0}, 2.0)):
            b = ImprovementBandit(["a", "b", "c"], decay=0.9 ** 3, **kw)
            for arm, gain in (("a", 0.2), ("b", 0.1), ("b", 0.1)):
                b.update(arm, gain)
            self.assertEqual(b.ucb1()["c"], math.inf)
            got, log = b.ucb1(["a", "b"]), math.log(0.81 + 1.9)
            self.assertAlmostEqual(got["a"], 1 + explore * math.sqrt(log / 0.81))
            self.assertAlmostEqual(got["b"], 0.5 + explore * math.sqrt(log / 1.9))
            self.assertAlmostEqual(b.ucb1(["a", "b"], {"a": 1})["a"], 1 + explore * math.sqrt(math.log(3.71) / 1.81))
            self.assertEqual(b.ucb1(["a"]), {"a": 1.0})             # the others do not count: nothing to explore

    def test_scores_stay_numbers_however_long_an_arm_waits(self):
        for exploration in (0, 0.7):
            b = ImprovementBandit(["a", "b"], decay=0.5, exploration=exploration)
            b.update("b", 1.0)
            for _ in range(2200):                                       # the visits of b fade to the smallest float
                b.update("a", 1.0)
                for got in (b.means(), b.ucb1(), b.thompson("beta"), b.thompson("normal")):
                    self.assertFalse(any(map(math.isnan, got.values())), got)
            self.assertLess(b.arms["b"].visits, 1e-320)

    def test_ucb1_tries_every_arm_first_in_order(self):
        b, seen = ImprovementBandit(["a", "b", "c"]), []
        for _ in range(3):
            seen.append(b.select())
            b.update(seen[-1], 1.0)
        b.add_arm("d")
        self.assertEqual([*seen, b.select()], ["a", "b", "c", "d"])
        self.assertEqual(b.select(arms=["b", "c"], pending={"b": 1}), "c")

    def test_slots_given_out_together_spread_over_the_arms(self):
        b, pending = ImprovementBandit(list("abcd")), Counter()
        for _ in range(8):
            pending[b.select(pending=pending)] += 1
        self.assertEqual(pending, dict.fromkeys("abcd", 2))

    def test_thompson_draws_from_a_beta_or_a_normal_distribution(self):
        b, rng = ImprovementBandit(["a", "b", "new"]), random.Random(1)
        for _ in range(3):
            b.update("a", 1.0)
            b.update("b", 0.25)
        for kind in ("beta", "normal"):
            draws = [b.thompson(kind, rng=rng) for _ in range(4000)]
            for arm, m in (("a", 1.0), ("b", 0.25), ("new", 0.0)):
                w = b.arms[arm].visits
                p, q = 1 + m * w, 1 + (1 - m) * w
                mean, deviation = (p / (p + q), math.sqrt(p * q / (p + q + 1)) / (p + q)) if kind == "beta" else \
                    ((m * w + 0.5) / (w + 1), 0.5 / math.sqrt(w + 1))
                with self.subTest(kind=kind, arm=arm):
                    self.assertAlmostEqual(statistics.fmean(d[arm] for d in draws), mean, delta=0.03)
                    self.assertAlmostEqual(statistics.stdev(d[arm] for d in draws), deviation, delta=0.03)

    def play(self, b, strategy, gain, slots):
        """`slots` attempts, `gain(arm, i)` each -> how many each arm got in the first and in the second half."""
        halves = Counter(), Counter()
        for i in range(slots):
            arm = b.select(strategy)
            halves[2 * i // slots][arm] += 1
            b.update(arm, gain(arm, i))
        return halves

    def test_converges_onto_the_faster_arm_at_any_scale(self):
        speed = {"slow": 0.25, "fast": 0.5, "stalled": 0.0}
        for strategy in islands.STRATEGIES:
            got = [self.play(ImprovementBandit(speed), strategy, lambda arm, i: speed[arm] * scale, 200)
                   for scale in (2.0 ** -30, 1.0, 2.0 ** 30)]
            with self.subTest(strategy=strategy):
                self.assertGreater(got[0][1]["fast"], 65)               # of 100
                self.assertEqual(got, [got[0]] * 3)

    def test_converges_on_arms_that_gain_now_and_then(self):
        chance = {"a": 0.1, "b": 0.4, "c": 0.1}
        for strategy in islands.STRATEGIES:
            total = Counter()
            for seed in range(20):
                rng = random.Random(seed)
                total += self.play(ImprovementBandit(chance, seed=seed), strategy,
                                   lambda arm, i: 0.01 * (rng.random() < chance[arm]), 300)[1]
            with self.subTest(strategy=strategy):
                self.assertGreater(total["b"], 1.4 * max(total["a"], total["c"]))

    def test_a_lucky_arm_is_let_go(self):
        for strategy in islands.STRATEGIES:
            for before in (0, 200):
                b = ImprovementBandit(list("abcd"))
                for i in range(before):
                    b.update("abcd"[i % 4], 0.0)
                b.update("b", 0.5)                                      # gains once, and nobody gains after
                got = self.play(b, strategy, lambda arm, i: 0.0, 200)
                with self.subTest(strategy=strategy, before=before):
                    self.assertLess(got[0]["b"], 65)                    # of 100
                    self.assertLess(got[1]["b"], 40)

    def test_follows_the_gains_to_another_arm(self):
        for strategy in islands.STRATEGIES:
            got = self.play(ImprovementBandit(["a", "b"]), strategy,
                            lambda arm, i: 0.1 * (arm == ("a" if i < 100 else "b")), 200)
            with self.subTest(strategy=strategy):
                self.assertGreater(got[0]["a"], 65)
                self.assertGreater(got[1]["b"], 65)

    def test_an_arm_that_was_given_up_is_tried_again(self):
        """After a stall a gains a little every time, and 50 slots later b would gain a hundred times as much."""
        for strategy in islands.STRATEGIES:
            b = ImprovementBandit(list("abcd"))
            self.play(b, strategy, lambda arm, i: 0.0, 200)
            self.play(b, strategy, lambda arm, i: 0.001 * (arm == "a"), 50)
            got = self.play(b, strategy, lambda arm, i: {"a": 0.001, "b": 0.1}.get(arm, 0.0), 600)
            with self.subTest(strategy=strategy):
                self.assertGreater(got[1]["b"], 200)                    # of 300

    def test_an_arm_that_joins_late_need_not_catch_up(self):
        for strategy in islands.STRATEGIES:
            b = ImprovementBandit(["a", "b"])
            self.play(b, strategy, lambda arm, i: 0.0, 400)
            b.add_arm("late")
            with self.subTest(strategy=strategy):
                self.assertIn(self.play(b, strategy, lambda arm, i: 0.0, 200)[0]["late"], range(20, 61))    # of 100

    def test_thompson_draws_are_seeded(self):
        gain = {"a": 0.1, "b": 0.12, "c": 0.11}
        for strategy in ("thompson_beta", "thompson_normal"):
            def order(seed):
                b, out = ImprovementBandit(gain, seed=seed), []
                for _ in range(40):
                    out.append(b.select(strategy))
                    b.update(out[-1], gain[out[-1]])
                return out
            with self.subTest(strategy=strategy):
                self.assertEqual(order(1), order(1))
                self.assertNotEqual(order(1), order(2))
                b = ImprovementBandit(gain)
                self.assertEqual({b.select(strategy, rng=random.Random(i)) for i in range(40)}, set(gain))
                self.assertGreater(len({b.select(strategy, pending={"a": i}) for i in range(20)}), 1)

    def test_bad_input_is_refused_and_changes_nothing(self):
        b = ImprovementBandit(["a", "b"])
        b.update("a", 1.0)
        before = b.to_dict()
        for args in (*(("a", bad) for bad in BAD), ("c", 1.0), (None, 1.0), ([], 1.0)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                b.update(*args)
        for kw in ({"strategy": "greedy"}, {"strategy": "beta"}, {"arms": []}, {"arms": ["c"]}, {"arms": "a"},
                   *({"strategy": s, "pending": p} for s in islands.STRATEGIES
                     for p in ({"c": 1}, *({"a": n} for n in (-1, True, 0.5, "1"))))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                b.select(**kw)
        for call in (lambda: b.add_arm("a"), lambda: b.add_arm(""), lambda: b.thompson("thompson_beta")):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(b.to_dict(), before)
        b.update("b", 1.7e308)
        before = b.to_dict()
        with self.assertRaises(ValueError):                             # a sum of inf could not be saved
            b.update("b", 1.7e308)
        self.assertEqual(b.to_dict(), before)
        for kw in ({"arms": []}, {"arms": ["a", "a"]}, {"decay": 1}, {"decay": 0}, {"decay": -0.1}, {"decay": True},
                   {"decay": math.nan}, {"exploration": -1}, {"exploration": math.inf}, {"seed": None}, {"seed": True},
                   {"seed": 1.0}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                ImprovementBandit(**{"arms": ["a"], **kw})


class Slots(unittest.TestCase):
    def setUp(self):
        self.a = IslandArchive(["x", "y", "z"])
        self.b, self.m = ImprovementBandit(self.a.islands), ImprovementBandit(["claude", "gemini"])

    def lead(self, island):
        """Make `island` the one that ucb1 chooses, with 5 attempts by each."""
        for _ in range(5):
            for name in self.a.islands:
                self.b.update(name, 0.5 if name == island else 0.0)

    def test_a_plan_unpacks_and_is_the_same_for_the_same_state(self):
        fill(self.a, 30)
        self.lead("y")
        self.m.update("claude", 0.0)
        for strategy in islands.STRATEGIES:
            self.assertEqual(len({select_slot_plan(self.a, self.b, self.m, strategy=strategy) for _ in range(20)}), 1)
        plan = select_slot_plan(self.a, self.b, self.m, migration_interval=6, parents=2, model_strategy="ucb1")
        island, parent_ids, model_family, is_migration = plan
        self.assertEqual((island, model_family, is_migration), ("y", "gemini", True))
        mine = ids(self.a.elites("y"))
        self.assertEqual([p in mine for p in parent_ids], [True, True, False])
        self.assertIsNone(select_slot_plan(self.a, self.b).model_family)

    def test_what_a_plan_is_drawn_from(self):
        fill(self.a, 30)
        self.lead("y")
        kw = {"strategy": "thompson_beta", "pressure": 0}
        plan = select_slot_plan(self.a, self.b, self.m, **kw)
        for what, plans in (
                ("rng", [select_slot_plan(self.a, self.b, self.m, rng=random.Random(i), **kw) for i in range(20)]),
                ("pending", [select_slot_plan(self.a, self.b, self.m, pending=[plan] * i, **kw) for i in range(20)]),
                ("island seed", [select_slot_plan(self.a, ImprovementBandit.from_dict({**self.b.to_dict(), "seed": i}),
                                                  self.m, **kw) for i in range(20)]),
                ("model seed", [select_slot_plan(self.a, self.b, ImprovementBandit(self.m.arms, seed=i), **kw)
                                for i in range(20)])):
            with self.subTest(what=what):
                self.assertGreater(len(set(plans)), 2)
        # A hub that keeps its plans as JSON gets them back as lists.
        again = json.loads(json.dumps([plan, plan]))
        self.assertEqual(select_slot_plan(self.a, self.b, self.m, pending=again, **kw),
                         select_slot_plan(self.a, self.b, self.m, pending=[plan, plan], **kw))
        self.assertEqual(select_slot_plan(self.a, self.b, self.m, pending=None, **kw), plan)

    def test_every_so_many_slots_of_each_island_are_crossovers(self):
        # Nobody gains, so ucb1 goes round the three islands, in step with an interval of 3 over all slots.
        for interval, kw in ((5, {}), *((i, {"migration_interval": i}) for i in (0, 1, 2, 3))):
            for together in (1, 4):
                a, b, got = fill(IslandArchive(["x", "y", "z"]), 30), ImprovementBandit(["x", "y", "z"]), {}
                for _ in range(0, 60, together):
                    plans = []
                    for _ in range(together):
                        plans.append(select_slot_plan(a, b, pending=plans, **kw))
                    for p in plans:
                        got.setdefault(p.island, []).append(p.is_migration)
                        b.update(p.island, 0.0)
                with self.subTest(interval=interval, together=together):
                    self.assertEqual({len(x) for x in got.values()}, {20})
                    for x in got.values():
                        self.assertEqual(x, [bool(interval) and i % interval == 0 for i in range(1, 21)])

    def test_every_model_works_on_every_island(self):
        """The bandits are told the same gains at the same time: two that go by ucb1 make one pair of each island."""
        for strategy in islands.STRATEGIES:
            for gain in (0.0, 0.1):
                pairs = set()
                for seed in range(5):
                    b = ImprovementBandit(["x", "y", "z"], seed=seed)
                    m = ImprovementBandit(["claude", "gemini", "gpt"], seed=seed)
                    for _ in range(90):
                        p = select_slot_plan(self.a, b, m, strategy=strategy)
                        pairs.add((seed, p.island, p.model_family))
                        b.update(p.island, gain)
                        m.update(p.model_family, gain)
                with self.subTest(strategy=strategy, gain=gain):
                    self.assertGreater(len(pairs), 30)                      # of 45, and 15 for bandits in step

    def test_an_empty_island_starts_its_own_line(self):
        for k in range(3):
            self.a.add("x", f"x{k}", 9.0 - k, (k,))
        self.lead("y")
        self.assertEqual(select_slot_plan(self.a, self.b, migration_interval=1), ("y", (), None, False))
        self.a.add("y", "own", 1.0, (0,))
        plan = select_slot_plan(self.a, self.b, migration_interval=1)
        self.assertEqual((plan.parent_ids[0], len(plan.parent_ids), plan.is_migration), ("own", 2, True))
        alone = fill(IslandArchive(["x"]), 5)
        # Due, but with nobody to send one.
        plan = select_slot_plan(alone, ImprovementBandit(["x"]), migration_interval=1)
        self.assertEqual((len(plan.parent_ids), plan.is_migration), (1, False))

    def test_the_champion_stays_home(self):
        self.a.add("x", "xa", 9.0, ("a",))
        self.assertEqual(self.a.migrants("x", "y"), [])                 # not even when it is all there is
        for i, niche in enumerate("bcd"):
            self.a.add("x", f"x{niche}", 8.0 - i, (niche,))
        self.assertEqual(ids(self.a.migrants("x", "y")), ["xb", "xc", "xd"])
        self.a.add("y", "xc", 7.0, ("c",))                              # y has this one now
        self.assertEqual(ids(self.a.migrants("x", "y")), ["xb", "xd"])
        with self.assertRaises(ValueError):
            self.a.migrants("x", "x")

    def test_migrants_come_from_every_island_and_rank(self):
        for name in "xyz":
            for k in range(4):
                self.a.add(name, f"{name}{k}", 9.0 - k, (name, k))
        got, rng = Counter(), random.Random(2)
        for _ in range(3000):
            plan = select_slot_plan(self.a, self.b, migration_interval=1, rng=rng)
            got[plan.parent_ids[-1]] += 1
        for name in "yz":
            for rank in (1, 2, 3):                                      # the first of the three has rank 2 at home
                self.assertAlmostEqual(got[f"{name}{rank}"] / 3000, 1 / 2 / rank / (1 + 1 / 2 + 1 / 3), delta=0.03)

    def test_migrate_copies_what_can_take_its_niche(self):
        for mode, s in SIGNS:
            a = IslandArchive(["x", "y", "z"], mode)
            for i, niche in enumerate("abcd"):
                a.add("x", f"x{niche}", (9.0 - i) * s, (niche,), ["p"], "claude")
                a.add("y", f"y{niche}", (1.0 if niche < "d" else 6.5) * s, (niche,))
            new = a.migrate("x", "z")
            self.assertEqual(new[2:], (True, True, False, 0.0))
            self.assertEqual((new.candidate.parent_ids, new.candidate.model_family), (("p",), "claude"))
            moved = []
            while new := a.migrate("x", "y"):
                moved.append(new.candidate.candidate_id)
                self.assertEqual((new.gain, new.candidate.island), (0.0, "y"))
            self.assertEqual(sorted(moved), ["xb", "xc"])               # not xa, the champion, nor xd, which is worse
            self.assertEqual(sorted(ids(a.elites("y"))), ["xb", "xc", "ya", "yd"])
            self.assertEqual(ids(a.elites("x")), ["xa", "xb", "xc", "xd"])
            # One that beats the island's best takes its niche too, even from a holder that is ahead of that by noise.
            a = IslandArchive(["x", "y"], mode, min_delta=0.1)
            for name, score, niche in (("x0", 1.3, 0), ("x1", 1.12, 1), ("y0", 1.0, 0), ("y1", 1.09, 1)):
                a.add(name[0], name, score * s, (niche,))
            self.assertEqual(a.migrate("x", "y")[1:], (False, True, True, False, 0.0))

    def test_migrate_draws_by_rank_and_from_its_rng(self):
        def first(**kw):
            a = IslandArchive(["x", "y"])
            for i in range(5):
                a.add("x", f"x{i}", 9.0 - i, (i,))
            return a.migrate("x", "y", **kw).candidate.candidate_id
        self.assertEqual({first(pressure=math.inf) for _ in range(5)}, {"x1"})
        self.assertEqual(len({first() for _ in range(5)}), 1)
        self.assertEqual({first(pressure=0, rng=random.Random(i)) for i in range(40)}, {"x1", "x2", "x3", "x4"})
        for i in range(40):
            self.assertEqual(first(rng=random.Random(i)), first(pressure=1, rng=random.Random(i)))

    def test_a_round_planned_before_its_results_spreads_out(self):
        plans = []
        for _ in range(6):
            plans.append(select_slot_plan(self.a, self.b, self.m, model_strategy="ucb1", pending=plans))
        self.assertEqual(Counter(p.island for p in plans), {"x": 2, "y": 2, "z": 2})
        self.assertEqual(Counter(p.model_family for p in plans), {"claude": 3, "gemini": 3})

    def test_a_run_moves_slots_to_the_islands_and_models_that_climb(self):
        """x starts far ahead and stalls, y and z climb, and gemini takes larger steps than claude."""
        for strategy in islands.STRATEGIES:
            slots, donors = Counter(), Counter()
            for seed in range(5):
                a, b = IslandArchive(["x", "y", "z"], min_delta=0.01), ImprovementBandit(["x", "y", "z"], seed=seed)
                m, rng, crossed = ImprovementBandit(["claude", "gemini"], seed=seed), random.Random(seed), Counter()
                for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
                    for k in range(2):
                        a.add(name, f"{name}{k}", score - k, (name, k))
                for i in range(150):
                    p = select_slot_plan(a, b, m, migration_interval=4, strategy=strategy)
                    mine = a.islands[p.island].known()
                    self.assertEqual(len(p.parent_ids), 1 + p.is_migration)
                    if p.is_migration:
                        self.assertNotIn(p.parent_ids[1], mine)
                        donors[next(name for name in a.islands if p.parent_ids[1] in a.islands[name].known())] += 1
                        crossed[p.island] += 1
                    step = 0.0 if p.island == "x" else 0.5 if p.model_family == "gemini" else 0.1
                    new = a.add(p.island, f"s{i}", mine[p.parent_ids[0]].score + step, (p.island, rng.randrange(4)),
                                p.parent_ids, p.model_family)
                    for bandit, arm in ((b, p.island), (m, p.model_family)):
                        bandit.update(arm, new.gain)
                        slots[arm] += 1
                self.assertEqual([crossed[name] for name in b.arms], [arm.attempts // 4 for arm in b.arms.values()])
                self.assertGreater(a.best("y").score + a.best("z").score, 20.0)
            with self.subTest(strategy=strategy):
                self.assertEqual(set(donors), {"x", "y", "z"})
                self.assertLess(slots["x"], min(slots["y"], slots["z"]))
                self.assertGreater(slots["gemini"], slots["claude"])

    def test_copies_of_a_far_better_island_do_not_take_its_slots_or_the_other_islands(self):
        """The worst case: a child is its best parent over again. x is far ahead, and the only one that still climbs."""
        for strategy in islands.STRATEGIES:
            slots = Counter()
            for seed in range(5):
                a, b = IslandArchive(["x", "y", "z"]), ImprovementBandit(["x", "y", "z"], seed=seed)
                rng = random.Random(seed)
                for name, score in (("x", 50.0), ("y", 10.0), ("z", 8.0)):
                    for k in range(4):
                        a.add(name, f"{name}{k}", score - k, (k,))
                for i in range(200):
                    p = select_slot_plan(a, b, strategy=strategy)
                    known = {k: c for island in a.islands.values() for k, c in island.known().items()}
                    self.assertFalse(p.is_migration and p.parent_ids[1] in ids(map(a.best, a.islands)))
                    child = max((known[k] for k in p.parent_ids), key=lambda c: c.score)
                    climbs = 0.5 * (p.island == "x" and rng.random() < 0.3)
                    new = a.add(p.island, f"s{i}", child.score + climbs, child.descriptor, p.parent_ids)
                    b.update(p.island, new.gain)
                    slots[p.island] += 1
                self.assertNotIn(a.best().score, {a.best(name).score for name in "yz"})
                slots["own niches"] += sum(c.score <= 10 for name in "yz" for c in a.elites(name))
            with self.subTest(strategy=strategy):
                self.assertGreater(slots["x"], 600)                             # of 1000
                self.assertGreater(slots["own niches"], 16)                     # of 40: those x's line did not take

    def test_bad_input_is_refused(self):
        for kw in ({"migration_interval": 1.5}, {"migration_interval": -1}, {"parents": 0}, {"parents": True},
                   {"strategy": "best"}, {"model_strategy": "best"}, {"pressure": -1}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                select_slot_plan(self.a, self.b, self.m, **kw)
        with self.assertRaisesRegex(ValueError, "no arm 'y'"):
            select_slot_plan(self.a, ImprovementBandit(["x"]))
        plan = select_slot_plan(self.a, self.b, self.m)
        for bad, why in ((plan._asdict(), "no arm 'island'"), (plan._replace(model_family="gpt"), "no arm 'gpt'")):
            with self.assertRaisesRegex(ValueError, why):
                select_slot_plan(self.a, self.b, self.m, pending=[bad])
        select_slot_plan(self.a, self.b, self.m, pending=[plan._replace(model_family=None)])    # from before `self.m`


class Saved(unittest.TestCase):
    def archives(self):
        yield IslandArchive(["x", "y"])
        yield fill(IslandArchive(["x", "y"]), 15)
        yield fill(IslandArchive(["x", "y", "z"], "min", 0.3, -0.25, 3), 40, seed=1)
        one = IslandArchive(["x", "empty"], baseline=-0.0)
        one.add("x", "int", 0.1 + 0.2, (1, "2"), ["p", "q"], "claude")
        one.add("x", "str", -1e-300, ("1", 2))                          # another niche than (1, "2")
        one.add("x", "\u00e9\U0001f600", -0.0, ("\u00e9",))
        yield one

    def bandit(self):
        b, rng = ImprovementBandit(["a", "b", "new"], decay=0.8, exploration=0.5, seed=-3), random.Random(2)
        for _ in range(30):
            b.update(rng.choice("ab"), rng.gauss(0, 0.1))
        return b

    @staticmethod
    def again(x):
        return type(x).from_dict(json.loads(json.dumps(x.to_dict(), allow_nan=False)))

    def same(self, x, y):
        self.assertEqual(vars(x), vars(y))
        self.assertEqual(json.dumps(x.to_dict()), json.dumps(y.to_dict()))      # as text: -0.0 is equal to 0.0

    def test_an_archive_comes_back_the_same_and_goes_on_the_same(self):
        for a in self.archives():
            b = self.again(a)
            self.same(a, b)
            self.assertEqual(json.loads(json.dumps(a.to_dict())), a.to_dict())      # plain JSON: no tuples
            for x in (a, b):
                x.add("x", "next", 0.4, (0, "a"), ["c1"])
                x.migrate("x", list(x.islands)[1])
            self.same(a, b)
            self.assertEqual(b.sample_parents("x", 3), a.sample_parents("x", 3))

    def test_every_state_on_the_way_can_be_loaded(self):
        for mode in ("max", "min"):
            for keep in (None, 1, 3):
                a, rng = IslandArchive(["x", "y", "z"], mode, 0.4, max_history=keep), random.Random(5)
                for i in range(120):
                    a.add(rng.choice("xyz"), f"c{i}", rng.gauss(0, 1), (rng.randrange(4),))
                    if i % 7 == 0:
                        a.migrate(*rng.sample("xyz", 2))
                    self.same(self.again(a), a)
        for decay in (1e-9, 0.5, 1 - 1e-9, math.nextafter(1, 0)):
            b, rng = ImprovementBandit(["a", "b"], decay), random.Random(6)
            for i in range(300):
                b.update(rng.choice("ab"), 0.01 * (i < 30 or rng.random() < 0.3))
                self.same(self.again(b), b)

    def test_a_bandit_comes_back_the_same_and_goes_on_the_same(self):
        for b in (ImprovementBandit(["a"]), self.bandit()):
            c = self.again(b)
            self.same(b, c)
            for strategy in islands.STRATEGIES * 10:
                arm = b.select(strategy)
                self.assertEqual(c.select(strategy), arm)
                for x in (b, c):
                    x.update(arm, 0.01)
            self.same(b, c)

    def places(self, data, at=()):
        """The path of every value in `data`, lists and dicts included, and the value."""
        if at:
            yield at, data
        if isinstance(data, (dict, list)):
            for k, v in data.items() if isinstance(data, dict) else enumerate(data):
                yield from self.places(v, (*at, k))

    def edited(self, data, at, value):
        data = copy.deepcopy(data)
        *way, last = at
        spot = data
        for k in way:
            spot = spot[k]
        spot[last] = value
        return data

    def test_no_value_may_be_nan_inf_or_a_bool(self):
        for x in (*self.archives(), self.bandit()):
            data = x.to_dict()
            for at, value in self.places(data):
                for bad in (math.nan, math.inf, -math.inf, True, False, {}, *([] if isinstance(value, list) else [[]])):
                    with self.subTest(at=at, bad=bad), self.assertRaises(ValueError):
                        type(x).from_dict(self.edited(data, at, bad))
                if isinstance(value, float):
                    for bad in ("0.7", 10 ** 400):
                        with self.subTest(at=at, bad=bad), self.assertRaises(ValueError):
                            type(x).from_dict(self.edited(data, at, bad))

    def test_no_record_may_lack_a_key_or_have_another(self):
        for x in (fill(IslandArchive(["x"]), 3), self.bandit()):
            data = x.to_dict()
            records = [(), *(at for at, value in self.places(data) if isinstance(value, dict))]
            self.assertGreater(len(records), 2)
            for at in records:
                for change in ("lacks", "has"):
                    bad = copy.deepcopy(data)
                    spot = bad
                    for k in at:
                        spot = spot[k]
                    if change == "lacks":
                        spot.pop(next(iter(spot)))
                    else:
                        spot["other"] = 1
                    with self.subTest(at=at, change=change), self.assertRaises(ValueError):
                        type(x).from_dict(bad)
        for bad in (None, [], "x", 1, {}):
            for cls in (IslandArchive, ImprovementBandit):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    cls.from_dict(bad)

    def test_an_archive_that_does_not_add_up_is_refused(self):
        def saved(**kw):
            a = IslandArchive(["x", "y"], min_delta=0.1, **kw)
            for i, (name, score, niche) in enumerate((("x", 1.0, 0), ("x", 3.0, 1), ("y", 2.0, 0), ("x", 0.5, 0),
                                                      ("y", 0.5, 0), ("x", 0.5, 0), ("y", 0.5, 0), ("y", 0.5, 0))):
                a.add(name, f"c{i}", score, (niche,))
            return a.to_dict()

        whole, kept = saved(), saved(max_history=2)                     # `kept` has no record of c4, from step 5
        x, y = (("islands", i) for i in range(2))
        moved = self.edited(kept, (*x, "evaluations"), 3)
        for data, at, bad in (
                (whole, ("version",), 2), (whole, ("mode",), "min"), (whole, ("max_history",), 1),
                *((whole, ("champion_island",), bad) for bad in (None, "y", "z")),
                (whole, (*x, "name"), "y"), (whole, (*x, "evaluations"), 5), (whole, (*x, "evaluations"), 0),
                (whole, (*x, "stagnation"), 1), (whole, (*x, "stagnation"), 3),
                (whole, (*y, "elites"), []), (whole, (*x, "elites"), whole["islands"][0]["elites"][::-1]),
                (whole, (*x, "elites"), whole["islands"][0]["elites"][:1]),
                (whole, (*x, "elites", 1, "descriptor"), [1]),
                (whole, (*x, "elites", 0, "score"), 3.5), (whole, (*x, "elites", 0, "candidate_id"), "c0"),
                (whole, (*x, "history"), []), (whole, (*x, "history"), whole["islands"][0]["history"][::-1]),
                (whole, (*x, "history", 0, "step"), 2), (whole, (*x, "history", 1, "step"), 3),
                (whole, (*x, "history", 2, "score"), 9.0), (whole, (*x, "history", 2, "score"), 1.5),
                (whole, (*x, "history", 2, "descriptor"), [7]), (whole, (*x, "history", 2, "candidate_id"), "c0"),
                (whole, (*y, "history", 1, "candidate_id"), "c0"),
                (kept, (*x, "evaluations"), 5), (moved, (*y, "evaluations"), 5),
                (kept, (*y, "stagnation"), 1), (kept, (*y, "stagnation"), 4),
                (kept, (*y, "elites"), [*kept["islands"][1]["elites"], whole["islands"][1]["history"][1]]),
                (kept, (*x, "elites", 1, "step"), 5), (kept, (*x, "elites", 1, "score"), 9.0),
                (kept, (*x, "history", 1, "step"), 7), (kept, (*y, "history", 1, "step"), 9)):
            with self.subTest(at=at, bad=bad, max_history=data["max_history"]), self.assertRaises(ValueError):
                IslandArchive.from_dict(self.edited(data, at, bad))
        with self.assertRaises(ValueError):
            IslandArchive.from_dict({**IslandArchive(["x"]).to_dict(), "champion_island": "x"})

    def test_a_bandit_that_does_not_add_up_is_refused(self):
        b = ImprovementBandit(["a", "b"])
        b.update("a", 1.0)
        b.update("a", 0.0)
        good = b.to_dict()
        for at, bad in (
                (("version",), 2), (("decay",), 1.0), (("arms",), []), (("arms", 1, "name"), "a"),
                (("arms", 0, "attempts"), 1), (("arms", 0, "attempts"), 10 ** 400), (("arms", 0, "visits"), 0.5),
                (("arms", 0, "visits"), 1.98), (("arms", 0, "hits"), 0.98), (("arms", 0, "reward"), -1.0),
                (("arms", 0, "long_visits"), 1.9), (("arms", 0, "long_visits"), 2.5), (("arms", 0, "long_hits"), 0.9),
                (("arms", 0, "long_hits"), 1.98), (("arms", 1, "reward"), 0.5), (("arms", 1, "long_hits"), 0.5)):
            with self.subTest(at=at, bad=bad), self.assertRaises(ValueError):
                ImprovementBandit.from_dict(self.edited(good, at, bad))
        # A velocity of inf would be a mean of NaN, and random.betavariate never returns for one.
        endless = self.edited(self.edited(good, ("arms", 0, "hits"), 0.0), ("arms", 0, "visits"), 5e-324)
        with self.assertRaisesRegex(ValueError, "velocity"):
            ImprovementBandit.from_dict(endless)


if __name__ == "__main__":
    unittest.main()
