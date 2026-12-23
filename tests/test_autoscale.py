"""Unit tests for hamstercule/autoscale.py: how many workers and copies a machine should run."""
import ast
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import autoscale  # noqa: E402
from hamstercule.autoscale import Autoscaler, HarnessBudget, HostResources, ScalePlan, probe_resources  # noqa: E402

BIG = HostResources(available_ram_mb=64 * 1024, cpus=64)
CLAUDE = HarnessBudget("claude", max_workers=8, quota_mode="unlimited", max_copies=8)
CODEX = HarnessBudget("codex", max_workers=2, quota_mode="metered", max_copies=4)


def host(workers, cpus=64, **kw):
    """A machine whose free RAM is enough for this many more 512 MB workers."""
    return HostResources(2048 + 512 * workers, cpus, **kw)


def decide(queue, active=None, resources=BIG, now=1000, budgets=(CLAUDE, CODEX), scaler=None, **kw):
    scaler = scaler or Autoscaler(**{"max_total_workers": 16, **kw})
    return scaler.decide(queue, active or {}, resources, now, budgets)


class Workers(unittest.TestCase):
    def test_deep_queue_bursts_to_the_caps(self):
        p = decide({"easy": 20, "hard": 5})
        self.assertEqual(p.target_workers, {"claude": 8, "codex": 2})
        self.assertEqual(p.can_start, {"claude": 8, "codex": 2})
        self.assertEqual(p.harnesses["claude"]["limited_by"], "max_workers")

    def test_unlimited_fills_first_whatever_the_order(self):
        self.assertEqual(decide({"medium": 3}, budgets=(CODEX, CLAUDE)).target_workers, {"codex": 0, "claude": 3})
        self.assertEqual(decide({"medium": 9}, budgets=(CODEX, CLAUDE)).target_workers, {"codex": 1, "claude": 8})

    def test_no_more_workers_than_tasks(self):
        self.assertEqual(decide({}).target_workers, {"claude": 0, "codex": 0})
        self.assertEqual(decide({"hard": 1}, {"codex": 1}).target_workers, {"claude": 1, "codex": 1})

    def test_min_workers_take_from_the_queue(self):
        codex = HarnessBudget("codex", min_workers=1, max_workers=2)
        self.assertEqual(decide({}, budgets=(CLAUDE, codex)).target_workers, {"claude": 0, "codex": 1})
        self.assertEqual(decide({"easy": 3}, budgets=(CLAUDE, codex)).target_workers, {"claude": 2, "codex": 1})
        self.assertEqual(decide({}, budgets=(codex,), resources=host(0)).target_workers, {"codex": 0})

    def test_unlimited_harnesses_share_evenly(self):
        two = [HarnessBudget(n, max_workers=6, quota_mode="unlimited") for n in ("a", "b")]
        self.assertEqual(decide({"easy": 5}, budgets=two).target_workers, {"a": 3, "b": 2})
        self.assertEqual(decide({"easy": 2}, {"a": 3}, budgets=two).target_workers, {"a": 3, "b": 2})

    def test_each_cap_holds(self):
        for cap, kw in (("ram", {"resources": host(3)}), ("cpu", {"resources": host(50, cpus=4)}),
                        ("max_total_workers", {"max_total_workers": 3})):
            with self.subTest(cap):
                p = decide({"hard": 30}, **kw)
                self.assertEqual(p.target_workers, {"claude": 3, "codex": 0})
                self.assertEqual(p.harnesses["claude"]["limited_by"], cap)
                self.assertIn(cap, p.harnesses["claude"]["reason"])

    def test_running_workers_are_out_of_measured_ram_only(self):
        self.assertEqual(decide({"easy": 9}, {"claude": 2}, host(3)).target_workers["claude"], 5)
        self.assertEqual(decide({"easy": 9}, {"claude": 2}, host(3, ram_measured=False)).target_workers["claude"], 3)

    def test_a_smaller_harness_uses_ram_a_larger_one_cannot(self):
        large = HarnessBudget("large", max_workers=4, quota_mode="unlimited", ram_mb_per_worker=4096)
        self.assertEqual(decide({"easy": 9}, resources=host(9), budgets=(large, CODEX)).target_workers,
                         {"large": 1, "codex": 1})

    def test_workers_with_no_budget_take_room(self):
        p = decide({"easy": 9}, {"agy": 3}, max_total_workers=5)
        self.assertEqual(p.target_workers, {"claude": 2, "codex": 0})

    def test_random_plans_stay_inside_every_cap(self):
        rnd = random.Random(21)
        for _ in range(300):
            budgets = [HarnessBudget(f"h{i}", 0, rnd.randint(0, 9), rnd.choice(autoscale.QUOTA_MODES),
                                     rnd.randint(0, 9), rnd.choice((256, 512, 1500)), rnd.choice((0, 0, 1100)))
                       for i in range(3)]
            ram = {b.name: b.ram_mb_per_worker for b in budgets}
            s, now, active = Autoscaler(rnd.randint(0, 12), 60), 1000, dict.fromkeys(ram, 0)
            for _ in range(8):
                res = HostResources(rnd.randint(0, 16000), rnd.randint(1, 16), 2048, 1)
                queue = {d: rnd.randint(0, 6) for d in autoscale.DIFFICULTY}
                extra = {h: rnd.randint(0, 2) for h, n in active.items() if n}
                p = s.decide(queue, active, res, now, budgets, extra)
                running = sum(active.values())
                self.assertLessEqual(sum(p.target_workers.values()), min(s.max_total_workers, res.cpus - 1))
                if sum(p.target_workers.values()):
                    self.assertLessEqual(sum(n * ram[h] for h, n in p.target_workers.items()), p.limits["ram_mb_now"])
                new = sum(p.can_start.values())
                if new:
                    self.assertLessEqual(running + new, s.max_total_workers)
                    self.assertLessEqual(running + new + sum(extra.values()), res.cpus - 1)
                    self.assertLessEqual(sum(n * ram[h] for h, n in p.can_start.items()), res.available_ram_mb - 2048)
                workers = {h: max(n, active[h]) for h, n in p.target_workers.items()}
                rooms = {h: min(n, active[h] + queue["medium"] + queue["hard"]) * p.recommended_copies(h, "hard")
                         for h, n in workers.items()}
                if sum(rooms.values()):
                    self.assertLessEqual(sum(workers.values()) + sum(rooms.values()), res.cpus - 1)
                    self.assertLessEqual(sum((n + rooms[h]) * ram[h] for h, n in workers.items()),
                                         p.limits["ram_mb_now"])
                for b in budgets:
                    self.assertLessEqual(p.target_workers[b.name], b.max_workers)
                    self.assertLessEqual(p.recommended_copies(b.name, "hard"), b.max_copies)
                    if b.cooldown_until > now:
                        self.assertEqual(p.target_workers[b.name], 0)
                active = {h: rnd.randint(0, n + p.can_start[h]) for h, n in active.items()}
                now += rnd.randint(1, 50)


