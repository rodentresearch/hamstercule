"""An integrator's run: slots planned while others are out; results out of order, failed, or never there; islands that stay empty;
arms that join; saves between any two calls. Everything is kept twice: one copy is saved and loaded as JSON text all the time."""
import sys; sys.path.insert(0, ".")
import json, math, random, time, traceback
from collections import Counter
from multiprocessing import Pool
from hamstercule.islands import STRATEGIES, ImprovementBandit, IslandArchive, select_slot_plan

def again(x): return type(x).from_dict(json.loads(json.dumps(x.to_dict(), allow_nan=False)))
def text(s): return [json.dumps(x.to_dict(), allow_nan=False) if x else None for x in s]

def check_plan(s, p, out, kw, stats):
    a, b, m = s; here = a.islands[p.island]; own = p.parent_ids[:-1] if p.is_migration else p.parent_ids
    mine = {c.candidate_id for c in here.elites.values()}
    assert set(own) <= mine and len(set(p.parent_ids)) == len(p.parent_ids), "parents"
    assert len(own) == min(kw["parents"], len(mine)), "how many parents"
    nth = b.arms[p.island].attempts + sum(q.island == p.island for q in out) + 1
    due = kw["migration_interval"] and nth % kw["migration_interval"] == 0
    could = any(a.migrants(n, p.island) for n in a.islands if n != p.island)
    assert p.is_migration == bool(due and own and could), "crossover or not"
    assert (p.model_family is None) == (m is None) and (m is None or p.model_family in m.arms), "model"
    stats["plans"] += 1; stats["crossovers"] += p.is_migration; stats["fresh starts"] += not own
    if p.is_migration:
        w = p.parent_ids[-1]
        assert w not in here.known(), "migrant known"
        homes = [i for i in a.islands.values() if any(c.candidate_id == w for c in i.elites.values())]
        assert any(i.best.candidate_id != w for i in homes), "a best was sent from its own island"
        stats["champion sent"] += w == a.best().candidate_id
        stats["migrant is some island's best"] += any(i.best and i.best.candidate_id == w for i in a.islands.values())

