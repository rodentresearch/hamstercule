"""A shared run with round.family_bandit on, as its own files tell it: a hub, alice (claude) whose drafts improve the score
and bob (gemini) whose drafts make it worse. For the last round's drafts alice is not there.

    python3 show.py [ROUNDS]        # from the repository root, half a minute for 8"""
import sys
from collections import Counter

sys.path[:0] = [".", "tests"]
import test_family_rounds as T  # noqa: E402
from hamstercule import engine  # noqa: E402

last = int((sys.argv[1:] or ["8"])[0])
case = T.FamilyRounds("setUp")
case.setUp()
try:
    t, both = case.team(last, alice="claude", bob="gemini"), {"alice": "good", "bob": "regress"}
    case.play(t, both, T.PROVING(last))
    del t.hub.asking["alice"]
    case.play(t, {"bob": "regress"}, lambda v: v["phase"] != "prove")
    case.play(t, both, lambda v: False)
    rec, late = {engine.key(e): e for e in t.ws.record()}, Counter()
    for r in range(1, last + 1):
        rows = [(s, rec[f"R{r:03}/{s['slot']}"]) for s in engine.slots(t.ws, r)]
        late.update(e["family"] for _, e in rows if last / 2 < r < last)
        print(f"R{r:03}  " + "  ".join(f"{s['slot']} {s['mode']}: for {s['prefer_family']}, by {e['family']}, {e['gate_score']:.4g};"
                                       for s, e in rows))
    print(f"rounds {last // 2 + 1} to {last - 1}: {dict(late)}")
    for r in (last - 1, last):
        print("\n".join(ln[:170] for ln in t.ws.p("rounds", f"R{r:03}", "summary.md").read_text().splitlines() if "meant for" in ln))
finally:
    case.doCleanups()
