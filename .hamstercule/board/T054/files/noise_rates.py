"""How often does eval.noise_gate let a candidate through, by scores a side and by its true gain?

    python3 noise_rates.py [trials]

Simulates what a round does with normal noise of standard deviation 1: the champion is known by one score, the
candidate is scored `n` times once its first score beats that, its mean has to beat it too, and then
`gates.evaluate_gates` (unpaired, 95%) compares its n scores with n of the champion's. `means only` is the round
without the gate. Shares are of all candidates handed in; `gate alone` is of all pairs, whatever the first score was."""
import os
import random
import statistics
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "hamstercule" / "gates.py").exists())
sys.path.insert(0, str(ROOT))
from hamstercule import gates  # noqa: E402

SIZES, GAINS = (2, 3, 4, 5, 6, 8, 10, 15), (0.0, 1.0, 2.0, 3.0)


def cell(job):
    n, gain, trials, seed = job
    rng = random.Random(f"{n}/{gain}/{seed}")
    alone = means = both = 0
    for _ in range(trials):
        old, new = [rng.gauss(0, 1) for _ in range(n)], [rng.gauss(gain, 1) for _ in range(n)]
        passed = gates.evaluate_gates(new, old, "max", paired=False, min_samples=n).passed
        led = new[0] > old[0] and statistics.fmean(new) > old[0]
        alone, means, both = alone + passed, means + led, both + (led and passed)
    return n, gain, alone, means, both


def main():
    trials, workers = int(sys.argv[1]) if sys.argv[1:] else 2000, min(12, os.cpu_count() or 4)
    parts = 4
    jobs = [(n, g, trials // parts, s) for n in reversed(SIZES) for g in GAINS for s in range(parts)]
    got = {}
    with ProcessPoolExecutor(workers) as pool:
        for n, g, *counts in pool.map(cell, jobs):
            got[n, g] = [a + b for a, b in zip(got.get((n, g), (0, 0, 0)), counts)]
    total = trials // parts * parts
    print(f"{total} candidates a cell; noise: normal, standard deviation 1\n")
    print("scores a side | true gain | gate alone | promoted by means only | promoted with the gate")
    for n in SIZES:
        for g in GAINS:
            a, m, b = (100 * x / total for x in got[n, g])
            print(f"{n:13d} | {g:9.0f} | {a:9.1f}% | {m:21.1f}% | {b:21.1f}%")


if __name__ == "__main__":
    main()
