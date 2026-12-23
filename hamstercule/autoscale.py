"""How many workers of each harness a machine should run now, and how many copies each worker may start.

Nothing here starts, stops or claims anything: `Autoscaler.decide` takes what the caller measured and returns a
`ScalePlan`. A worker is an agent holding a task, so `active` counts busy workers and the queue counts the tasks nobody
has taken; a harness is wanted for the tasks it holds and its part of the queue. Unlimited harnesses fill first, metered
ones take what is left, and one on a rate-limit cooldown is given nothing until it ends.

Two windows of `hold_seconds` keep the numbers still. A target comes down only when nothing in the window wanted more,
and free RAM counts as the least of the window, so a dip lowers a target at once and a recovery must last to raise it.
The second also keeps new workers from being taken for small before they have grown: it covers growth within
`hold_seconds`. After that a worker using less than its `ram_mb_per_worker` leaves the rest to others, so set that, or
the reserve, for workers that grow late."""
import dataclasses
import math
import os
from dataclasses import dataclass, field

DIFFICULTY = ("easy", "medium", "hard")     # as in board.py; a task with none, or another, counts as medium
QUOTA_MODES = ("unlimited", "metered")
MAX_COPIES = 32                             # the most copies one worker may be allowed
RAM_MB_PER_WORKER = 512
RESERVE_RAM_MB = 2048                       # left for the person at the machine
FALLBACK_RAM_MB = 4096                      # taken as this machine's RAM for agents and reserve when nothing says


def _number(name, value, least=0, whole=False):
    if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)) or not math.isfinite(value) \
            or value < least:
        raise ValueError(f"{name}: a {'whole ' if whole else ''}number, {least} or more, not {value!r}")
    return value


def _counts(name, counts):
    return {k: _number(f"{name}[{k!r}]", n, whole=True) for k, n in (counts or {}).items()}


