"""Evaluator for out-of-fold class scores:  python3 tools/cv_score.py <scores.npy>

<scores.npy> is an (n_rows, n_classes) array, rows in LABELS_CSV order and columns in sorted label order. Prints
the balanced accuracy (mean per-class recall) of the row-wise argmax. Exits 1 on a malformed array.
"""
import csv
import sys

import numpy as np

LABELS_CSV, LABEL_COLUMN = "data/train.csv", "label"

csv.field_size_limit(10**9)
with open(LABELS_CSV, newline="") as f:
    labels = [r[LABEL_COLUMN] for r in csv.DictReader(f)]
classes = sorted(set(labels))
y = np.array([classes.index(m) for m in labels])
s = np.load(sys.argv[1], allow_pickle=False)
if s.shape != (len(y), len(classes)) or not np.isfinite(s).all():
    print(f"INVALID: expected a finite array of shape {(len(y), len(classes))}, got {s.shape}")
    sys.exit(1)
pred = s.argmax(1)
recall = [float((pred[y == k] == k).mean()) for k in range(len(classes))]
print(f"balanced_accuracy {sum(recall) / len(recall):.5f}")