def world(seed):
    r = random.Random(seed); stats = Counter()
    mode = r.choice(("max", "min")); sign = 1 if mode == "max" else -1; K, M = r.choice((1, 2, 3, 5, 12)), r.choice((0, 1, 2, 4))
    level, scale, delta = r.choice((-50., -1., 0., 1., 50.)), r.choice((1e-6, 1., 1e6)), r.choice((0., 0., .05, 1.))
    names = [f"i{k}" for k in range(K)]; extra = r.choice(([], ["other"]))
    a = IslandArchive(names, mode, delta * scale, r.choice((None, level * scale)), r.choice((None, 1, 2, 7)))
    b = ImprovementBandit(r.sample(names + extra, K + len(extra)), r.choice((.5, .9, .99)), r.choice((0, .7, 2.)), r.randrange(5))
    m = ImprovementBandit([f"m{k}" for k in range(M)], seed=r.randrange(5)) if M else None
    kw = dict(migration_interval=r.choice((0, 1, 2, 3, 5)), parents=r.choice((1, 1, 2, 4)), strategy=r.choice(STRATEGIES),
              model_strategy=r.choice(STRATEGIES), pressure=r.choice((0, 1., 3., math.inf)))
    workers, fail, lose, dead = r.choice((1, 3, 8, 20)), r.choice((0, .2, .9)), r.choice((0, 0, .1)), r.choice((None, None, names[0]))
    coarse = r.random() < .5
    one, two, out, n = [a, b, m], [again(x) if x else None for x in (a, b, m)], [], 0
    def reload():
        for k in range(3):
            if two[k] is not None and r.random() < .4: two[k] = again(two[k]); stats["loads"] += 1
    first = names[0]
    bad = [lambda s: s[0].add("nowhere", "new", 1., (0,)), lambda s: s[0].add(first, "new", math.nan, (0,)), lambda s: s[0].add(first, "new", 1., (.5,)),
           lambda s: s[0].add(first, "new", 1., (0,), ["ok", 3]), lambda s: s[0].migrate(first, first), lambda s: s[1].update("nowhere", 1.),
           lambda s: s[1].update(first, math.inf), lambda s: s[1].add_arm(first), lambda s: select_slot_plan(*s, migration_interval=-1),
           lambda s: select_slot_plan(*s, pressure=-1), lambda s: select_slot_plan(*s, strategy="best"), lambda s: s[1].select(pending={first: -1})]
    for t in range(160):
        while len(out) < workers:
            reload(); was = text(one); shipped = out if r.random() < .5 else json.loads(json.dumps(out))
            p = select_slot_plan(*one, pending=out, **kw); q = select_slot_plan(*two, pending=shipped, **kw)
            assert p == q, ("after a load another plan", p, q); assert text(one) == was, "planning changed the state"
            check_plan(one, p, out, kw, stats); out.append(p)
        p = out.pop(r.randrange(len(out)))
        if r.random() < lose: stats["lost"] += 1; continue
        gain = 0.0
        if p.island != dead and r.random() >= fail:
            n += 1; score = level + r.gauss(sign * t / 50, 1); score = (round(score, 1) if coarse else score) * scale; reload()
            args = p.island, f"c{n}", score, (r.randrange(3), r.choice("ab")), p.parent_ids, p.model_family
            x, y = one[0].add(*args), two[0].add(*args); assert x == y, "add"; gain = x.gain
            assert 0 <= gain <= 2 and (not gain or x.island_best) and x.global_best <= x.island_best <= x.niche_best, ("flags", x)
            stats["gains"] += gain > 0
        else: stats["failed"] += 1
        reload()
        for s in (one, two):
            s[1].update(p.island, gain)
            if s[2]: s[2].update(p.model_family, gain)
        if K > 1 and r.random() < .05:
            q = r.sample(names, 2); x, y = one[0].migrate(*q), two[0].migrate(*q); assert x == y, "migrate"; stats["migrated"] += x is not None
            assert x is None or not x.global_best and x.niche_best, "a migrant"
        if M and r.random() < .01:
            for s in (one, two): s[2].add_arm(f"late{t}")
        if r.random() < .2:
            was, call = text(one), r.choice(bad)
            try: call(one); raise AssertionError("a bad call was accepted")
            except ValueError: stats["refused"] += 1
            assert text(one) == was, "a call that raised changed the state"
        assert text(one) == text(two), "the saved copy went another way"
        for k in (1, 2):
            if one[k]:
                for got in (one[k].means(), one[k].thompson("beta"), one[k].thompson("normal"), one[k].ucb1()):
                    assert not any(map(math.isnan, got.values())), "nan"
                assert all(0 <= v <= 1 for v in one[k].means().values()), "means"
    if dead: assert all(c.parent_ids or True for c in one[0].islands[dead].elites.values()) and one[0].islands[dead].evaluations <= stats["migrated"], "the dead island made something"
    return stats

def job(seed):
    try: return seed, world(seed), None
    except Exception: return seed, Counter(), traceback.format_exc()[-900:]
if __name__ == "__main__":
    t0, total, wrong, done = time.time(), Counter(), [], 0
    with Pool(4) as pool:
        for seed, stats, err in pool.imap_unordered(job, range(4000), chunksize=10):
            total += stats; done += 1
            if err: wrong.append((seed, err))
            if time.time() - t0 > 50: pool.terminate(); break
    print(f"{done} runs, {len(wrong)} wrong, {time.time() - t0:.0f} s\n{dict(total)}")
    print(Counter(e.strip().splitlines()[-1][:160] for _, e in wrong))
    for seed, err in wrong[:3]: print(f"--- seed {seed}\n{err}")