class Cooldown(unittest.TestCase):
    def test_backs_off_and_recovers(self):
        s = Autoscaler(16)
        limited = HarnessBudget("claude", max_workers=8, quota_mode="unlimited", max_copies=8, cooldown_until=1100)
        self.assertEqual(decide({"easy": 9}, scaler=s, now=1000).target_workers, {"claude": 8, "codex": 1})
        p = decide({"hard": 9}, scaler=s, now=1010, budgets=(limited, CODEX))
        self.assertEqual(p.target_workers, {"claude": 0, "codex": 2})       # at once: no hold on a rate limit
        self.assertEqual(p.recommended_copies("claude", "hard"), 0)
        self.assertEqual((p.harnesses["claude"]["state"], p.harnesses["claude"]["change"]), ("cooling_down", "down"))
        self.assertIn("90s", p.harnesses["claude"]["reason"])
        self.assertEqual(decide({}, scaler=s, now=1100, budgets=(limited, CODEX)).target_workers["claude"], 0)
        self.assertEqual(decide({"easy": 9}, scaler=s, now=1101, budgets=(limited, CODEX)).target_workers["claude"], 8)

    def test_its_running_workers_do_not_starve_the_others(self):
        limited = HarnessBudget("codex", max_workers=4, cooldown_until=2000)
        p = decide({"easy": 9}, {"codex": 4}, budgets=(CLAUDE, limited), max_total_workers=4)
        self.assertEqual(p.target_workers, {"claude": 4, "codex": 0})
        self.assertEqual(p.can_start, {"claude": 0, "codex": 0})            # the slots are still taken
        p = decide({"easy": 9}, {"codex": 1}, budgets=(CLAUDE, limited), max_total_workers=4)
        self.assertEqual(p.can_start, {"claude": 3, "codex": 0})


