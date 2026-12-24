"""Does a shared run with round.family_bandit left out give the same slots, events and leases as before T058?

    python3 hub_parity.py BASE_TREE CHANGED_TREE [SHARE OF]      # "0 2" and "1 2": half of the scenes each, for two jobs

Plays scripted shared runs on both source trees: a hub, nodes of several model families that hold tasks at the same time
and hand them in a turn later, and a clock of the script's (tests/test_team.py's Team). Compared, as text: every answer to
a node that asked for work, the lease table after it, each round's slots.json and summary.md, the events and the record.
Lease ids, commits, temp paths and the real time in the events differ from run to run: they are numbered in the order they
turn up, or taken out. Two controls: the base against itself (is the comparison steady?) and against the changed tree with
the setting on (would it show a difference?). Exit 0 when nothing else differs and the second control does, but for PLAIN."""
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLAIN = "a control run", "one family"        # here nothing may differ with the setting on either
THREE = {"alice": ("claude", 3), "bob": ("gemini", 2), "carol": ("gpt", 1)}     # node: (its family, how many tasks it asks for)
SCENES = {      # name: (the nodes, make_repo's arguments, [round] settings, seconds between turns, what else happens)
    "three families": (THREE, {"rounds": 3}, {}, 7, ""),
    "one owner's two nodes, 4 drafts": ({**THREE, "dave": ("claude", 2)}, {"rounds": 2, "provers": 4}, {}, 4, "same owner"),
    "blind pairs": (THREE, {"rounds": 2}, {"blind_pair_percent": 100}, 7, ""),
    "revisits": (THREE, {"rounds": 3}, {"revisit_percent": 100}, 7, "regress"),
    "islands": (THREE, {"rounds": 3}, {"islands": 2}, 7, ""),
    "a control run": (THREE, {"rounds": 2}, {"control": "independent"}, 7, ""),
    "one family": ({n: ("claude", p) for n, (_, p) in THREE.items()}, {"rounds": 2}, {}, 7, ""),
    "a node that vanishes": (THREE, {"rounds": 1}, {}, 7, "alice vanishes"),
    "board tasks, dispatch on": (THREE, {"rounds": 1}, {}, 7, "board"),
}


