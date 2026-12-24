"""Which draw should share a round's drafts among model families? Simulated runs with the project's own archive and bandit.

    python3 strategy.py RUNS SCENE...       # from the repository root; the scenes by number, half a minute for three

A draft of family a halves the distance to the optimum with the chance given, one of b and c with theirs, else it is
worse than what it built on. Family z is on the roster, and none of its nodes is there any more: what is meant for it is
written by one of the others. Draws:
    ucb1, beta          the bandit's own `ucb1` and `thompson_beta`
    first+beta          before it: a family with less than one attempt left in memory comes first, in random order
    last N+beta         before it: a family that none of the last N slots per family were meant for or written by
    engine              what the code does: engine.prefer_families itself, told the record of the simulated run
For each: the share of the later half of the drafts that a wrote, in how many runs another family that is there wrote none
of those, how often the distance was halved, and with 3 islands how many (island, family) pairs were tried."""
import math
import os
import random
import sys
import time
from collections import Counter
from multiprocessing import Pool
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path.cwd()))
from hamstercule import engine  # noqa: E402
from hamstercule.islands import ImprovementBandit, IslandArchive, select_slot_plan  # noqa: E402

SCENES = [      # what, the chances, are they swapped half way, islands
    ("one of two improves", {"a": 1.0, "b": 0.0}, False, 1), ("one of three improves, 3 islands", {"a": 1.0, "b": 0.0, "c": 0.0}, False, 3),
    ("0.5 against 0.1", {"a": 0.5, "b": 0.1}, False, 1), ("0.5 against 0.1, swapped half way", {"a": 0.5, "b": 0.1}, True, 1),
    ("0.5 against 0.1, and a family that left", {"a": 0.5, "b": 0.1, "z": None}, False, 1),
    ("0.5 against 0.1, and two that left, 3 islands", {"a": 0.5, "b": 0.1, "y": None, "z": None}, False, 3)]
DRAWS = [("ucb1", 0.9), ("beta", 0.9), ("first+beta", 0.8), ("last 5+beta", 0.9), ("last 4+beta", 0.9), ("engine", 0.9)]


def pick(bandit, how, given, had, rng):
    new = []
    if how.startswith("first"):
        new = [f for f, a in bandit.arms.items() if a.visits + given[f] < 1]
    elif how.startswith("last"):
        lately = {x for pair in had[-int(how[5]) * len(bandit.arms):] for x in pair}
        new = [f for f in bandit.arms if f not in lately and not given[f]]
    return rng.choice(new) if new else bandit.select("ucb1" if how == "ucb1" else "thompson_beta", pending=given, rng=rng)


def play(run, chances, swap, islands, rounds, how, decay, slots=3):
    names, there = sorted(chances), [x for x in sorted(chances) if chances[x] is not None]
    rec = []        # and what engine.prefer_families reads of a workspace:
    ws = SimpleNamespace(record=lambda: rec, team=lambda: {"members": {f: {"family": f, "qualified": True, "roles": ["prove"]} for f in names}},
                         cfg={"round": {"family_bandit": True, "control": "", "islands": islands}, "problem": {"mode": "min"},
                              "eval": {"min_delta": 0.0}})
    home = IslandArchive([str(i + 1) for i in range(islands)], "min", 0.0, 1.0)
    isl, fam = ImprovementBandit(home.islands), ImprovementBandit(names, decay=decay)
    dice, took, pairs, had = random.Random(f"{run}/dice"), [], set(), []
    for r in range(1, rounds + 1):
        now = {"a": chances["b"], "b": chances["a"]} if swap and r > rounds // 2 else chances
        rng, plans, given = random.Random(f"{run}/{r}"), [], Counter()
        begin = [{"mode": "explore"} for _ in range(slots)]
        if how == "engine":
            engine.prefer_families(ws, {"created": run, "round": r, "baseline": 1.0}, begin)
        for b in begin:
            f = b.get("prefer_family") or pick(fam, how, given, had, rng)
            given[f] += 1
            plans.append(select_slot_plan(home, isl, pending=plans)._replace(model_family=f))
        best = {i: home.best(i).score if home.best(i) else 1.0 for i in home.islands}
        for i, p in enumerate(plans, 1):
            by = p.model_family if p.model_family in there else dice.choice(there)
            score = best[p.island] * (0.5 if dice.random() < now[by] else 1.5)
            parent, *also = p.parent_ids or [None]
            rec.append({"round": r, "slot": f"P{i}", "direction": "D1", "approach": f"m{len(took) % 5}: x", "artifact": "x", "parent": parent,
                        "also": also, "status": "scored", "gate_ok": True, "gate_score": score, "objections": [], "island": p.island,
                        "family": by, "prefer_family": p.model_family})
            gain = home.add(p.island, engine.key(rec[-1]), score, (f"m{len(took) % 5}", "D1"), p.parent_ids).gain
            isl.update(p.island, gain)
            fam.update(by, gain)
            took.append((r, by))
            had.append((p.model_family, by))
            pairs.add((p.island, by))
    return took, pairs, max(0.0, -math.log2(home.best().score))


def cell(job):
    chances, swap, islands, rounds, how, decay = job
    there = [x for x in chances if chances[x] is not None]
    share = none = gain = seen = 0
    for run in range(RUNS):
        took, pairs, best = play(run, *job)
        late = Counter(f for r, f in took if r > rounds // 2)
        share += late["a"] / sum(late.values())
        none += any(not late[f] for f in there if f != "a")
        gain, seen = gain + best, seen + len(pairs)
    return (f"  {how:<12}{decay}: a wrote {share / RUNS:4.0%} of the later drafts, another none of them in {none / RUNS:4.0%} of runs; "
            f"{gain / RUNS:5.2f} halvings" + (f"; {seen / RUNS:.1f} of {islands * len(there)} pairs" if islands > 1 else ""))


if __name__ == "__main__":
    RUNS, t0 = int(sys.argv[1]), time.time()
    heads = [(*SCENES[int(i)], rounds) for i in sys.argv[2:] for rounds in (6, 12)]
    jobs = [(c, s, i, r, *d) for _, c, s, i, r in heads for d in DRAWS]
    with Pool(min(8, os.cpu_count() or 2)) as pool:         # forked: RUNS is known there
        lines = pool.map(cell, jobs, chunksize=1)
    for n, (what, *_, rounds) in enumerate(heads):
        print(f"\n{what}; {rounds} rounds of 3")
        print("\n".join(lines[n * len(DRAWS):(n + 1) * len(DRAWS)]))
    print(f"\n{RUNS} runs each, {time.time() - t0:.0f} s")
