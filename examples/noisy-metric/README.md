# Pattern: a noisy score computed from predictions

Typical of machine-learning competitions: the candidate is a file of out-of-fold predictions and the score is a
metric against known labels. Two things need care.

**The evaluator cannot see leakage.** It scores the numbers it is given; it cannot tell whether each row's
prediction came from a model that never saw that row. Say so in `problem.md`, state the exact fold scheme a valid
candidate must use, and give one verifier a lens aimed at it:

```toml
[round]
solo_verifiers = 2
lenses = ["reproduction and validity", "leakage: fold hygiene, grouping, tuning on the scored rows"]
```

**The score is noisy.** Produce the same candidate twice, score both, and set `eval.min_delta` to the difference
you see, so the champion only changes on gains larger than run-to-run variation.

`cv_score.py` is an evaluator of this shape: balanced accuracy of the row-wise argmax of an `(n_rows, n_classes)`
score matrix against a label column. Adapt the two paths at the top and protect the script and the label file:

```toml
[eval]
cmd = "python3 tools/cv_score.py {artifact}"
score_regex = "balanced_accuracy ([0-9.]+)"
min_delta = 0.003
protected = ["tools/cv_score.py", "data/train.csv"]
```
