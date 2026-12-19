"""Run board.weakened_tests over the last N first-parent commits of ham/main (or HEAD) and print what it marks."""
import subprocess, sys, types
sys.path.insert(0, ".")
from hamstercule import board
root = sys.argv[1] if len(sys.argv) > 1 else "."
n = int(sys.argv[2]) if len(sys.argv) > 2 else 134
ws = types.SimpleNamespace(root=root, cfg={"board": {"tests": board.TESTS}})
revs = subprocess.run(["git", "rev-list", "--first-parent", f"-{n}", "HEAD"], cwd=root, capture_output=True,
                      text=True).stdout.split()
marked = 0
for r in revs:
    found = board.weakened_tests(ws, r + "^", r)
    title = subprocess.run(["git", "log", "-1", "--format=%s", r], cwd=root, capture_output=True, text=True).stdout.strip()
    if found:
        marked += 1
        print(r[:10], title[:70], "|", board.weakened_text(found, 4))
print(f"{marked} of {len(revs)} commits marked")
print(board.test_counts(["    @unittest.skip('x')", "    def test_a(self):", "        self.assertTrue(x)"], []))
print(board.test_counts([], ["    @pytest.mark.skip", "  it.skip('does', () => {"]))
print(board.test_counts(["        assert a == 1"], ["        assert a == 2"]))
