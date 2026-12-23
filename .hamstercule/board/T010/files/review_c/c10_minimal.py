"""The lifetime rate, without chance: `old` has 100 attempts before `new` joins; then they take turns, 100 each, and each gains at every tenth of its own
attempts, old 0.04 and new 0.01. Only what the first 100 attempts of old were differs."""
import sys; sys.path.insert(0, ".")
from hamstercule.islands import ImprovementBandit
for name, first in (("every tenth gained", lambda i: .04 * (i % 10 == 9)), ("every one gained", lambda i: .04)):
    b = ImprovementBandit(["old"])
    for i in range(100): b.update("old", first(i))
    b.add_arm("new")
    for i in range(100): b.update("old", .04 * (i % 10 == 9)); b.update("new", .01 * (i % 10 == 9))
    left = b.decay ** (200 / 2)
    print(f"first 100 of old: {name:<19} velocity old {b.velocity('old'):.5f} new {b.velocity('new'):.5f}   means old {b.means()['old']:.3f} new {b.means()['new']:.3f}   "
          f"ucb1 old {b.ucb1()['old']:.3f} new {b.ucb1()['new']:.3f} -> {b.select()}   (share of the first 100 still in the fading sums: {left:.1e})")
    n = {"old": 0, "new": 0}
    for i in range(200): arm = b.select(); n[arm] += 1; b.update(arm, (.04 if arm == "old" else .01) * (b.arms[arm].attempts % 10 == 9))
    print("   the next 200 slots by ucb1, each still gaining at every tenth of its own attempts:", n)
