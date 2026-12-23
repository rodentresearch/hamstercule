# Toy bin packing

## Goal

Pack the 60 items in `data/items.json` into as few bins of capacity 100 as possible. Fewer bins is better.

## Metric and evaluator

A candidate is a JSON file `{"assign": [b0, b1, ...]}` giving a bin index (a non-negative integer) for each item, in
file order. `ham score <file>` exits non-zero if any bin's total weight exceeds 100, and otherwise prints the number
of distinct bins used.

## Current state

`baseline.json` is a next-fit packing in file order.

## Resources

One CPU core, standard-library Python only, a few minutes at most.

## Rules

- Do not edit `tools/score.py` or `data/items.json`.
- Standard-library Python only; no network access.

## Background

None.
