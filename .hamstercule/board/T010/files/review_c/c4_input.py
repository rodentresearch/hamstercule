"""Nonsense for every parameter of every public call: what is accepted, what raises something else than ValueError, and what leaves a mark.
And Python 3.11: the grammar as of 3.11, and f-strings that only 3.12 reads."""
import sys; sys.path.insert(0, ".")
import ast, io, json, math, random, tokenize
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from hamstercule.islands import (ImprovementBandit, IslandArchive, normalized_gain, select_slot_plan)

def make():
    a = IslandArchive(["x", "y"], min_delta=.1, baseline=0.); r = random.Random(1)
    for i in range(12): a.add(r.choice("xy"), f"c{i}", r.random() * 5, (r.randrange(3),))
    b, m = ImprovementBandit(["x", "y"]), ImprovementBandit(["c", "g"])
    for i in range(8): b.update(r.choice("xy"), r.random() * .1); m.update(r.choice("cg"), r.random() * .1)
    return a, b, m
ODD = {"None": None, "True": True, "False": False, "0": 0, "-1": -1, "1.5": 1.5, "''": "", "'x'": "x", "' '": " ", "b'x'": b"x", "[]": [], "{}": {}, "()": (), "set": {"x"},
       "object": object(), "nan": math.nan, "inf": math.inf, "-inf": -math.inf, "10**400": 10 ** 400, "10**5000": 10 ** 5000, "[None]": [None], "['x', None]": ["x", None], "{'x': 1}": {"x": 1},
       "{'x': 'y'}": {"x": "y"}, "'abcd'": "abcd", "Decimal": Decimal(1), "Fraction": Fraction(1, 2), "1j": 1j, "[[]]": [[]], "['zz']": ["zz"], "{'zz': 3}": {"zz": 3}, "half": "\ud83d", "['abcd']": ["abcd"], "5": 5}
CALLS = {
    "IslandArchive": (lambda s, **k: IslandArchive(**{"islands": ["x"], **k}), "islands mode min_delta baseline max_history"),
    "archive.add": (lambda s, **k: s[0].add(**{"island": "x", "candidate_id": "new", "score": 1., "descriptor": (0,), **k}), "island candidate_id score descriptor parent_ids model_family"),
    "archive.best": (lambda s, **k: s[0].best(**k), "island"), "archive.elites": (lambda s, **k: s[0].elites(**k), "island"),
    "archive.sample_parents": (lambda s, **k: s[0].sample_parents(**{"island": "x", **k}), "island count pressure rng"),
    "archive.migrants": (lambda s, **k: s[0].migrants(**{"source": "x", "target": "y", **k}), "source target"),
    "archive.migrate": (lambda s, **k: s[0].migrate(**{"source": "x", "target": "y", **k}), "source target pressure rng"),
    "ImprovementBandit": (lambda s, **k: ImprovementBandit(**{"arms": ["x"], **k}), "arms decay exploration seed"),
    "bandit.add_arm": (lambda s, **k: s[1].add_arm(**k), "name"), "bandit.update": (lambda s, **k: s[1].update(**{"arm": "x", "gain": .1, **k}), "arm gain"),
    "bandit.velocity": (lambda s, **k: s[1].velocity(**k), "arm"), "bandit.means": (lambda s, **k: s[1].means(**k), "arms"),
    "bandit.ucb1": (lambda s, **k: s[1].ucb1(**k), "arms pending"), "bandit.thompson": (lambda s, **k: s[1].thompson(**k), "kind arms pending rng"),
    "bandit.select": (lambda s, **k: s[1].select(**k), "strategy arms pending rng"),
    "select_slot_plan": (lambda s, **k: select_slot_plan(**{"archive": s[0], "island_bandit": s[1], "model_bandit": s[2], **k}),
                         "migration_interval parents strategy model_strategy pressure pending rng"),
    "normalized_gain": (lambda s, **k: normalized_gain(**{"score": 2., "incumbent": 1., **k}), "score incumbent mode min_delta best")}
def dump(s):
    try: return json.dumps([x.to_dict() for x in s])
    except Exception as e: return f"cannot be saved: {type(e).__name__}"
for name, (call, params) in CALLS.items():
    for param in params.split():
        taken, other = [], {}
        for label, v in ODD.items():
            s = make(); was = dump(s)
            try: got = call(s, **{param: v}); taken.append(label + ("!!unsaveable" if "cannot" in dump(s) or hasattr(got, "to_dict") and "cannot" in dump([got]) else ""))
            except ValueError: pass
            except Exception as e: other.setdefault(f"{type(e).__name__}: {str(e)[:60]}", []).append(label)
            else: continue
            if dump(s) != was: print("  STATE CHANGED BY A CALL THAT RAISED", name, param, label)
        print(f"{name}({param}): accepted {', '.join(taken) or '-'}" + "".join(f"\n      {k}  <- {', '.join(v)}" for k, v in other.items()))
print()
for f in ("hamstercule/islands.py", "tests/test_islands.py"):
    src = Path(f).read_text(encoding="utf-8"); ast.parse(src, feature_version=(3, 11)); stack, bad = [], []
    for t in tokenize.generate_tokens(io.StringIO(src).readline):
        kind = tokenize.tok_name[t.type]
        if kind == "FSTRING_START": 
            if stack and stack[-1][0] == t.string[-1]: bad.append(t.start)
            stack.append((t.string[-1], t.start))
        elif kind == "FSTRING_END": stack.pop()
        elif stack and (kind == "STRING" and (stack[-1][0] in t.string or "\\" in t.string) or kind == "COMMENT"): bad.append(t.start)
        elif stack and kind in ("NL",) and t.line.count('"""') == 0: bad.append(t.start)
    print(f, "parses with the grammar of 3.11; f-strings that 3.11 cannot read:", bad)