class Copies(unittest.TestCase):
    def table(self, plan, harness):
        return [plan.recommended_copies(harness, d) for d in autoscale.DIFFICULTY]

    def test_by_difficulty_and_quota(self):
        p = decide({"hard": 1}, {"claude": 1, "codex": 1})
        self.assertEqual(self.table(p, "claude"), [0, 4, 8])
        self.assertEqual(self.table(p, "codex"), [0, 1, 2])
        self.assertEqual(p.recommended_copies("claude", None), 4)
        self.assertEqual(p.recommended_copies("nobody", "hard"), 0)

    def test_only_what_fits_beside_the_workers(self):
        self.assertEqual(self.table(decide({"hard": 2}, resources=host(8)), "claude"), [0, 3, 3])   # 2 + 2 * 3
        self.assertEqual(self.table(decide({"hard": 2}, resources=host(50, cpus=7)), "claude"), [0, 2, 2])
        self.assertEqual(self.table(decide({"hard": 8}, resources=host(8)), "claude"), [0, 0, 0])

    def test_easy_tasks_leave_the_copies_to_the_hard_one(self):
        self.assertEqual(self.table(decide({"easy": 5, "hard": 1}, resources=host(12)), "claude"), [0, 4, 6])

    def test_running_copies_hold_their_room(self):
        s, small = Autoscaler(16), HostResources(65536, 9)
        self.assertEqual(self.table(decide({"hard": 1}, None, small, 0, [CLAUDE], s), "claude"), [0, 4, 7])
        p = s.decide({"easy": 7}, {"claude": 1}, small, 5, [CLAUDE], {"claude": 7})
        self.assertEqual((p.target_workers["claude"], p.can_start["claude"]), (8, 0))

    def test_running_copies_do_not_shrink_the_allowance(self):
        s = Autoscaler(16)
        self.assertEqual(self.table(decide({"hard": 2}, None, host(8), 0, [CLAUDE], s), "claude"), [0, 3, 3])
        p = s.decide({}, {"claude": 2}, host(0), 10, [CLAUDE], {"claude": 6})
        self.assertEqual(self.table(p, "claude"), [0, 3, 3])

    def test_a_dip_of_the_queue_does_not_raise_them(self):
        s, host16 = Autoscaler(16), HostResources(65536, 17)
        got = [decide(q, {"claude": 1}, host16, t, [CLAUDE], s).recommended_copies("claude", "hard")
               for t, q in ((0, {"hard": 7}), (5, {}), (10, {"hard": 7}), (100, {}), (230, {}))]
        self.assertEqual(got, [1, 1, 1, 1, 8])

    def test_a_task_claimed_before_the_next_plan_has_some(self):
        for queue in ({}, {"easy": 3}):
            self.assertEqual(self.table(decide(queue), "claude"), [0, 4, 8])
        self.assertEqual(self.table(decide({}, resources=host(4)), "claude"), [0, 3, 3])


class Hysteresis(unittest.TestCase):
    def targets(self, s, steps, budgets=(CLAUDE,)):
        return [decide(q, a, r, t, budgets, s).target_workers["claude"] for t, q, a, r in steps]

    def test_a_short_dip_of_the_queue_changes_nothing(self):
        s = Autoscaler(16, hold_seconds=60)
        self.assertEqual(self.targets(s, [(0, {"easy": 6}, {}, BIG), (20, {}, {"claude": 1}, BIG),
                                          (40, {"easy": 5}, {"claude": 1}, BIG), (90, {}, {"claude": 1}, BIG)]),
                         [6] * 4)
        self.assertIn("5 kept", s.last.harnesses["claude"]["reason"])

    def test_comes_down_when_the_dip_lasts(self):
        s = Autoscaler(16, hold_seconds=60)
        self.assertEqual(self.targets(s, [(0, {"easy": 6}, {}, BIG), (500, {}, {"claude": 3}, BIG),
                                          (530, {}, {"claude": 1}, BIG), (559, {}, {}, BIG), (560, {}, {}, BIG),
                                          (590, {}, {}, BIG), (619, {}, {}, BIG)]), [6, 6, 6, 6, 3, 1, 0])

    def test_no_hold(self):
        self.assertEqual(self.targets(Autoscaler(16, hold_seconds=0), [(0, {"easy": 6}, {}, BIG), (1, {}, {}, BIG)]),
                         [6, 0])

    def test_noisy_ram_settles_on_what_is_always_there(self):
        s = Autoscaler(16, hold_seconds=60)
        got = self.targets(s, [(t, {"easy": 9}, {}, host(5 if t % 20 else 4)) for t in range(0, 300, 10)])
        self.assertEqual(got, [4] * 30)
        self.assertEqual(self.targets(s, [(t, {"easy": 9}, {}, host(5)) for t in (300, 320, 340, 360)]), [4, 4, 4, 5])

    def test_a_burst_is_not_free_ram_until_it_has_grown(self):
        s = Autoscaler(16, hold_seconds=60)
        self.assertEqual(self.targets(s, [(0, {"easy": 9}, {}, host(4)), (5, {"easy": 5}, {"claude": 4}, host(3))]),
                         [4, 4])

    def test_a_clock_set_back(self):
        s = Autoscaler(16, hold_seconds=60)
        self.assertEqual(self.targets(s, [(9000, {"easy": 6}, {}, BIG), (10, {"easy": 2}, {}, BIG),
                                          (70, {"easy": 2}, {}, BIG)]), [6, 6, 2])