def one(tree, scene, on):
    """{what: its text} of one scene on one source tree."""
    tree = str(Path(tree).resolve())
    sys.path[:0] = [tree, f"{tree}/tests"]
    import fake_agent
    import test_team
    from hamstercule import board, engine
    assert engine.__file__.startswith(tree + "/"), engine.__file__
    nodes, cfg, settings, tick, what = SCENES[scene]
    with tempfile.TemporaryDirectory() as tmp:
        t = test_team.Team(tmp, names=(), **cfg)
        try:
            for name in nodes:
                t.add(name, owner="alice" if what == "same owner" and name == "dave" else None)
            team = t.hub.team()
            for name, (family, _) in nodes.items():
                team["members"][name]["family"] = family
            t.hub.save_team(team)
            t.hub.ws.cfg["round"].update(settings, **({"family_bandit": True} if on else {}))
            with t.ws.lock():
                t.ws.save_state({**t.ws.state(), "created": 7})
                if what == "board":
                    t.hub.ws.cfg["board"]["dispatch"]["enabled"] = True
                    st = board.load(t.ws)
                    for n in range(4):
                        board.post(t.ws, st, f"what does part {n} of score.py measure?", kind="research", now=t.clock)
                    board.save(t.ws, st)
            held, said, drafts = {n: [] for n in nodes}, [], 0
            for turn in range(150):
                v = t.hub.cycle(now=t.clock)
                said.append([v["round"], v["phase"], v["status"]])
                if v["done"] and not any(held.values()):
                    break
                for name, (family, places) in nodes.items():
                    if what == "alice vanishes" and name == "alice" and drafts:
                        held[name] = []         # what she took is never handed in
                        continue
                    does = "regress" if what == "regress" or family == "gemini" else "good"
                    sc = {"slots": cfg.get("provers", 3), "prover": {f"R{r:03}.P{p}": does for r in range(1, 9) for p in range(1, 9)}}
                    for task in held[name]:
                        fake_agent.act(task["prompt_file"][:-3] + ".json", sc)
                        said.append([name, "handed in", task["id"], t.nodes[name].submit(task["id"]).get("ok")])
                    got = t.nodes[name].next(places)
                    held[name] = got["tasks"]
                    drafts += name == "alice" and sum(".prove." in x["id"] for x in got["tasks"])
                    said += [[name, [x["id"] for x in got["tasks"]], got["reason"]], t.ws.state()["tasks"]]
                t.clock += 11 * 60 if what == "alice vanishes" and drafts else tick
            else:
                raise SystemExit(f"{scene}: not done after {turn + 1} turns")
            out = {"answers and leases": json.dumps(said, indent=0, default=str),
                   **{f: t.ws.p(f).read_text() for f in ("events.jsonl", "record.jsonl")},
                   **{p.relative_to(t.ws.dir).as_posix(): p.read_text() for name in ("slots.json", "summary.md")
                      for p in sorted(t.ws.p("rounds").glob(f"*/{name}"))}}
        finally:
            t.close()
        names = {}
        number = lambda kind: lambda m: names.setdefault(m[0], f"{kind}{len(names)}")       # noqa: E731
        leases = "|".join(sorted(set(re.findall(r'"lease": "(\w+)"', out["answers and leases"])))) or "-"
        for f, text in out.items():
            for p in (str(Path(tmp).resolve()), tmp, tree):
                text = text.replace(p, "PATH")
            text = re.sub(r'("(?:t|seconds|took|mtime)": )[\d.]+', r"\1 0", text)      # first: the time has ten digits, as a short commit id has
            text = re.sub(rf"\b({leases})\b", number("lease"), re.sub(r"\b[0-9a-f]{40}\b", number("commit"), text))
            out[f] = re.sub(r"\b[0-9a-f]{10}\b", number("short"), text)
        return out


def main():
    if sys.argv[1] == "--one":
        json.dump(one(sys.argv[2], sys.argv[3], sys.argv[4] == "on"), sys.stdout)
        return 0
    t0, (base, new) = time.time(), sys.argv[1:3]
    share, of = (int(x) for x in (sys.argv[3:] or ("0", "1")))
    scenes = list(SCENES)[share::of]

    def left(job):
        p = subprocess.run([sys.executable, __file__, "--one", job[1], job[0], job[2]], capture_output=True, text=True)
        if p.returncode:
            raise SystemExit(f"{job}: {p.stderr[-3000:]}")
        return json.loads(p.stdout)
    jobs = [(s, *x) for s in scenes for x in ((base, "off"), (new, "off"), (base, "off"), (new, "on"))]
    with ThreadPoolExecutor(12) as pool:
        got = list(pool.map(left, jobs))
    bad = 0
    differ = lambda a, b: [f for f in sorted({*a, *b}) if a.get(f) != b.get(f)]     # noqa: E731
    for name, a, b, again, on in zip(scenes, got[::4], got[1::4], got[2::4], got[3::4]):
        kinds = [json.loads(ln)["event"] for ln in a["events.jsonl"].splitlines()]
        mine, noise, shown = differ(a, b), differ(a, again), differ(a, on)
        bad += bool(mine or noise) or bool(shown) == (name in PLAIN)
        print(f"{name}: {len(a)} lists and files, {len(kinds)} events, {kinds.count('leased')} leases: "
              + (f"DIFFER {mine}" if mine else "the same as before") + (f"; NOT STEADY {noise}" if noise else "")
              + f"; with the setting on {len(shown)} differ")
        for f in (mine or noise)[:3]:
            x, y = ((t.get(f) or "").splitlines() for t in (a, b if mine else again))
            print("\n".join(f"     {f}: {p[:220]!r} -> {q[:220]!r}" for p, q in zip(x, y) if p != q)[:1500])
    print(f"{len(scenes) - bad} of {len(scenes)} scenes as they should be, {time.time() - t0:.0f} s")
    return bad


if __name__ == "__main__":
    sys.exit(main())