@dataclass(frozen=True)
class HarnessBudget:
    """What the owner of this machine allows one harness. `max_copies` is per worker; `cooldown_until` is the time
    (as `now`) its rate limit ends."""
    name: str
    min_workers: int = 0
    max_workers: int = 1
    quota_mode: str = "metered"
    max_copies: int = 2
    ram_mb_per_worker: float = RAM_MB_PER_WORKER
    cooldown_until: float = 0.0

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name:
            raise ValueError(f"name: a harness's name, not {self.name!r}")
        _number(f"{self.name}: min_workers", self.min_workers, whole=True)
        _number(f"{self.name}: max_workers", self.max_workers, self.min_workers, whole=True)
        if self.quota_mode not in QUOTA_MODES:
            raise ValueError(f"{self.name}: quota_mode: {' or '.join(QUOTA_MODES)}, not {self.quota_mode!r}")
        if _number(f"{self.name}: max_copies", self.max_copies, whole=True) > MAX_COPIES:
            raise ValueError(f"{self.name}: max_copies: at most {MAX_COPIES}, not {self.max_copies}")
        _number(f"{self.name}: ram_mb_per_worker", self.ram_mb_per_worker, 1)
        _number(f"{self.name}: cooldown_until", self.cooldown_until)

    def copies(self, difficulty) -> int:
        """The copies a task of this difficulty is worth, before the machine is looked at: none for an easy one, all
        for a hard one, half for one between; a metered harness gives half of each."""
        if difficulty == "easy" or not self.max_copies:
            return 0
        most = self.max_copies if self.quota_mode == "unlimited" else max(1, self.max_copies // 2)
        return most if difficulty == "hard" else most // 2


@dataclass(frozen=True)
class HostResources:
    """What the machine has. `ram_measured`: `available_ram_mb` is what is free now, so running workers are already
    out of it. False: it is an estimate that does not move, and running workers are counted against it."""
    available_ram_mb: float
    cpus: int
    reserve_ram_mb: float = RESERVE_RAM_MB
    reserve_cpus: int = 1
    ram_measured: bool = True

    def __post_init__(self):
        _number("available_ram_mb", self.available_ram_mb)
        _number("cpus", self.cpus, whole=True)
        _number("reserve_ram_mb", self.reserve_ram_mb)
        _number("reserve_cpus", self.reserve_cpus, whole=True)


def probe_resources(reserve_ram_mb=RESERVE_RAM_MB, reserve_cpus=None, meminfo="/proc/meminfo") -> HostResources:
    """This machine now. With no MemAvailable to read (macOS, Windows), half its RAM, or FALLBACK_RAM_MB when that is
    not known either. `reserve_cpus` is 1 unless given, and 0 on a machine with only one."""
    cpus = os.cpu_count() or 1
    free, measured = None, False
    try:
        with open(meminfo, encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    free, measured = int(line.split()[1]) / 1024, True
                    break
    except (OSError, ValueError, IndexError):
        pass
    if free is None:
        try:
            free = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024 / 1024 / 2
        except (AttributeError, OSError, ValueError):
            free = 0
        if free <= 0:
            free = FALLBACK_RAM_MB
    spare = min(1, cpus - 1) if reserve_cpus is None else reserve_cpus
    return HostResources(round(free, 1), cpus, reserve_ram_mb, spare, measured)


host_resources = probe_resources


@dataclass(frozen=True)
class ScalePlan:
    """One decision and all it was made from, in plain JSON values.

    `target_workers`: the workers each harness should have. Below `active` it means take no new task there, never stop
    a running one. `can_start`: the workers that may start this moment. It is less than target minus active while
    workers on their way out (a harness on cooldown) or running copies still hold the RAM and slots: start by this one.
    `copies`: by harness and difficulty, for `recommended_copies`."""
    now: float
    target_workers: dict
    can_start: dict
    copies: dict
    queue: dict
    active: dict
    copies_running: dict
    resources: dict
    budgets: dict
    limits: dict
    harnesses: dict = field(default_factory=dict)       # each one's state, previous, wanted, change, limited_by, reason

    def recommended_copies(self, harness, difficulty=None) -> int:
        """The copies a worker on this harness may have at once for a task this hard, those it already runs included; 0
        for a harness not in the plan.
        It is what fits beside the workers of this plan: ask the newest plan when a copy is asked for."""
        return self.copies.get(harness, {}).get(difficulty if difficulty in DIFFICULTY else "medium", 0)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d) -> "ScalePlan":
        return cls(**d)

    def explain(self) -> list:
        """One line for each harness, for a log or `ham status`."""
        return [f"{h}: {x['previous']} -> {self.target_workers[h]} workers ({x['reason']})"
                for h, x in self.harnesses.items()]


class _Window:
    """The best (max or min) of the values seen in the last `hold` seconds. A value stands until the next one is seen,
    so its time runs from then: callers that look rarely are damped too."""

    def __init__(self, best):
        self.best, self.rows = best, []

    def add(self, now, value, hold):
        rows = [(min(t, now), v) for t, v in self.rows]         # a clock set back does not end the hold
        if rows:
            rows[-1] = (now, rows[-1][1])
        self.rows = [r for r in rows if now - r[0] < hold] + [(now, value)]
        return self.best(v for _, v in self.rows)


class _Room:
    """What is left of each cap. `take` uses it for agents of `mb` each, or names the cap that has no room for them."""

    def __init__(self, workers, cpu, mb):
        self.workers, self.cpu, self.mb = workers, cpu, mb

    def take(self, mb, n=1):
        if self.workers < n:
            return "max_total_workers"
        if self.cpu < n:
            return "cpu"
        if self.mb < mb * n:
            return "ram"
        self.workers, self.cpu, self.mb = self.workers - n, self.cpu - n, self.mb - mb * n
        return None


class Autoscaler:
    """Keeps the two windows between decisions: make one for the node and call `decide` each time it looks at the
    queue. `workers_per_cpu`: the agents, copies included, one CPU outside the reserve may carry."""

    def __init__(self, max_total_workers=8, hold_seconds=120.0, workers_per_cpu=1.0):
        self.max_total_workers = _number("max_total_workers", max_total_workers, whole=True)
        self.hold_seconds = _number("hold_seconds", hold_seconds)
        self.workers_per_cpu = _number("workers_per_cpu", workers_per_cpu)
        self.last = None                    # the last ScalePlan
        self._ram = _Window(min)
        self._wanted, self._sharing = {}, {}            # harness -> _Window(max): its workers, those that want copies

    def to_dict(self) -> dict:
        return {"max_total_workers": self.max_total_workers, "hold_seconds": self.hold_seconds,
                "workers_per_cpu": self.workers_per_cpu, "last": self.last.to_dict() if self.last else None}

    def decide(self, queue_by_difficulty, active_by_harness, resources, now, budgets,
               copies_by_harness=None) -> ScalePlan:
        """`queue_by_difficulty`: tasks nobody has taken, {"easy": n, ...}. `active_by_harness`: workers holding a task.
        `budgets`: HarnessBudgets, in the order harnesses alike are preferred (or a dict with them as its values).
        `copies_by_harness`: the copies running now. Leave it out only if none can run: nothing else shows the CPUs
        they use, and the RAM they use would count against the workers."""
        _number("now", now)
        budgets = list(budgets.values() if isinstance(budgets, dict) else budgets)
        by = {b.name: b for b in budgets}
        if len(by) != len(budgets):
            raise ValueError("budgets: one for each harness")
        queue = dict.fromkeys(DIFFICULTY, 0)
        for d, n in _counts("queue_by_difficulty", queue_by_difficulty).items():
            queue[d if d in DIFFICULTY else "medium"] += n
        queued = sum(queue.values())
        active = {**dict.fromkeys(by, 0), **_counts("active_by_harness", active_by_harness)}
        running = _counts("copies_by_harness", copies_by_harness)
        for h in (*active, *running):
            if not isinstance(h, str):
                raise ValueError(f"a harness is named by a string, not {h!r}")
        ram_of = lambda h: by[h].ram_mb_per_worker if h in by else RAM_MB_PER_WORKER
        held = lambda workers: sum(n * ram_of(h) for h, n in workers.items())

        # The caps, for all agents together: what is free, and what the running workers have.
        cpu = int(max(0, resources.cpus - resources.reserve_cpus) * self.workers_per_cpu)
        ram_now = resources.available_ram_mb - resources.reserve_ram_mb
        if resources.ram_measured:
            ram_now += held(active) + held(running)
        ram = self._ram.add(now, ram_now, self.hold_seconds)
        others = {h: n for h, n in active.items() if h not in by}       # no budget: only the room they take counts
        n_others = sum(others.values())
        room = _Room(self.max_total_workers - n_others, cpu - n_others, ram - held(others))

        cooling = {h for h, b in by.items() if b.cooldown_until > now}
        healthy = sorted((h for h in by if h not in cooling), key=lambda h: by[h].quota_mode != "unlimited")
        target, full = dict.fromkeys(by, 0), {}

        def grow(h, upto):
            while target[h] < min(upto, by[h].max_workers):
                lacks = room.take(ram_of(h))
                if lacks:
                    full[h] = lacks
                    return
                target[h] += 1

        for h in healthy:
            grow(h, by[h].min_workers)
        for h in healthy:
            grow(h, active[h])
        left = queued - sum(max(0, target[h] - active[h]) for h in healthy)
        for mode in QUOTA_MODES:            # unlimited ones share the queue evenly, then metered ones what is left
            open_ = [h for h in healthy if by[h].quota_mode == mode]
            while left > 0 and open_:
                h = min(open_, key=target.get)
                before = target[h]
                grow(h, before + 1)
                if target[h] == before:
                    full.setdefault(h, "max_workers")
                    open_.remove(h)
                else:
                    left -= 1
        wanted = dict(target)
        for h in healthy:                   # what the window still holds, in the room nobody needs now
            grow(h, self._wanted.setdefault(h, _Window(max)).add(now, wanted[h], self.hold_seconds))
        self._wanted = {h: self._wanted[h] for h in healthy}            # a cooldown starts its harness afresh

        # What may start beside everything running, and then what copies fit beside the workers.
        n_running = sum(active.values()) + sum(running.values())
        room = _Room(self.max_total_workers - sum(active.values()), cpu - n_running, ram - held(active) - held(running))
        can_start = dict.fromkeys(by, 0)
        for h in healthy:
            while can_start[h] < target[h] - active[h] and not room.take(ram_of(h)):
                can_start[h] += 1
        workers = {h: max(n, target.get(h, 0)) for h, n in active.items()}
        stray = {h: n for h, n in running.items() if h not in healthy}
        room = _Room(math.inf, cpu - sum(workers.values()) - sum(stray.values()), ram - held(workers) - held(stray))
        sharing = {h: self._sharing.setdefault(h, _Window(max)).add(
            now, min(workers[h], active[h] + queue["medium"] + queue["hard"]), self.hold_seconds) for h in healthy}
        self._sharing = {h: self._sharing[h] for h in healthy}
        level = self._levels([by[h] for h in healthy], room, workers, sharing)
        copies = {h: {d: min(by[h].copies(d), level.get(h, 0)) for d in DIFFICULTY} for h in by}

        previous = {h: self.last.target_workers.get(h, active[h]) if self.last else active[h] for h in by}
        harnesses = {}
        for h, b in by.items():
            if h in cooling:
                why = f"rate limited for {math.ceil(b.cooldown_until - now)}s more"
            else:
                why = f"{b.quota_mode}, {queued} queued, {active[h]} running"
                if target[h] > wanted[h]:
                    why += f", {target[h] - wanted[h]} kept for up to {self.hold_seconds:g}s"
                if h in full:
                    why += f", no more: {full[h]}"
            harnesses[h] = {"state": "cooling_down" if h in cooling else b.quota_mode, "previous": previous[h],
                            "wanted": wanted[h], "limited_by": full.get(h), "reason": why,
                            "change": "same" if target[h] == previous[h] else
                                      "up" if target[h] > previous[h] else "down"}
        self.last = ScalePlan(
            now=now, target_workers=target, can_start=can_start, copies=copies, queue=queue, active=active,
            copies_running=running, resources=dataclasses.asdict(resources),
            budgets={h: dataclasses.asdict(b) for h, b in by.items()},
            limits={"max_total_workers": self.max_total_workers, "cpu_agents": cpu, "ram_mb": ram,
                    "ram_mb_now": ram_now, "hold_seconds": self.hold_seconds}, harnesses=harnesses)
        return self.last

    @staticmethod
    def _levels(budgets, room, workers, sharing) -> dict:
        """The copies each worker of a harness can have if all that may hold a task worth copies (`sharing`) use them
        at once: one more for each in turn, while they fit. Then a harness with none of those gets what one task could
        use of the rest, for a task that is claimed before the next plan."""
        level = {b.name: 0 for b in budgets}

        def share(open_, workers_each):
            while open_:
                for b in list(open_):
                    if level[b.name] >= b.copies("hard") or room.take(b.ram_mb_per_worker, workers_each(b)):
                        open_.remove(b)
                    else:
                        level[b.name] += 1

        share([b for b in budgets if sharing[b.name]], lambda b: sharing[b.name])
        for b in budgets:
            if not sharing[b.name] and b.max_workers and (workers[b.name] or not room.take(b.ram_mb_per_worker)):
                share([b], lambda b: 1)
        return level
