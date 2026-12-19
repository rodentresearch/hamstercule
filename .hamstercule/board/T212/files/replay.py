"""Replay saved Claude Code logs of earlier do tasks through drive.Refocus, as node.refocuser would build it, and
say which notes each run would have been given (trigger, call) and one note's text. Usage:
python3 .hamstercule/board/T212/files/replay.py .hamstercule/board/T212/files/in"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from hamstercule import census, drive  # noqa: E402

d = Path(sys.argv[1])
for log in sorted(d.glob("T*.do.1.json")):
    item = log.name.split(".")[0]
    desc = json.loads((d / f"{item}.json").read_text())
    pf = d / f"{item}.do.1.prompt.md"
    prompt = pf.read_text() if pf.exists() else ""
    raw = log.read_bytes()
    root = None
    for line in raw.split(b"\n"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "system" and e.get("subtype") == "init":
            root = e.get("cwd")
            break
    scope = census.declared_scope(item, prompt, d) or []
    seed = list(census.seed_index(prompt))
    ctx = [x for x in census.prompt_parts(prompt)["context"]["items"] if census.IS_PATH.match(x)]
    r = drive.Refocus(item, desc.get("title"), desc.get("behaviours") or [], scope, [*scope, *seed, *ctx], root, {})
    notes = []
    for i in range(0, len(raw), 1 << 16):           # in pieces, as the node reads a growing file
        r.feed(raw[i:i + (1 << 16)])
        notes += r.due()
    print(json.dumps({"task": item, "calls": r.calls, "footprint": len(r.footprint), "prompt": bool(prompt),
                      "notes": r.take()}))
    if notes:
        print(f"  first note ({len(notes[0])} chars):\n    " + notes[0].replace("\n", "\n    "))