class Probe(unittest.TestCase):
    def probe(self, text, **kw):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "meminfo"
            if text is not None:
                path.write_text(text)
            return probe_resources(meminfo=str(path), **kw)

    def test_reads_meminfo(self):
        with mock.patch("os.cpu_count", return_value=8):
            r = self.probe("MemTotal: 16000000 kB\nMemAvailable:    8388608 kB\n", reserve_ram_mb=1024, reserve_cpus=2)
        self.assertEqual(r, HostResources(8192.0, 8, 1024, 2, True))

    def test_falls_back(self):
        for text in (None, "", "MemAvailable:\n", "MemAvailable: lots kB\n"):
            with self.subTest(text), mock.patch("os.cpu_count", return_value=None):
                with mock.patch("os.sysconf", side_effect=lambda n: {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": 2 ** 21}[n],
                                create=True):
                    self.assertEqual(self.probe(text), HostResources(4096.0, 1, 2048, 0, False))
                with mock.patch("os.sysconf", side_effect=ValueError, create=True):
                    self.assertEqual(self.probe(text).available_ram_mb, autoscale.FALLBACK_RAM_MB)

    def test_this_machine(self):
        r = autoscale.host_resources()
        self.assertGreater(r.available_ram_mb, 0)
        self.assertGreaterEqual(r.cpus, 1)


class Snapshot(unittest.TestCase):
    def test_json_round_trip(self):
        s = Autoscaler(16)
        self.assertIsNone(json.loads(json.dumps(s.to_dict()))["last"])
        p = decide({"hard": 3, None: 1, "odd": 1}, {"claude": 1, "agy": 1}, scaler=s)
        d = json.loads(json.dumps(p.to_dict(), allow_nan=False))
        self.assertEqual(d, p.to_dict())
        self.assertEqual(ScalePlan.from_dict(d), p)
        self.assertEqual(s.to_dict()["last"], d)
        self.assertEqual(d["queue"], {"easy": 0, "medium": 2, "hard": 3})
        self.assertEqual(p.explain()[0], "claude: 1 -> 6 workers (unlimited, 5 queued, 1 running)")

    def test_refuses_bad_values(self):
        for kw in ({"name": ""}, {"min_workers": 3}, {"max_workers": -1}, {"max_workers": True}, {"quota_mode": "free"},
                   {"max_copies": 33}, {"ram_mb_per_worker": 0}, {"cooldown_until": float("inf")}):
            with self.subTest(kw), self.assertRaises(ValueError):
                HarnessBudget(**{"name": "x", "max_workers": 2, **kw})
        for queue, active, budgets in (({"easy": -1}, {}, [CLAUDE]), ({}, {"claude": 1.5}, [CLAUDE]),
                                       ({}, {None: 1}, [CLAUDE]),
                                       ({}, {}, [CLAUDE, CLAUDE])):
            with self.subTest((queue, active)), self.assertRaises(ValueError):
                decide(queue, active, budgets=budgets)

    def test_standard_library_only(self):
        tree = ast.parse(Path(autoscale.__file__).read_text())
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {
            "." * n.level + (n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual({n.split(".")[0] for n in names}, set(sys.stdlib_module_names))


if __name__ == "__main__":
    unittest.main()
