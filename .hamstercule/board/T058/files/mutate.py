"""Break one rule of round.family_bandit at a time, in a copy of the tree: does the test that is about it notice?
(after T056's mutate.py)

    python3 mutate.py [SHARE OF]        # from the repository root; "0 2" and "1 2": two halves, for two jobs

Each mutant runs against the tests named beside it (words of their names); exit 1 when one survives or no longer applies."""
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

E, H, R, W = (f"hamstercule/{n}.py" for n in ("engine", "hub", "render", "ws"))
WHO = 'if m.get("qualified") and "prove" in m.get("roles", [])}'
HAD = 'had = [{e.get("prefer_family"), family_name(e.get("family"))} for e in rec]'
KIN = 'kin = {x["node"] for x in self.free_nodes(turn, {}, None, now) if x["family"] == meant} if meant else ()'
MUTANTS = [     # what is broken, the file, its text, what it becomes, words of the names of the tests that must fail
    ("the setting is always on", W, '"family_bandit": False', '"family_bandit": True', "off_nothing"),
    ("a control run has families", E, 'if not cfg["family_bandit"] or cfg["control"] or', 'if not cfg["family_bandit"] or', "who_is_there"),
    ("one family is a choice", E, 'cfg["control"] or len(names) < 2:', 'cfg["control"] or len(names) < 1:', "who_is_there off_nothing"),
    ("a node that is not qualified counts", E, WHO, 'if "prove" in m.get("roles", [])}', "who_is_there"),
    ("one that writes no drafts counts", E, WHO, 'if m.get("qualified")}', "who_is_there"),
    ("a name is taken as the node says it", E, 'names = sorted({family_name(m.get("family")) for m', 'names = sorted({str(m.get("family")) for m', "who_is_there"),
    ("every attempt gains the same", E, "gains.get(key(e), 0.0))", "1.0)", "gains_are improves"),
    ("no gain is handed on", E, "            gains[k] = gain", "            pass", "gains_are improves"),
    ("nobody comes first", E, "left = [n for n in names if n not in set().union(*had[-LEFT_OUT * len(names):])]", "left = []", "had_none"),
    ("the window is one slot for each family", E, "had[-LEFT_OUT * len(names):]", "had[-len(names):]", "had_none"),
    ("a slot only meant for a family is not its turn", E, HAD, 'had = [{family_name(e.get("family"))} for e in rec]', "had_none"),
    ("nor is a draft it wrote", E, HAD, 'had = [{e.get("prefer_family")} for e in rec]', "had_none"),
    ("the round's own slots do not count", E, '            had.append({b["prefer_family"]})', "            pass", "had_none"),
    ("who comes first is not drawn", E, "rng.choice(left) if left", "left[0] if left", "had_none"),
    ("families go by ucb1", E, 'bandit.select("thompson_beta", rng=rng)', "bandit.select()", "gains_are"),
    ("blind slots have a family", E, "        if not render.blind(b):\n            left", "        if True:\n            left", "rule_of_its_own"),
    ("a restart draws anew", E, "random.Random(f\"{st.get('created')}/{st['round']}/family\")", "random.Random()", "restart"),
    ("the combination is left out", E, "    prefer_families(ws, st, begin)\n    out = []", "    prefer_families(ws, st, begin[:3])\n    out = []", "record_and"),
    ("the record does not say it", E, '"island", "prefer_family") if s.get(k)', '"island") if s.get(k)', "record_and improves"),
    ("nor does the lease", E, '    if t.role == "prover" and slot.get("prefer_family"):', "    if False:", "waits_a_moment"),
    ("nobody waits", H, "                if meant and not own:", "                if False:", "waits_a_moment"),
    ("a busy node is waited for", H, KIN, "kin = {n for n in members if board.family_name(family(n)) == meant} if meant else ()", "waits_a_moment"),
    ("one that may not have it is", H, "n in kin\n                                  and self.eligible(st, turn.team, n, tid, rec, now, people=turn.people))\n                # A node on stale",
     "n in kin)\n                # A node on stale", "waits_a_moment"),
    ("its own family's draft is not offered first", H, 'tasks[t].get("opened", 0), other(t), t)', 'tasks[t].get("opened", 0), t)', "waits_a_moment"),
    ("a twin is left to another family", H, "self.owner(turn.team, n) != mine and fits(n)]", "self.owner(turn.team, n) != mine]", "waits_a_moment"),
    ("so is one for an idle node", H, "n in idle and fits(n))", "n in idle)", "waits_a_moment"),
    ("nodes of a family do not share", H, "own=own, kin=kin: not own or n in kin", "own=own, kin=kin: not own", "waits_a_moment"),
    ("the node is not told why", H, "kept = kept or bool(kin) and not own", "pass", "waits_a_moment"),
    ("the summary does not say it", R, "        if shared:", "        if False:", "record_and improves"),
]
NAMES = re.findall(r"    def (test_\w+)", Path("tests/test_family_rounds.py").read_text())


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
        p = subprocess.run([sys.executable, "-m", "unittest", *(f"tests.test_family_rounds.FamilyRounds.{t}" for t in tests)],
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
