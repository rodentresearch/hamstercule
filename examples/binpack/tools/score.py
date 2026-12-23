"""Evaluator: python3 tools/score.py <packing.json>. A packing is {"assign": [bin index per item]}.
Exit 1 if any bin exceeds capacity or the list is malformed; otherwise print the number of bins used."""
import json, sys
inst = json.load(open("data/items.json"))
w, cap = inst["weights"], inst["capacity"]
try:
    a = json.load(open(sys.argv[1]))["assign"]
    assert isinstance(a, list) and len(a) == len(w) and all(type(b) is int and b >= 0 for b in a)
except Exception as e:
    print("INVALID: malformed packing:", e); sys.exit(1)
load = {}
for x, b in zip(w, a):
    load[b] = load.get(b, 0) + x
over = [b for b, l in load.items() if l > cap]
if over:
    print("INVALID: bins over capacity:", over[:5]); sys.exit(1)
print("bins", len(load))
