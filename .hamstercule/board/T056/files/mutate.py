"""Break one rule of the islands at a time, in a copy of the tree: does the test that is about it notice? (after T054's)

    python3 mutate.py [SHARE OF]        # from the repository root; "0 2" and "1 2": two halves, for two jobs

Each mutant runs against the tests named beside it (words of their names); exit 1 when one survives or no longer applies."""
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E, R, W = "hamstercule/engine.py", "hamstercule/render.py", "hamstercule/ws.py"
CHAMP = '        if champ and champ not in at and any(e["status"] == "accepted" for e in arch):'
MUTANTS = [     # what is broken, the file, its text, what it becomes, words of the names of the tests that must fail
    ("a control run has islands", E, 'return ws.cfg["round"]["islands"] > 0 and not ws.cfg["round"]["control"]', 'return ws.cfg["round"]["islands"] > 0', "its_own"),
    ("the setting is always on", W, '"islands": 0, "control"', '"islands": 3, "control"', "off_a_round"),
    ("an attempt without a score does not count", E, "        bandit.update(where, gain)", "        if gain:\n            bandit.update(where, gain)", "improves no_island_placed"),
    ("the baseline is not passed in", E, '                         st.get("baseline"))\n    bandit', "                         None)\n    bandit", "no_island_placed"),
    ("the higher score is always the better one", E, '"min" if cfg["problem"]["mode"] == "min" else "max", max(0.0', '"max", max(0.0', "lower_score"),
    ("one niche for an island", E, '(fam, e["direction"]), built_on)', '("",), built_on)', "no_island_placed"),
    ("a fatally wrong result is built on", E, "        if k in sound:", '        if e.get("gate_score") is not None:', "no_island_placed"),
    ("the record's island is not read", E, '        if e.get("island") in names:', "        if False:", "no_island_placed"),
    ("nor written", E, '("blind_pair", "revisit_of", "island")', '("blind_pair", "revisit_of")', "improves"),
    ("a gain need not beat the parents", E, '(fam, e["direction"]), built_on)', '(fam, e["direction"]))', "no_island_placed"),
    ("the score that ablation left is not used", E, "home.add(where, k, stands(e)[1], (fam", 'home.add(where, k, e["gate_score"], (fam', "no_island_placed"),
    ("a negative min_delta stops the run", E, 'else "max", max(0.0, cfg["eval"]["min_delta"]),', 'else "max", cfg["eval"]["min_delta"],', "lower_score"),
    ("a child is not on its parent's island", E, '        elif e.get("parent") in at:', "        elif False:", "no_island_placed"),
    ("a method does not stay on its island", E, "lines.get(fam) or min(names", "min(names", "no_island_placed"),
    ("a new line goes to the first island", E, "min(names, key=lambda n: bandit.arms[n].attempts)", "names[0]", "no_island_placed"),
    ("a slot that gave nothing opens a line", E, "            continue\n        else:\n            where = lines", "            where = names[0]\n        else:\n            where = lines", "no_island_placed"),
    ("plans of the round are not pending", E, "select_slot_plan(home, bandit, pending=plans)", "select_slot_plan(home, bandit)", "improves"),
    ("a stuck result is a start", E, "for niche, c in i.elites.items() if not stuck(c.candidate_id, c.score)}", "for niche, c in i.elites.items()}", "stuck"),
    ("a slot with `from` is placed too", E, '                out.append({"mode": "refine", "base": s["from"], "also": []})\n                continue\n            plans', "                pass\n            plans", "its_own"),
    ("a champion set by hand is not seen", E, CHAMP, "        if False:", "set_by_hand"),
    ("the first baseline is an island's", E, CHAMP, "        if champ and champ not in at:", "improves"),
    ("the second parent is lost", E, '"base": base, "also": also, "island"', '"base": base, "also": [], "island"', "told_of_a_parent"),
    ("the fixed rules place the slots", E, "    if islands_on(ws):\n        home", "    if False:\n        home", "improves"),
    ("check_plan goes by the stage", E, "    if islands_on(ws):          # `stage`", "    if False:          # `stage`", "planner_is_told"),
    ("check_plan lets fresh starts stack", E, "        for d in sorted({d for d in fresh if fresh.count(d) > 1}):", "        for d in []:", "planner_is_told"),
    ("check_plan refuses all that stack", E, 'for d, b in zip(named, begin) if not b["base"]]', "for d, b in zip(named, begin)]", "planner_is_told"),
    ("check_plan stops at a missing direction", E, "fresh = [str(d) for d, b", "fresh = [d for d, b", "planner_is_told"),
    ("the planner is told of the stage", R, "    elif islands_on(ws):\n        begin", "    elif False:\n        begin", "planner_is_told"),
    ("the planner is always asked for other directions", R, 'if sum(not b["base"] for b in begin) > 1 else ""', 'if True else ""', "planner_is_told"),
    ("the prover is not shown the second parent", R, 'f"this one what can improve it.\\n\\n{others}" if also else ""', 'f"this one what can improve it.\\n\\n{others}" if False else ""', "told_of_a_parent"),
    ("the summary names no island", R, '        where = "" if at is None else', '        where = "" if True else', "told_of_a_parent"),
    ("nor the second parent's", R, 'for k in e.get("also") or []\n                if at', "for k in []\n                if at", "told_of_a_parent"),
    ("any count is taken", W, '    ("round", "islands"): (True, 0, None),\n', "", "no_count"),
]
NAMES = re.findall(r"    def (test_\w+)", Path("tests/test_island_rounds.py").read_text())


def one(mutant):
    what, path, old, new, words = mutant
    tests = [n for n in NAMES if any(w in n for w in words.split())]
    with tempfile.TemporaryDirectory() as tmp:
        for d in ("hamstercule", "tests"):
            shutil.copytree(d, Path(tmp, d), ignore=shutil.ignore_patterns("__pycache__"))
        f = Path(tmp, path)
        text = f.read_text()
        if text.count(old) != 1 or len(tests) != len(words.split()):
            return False, f"NOT APPLIED ({text.count(old)} places, {len(tests)} tests): {what}"
        f.write_text(text.replace(old, new))
        compile(f.read_text(), path, "exec")        # a mutant that is no Python would only show that it is none
        p = subprocess.run([sys.executable, "-m", "unittest", *(f"tests.test_island_rounds.IslandRounds.{t}" for t in tests)],
                           cwd=tmp, capture_output=True, text=True, timeout=300)
        failed = set(re.findall(r"^(?:FAIL|ERROR): (test_\w+)", p.stderr, re.M))
        last = [ln for ln in p.stderr.splitlines() if re.match(r"\w*(Error|HamError)\b|hamstercule\.", ln)][-1:]
        return failed == set(tests), (f"noticed: {what} ({(last or ['?'])[0][:120]})" if failed == set(tests)
                                      else f"SURVIVED: {what} (in {sorted(set(tests) - failed)})")


share, of = (int(x) for x in (sys.argv[1:] or ("0", "1")))
with ThreadPoolExecutor(10) as pool:
    got = list(pool.map(one, MUTANTS[share::of]))
for ok, said in got:
    print(said)
print(f"{sum(ok for ok, _ in got)} of {len(got)} noticed")
sys.exit(not all(ok for ok, _ in got))
