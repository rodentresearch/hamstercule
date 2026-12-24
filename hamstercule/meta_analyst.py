"""`ham meta`: propose or score a patch to the harness itself, and may it go on the board? Opt-in: `[meta] enabled`.

`propose` runs one confined analyst agent (`hamstercule/prompts/meta_analyst.md`) over a fresh, read-only discovery
snapshot (items settled before `discovery_before`, selected Pareto parents, and bounded raw trace access via
`lineage.read_trace`) and writes a folder with `manifest.json`, `proposal.json`, and `patch.diff` ready for `run`.
It never runs the replay, never spends a holdout use, never posts a task, and never touches the project's files.

`run` carries a proposal folder through everything that could refuse it and stops at the first step that does: the
safety gate (meta_safety), replay on the validation split (meta_replay, Tier A then Tier B), the Pareto archive
(meta_pareto), one use of the holdout, and `meta.promote`. Nothing here writes to ham/main: "board_pr" and "ab_arm"
post a task that is given to nobody before a person approves it, and the change made of it goes the way of every other.

Nothing of a patch runs in this process. Tier A replays settings of the context selector this hub runs, and the ones a
patch makes are read from its text (`_measured`): it is never imported, and never handed over as a function. A patch
that changes what the replay cannot see is refused, or a gain measured on one part would carry the other along.

Of the holdout only a pass, the gates that failed or the kind of an error leaves meta_replay. Which tasks are in it, or
how one came out, is never printed, posted, logged or saved from here, not even when a proposal cites one of them.
"""
from __future__ import annotations

import ast
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from . import board, context, drive, library, lineage, meta_replay, meta_safety, render, seed, standing
from .gates import HoldoutExhausted
from .gitio import IDENT, git, git_rc, read_blobs, rev
from .messages import defuse, label
from .meta_pareto import HarnessVariant, ParetoArchive
from .metrics import LOG_NAME
from .ws import WS, HamError, globbed, when

SELECTOR = "hamstercule/context.py"
SEED_SELECTOR = "hamstercule/seed.py"
NAMES = {name: key for key, name in meta_replay.SETTINGS.items()}   # context.py's name of a setting: the replay's
SEED_NAMES = {name: key for key, name in meta_replay.SEED_SETTINGS.items()}   # seed.py's name: the replay's
# Who posts a promoted patch. No agent can have a name with a space in it (Hub.invite), and an agent the roster does not
# know is a newcomer (standing.stage), so its tasks, and the changes made for them, wait for the run's owner.
POSTER = "ham meta"
MAX_WORDS = 4000            # characters of a proposal's own words, its evidence included
MAX_PROPOSAL_BYTES = 128 * 1024
MAX_PATCH_BYTES = 1024 * 1024
MAX_TRACE_BYTES = 16 * 1024 * 1024
MAX_TRACE_DEPTH = 3
TRACE_EXTS = frozenset((".md", ".json", ".jsonl", ".txt", ".log", ".diff", ".err"))
JSON_EXTS = frozenset((".json", ".jsonl"))
_LOOSE_TASK = re.compile(r"(?i)\b(?:tasks?|t(?=[-_#]))[-_#* ]{0,4}(\d{3,})")
_CYCLE_NAME = re.compile(r"M(\d+)$")
_SYSTEM_DIRS = ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/etc", "/dev", "/proc", "/sys")
_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE", "PYTHONPATH", "PYTHONHOME",
            "HAM_COPY_SOCKET", "HAM_EGRESS")
_ANALYST_PROMPT = Path(__file__).resolve().parent / "prompts" / "meta_analyst.md"
SCORABLE_NOTE = (
    f"`ham meta run` scores changes to `{SELECTOR}` or `{SEED_SELECTOR}` "
    "(optionally alongside `hamstercule/prompts/*.md`, never both Python files in one patch). "
    f"Inside `{SELECTOR}`, only the four top-level literal assignments may change: "
    f"{', '.join(f'`{name}`' for name in NAMES)} "
    f"(`WEIGHTING` must be one of {', '.join(repr(k) for k in context.WEIGHTINGS)}). "
    f"Inside `{SEED_SELECTOR}`, only the six top-level literal ranking assignments may change: "
    f"{', '.join(f'`{name}`' for name in SEED_NAMES)} "
    "(non-negative finite numbers; `WEIGHTS` has 3 and `PROSE_WEIGHTS` has 4). "
    "At least one scorable setting must change: a patch that changes prompts alone, edits any other code "
    f"in `{SELECTOR}` or `{SEED_SELECTOR}`, touches both together, or touches any other file is refused by Tier A."
)
_TRACE_CLI = '''"""Bounded, fenced trace reader for the meta-analyst sandbox (uses lineage.read_trace)."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hamstercule import lineage, render


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path", help="path relative to the discovery trace directory")
    ap.add_argument("--mode", choices=lineage.TRACE_MODES, default="tail")
    ap.add_argument("--lines", type=int, default=120)
    ap.add_argument("--pattern", default=None)
    ap.add_argument("--max-bytes", type=int, default=65536)
    a = ap.parse_args()
    root = os.environ.get("META_DISCOVERY")
    if not root:
        print("META_DISCOVERY is not set", file=sys.stderr)
        return 2
    cap = max(1, min(int(a.max_bytes), 65536))
    try:
        got = lineage.read_trace(root, a.path, mode=a.mode, lines=a.lines, pattern=a.pattern, max_bytes=cap)
    except (lineage.TraceRefused, FileNotFoundError, ValueError, OSError) as e:
        print(str(e), file=sys.stderr)
        return 1
    meta = {"path": got["path"], "truncated": got["truncated"], "total_bytes": got["total_bytes"]}
    print(json.dumps(meta))
    print(render.fenced("file", got["text"], path=got["path"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
OFF = f"`ham meta` is off: `enabled = true` under [meta] in {WS}/config.toml turns it on (then `ham freeze`)"
UNREADABLE = (SyntaxError, ValueError, TypeError, RecursionError, MemoryError)

# The steps, as a refusal names them.
SAFETY, TIER_A, TIER_B = "the safety gate", "the replay (Tier A)", "the replay (Tier B)"
EVIDENCE, ARCHIVE, HOLDOUT, BOARD = "the evidence check", "the archive", "the holdout", "the board"


class Refused(Exception):
    """The proposal goes no further: `stage` is the step that refused it."""

    def __init__(self, stage, why):
        super().__init__(why)
        self.stage = stage


@dataclass(frozen=True)
class Proposal:
    patch: str
    sha: str                # sha256 of `patch`
    hypothesis: str
    evidence: tuple         # ({"id": ..., "finding": ...}, ...)
    parents: tuple          # ids of the variants it was made from


def read(folder) -> Proposal:
    """The proposal in a folder. HamError when it is none, saying what is missing."""
    folder = Path(folder)
    try:
        d = json.loads((folder / "proposal.json").read_bytes())
        json.dumps(d, ensure_ascii=False).encode()                      # half an emoji could be read, and not posted
        patch = (folder / "patch.diff").read_bytes().decode()           # read_text would turn \r\n into \n
    except FileNotFoundError as e:
        raise HamError(f"no {e.filename}: a proposal is a folder with proposal.json and patch.diff")
    except (OSError, ValueError, RecursionError) as e:
        raise HamError(f"cannot read the proposal in {folder}: {e}")
    text = lambda v: isinstance(v, str) and bool(v.strip())             # noqa: E731
    if not isinstance(d, dict) or not text(d.get("hypothesis")):
        raise HamError('proposal.json must be an object with a "hypothesis": why the patch should help')
    parents, evidence = d.get("parent_ids") or [], d.get("trace_evidence") or []
    if not isinstance(parents, list) or not all(text(x) and len(x) <= 40 for x in parents):
        raise HamError("proposal.json: parent_ids must be a list of variant ids (`ham meta archive` lists them)")
    if not isinstance(evidence, list) or not all(isinstance(e, dict) and all(isinstance(v, str) for v in e.values())
                                                 and meta_safety._ids(e.get("id", "")) for e in evidence):
        raise HamError('proposal.json: trace_evidence must be a list of {"id": "T...", "finding": "..."}, all text. An '
                       "id is a task's (T012), an attempt's (R003/P1) or a library entry's (K003)")
    patch += "" if patch.endswith("\n") else "\n"
    p = Proposal(patch, hashlib.sha256(patch.encode()).hexdigest(), d["hypothesis"].strip(), tuple(evidence),
                 tuple(dict.fromkeys(x.strip() for x in parents)))
    if len(_words(p)) > MAX_WORDS:
        raise HamError(f"proposal.json: the hypothesis and the evidence are at most {MAX_WORDS} characters together")
    return p


def _words(p) -> str:
    return "\n".join([p.hypothesis, *p.parents, *(v for e in p.evidence for v in e.values())])


# --------------------------------------------------------------------------- one proposal

def run(ws, folder, hub=None, out=print) -> dict:
    """Carry the proposal in `folder` through every step, telling `out` what each came to. Gives {"passed", "stage" (the
    step that refused it), "id" and "task" (once it has them)}. HamError when it could not be judged, which says
    nothing against the patch: with [meta] off, for a start, and then nothing was read or written."""
    m = ws.cfg["meta"]
    if not m["enabled"]:
        raise HamError(OFF)
    p, res = read(folder), {"passed": False, "stage": None, "id": None, "task": None}
    with _alone(ws):
        try:
            _carry(ws, m, p, hub, out, res)
            res["passed"] = True
        except Refused as e:
            res["stage"] = e.stage
            out(f"refused by {e.stage}: {e}")
    ws.event("meta_run", patch=p.sha[:12], passed=res["passed"], **{k: v for k, v in (
        ("stage", res["stage"]), ("id", res["id"]), ("posted", res["task"])) if v})
    if res["task"]:
        hub.handle([])                  # the board's next step, and the state is published
    return res


@contextlib.contextmanager
def _alone(ws):
    """One proposal at a time: two at once could spend two uses of the holdout on one patch, or post it twice."""
    path = ws.p("local", "meta.lock")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise HamError("another `ham meta run` is at work here: run this one again once it is done") from None
        yield


def _carry(ws, m, p, hub, out, res):
    """The steps of `run`, in their order. The safety gate comes before everything that takes the patch into account."""
    base = rev(ws.root, board.MAIN) or rev(ws.root, "HEAD")
    try:        # made here, since the gate refuses every patch while it cannot look into the holdout's folder
        meta_replay.private_dir(ws, m["holdout_dir"]).mkdir(parents=True, exist_ok=True, mode=0o700)
    except ValueError as e:
        raise HamError(f"[meta] {e}") from None
    except OSError as e:
        raise HamError(f"[meta] holdout_dir cannot be made: {e}") from None
    judged = meta_safety.check_patch_safety(ws, base, p.patch, m["allow_paths"], m["holdout_dir"])
    if not judged.ok:
        why = "; ".join(f"{v['path']}: {v['why']}" if v["path"] else v["why"] for v in judged.violations)
        why = meta_safety._ID.sub("an id", why)         # not repeated: the patch may name a task of the holdout
        raise Refused(SAFETY, f"{why}. Nothing was replayed, and no use of the holdout was spent")
    out("safety gate: passed")
    tree, files = judged.checks["patch"]["tree"], judged.checks["paths"]["files"]
    changed = ws.tampered() if ws.p("frozen.json").exists() else []
    if changed:                         # config.toml holds the bar a proposal has to clear
        raise HamError("protected files changed since `ham freeze`: " + "; ".join(changed[:6])
                       + ". Restore them, or `ham freeze` if the change is yours")
    if m["promote"] in ("board_pr", "ab_arm"):
        if hub is None:
            raise HamError(f'meta.promote = "{m["promote"]}" needs a shared run, whose board takes the patch '
                           "(`ham hub init`)")
        if _outdated(ws, hub):
            raise HamError("the hub that serves this run was started before config.toml was last changed, and a hub "
                           "reads it once: it may not know that a patch has to wait for you. Restart it, then run this "
                           "again")

    old, new, code, diff = _measured(ws, base, p.patch, tree)
    p = replace(p, patch=diff, sha=hashlib.sha256(diff.encode()).hexdigest())
    split = splits(ws, m, surface=old.surface)
    try:
        budget = _budget(ws, m)
    except ValueError as e:
        raise HamError(f"[meta] {e}") from None
    if budget and budget.max_uses != m["holdout_max_uses"]:     # refused by meta_replay too, but after all the replays
        raise HamError(f"meta.holdout_max_uses = {m['holdout_max_uses']}, and the holdout in use was begun with "
                       f"{budget.max_uses}: set it back, or begin a new one (later dates and a new meta.holdout_dir)")
    known = {x for i in split.discovery for x in (i["id"], i["id"].partition("/")[0])}
    said, cut = meta_safety._plainer(_words(p)), meta_replay._manifest(meta_replay.private_dir(ws, m["holdout_dir"]))
    cited = {re.sub("[* ]", "", i) for i in meta_safety._ids(said) if i[0] != "K"} - known      # a K: a library entry
    # "task 901" and t-901 as well, but only where they are a task to hide: "chars/task 800" is a quantity.
    loose = {f"T{n}" for n in re.findall(r"(?i)\b(?:tasks?|t(?=[-_#]))[-_#* ]{0,4}(\d{3,})", said)}
    if cited or loose & {i["id"] for i in cut["validation"] + cut["holdout"]}:      # which one it is stays unsaid
        raise Refused(EVIDENCE, "it cites a task or an attempt that is not in the discovery split. A proposal may rest "
                                f"only on what settled before {_day(split.discovery_before)}")
    # Named by the change alone: written another way, or made after an unrelated prompt has changed, it is the same one.
    texts = {path: [side.prompts.get(path) for side in (old, new)] for path in {*old.prompts, *new.prompts}}
    plain = lambda s: {k: _plain_val(v) for k, v in s.items()}   # noqa: E731  3.0 is 3
    changed_prompts = {k: v for k, v in texts.items() if v[0] != v[1]}
    same = json.dumps([plain(old.settings), plain(new.settings), changed_prompts]
                      if old.surface == "context"
                      else [old.target, plain(old.settings), plain(new.settings), changed_prompts],
                      sort_keys=True)
    vid = res["id"] = "H" + hashlib.sha256(same.encode()).hexdigest()[:8]
    # What was measured on other tasks, or with other code in the target module, says nothing here: another archive.
    basis_text = (f"{split.summary()['validation']['sha256']} {code}" if old.surface == "context"
                  else f"{split.summary()['validation']['sha256']} {old.target} {code}")
    basis = hashlib.sha256(basis_text.encode()).hexdigest()
    before = Kept(ws, basis).came(vid)
    _not_posted(ws, vid)
    if before.get("holdout") == "failed":
        raise Refused(HOLDOUT, f"{vid} failed it before, and the same patch gets no second look")
    what = _change(old, new)
    out(f"{vid}: {', '.join(what)}")

    prompts = (old.prompts, new.prompts) if old.prompts or new.prompts else None    # all, or costs do not compare
    bar = {"min_samples": m["min_val_tasks"], "confidence": 1 - m["bootstrap_alpha"],
           "resamples": m["bootstrap_samples"]}
    try:
        result = meta_replay.run_tier_a(split.validation, old.settings, new.settings, prompts=prompts)
    except ValueError as e:
        raise Refused(TIER_A, str(e)) from None
    report = meta_replay.gate(result, **bar)
    was, now = _numbers(result, "baseline"), _numbers(result, "candidate")
    if not report.passed:
        raise Refused(TIER_A, f"{_gain(was, now)}, over {result['n']} tasks; "
                              + report.summary.removeprefix("rejected: "))
    out(f"replay, Tier A: passed over {result['n']} tasks of the validation split: {_gain(was, now)}")
    trial = meta_replay.run_tier_b(ws, base, p.patch)
    if not trial["ok"]:
        last = trial["steps"][-1] if trial["steps"] else {"stdout": "", "stderr": ""}
        tail = (last["stderr"].strip() or last["stdout"].strip()).splitlines()[-12:]
        raise Refused(TIER_B, "\n    ".join([trial["reason"], *tail]))
    if trial["tree"] != tree:
        raise HamError("Tier B ran another tree than the one the safety gate judged")
    out("replay, Tier B: passed: every module imports, and the security and fence tests pass inside the wrap")

    with ws.lock():
        kept = Kept(ws, basis)
        kept.scored = [v for v in kept.scored if v.variant_id != vid] + [HarnessVariant(
            vid, now, p.sha, p.parents, created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            metadata={"base": base, "tree": tree, "files": files, "change": what, "hypothesis": p.hypothesis,
                      "tasks": result["n"], "before": was})]
        ws.write_text(ws.p("meta", f"{vid}.diff"), p.patch)
        kept.save()
    archive = kept.archive()
    if archive.get(vid) is None:
        beaten = archive.lineage_record(vid)["status"] == "dominated"
        raise Refused(ARCHIVE, "a variant kept there is at least as good in quality, cost and weakest slice, and "
                               "better in one" if beaten else
                               f"it is full (meta.max_pareto_size = {m['max_pareto_size']}), and this variant adds the "
                               "least to it")
    out(f"archive: kept, one of {len(archive)}")

    if before.get("holdout") == "passed":
        out("holdout: passed before, so no use of it was spent now")
    else:
        _look(ws, m, basis, vid, old, new, prompts, bar, out)
    if m["promote"] == "archive_only":
        out(f'{vid} passed every step. It is in the archive; meta.promote = "archive_only" posts nothing')
        return
    text = _text(vid, p, base, tree, files, what, f"{_gain(was, now)}, over {result['n']} tasks", promote=m["promote"])
    res["task"] = tid = _post(ws, hub, basis, vid, what, text, files, promote=m["promote"])
    out(f"{vid} passed every step. {tid} carries it and waits for you, given to nobody until then: "
        f"`ham task show {tid}`, then `ham task approve {tid}`")


def _outdated(ws, hub) -> bool:
    """Does a hub serve this run that was started before config.toml was last changed? It reads that file once: if
    board.approval and board.hold_newcomers were both off then, it would let the task in by itself. Told by ctime, since
    a copy put there can bring an older mtime along. That is one restart too many after a chmod, or after the hub itself
    added a check to the file (register_check), and one too few after a second `ham hub serve`, which is refused but
    renews the lock's time."""
    started = ws.p("local", "serving.lock")             # opened anew by each hub that begins to serve
    return hub.served_elsewhere() and ws.p("config.toml").stat().st_ctime > started.stat().st_mtime


def _look(ws, m, basis, vid, old, new, prompts, bar, out):
    """One use of the holdout for a variant that passed everything before it, and what came of it: pass or fail."""
    full = board.proposals_full(ws, board.load(ws)) if m["promote"] in ("board_pr", "ab_arm") else 0
    if full:            # asked before a use is spent on a patch that could not be posted
        raise HamError(f"{full} proposed tasks wait for a person already (board.max_proposed), so {vid} could not be "
                       "posted. It is in the archive, and no use of the holdout was spent: run it again once some are "
                       "approved or canceled")
    try:
        got = meta_replay.holdout_gate(ws, m["holdout_dir"], vid, old.settings, new.settings,
                                       max_uses=m["holdout_max_uses"], prompts=prompts, **bar)
    except HoldoutExhausted:
        raise Refused(HOLDOUT, f"its {m['holdout_max_uses']} uses are spent. Nothing more is promoted until there is a "
                               "new one: later dates and a new meta.holdout_dir") from None
    except ValueError as e:
        raise HamError(f"[meta] {e}") from None
    with ws.lock():
        Kept(ws, basis).note(vid, holdout="passed" if got["passed"] else "failed")
    uses = f"use {got['use']} of {got['max_uses']}"
    if not got["passed"]:
        failed = ", ".join(name for name, ok in got["gates"].items() if not ok)
        raise Refused(HOLDOUT, (f"the replay broke there ({got['error']})" if got["error"] else f"it failed ({failed})")
                      + f"; {uses}. {vid} is not kept in the archive")
    out(f"holdout: passed ({uses})")


# --------------------------------------------------------------------------- what the replay can score

def _plain_val(v):
    if isinstance(v, list):
        return [_plain_val(x) for x in v]
    return v if isinstance(v, str) or v % 1 else int(v)


def _parse_settings(data, names, surface) -> tuple:
    """(settings, the rest) of one version of a scorable module: each setting in `names` assigned once at top level
    as a plain literal, and a dump of all its other code, without comments. Parsed as Python would, never run."""
    code, got = ast.parse(data), {}
    for node in code.body:
        to = node.targets if isinstance(node, ast.Assign) else []
        key = names.get(to[0].id) if len(to) == 1 and isinstance(to[0], ast.Name) else None
        if key and key not in got:          # assigned again, it stays in the rest, where it shows
            got[key], node.value = ast.literal_eval(node.value), ast.Constant(None)
    if len(got) < len(names):
        raise ValueError(f"each of {', '.join(names)} must be set to a number or a text, on a line of its own"
                         if surface == "context"
                         else f"each of {', '.join(names)} must be set to a literal value, on a line of its own")
    if surface == "context":
        if not all(not isinstance(v, bool) and isinstance(v, (int, float, str)) for v in got.values()):
            raise ValueError(f"each of {', '.join(names)} must be set to a number or a text, on a line of its own")
    else:
        for key, val in got.items():
            if key in meta_replay.SEED_LIST_LENGTHS:
                want = meta_replay.SEED_LIST_LENGTHS[key]
                if not isinstance(val, (list, tuple)) or len(val) != want or not all(
                        meta_replay._finite(x) and x >= 0 for x in val):
                    raise ValueError(f"{meta_replay.SEED_SETTINGS[key]} must be a list of {want} non-negative numbers")
                got[key] = list(val)
            elif not meta_replay._finite(val) or val < 0:
                raise ValueError(f"{meta_replay.SEED_SETTINGS[key]} must be a non-negative finite number")
    return got, ast.dump(code)


def _selector(data) -> tuple:
    """(settings, the rest) of one version of context.py: the four values a replay takes, each assigned once and as a
    plain value, and a dump of all its other code, without comments. Parsed as Python would, never run."""
    return _parse_settings(data, NAMES, "context")


def _measured(ws, base, patch, tree) -> tuple:
    """(old, new, code, diff). The harness at `base` and with the patch, as far as a replay scores it: either
    `context.py`'s or `seed.py`'s literal `settings` and the prompt templates (`prompts`, {path: text}), read from the
    files' text. `code` stands for the rest of the target module, which both have. `diff` is the patch as git writes
    it, without what a proposal may have around it (a commit's message, its author), which no check has read. Refused
    when the patch changes anything else, both Python modules at once, or nothing that a gain could come from."""
    with tempfile.TemporaryDirectory(prefix="ham-meta-") as tmp:
        if meta_safety._apply(ws.root, tmp, base, patch)[0] != tree:
            raise HamError("the patch gave another tree than the one the safety gate judged")
        changed = {f.path: f.new for f in meta_safety._touched(tmp, base, tree)}
        diff = git(tmp, "diff-tree", "-p", "--text", "--no-renames", "--no-ext-diff", "--no-textconv",
                   f"{base}^{{tree}}", tree, raw=True)
    scored = lambda path: path in (SELECTOR, SEED_SELECTOR) or globbed([meta_safety.PROMPTS], path)  # noqa: E731
    rows = git(ws.root, "ls-tree", "-r", "-z", base, "--", SELECTOR, SEED_SELECTOR, "hamstercule/prompts/",
               raw=True).split("\0")
    ids = {path: about.split()[2] for about, _, path in (r.partition("\t") for r in rows if r) if scored(path)}
    blobs = read_blobs(ws.root, ids.values())
    old = {path: blobs[sha] for path, sha in ids.items()}
    if SELECTOR not in old and SEED_SELECTOR not in old:
        raise HamError(f"this project has no {SELECTOR}: `ham meta` scores patches to Hamstercule itself")
    odd = meta_safety._ID.sub("an id", ", ".join(path for path in changed if not scored(path)))
    if odd:
        raise Refused(TIER_A, f"it cannot score a change to {odd}, so nothing would show that it is better")
    has_ctx, has_seed = SELECTOR in changed, SEED_SELECTOR in changed
    if has_ctx and has_seed:
        raise Refused(TIER_A, f"it cannot score changes to both {SELECTOR} and {SEED_SELECTOR} in one patch")
    if not has_ctx and not has_seed:
        raise Refused(TIER_A, f"it finds a gain only in {', '.join(NAMES)} of {SELECTOR} or "
                              f"{', '.join(SEED_NAMES)} of {SEED_SELECTOR}, and the patch leaves them as they are")
    target, names, surface, mod = ((SEED_SELECTOR, SEED_NAMES, "seed", seed) if has_seed
                                   else (SELECTOR, NAMES, "context", context))
    if target not in old:
        raise HamError(f"this project has no {target}: `ham meta` scores patches to Hamstercule itself")
    if changed[target] is None:
        raise Refused(TIER_A, f"it cannot score removing {target}")
    try:
        was, rest = _parse_settings(old[target], names, surface)
        running = _parse_settings(Path(mod.__file__).read_bytes(), names, surface)[1]
    except UNREADABLE as e:
        raise HamError(f"cannot read the settings in {target} as it is: {e}")
    if running != rest:
        raise HamError(f"this hub runs another version of {target} than the one the patch is against. The replay "
                       "would score code that nobody proposes: bring the hub and ham/main to the same version first")
    new = {**old, **changed}
    try:
        now, left = _parse_settings(new[target], names, surface)
    except UNREADABLE as e:
        raise Refused(TIER_A, f"it cannot read the settings in {target} with the patch: {e}") from None
    if left != rest:
        raise Refused(TIER_A, f"it can score {', '.join(names)} in {target}, and the patch changes more of its code")
    if now == was:
        raise Refused(TIER_A, f"it finds a gain only in {', '.join(names)} of {target}, and the patch leaves them as "
                              "they are")

    def prompts(files):
        return {k: v.decode(errors="replace") for k, v in files.items()
                if k not in (SELECTOR, SEED_SELECTOR) and v is not None}
    return (SimpleNamespace(settings=was, prompts=prompts(old), surface=surface, target=target),
            SimpleNamespace(settings=now, prompts=prompts(new), surface=surface, target=target),
            hashlib.sha256(rest.encode()).hexdigest(), diff)


def _change(old, new) -> list:
    """What a patch changes, in a few words each."""
    names = SEED_NAMES if getattr(old, "surface", "context") == "seed" else NAMES
    return [f"{name} {old.settings[key]} to {new.settings[key]}" for name, key in names.items()
            if old.settings[key] != new.settings[key]] + [
        path for path in sorted({*old.prompts, *new.prompts}) if old.prompts.get(path) != new.prompts.get(path)]


def _numbers(result, side) -> dict:
    """One side of a replay: what the archive ranks (quality, efficiency, robustness) and what a person reads. Of the
    prompts' length only what the patch adds is a cost here: the rest changes on ham/main from one variant to the next,
    and would make a later one look worse, or better, than it is."""
    metric_names = meta_replay.SEED_METRICS if result.get("surface") == "seed" else meta_replay.METRICS
    shown = {k: statistics.fmean(result["pairs"][k][side]) for k in metric_names}
    added = result["prompts"]["chars"]["delta"] if result["prompts"] and side == "candidate" else [0]
    return {**result["metrics"][side], **shown, "efficiency": -(shown["chars_per_task"] + statistics.fmean(added))}


def _gain(was, now) -> str:
    if "mrr" in was and "mrr" in now:
        return (f"MRR {was['mrr']:.2f} to {now['mrr']:.2f}, "
                f"R@5 {was['recall']:.2f} to {now['recall']:.2f}, "
                f"P@5 {was['precision']:.2f} to {now['precision']:.2f}, "
                f"{was['chars_per_task']:,.1f} to {now['chars_per_task']:,.1f} files picked per task, "
                f"weakest slice {was['robustness']:.2f} to {now['robustness']:.2f}")
    return (f"precision {was['precision']:.2f} to {now['precision']:.2f}, "
            f"recall {was['recall']:.2f} to {now['recall']:.2f}, "
            f"{was['chars_per_task']:,.0f} to {now['chars_per_task']:,.0f} characters picked per task, "
            f"weakest slice {was['robustness']:.2f} to {now['robustness']:.2f}")


# --------------------------------------------------------------------------- the splits

def history(ws, folders, *, seed_cases=True) -> list:
    """What this run has settled (meta_replay.settled_items), each landed task with what its agent used where one of
    `folders` has a log of it that can be read. Of several it is the longest of the last attempt, which has more than
    one if it was given out again or its agent's session was resumed. Claude Code's logs and Antigravity's."""
    logs = [(int(m[1]), f.stat().st_size, f) for d in folders for f in ws.abs(d).glob("T*.json")
            if (m := LOG_NAME.fullmatch(f.name)) and os.access(f, os.R_OK)]
    last = {f.name.partition(".")[0]: f for *_, f in sorted(logs)}
    agy = [f for f in last.values() if b'"step_update"' in f.read_bytes()]          # in a string its quotes are escaped
    items = meta_replay.settled_items(ws, [f for f in last.values() if f not in agy], seed_cases=seed_cases)
    cases = ({i["id"]: i["case"] for i in meta_replay.settled_items(ws, agy, "agy", seed_cases=False) if "case" in i}
             if agy else {})
    return [{**i, "case": cases[i["id"]]} if i["id"] in cases else i for i in items]


def splits(ws, m, *, surface="context"):
    """The run's history cut into discovery, validation and holdout (meta_replay.build_splits), frozen now if it is not
    yet. HamError, with nothing frozen, while the validation split or the holdout has too few tasks that can be
    replayed: a cut is for good, and a log found later would not count."""
    a, b = when(m["discovery_before"]), when(m["val_before"])
    if a is None or b is None:
        raise HamError("meta.discovery_before and meta.val_before are not set: they say which tasks a proposal may be "
                       "made from, and which ones judge it")
    try:
        where = meta_replay.private_dir(ws, m["holdout_dir"])
        if (where / meta_replay.MANIFEST).exists():
            cut = meta_replay._manifest(where, (a, b))
            items = cut["discovery"] + cut["validation"] + cut["holdout"]
        else:
            items = history(ws, m["logs"])
        key = "seed_case" if surface == "seed" else "case"
        ok = (lambda i: isinstance(i.get(key), dict) and bool(i[key].get("gold"))) if surface == "seed" \
            else (lambda i: key in i)
        few = [name for name, lo, hi in (("the validation split", a, b), ("the holdout", b, math.inf))
               if sum(ok(i) for i in items if lo <= i["t"] < hi) < m["min_val_tasks"]]
        if few:
            what = "landed commit" if surface == "seed" else "agent's log"
            raise HamError(f"too few tasks can be replayed in {' and in '.join(few)}: meta.min_val_tasks = "
                           f"{m['min_val_tasks']} each. A task counts once it has landed and has its {what}")
        return meta_replay.build_splits(ws, a, b, m["holdout_dir"], items=items)
    except ValueError as e:
        raise HamError(f"[meta] {e}") from None


def _day(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))


# --------------------------------------------------------------------------- the archive

class Kept:
    """`.hamstercule/meta/archive.json`, which is published: every variant that passed the replay on one `basis`, a
    validation split and the code of the selector, in that order (`scored`), and what came of it (`runs`: {id:
    {"holdout": "passed" or "failed", "task": id}}).

    `archive()` is the Pareto archive of those that did not fail the holdout. It is worked out from them each time, so
    one whose gain did not hold gives back the places it took from others. With `basis`, a saved archive of another
    one is put aside when this one is saved, and found again once its basis is back: its variants were measured on
    other tasks or with other code, so none of them can be better or worse than one of these. Whoever saves holds the
    workspace's lock since before this was read."""

    def __init__(self, ws, basis=None):
        self.ws, self.path, self.basis = ws, ws.p("meta", "archive.json"), basis
        self.scored, self.runs, self.other = [], {}, None
        if not self.path.exists():
            return
        of, *found = self._load(self.path)
        if basis not in (None, of):
            self.other, aside = of, self._aside(basis)
            found = self._load(aside)[1:] if aside.exists() else ([], {})
        self.basis = basis or of
        self.scored, self.runs = found

    def _aside(self, basis) -> Path:
        return self.path.with_name(f"archive.{basis[:12]}.json")

    def _load(self, path) -> tuple:
        try:
            d = json.loads(path.read_text())
            scored = {v["variant_id"]: HarnessVariant.from_dict(v) for v in d["scored"]}
            return str(d["basis"]), list(scored.values()), {vid: dict(came) for vid, came in d["runs"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise HamError(f"{self.ws.rel(path)} is damaged ({e}): take it back from the ref ham/state, or move it "
                           "away to start a new archive") from None

    def came(self, vid) -> dict:
        return self.runs.get(vid) or {}

    def archive(self) -> ParetoArchive:
        out = ParetoArchive(self.ws.cfg["meta"]["max_pareto_size"])
        for v in self.scored:
            if self.came(v.variant_id).get("holdout") != "failed":
                out.add(v)
        return out

    def note(self, vid, **what):
        """Save what came of a variant."""
        self.runs[vid] = {**self.came(vid), **what}
        self.save()

    def save(self):
        if self.other:                  # a copy: archive.json is there at any moment, if this run dies here too
            self.ws.write_text(self._aside(self.other), self.path.read_text())
            self.other = None
        self.ws.write_json(self.path, {"version": 1, "basis": self.basis,
                                       "scored": [v.to_dict() for v in self.scored], "runs": self.runs})


def listing(ws) -> str:
    """`ham meta archive`: the variants kept, the most precise first, and what became of the others."""
    kept = Kept(ws)
    if not kept.scored:
        return "the archive is empty: no proposal has passed the replay yet"
    archive, items = kept.archive(), board.load(ws)["items"]
    out = [f"{len(archive)} kept of {len(kept.scored)} that passed the replay (at most {archive.max_size} are kept)"]
    for v in archive.frontier():
        about, then = v.metadata, kept.came(v.variant_id)
        tid = then.get("task")
        posted = f"; on the board as {tid} ({(items.get(tid) or {'state': 'gone'})['state']})" if tid else ""
        out += ["", f"{v.variant_id}  {label(', '.join(about.get('change') or []), 200)}",
                f"    {_gain(about['before'], v.val_metrics)}, over {about.get('tasks')} tasks",
                f"    holdout: {then.get('holdout', 'not tried')}{posted}",
                f"    {label(about.get('hypothesis'), 300)}"]
        if v.parent_ids:
            out.append(f"    made from {label(', '.join(v.parent_ids), 200)}")
    lost = [v.variant_id for v in kept.scored if archive.get(v.variant_id) is None]
    why = [(archive.lineage_record(vid) or {"status": "failed the holdout"})["status"] for vid in lost]
    return "\n".join(out + (["", "not kept: " + ", ".join(f"{a} ({b})" for a, b in zip(lost, why))] if lost else []))


# --------------------------------------------------------------------------- the board

def _not_posted(ws, vid):
    """Refuse a variant that the board has already, by what the board says: it waits there, is at work or has landed, or
    it was dropped, which is for a person to undo. One that ended in "No change" may come again, since ham/main had
    moved on under it and it is scored here against what is there now."""
    for tid, item in board.load(ws)["items"].items():
        d = board.descriptor(ws, tid) or {}
        if d.get("posted_by") != POSTER or not (d["title"].startswith(f"Harness patch {vid}:")
                                                or d["title"].startswith(f"Harness patch {vid} (A/B arm):")):
            continue
        if item["state"] in ("failed", "canceled"):
            raise Refused(BOARD, f"{vid} was on it as {tid}, which is {item['state']}: `ham task reopen {tid}` takes "
                                 "it up again")
        if item.get("outcome") != "no change":
            raise Refused(BOARD, f"{vid} is on it already, as {tid} ({item['state']})")


def _text(vid, p, base, tree, files, what, gain, promote="board_pr") -> str:
    """The posted task's text. The patch is applied from its file, whose sha256 is in the text and so in what a person
    approves: in the text itself a fence tag, which prompt templates have, would reach an agent rewritten."""
    file = f"{WS}/meta/{vid}.diff"
    why = "\n".join(f"> {ln}".rstrip() for ln in p.hypothesis.splitlines())       # quoted: it is no step of the task
    cites = "".join(f"\n> - {label(e['id'], 40)}: {label(e.get('finding'), 500)}" for e in p.evidence)
    if promote == "ab_arm":
        lead = (
            "A patch to Hamstercule itself. `ham meta run` scored it, and it did better than what is on ham/main. "
            "Do not apply it directly or change any default yet: wire the change behind a new opt-in bit-packed A/B "
            "flag checked via `board._ab_on()` so live tasks measure uplift via `metrics.ab_block()` before changing "
            "any default. Never write to ham/main directly. In the root of the repository:\n\n"
            f"1. Check that the sha256 of `{file}` is `{p.sha}`.\n"
            f"2. Check that `git diff {base} HEAD -- {shlex.join(files)}` prints nothing: what was scored is the patch "
            "on these files as they were then. If either check fails, change nothing and say so under `## No change` "
            "in the report.\n"
            f"3. Inspect `{file}` and gate its change behind a new opt-in `board._ab_on()` flag (default off, using "
            "the next free bit of the task number in `board.issue()` and `metrics.ARM_BITS`), recording the arm in "
            "`rec[\"arms\"]` and `task_open` events, and reporting it in `metrics.ab_block()` (`ARMS` in "
            "`hamstercule/metrics.py`). Keep existing defaults unchanged and document the flag in "
            "`hamstercule/templates/config.toml`.\n"
            "4. Add focused tests for the new flag and its `metrics.ab_block()` arm without weakening existing "
            "tests.\n\n"
        )
    else:
        lead = (
            "A patch to Hamstercule itself. `ham meta run` scored it, and it did better than what is on ham/main. "
            "Apply it and hand that in, with nothing added. In the root of the repository:\n\n"
            f"1. Check that the sha256 of `{file}` is `{p.sha}`.\n"
            f"2. Check that `git diff {base} HEAD -- {shlex.join(files)}` prints nothing: what was scored is the patch "
            "on these files as they were then.\n"
            f"3. Run `git apply {file}`.\n\n"
            "If one of them comes out otherwise, change nothing and say so under `## No change` in the report: a patch "
            "somebody reworked, or one beside other changes, would have to be scored again.\n\n"
        )
    head = (lead
            + f"What it changes: {', '.join(what)}.\n\nWhy, in the words of whoever proposed it:\n\n{why}\n"
            + (f"\nWhat they rest it on:\n{cites}\n" if cites else "")
            + f"\nHow it did (against {base[:12]}; with the patch, tree {tree[:12]}):\n\n"
            f"- replay on the validation split, before to after: {gain}\n"
            "- it imports, and passes the security and fence tests, inside the [runner] wrap\n"
            "- holdout: passed. Which tasks are in it, and how each came out, is told to nobody\n")
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", p.patch)), default=0))
    shown = f"\nThe patch, to read:\n\n{fence}diff\n{p.patch}{fence}\n"
    return head + (shown if len(head) + len(shown) <= board.MAX_TEXT else
                   f"\nThe patch is too long to show here ({p.patch.count(chr(10))} lines): read it in `{file}`.\n")


def _post(ws, hub, basis, vid, what, text, files, promote="board_pr") -> str:
    """Put the patch on the board as a task that waits for a person; gives its id."""
    cfg = ws.cfg["board"]
    check = next((c for c in (cfg["hot_check"], cfg["required_check"]) if c in cfg["checks"]), None)
    if promote == "ab_arm":
        title = f"Harness patch {vid} (A/B arm): {', '.join(what)}"[:board.MAX_TITLE]
        scope = list(dict.fromkeys([*files, "hamstercule/board.py", "hamstercule/metrics.py",
                                    "hamstercule/ws.py", "hamstercule/templates/config.toml"]))
        difficulty = "medium"
    else:
        title = f"Harness patch {vid}: {', '.join(what)}"[:board.MAX_TITLE]
        scope = files
        difficulty = "easy"
    with ws.lock():
        st = board.load(ws)
        tid = board.post(ws, st, title, text, "do", check, by=POSTER, approved=False, now=hub.clock(), scope=scope,
                         difficulty=difficulty)
        # A proposal alone waits only where board.approval is on: elsewhere the hub's next step lets it in (board.step),
        # but for one that is held, which stays so until a person approves it (standing.hold_tasks; see POSTER).
        st["items"][tid]["held_task"] = True
        board.save(ws, st)
        Kept(ws, basis).note(vid, task=tid)
    return tid


# --------------------------------------------------------------------------- where it stands

def status(ws) -> str:
    """`ham meta status`: is it on, how the splits stand, and how many uses of the holdout are left. Changes nothing."""
    m = ws.cfg["meta"]
    on = (f"`ham meta` is on: a proposal may touch {', '.join(m['allow_paths']) or 'nothing'}; "
          f'promote = "{m["promote"]}"')
    out = [on if m["enabled"] else OFF, f"splits: {_split_line(ws, m)}", f"holdout: {_uses_line(ws, m)}"]
    if m["enabled"] and (why := meta_replay.wrap_refusal(ws)):
        out.append(f"Tier B refuses every proposal: {why}")
    return "\n".join(out)


def _split_line(ws, m) -> str:
    a, b = when(m["discovery_before"]), when(m["val_before"])
    if a is None or b is None:
        return "not cut: meta.discovery_before and meta.val_before are not both set"
    try:
        if not (meta_replay.private_dir(ws, m["holdout_dir"]) / meta_replay.MANIFEST).exists():
            return (f"not cut yet: discovery before {_day(a)}, validation from there to {_day(b)}, the holdout after "
                    "that. The first proposal that the replay can score freezes them")
        s = meta_replay.build_splits(ws, a, b, m["holdout_dir"], items=())      # frozen: the items are not read
    except (OSError, ValueError) as e:
        return f"unusable: {e}"
    ready = sum("case" in i for i in s.validation)
    seed_ready = sum(isinstance(i.get("seed_case"), dict) and bool(i["seed_case"].get("gold")) for i in s.validation)
    extra = f"; seed replay: {seed_ready} of {len(s.validation)}" if seed_ready else ""
    return (f"discovery, before {_day(a)}: {len(s.discovery)} tasks and attempts; validation, from there to {_day(b)}: "
            f"{len(s.validation)}, of which {ready} can be replayed; holdout, after that: {s.holdout_count}{extra}")


def _budget(ws, m):
    """The holdout's budget as it was saved, or None while no use was ever spent. ValueError for one that is damaged,
    that cannot be read, or that is gone: a use leaves its mark in the lock file."""
    where = meta_replay.private_dir(ws, m["holdout_dir"])
    lock = where / meta_replay.LOCK
    try:
        if (where / meta_replay.BUDGET).exists() or lock.exists() and lock.stat().st_size:
            return meta_replay.holdout_budget(ws, m["holdout_dir"])
    except OSError as e:
        raise ValueError(f"the holdout's budget cannot be read: {e}") from None
    return None


def _uses_line(ws, m) -> str:
    most = m["holdout_max_uses"]
    try:
        budget = _budget(ws, m)
    except ValueError as e:
        return f"unusable: {e}"
    if budget is None:
        return f"{most} of {most} uses left"
    return f"{budget.remaining} of {budget.max_uses} uses left" + (
        "" if budget.max_uses == most else f"; meta.holdout_max_uses = {most} now, so no proposal is tried on it")


# --------------------------------------------------------------------------- proposing one patch

def _defuse_obj(obj):
    if isinstance(obj, str):
        return defuse(obj)
    if isinstance(obj, list):
        return [_defuse_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {defuse(str(k)): _defuse_obj(v) for k, v in obj.items()}
    return obj


def _open_regular(path: Path) -> tuple[int, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _read_regular(path: Path, limit: int) -> bytes:
    fd, st = _open_regular(path)
    with os.fdopen(fd, "rb") as f:
        if st.st_size > limit:
            raise ValueError(f"{path.name} exceeds {limit} bytes")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} exceeds {limit} bytes")
    return data


def _copy_defused_stream(src: Path, dst: Path, limit: int = MAX_TRACE_BYTES) -> bool:
    """Copy a regular non-symlink file through `messages.defuse`, keeping valid JSON/JSONL and bounding size."""
    try:
        fd, st = _open_regular(src)
    except (OSError, ValueError):
        return False
    if st.st_size > limit:
        os.close(fd)
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with os.fdopen(fd, "rb") as fin, open(dst, "w", encoding="utf-8") as fout:
        for raw in fin:
            total += len(raw)
            if total > limit:
                fout.close()
                dst.unlink(missing_ok=True)
                return False
            fout.write(defuse(raw.decode("utf-8", errors="replace")))
    return True


def _write_fenced_file(src: Path, dst: Path, label_path: str, tag: str = "file", limit: int = MAX_TRACE_BYTES,
                       **attrs) -> bool:
    try:
        text = _read_regular(src, limit).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if tag == "file":
        dst.write_text(render.fenced("file", text, path=label_path, **attrs) + "\n", encoding="utf-8")
    else:
        dst.write_text(render.fenced(tag, text, **attrs) + "\n", encoding="utf-8")
    return True


def _id_hits(text: str) -> tuple[set[str], set[str]]:
    said = meta_safety._plainer(text)
    ids = {re.sub("[* ]", "", i) for i in meta_safety._ids(said)}
    loose = {f"T{n}" for n in _LOOSE_TASK.findall(said)}
    return ids, loose


def _mentions_forbidden(obj, forbidden: frozenset[str]) -> bool:
    if not forbidden:
        return False
    try:
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(obj)
    ids, loose = _id_hits(text)
    return bool((ids | loose) & forbidden)


def _norm_id(value) -> str:
    return re.sub(r"[-_#* ]", "", str(value or "")).upper()


def _item_keys(item) -> tuple[str, str]:
    ident = str(item.get("id") or "")
    return ident, ident.partition("/")[0]


def _discovery_data(ws, m, cutoff: float) -> tuple[list[dict], set[str], set[str], set[str], frozenset[str]]:
    """Discovery items strictly before `cutoff`, without freezing splits or spending any holdout use.
    Returns (items, task_ids, attempt_ids, round_ids, forbidden_ids)."""
    where = meta_replay.private_dir(ws, m["holdout_dir"])
    frozen = where / meta_replay.MANIFEST
    forbidden: set[str] = set()
    if frozen.exists():
        val_cut = when(m["val_before"])
        try:
            cut = meta_replay._manifest(where, (cutoff, val_cut) if val_cut is not None else None)
        except ValueError as e:
            raise HamError(f"[meta] {e}") from None
        if cut["discovery_before"] != cutoff:
            raise HamError("meta.discovery_before differs from the split frozen in meta.holdout_dir")
        items = [i for i in cut["discovery"] if meta_replay._finite(i.get("t")) and i["t"] < cutoff]
        for row in cut["validation"] + cut["holdout"]:
            for key in _item_keys(row):
                if key:
                    forbidden.add(_norm_id(key))
    else:
        all_items = history(ws, m["logs"], seed_cases=False)
        items = [i for i in all_items if meta_replay._finite(i.get("t")) and i["t"] < cutoff]
        kept_ids = {i["id"] for i in items}
        for row in all_items:
            if row["id"] not in kept_ids:
                for key in _item_keys(row):
                    if key:
                        forbidden.add(_norm_id(key))

    task_ids = {i["id"] for i in items if i["id"].startswith("T") and "/" not in i["id"]}
    attempt_ids = {i["id"] for i in items if i["id"].startswith("R") and "/" in i["id"]}
    round_ids = {k.partition("/")[0] for k in attempt_ids}

    st = ws.read_json(ws.p("board", "state.json")) or {}
    for tid in (st.get("items") or {}):
        if tid not in task_ids:
            forbidden.add(_norm_id(tid))
    for e in ws.record():
        if isinstance(e, dict) and e.get("slot") and isinstance(e.get("round"), int) and not isinstance(e.get("round"), bool):
            ak = f"R{e['round']:03d}/{e['slot']}"
            if ak not in attempt_ids:
                forbidden.add(_norm_id(ak))
                rk = ak.partition("/")[0]
                if rk not in round_ids:
                    forbidden.add(_norm_id(rk))
    withheld = standing.named_withheld(ws)
    for e in library.entries(ws):
        eid = e.get("id")
        if not eid:
            continue
        origin_task = str((e.get("origin") or {}).get("task") or "").split(".")[0]
        if (eid in withheld or not meta_replay._finite(e.get("t")) or e["t"] >= cutoff
                or (origin_task.startswith("T") and origin_task not in task_ids)
                or (origin_task.startswith("R") and origin_task not in attempt_ids and origin_task not in round_ids)):
            forbidden.add(_norm_id(eid))
    # Never forbid a discovery item itself (e.g., if a round has one discovery attempt and one newer attempt,
    # its specific attempt key stays forbidden while the round id itself is not).
    for ident in (*task_ids, *attempt_ids, *round_ids):
        forbidden.discard(_norm_id(ident))
    return items, task_ids, attempt_ids, round_ids, frozenset(forbidden)


def _pick_parents(ws, cutoff: float, forbidden: frozenset[str]) -> list[dict]:
    """Select Pareto parents from the archive without modifying it, dropping any forbidden IDs."""
    kept = Kept(ws)
    if not kept.scored:
        return []
    archive = kept.archive()
    if len(archive) == 0:
        return []
    mode = "crossover" if len(archive) >= 2 else "mutate"
    seed = int(hashlib.sha256(f"{cutoff}:{len(kept.scored)}".encode()).hexdigest()[:8], 16)
    selected = archive.select_parents(mode=mode, rng=seed)
    out = []
    for v in selected:
        about = v.metadata if isinstance(v.metadata, dict) else {}
        diff_text = None
        diff_file = ws.p("meta", f"{v.variant_id}.diff")
        if diff_file.exists():
            try:
                raw = _read_regular(diff_file, MAX_PATCH_BYTES).decode("utf-8", errors="replace")
                if not _mentions_forbidden(raw, forbidden):
                    diff_text = raw
            except (OSError, ValueError):
                diff_text = None
        failures = [defuse(str(ft)) for ft in v.failure_traces if not _mentions_forbidden(ft, forbidden)]
        hyp = str(about.get("hypothesis") or "")
        if _mentions_forbidden(hyp, forbidden):
            hyp = ""
        change = [defuse(str(c)) for c in (about.get("change") or []) if not _mentions_forbidden(c, forbidden)]
        out.append({
            "variant_id": v.variant_id,
            "patch_sha": v.patch_sha,
            "parent_ids": [defuse(str(x)) for x in v.parent_ids if not _mentions_forbidden(x, forbidden)],
            "val_metrics": dict(v.val_metrics),
            "change": change,
            "hypothesis": defuse(hyp),
            "failure_traces": failures,
            "diff_text": diff_text,
        })
    return out


def _stage_repo(ws, base: str, dst: Path, allow_paths=None):
    """Create a throwaway repo with a single orphan root commit holding only the base scorable files (no history)."""
    want_seed = bool(allow_paths and board.within(allow_paths, [SEED_SELECTOR]))
    targets = [SELECTOR, *([SEED_SELECTOR] if want_seed else []), "hamstercule/prompts/"]
    rows = git(ws.root, "ls-tree", "-r", "-z", base, "--", *targets, raw=True).split("\0")
    scored = lambda path: ((path in (SELECTOR, SEED_SELECTOR) if want_seed else path == SELECTOR)  # noqa: E731
                           or globbed([meta_safety.PROMPTS], path)) and not meta_safety.denied(path)
    ids = {path: about.split()[2] for about, _, path in (r.partition("\t") for r in rows if r) if scored(path)}
    if SELECTOR not in ids:
        raise HamError(f"this project has no {SELECTOR}: `ham meta` scores patches to Hamstercule itself")
    blobs = read_blobs(ws.root, ids.values())
    dst.mkdir(parents=True, exist_ok=True)
    for path, sha in sorted(ids.items()):
        target = dst / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[sha])
    env = {**IDENT, "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
    git(dst, "init", "-q")
    git(dst, "add", "-A")
    git(dst, "commit", "-q", "-m", "base", env=env)


def _stage_tools(dst: Path) -> Path:
    """Copy bounded read-only trace inspection tools (`lineage.read_trace`) outside the repo root."""
    pkg = dst / "hamstercule"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    src_pkg = Path(__file__).resolve().parent
    for name in ("lineage.py", "messages.py", "render.py"):
        shutil.copyfile(src_pkg / name, pkg / name)
    cli_path = dst / "trace_cli.py"
    cli_path.write_text(_TRACE_CLI, encoding="utf-8")
    return cli_path


def _task_scoped(row: dict, task_ids: set[str], attempt_ids: set[str], round_ids: set[str]) -> bool:
    """False when an event row explicitly names a task/attempt/round outside discovery."""
    for key in ("task", "item", "source"):
        val = row.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        head = val.strip().split(".")[0].split(":")[0]
        if re.fullmatch(r"T\d+", head) and head not in task_ids:
            return False
        if re.fullmatch(r"R\d+/P\d+", head) and head not in attempt_ids:
            return False
        if re.fullmatch(r"R\d+", head) and head not in round_ids:
            return False
    return True


def _write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_defuse_obj(obj), indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                    encoding="utf-8")


def _stage_discovery(ws, m, cutoff: float, items: list[dict], task_ids: set[str], attempt_ids: set[str],
                     round_ids: set[str], forbidden: frozenset[str], parents: list[dict],
                     dst: Path) -> tuple[dict, str, str]:
    """Write a read-only discovery-only snapshot under `dst`; return (manifest, parents_text, discovery_summary)."""
    dst.mkdir(parents=True, exist_ok=True)
    traces: dict[str, list[str]] = {
        "board": [], "rounds": [], "logs": [], "library": [], "messages": [], "cases": [], "parents": [],
    }
    def add_trace(bucket: str, rel: str):
        if rel not in traces[bucket]:
            traces[bucket].append(rel)

    # Filtered board state and discovery board task files/reports.
    st = ws.read_json(ws.p("board", "state.json")) or {}
    kept_board_items = {
        tid: info for tid, info in (st.get("items") or {}).items()
        if tid in task_ids and meta_replay._finite(info.get("done")) and info["done"] < cutoff
        and not _mentions_forbidden(info, forbidden)
    }
    kept_tasks = {
        tk: info for tk, info in (st.get("tasks") or {}).items()
        if tk.partition(".")[0] in task_ids and not _mentions_forbidden(info, forbidden)
    }
    board_titles: dict[str, str] = {}
    if kept_board_items or kept_tasks:
        _write_json(dst / "board" / "state.json", {"version": 1, "items": kept_board_items, "tasks": kept_tasks})
        add_trace("board", "board/state.json")
    for tid in sorted(task_ids):
        desc = ws.p("board", f"{tid}.json")
        if desc.exists() and not desc.is_symlink():
            try:
                d = json.loads(_read_regular(desc, MAX_TRACE_BYTES))
            except (OSError, ValueError):
                d = None
            if isinstance(d, dict) and not _mentions_forbidden(d, forbidden):
                board_titles[tid] = str(d.get("title") or "")
                _write_json(dst / "board" / f"{tid}.json", d)
                add_trace("board", f"board/{tid}.json")
        tdir = ws.p("board", tid)
        if tdir.is_dir() and not tdir.is_symlink():
            for cur, dirs, files in os.walk(tdir, followlinks=False):
                rel_cur = Path(cur).relative_to(tdir)
                if len(rel_cur.parts) >= MAX_TRACE_DEPTH:
                    dirs[:] = []
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(cur) / d).is_symlink())
                for name in sorted(files):
                    src = Path(cur) / name
                    ext = src.suffix.lower()
                    if name.startswith(".") or src.is_symlink() or ext not in TRACE_EXTS:
                        continue
                    rel = (Path("board") / tid / rel_cur / name).as_posix()
                    ok = (_copy_defused_stream(src, dst / rel) if ext in JSON_EXTS
                          else _write_fenced_file(src, dst / rel, rel))
                    if ok:
                        add_trace("board", rel)

    # Filtered round attempt directories (slot-level only, never round-level summaries that could cover newer slots).
    for ak in sorted(attempt_ids):
        rname, _, sname = ak.partition("/")
        sdir = ws.p("rounds", rname, sname)
        if sdir.is_dir() and not sdir.is_symlink():
            for cur, dirs, files in os.walk(sdir, followlinks=False):
                rel_cur = Path(cur).relative_to(sdir)
                if len(rel_cur.parts) >= MAX_TRACE_DEPTH:
                    dirs[:] = []
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (Path(cur) / d).is_symlink())
                for name in sorted(files):
                    src = Path(cur) / name
                    ext = src.suffix.lower()
                    if name.startswith(".") or src.is_symlink() or ext not in TRACE_EXTS:
                        continue
                    rel = (Path("rounds") / rname / sname / rel_cur / name).as_posix()
                    ok = (_copy_defused_stream(src, dst / rel) if ext in JSON_EXTS
                          else _write_fenced_file(src, dst / rel, rel))
                    if ok:
                        add_trace("rounds", rel)

    # Filtered record.jsonl (discovery attempts only).
    rec_rows = []
    for e in ws.record():
        if not isinstance(e, dict) or not meta_replay._finite(e.get("t")) or e["t"] >= cutoff:
            continue
        if not e.get("slot") or not isinstance(e.get("round"), int) or isinstance(e.get("round"), bool):
            continue
        ak = f"R{e['round']:03d}/{e['slot']}"
        if ak not in attempt_ids or _mentions_forbidden(e, forbidden):
            continue
        rec_rows.append(_defuse_obj(e))
    if rec_rows:
        (dst / "record.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in rec_rows), encoding="utf-8")
        traces["record"] = "record.jsonl"

    # Filtered events.jsonl (strictly < cutoff, no meta_run/meta_propose, no non-discovery tasks/ids).
    ev_rows = []
    for e in ws.read_jsonl(ws.p("events.jsonl")):
        if not isinstance(e, dict) or not meta_replay._finite(e.get("t")) or e["t"] >= cutoff:
            continue
        if e.get("event") in ("meta_run", "meta_propose"):
            continue
        if not _task_scoped(e, task_ids, attempt_ids, round_ids) or _mentions_forbidden(e, forbidden):
            continue
        ev_rows.append(_defuse_obj(e))
    if ev_rows:
        (dst / "events.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in ev_rows), encoding="utf-8")
        traces["events"] = "events.jsonl"

    # Filtered ledger.jsonl (strictly < cutoff, no forbidden ids).
    led_rows = []
    for e in ws.ledger():
        if not isinstance(e, dict) or not meta_replay._finite(e.get("t")) or e["t"] >= cutoff:
            continue
        origin = str(e.get("origin") or "")
        if origin.startswith("R") and origin not in attempt_ids and origin.partition("/")[0] not in round_ids:
            continue
        if _mentions_forbidden(e, forbidden):
            continue
        led_rows.append(_defuse_obj(e))
    if led_rows:
        (dst / "ledger.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in led_rows), encoding="utf-8")
        traces["ledger"] = "ledger.jsonl"

    # Filtered library entries (exclude withheld, >= cutoff, non-discovery origin, forbidden mentions).
    every = library.entries(ws)
    withheld = standing.named_withheld(ws)
    kept_lib = []
    for raw_e in every:
        eid = raw_e.get("id")
        if not eid or eid in withheld or _norm_id(eid) in forbidden:
            continue
        if not meta_replay._finite(raw_e.get("t")) or raw_e["t"] >= cutoff:
            continue
        origin_task = str((raw_e.get("origin") or {}).get("task") or "").split(".")[0]
        if origin_task.startswith("T") and origin_task not in task_ids:
            continue
        if origin_task.startswith("R") and origin_task not in attempt_ids and origin_task not in round_ids:
            continue
        e = context._as_of(dict(raw_e), every, cutoff)
        if e.get("status") == "open":
            e.pop("retired", None)
            e.pop("superseded_by", None)
        for live_key in ("helped", "hurt", "uses", "behind"):
            e.pop(live_key, None)
        md_path = ws.p("library", f"{eid}.md")
        md_text = None
        if md_path.exists() and not md_path.is_symlink():
            try:
                md_text = _read_regular(md_path, MAX_TRACE_BYTES).decode("utf-8", errors="replace")
            except (OSError, ValueError):
                md_text = None
        if _mentions_forbidden(e, forbidden) or (md_text is not None and _mentions_forbidden(md_text, forbidden)):
            continue
        for ref_key in ("links", "supersedes"):
            if isinstance(e.get(ref_key), list):
                e[ref_key] = [x for x in e[ref_key] if not _mentions_forbidden(x, forbidden)]
        kept_lib.append((e, md_text))
    if kept_lib:
        index_lines = ["# Discovery library index", ""]
        for e, md_text in kept_lib:
            eid = e["id"]
            _write_json(dst / "library" / f"{eid}.json", e)
            add_trace("library", f"library/{eid}.json")
            if md_text is not None:
                rel = f"library/{eid}.md"
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                (dst / rel).write_text(render.fenced("shared-entry", md_text, id=eid) + "\n", encoding="utf-8")
                add_trace("library", rel)
            index_lines.append(
                f"- {eid} ({label(e.get('kind'))}, {label(e.get('status'))}): "
                f"{label(e.get('title'), 120)} — {label(e.get('summary'), 200)}"
            )
        (dst / "library" / "INDEX.md").write_text(
            render.fenced("shared-entries", "\n".join(index_lines)) + "\n", encoding="utf-8")
        add_trace("library", "library/INDEX.md")

    # Filtered messages (discovery task threads, team, to-<owner>; never to-maintainers).
    mdir = ws.p("messages")
    if mdir.is_dir() and not mdir.is_symlink():
        for f in sorted(mdir.glob("*.jsonl")):
            if f.is_symlink():
                continue
            stem = f.stem
            if stem == "to-maintainers":
                continue
            if stem.startswith("T") and stem not in task_ids:
                continue
            if stem not in ("team",) and not stem.startswith(("to-", "T")):
                continue
            try:
                raw_lines = _read_regular(f, MAX_TRACE_BYTES).decode("utf-8", errors="replace").splitlines()
            except (OSError, ValueError):
                continue
            rows = []
            for ln in raw_lines:
                if not ln.strip():
                    continue
                try:
                    msg = json.loads(ln)
                except (ValueError, RecursionError):
                    continue
                if (isinstance(msg, dict) and meta_replay._finite(msg.get("t")) and msg["t"] < cutoff
                        and not _mentions_forbidden(msg, forbidden)):
                    rows.append(_defuse_obj(msg))
            if rows:
                rel = f"messages/{f.name}"
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                (dst / rel).write_text(
                    "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in rows), encoding="utf-8")
                add_trace("messages", rel)

    # Discovery task logs only (copied out of meta.logs without exposing source folder paths).
    seen_logs: dict[str, int] = {}
    for folder in m["logs"]:
        ldir = ws.abs(folder)
        if not ldir.is_dir():
            continue
        for f in sorted(ldir.glob("T*.json")):
            if not LOG_NAME.fullmatch(f.name) or f.is_symlink():
                continue
            tid = f.name.partition(".")[0]
            if tid not in task_ids:
                continue
            count = seen_logs.get(f.name, 0)
            seen_logs[f.name] = count + 1
            out_name = f.name if count == 0 else f"{count}_{f.name}"
            rel = f"logs/{out_name}"
            if _copy_defused_stream(f, dst / rel):
                add_trace("logs", rel)

    # Replay cases for discovery items that have one, stored out-of-line so manifest.json stays compact.
    manifest_items = []
    for item in items:
        entry = {k: v for k, v in item.items() if k not in ("case", "seed_case")}
        if isinstance(item.get("case"), dict) and not _mentions_forbidden(item["case"], forbidden):
            rel = f"cases/{item['id']}.json"
            _write_json(dst / rel, item["case"])
            add_trace("cases", rel)
            entry["has_case"] = True
            entry["case_path"] = rel
        else:
            entry["has_case"] = False
        manifest_items.append(_defuse_obj(entry))

    # Selected Pareto parents and their fenced diffs/failures.
    manifest_parents = []
    parent_lines = []
    for p in parents:
        diff_rel = None
        if p.get("diff_text") is not None:
            diff_rel = f"parents/{p['variant_id']}.diff"
            (dst / diff_rel).parent.mkdir(parents=True, exist_ok=True)
            (dst / diff_rel).write_text(render.fenced("file", p["diff_text"], path=diff_rel) + "\n", encoding="utf-8")
            add_trace("parents", diff_rel)
        row = {k: v for k, v in p.items() if k != "diff_text"}
        row["diff_path"] = diff_rel
        manifest_parents.append(row)
        parent_lines.append(
            f"- {p['variant_id']} (change: {', '.join(p['change']) or 'none'}; "
            f"val_metrics: {json.dumps(p['val_metrics'], sort_keys=True)}; "
            f"diff: {diff_rel or 'unavailable'})"
        )
        if p["hypothesis"]:
            parent_lines.append(f"  hypothesis: {p['hypothesis']}")
        if p["failure_traces"]:
            parent_lines.append("  failures: " + "; ".join(p["failure_traces"]))

    graph = lineage.LineageGraph.from_records(rec_rows)
    discovery_lines = []
    if task_ids:
        discovery_lines.append("Board tasks:")
        for item in manifest_items:
            if item["id"] in task_ids:
                title = label(board_titles.get(item["id"], ""), 120)
                extra = f" — {title}" if title else ""
                discovery_lines.append(
                    f"- {item['id']} ({item.get('state', 'unknown')}, t={item.get('t')}, "
                    f"has_case={item['has_case']}){extra}"
                )
    if attempt_ids:
        if discovery_lines:
            discovery_lines.append("")
        discovery_lines.append("Round attempts:")
        discovery_lines.append(graph.summary_table(sorted(attempt_ids)))
    if not discovery_lines:
        discovery_lines.append("No discovery items.")

    manifest = {
        "version": 1,
        "discovery_before": cutoff,
        "discovery_before_utc": _day(cutoff),
        "allow_paths": list(m["allow_paths"]),
        "scorable": SCORABLE_NOTE,
        "parents": manifest_parents,
        "items": manifest_items,
        "traces": traces,
    }
    _write_json(dst / "manifest.json", manifest)
    parents_text = "\n".join(parent_lines) if parent_lines else "Archive is empty; start from the staged base files."
    return manifest, parents_text, "\n".join(discovery_lines)


def render_prompt(manifest: dict, discovery_dir: Path | str, trace_tool: Path | str, repo_dir: Path | str,
                  out_dir: Path | str, parents_text: str, discovery_text: str) -> str:
    """Render `hamstercule/prompts/meta_analyst.md`, fencing all member/agent text."""
    return render.fill(_ANALYST_PROMPT.read_text(encoding="utf-8"), {
        "scorable": manifest["scorable"],
        "allow_paths": ", ".join(manifest.get("allow_paths") or []) or "none",
        "manifest": str(Path(discovery_dir) / "manifest.json"),
        "discovery_dir": str(discovery_dir),
        "trace_tool": str(trace_tool),
        "root": str(repo_dir),
        "out_dir": str(out_dir),
        "discovery_before": manifest["discovery_before_utc"],
        "parents": render.fenced("file", parents_text, path="parents"),
        "discovery_summary": render.fenced("member-notes", discovery_text),
    })


def _temp_root(ws, m) -> Path:
    """Pick a temp directory outside `ws.root` and `meta.holdout_dir`."""
    avoid = [Path(ws.root).resolve(), Path(ws.dir).resolve(), meta_replay.private_dir(ws, m["holdout_dir"]).resolve()]
    cand = Path(tempfile.gettempdir()).resolve()
    if any(cand == a or cand.is_relative_to(a) for a in avoid):
        cand = Path("/tmp").resolve()
    return Path(tempfile.mkdtemp(prefix="ham-meta-propose-", dir=cand)).resolve()


def _hide_paths(ws, m, stage_root: Path, h) -> list[Path]:
    """Paths that the analyst sandbox must never read, deduplicated so nested paths do not leak subfolder names."""
    raw: list[Path] = [Path(ws.root), Path(ws.dir), ws.p("local"), meta_replay.private_dir(ws, m["holdout_dir"])]
    rc, common, _ = git_rc(ws.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc == 0 and common.strip():
        raw.append(Path(common.strip()))
    rc, wt_out, _ = git_rc(ws.root, "worktree", "list", "--porcelain")
    if rc == 0:
        for ln in wt_out.splitlines():
            if ln.startswith("worktree "):
                raw.append(Path(ln[len("worktree "):].strip()))
    for folder in m["logs"]:
        raw.append(ws.abs(folder))

    state_dirs = [p.resolve() for spec in h.state for p in drive.expand(spec)]
    home = Path.home().resolve()
    sys_dirs = [Path(d) for d in _SYSTEM_DIRS]
    expanded = []
    for p in raw:
        for q in (Path(os.path.normpath(p)), p.resolve()):
            if str(q) == "/" or q == home:
                continue
            if any(q == s or s.is_relative_to(q) for s in sys_dirs):
                continue
            if stage_root == q or stage_root.is_relative_to(q) or q.is_relative_to(stage_root):
                continue
            if any(sd == q or sd.is_relative_to(q) for sd in state_dirs):
                continue
            expanded.append(q)
    # Deduplicate and drop paths already strictly below another hidden path.
    unique = sorted(dict.fromkeys(expanded), key=lambda p: (len(p.parts), str(p)))
    kept: list[Path] = []
    for p in unique:
        if not any(p != prev and p.is_relative_to(prev) for prev in kept):
            kept.append(p)
    return kept


def _inside_any(path: Path, roots: list[Path]) -> bool:
    for r in roots:
        if path == r or path.is_relative_to(r):
            return True
    return False


def _analyst_seen(base: list[str], args: list[str], h, hide: list[Path]) -> list[Path]:
    """Host binaries/scripts needed to launch the analyst, excluding anything inside `hide`."""
    candidates: list[Path] = [p for p in drive.installed(base[0])]
    if h.custom:
        for w in args:
            if w and w.startswith("/") and "\x00" not in w:
                p = Path(w)
                if p.exists() and not p.is_dir():
                    candidates.append(p)
    out = []
    for p in dict.fromkeys(candidates):
        if _inside_any(p, hide) or _inside_any(p.resolve(), hide):
            continue
        out.append(p.resolve() if p.is_symlink() else p)
    return list(dict.fromkeys(out))


def _meta_sandbox(ws, m, h, base: list[str], args: list[str], stage_root: Path, stage_repo: Path,
                  stage_discovery: Path, stage_tools: Path, stage_out: Path, copy: Path | None,
                  scratch: Path | None) -> tuple[list[str], list[Path]]:
    """Confine the analyst over the staged discovery snapshot, hiding the real repo, local/, holdout_dir and logs."""
    hide = _hide_paths(ws, m, stage_root, h)
    seen = _analyst_seen(base, args, h, hide)
    pins = [stage_repo / ".git"] if (stage_repo / ".git").exists() else []
    read = [*seen, stage_discovery, stage_tools]
    if sys.platform == "darwin":
        prefix = drive.seatbelt(stage_repo, read, [stage_out], pins, h)
        # Insert explicit read/write/clone denies for hidden paths before any /usr/bin/env suffix.
        rules = [prefix[2]]
        parents = []
        for p in hide:
            both = list(dict.fromkeys([p.parent.resolve() / p.name if p.parent.exists() else p, p.resolve()]))
            words = " ".join(f'(subpath {json.dumps(str(q), ensure_ascii=False)})' for q in both)
            rules.append(f"(deny file-read* file-write* {words})")
            rules.append(f"(if (defined? 'file-clone) (deny file-clone {words}))")
            for q in both:
                parents.extend(d for d in q.parents if d.name)
        for d in list(dict.fromkeys(parents)):
            rules.append(f"(if (defined? 'file-clone) (deny file-clone (literal {json.dumps(str(d), ensure_ascii=False)})))")
        prefix[2] = "\n".join(rules)
        return prefix, hide

    prefix = drive.sandbox(stage_repo, read, [stage_out], pins, config=copy, h=h, scratch=scratch)
    already = drive.hidden(Path.home())
    mask: list[str] = []
    for p in hide:
        if any(p != hd and p.is_relative_to(hd) for hd in already):
            continue
        if p.is_dir() and not p.is_symlink():
            mask += ["--tmpfs", str(p)]
        elif p.is_file() and not p.is_symlink():
            mask += ["--ro-bind", "/dev/null", str(p)]
    # Insert masks right before mounting stage_discovery so no earlier bind can re-expose a hidden path.
    needle = ["--ro-bind", str(stage_discovery), str(stage_discovery)]
    for i in range(len(prefix) - 2):
        if prefix[i:i + 3] == needle:
            prefix[i:i] = mask
            break
    else:
        raise HamError("internal error: could not place sandbox masks before discovery mount")
    return prefix, hide


def _analyst_env(h, stage_repo: Path, stage_discovery: Path, stage_out: Path, trace_tool: Path,
                 hide: list[Path]) -> dict:
    env = drive.agent_env(h, stage_repo, sandboxed=True)
    for k in _GIT_ENV:
        env.pop(k, None)
    if "PATH" in env:
        env["PATH"] = os.pathsep.join(
            entry for entry in env["PATH"].split(os.pathsep)
            if entry and not _inside_any(Path(entry), hide) and not _inside_any(Path(entry).resolve(), hide)
        )
    env.update({
        "META_MANIFEST": str(stage_discovery / "manifest.json"),
        "META_DISCOVERY": str(stage_discovery),
        "META_OUT": str(stage_out),
        "META_TRACE": str(trace_tool),
    })
    return env


def _choose_out_dir(ws, m, out_dir) -> Path:
    if out_dir is None:
        cycles = ws.p("meta", "cycles")
        nums = [int(mt[1]) for p in cycles.iterdir() if p.is_dir() and (mt := _CYCLE_NAME.fullmatch(p.name))] \
            if cycles.is_dir() else []
        return cycles / f"M{(max(nums, default=0) + 1):03d}"
    target = Path(out_dir).expanduser()
    resolved = (Path.cwd() / target).resolve() if not target.is_absolute() else target.resolve()
    avoid = [ws.p("local").resolve(), meta_replay.private_dir(ws, m["holdout_dir"]).resolve(),
             (ws.root / ".git").resolve()]
    if any(resolved == a or resolved.is_relative_to(a) for a in avoid) or resolved in (
            Path(ws.root).resolve(), Path(ws.dir).resolve()):
        raise HamError(f"output folder {out_dir} must not lie inside {WS}/local/, meta.holdout_dir or .git")
    if (resolved / "proposal.json").exists() or (resolved / "patch.diff").exists():
        raise HamError(f"{out_dir} already holds a proposal.json or patch.diff: pick a new folder")
    return resolved


def _collect_output(stage_out: Path, known: set[str], forbidden: frozenset[str], scratch: Path) -> tuple[bytes, bytes, Proposal]:
    """Read and validate the agent's proposal.json and patch.diff without trusting symlinks or oversized files."""
    prop_bytes = _read_regular(stage_out / "proposal.json", MAX_PROPOSAL_BYTES)
    patch_bytes = _read_regular(stage_out / "patch.diff", MAX_PATCH_BYTES)
    patch_text = patch_bytes.decode("utf-8")
    if not patch_text.strip():
        raise HamError("patch.diff is empty")
    check_dir = scratch / "validate"
    check_dir.mkdir(parents=True, exist_ok=True)
    (check_dir / "proposal.json").write_bytes(prop_bytes)
    (check_dir / "patch.diff").write_bytes(patch_bytes)
    proposal = read(check_dir)
    ids, loose = _id_hits(_words(proposal))
    bad_tr = {i for i in ids if i[0] != "K"} - known
    bad_forb = (ids | loose) & forbidden
    if bad_tr or bad_forb:
        raise HamError("proposal.json cites an item outside the discovery split")
    return prop_bytes, patch_bytes, proposal


def propose(ws, out_dir=None, *, harness=None, agent_cmd=None, timeout=None, out=print) -> dict:
    """Run one confined meta-analyst cycle and write `manifest.json`, `proposal.json` and `patch.diff` to `out_dir`
    (default: `.hamstercule/meta/cycles/M###`). Never runs replay, never spends a holdout use, never posts a task, and
    never changes the project's files."""
    m = ws.cfg["meta"]
    if not m["enabled"]:
        raise HamError(OFF)
    cutoff = when(m["discovery_before"])
    if cutoff is None:
        raise HamError("meta.discovery_before is not set: it says which settled items the analyst may read")
    drive.need_sandbox()
    h = drive.harness(harness, agent_cmd)
    base, args = drive.flags(ws, h)
    args = drive.trusted(args, h)
    drive.refuse_root(h, args)
    target = _choose_out_dir(ws, m, out_dir)
    limit = float(ws.cfg["drive"]["task_timeout"] if timeout is None else timeout)
    if not meta_replay._finite(limit) or limit <= 0:
        raise HamError("timeout must be a positive number of seconds")

    with _alone(ws):
        target = _choose_out_dir(ws, m, out_dir)
        base_rev = rev(ws.root, board.MAIN) or rev(ws.root, "HEAD")
        if not base_rev:
            raise HamError("this repository has no commit yet")
        items, task_ids, attempt_ids, round_ids, forbidden = _discovery_data(ws, m, cutoff)
        if not items:
            raise HamError(f"no items settled before {_day(cutoff)}: nothing in the discovery split to analyze")
        parents = _pick_parents(ws, cutoff, forbidden)
        known = {x for i in items for x in (i["id"], i["id"].partition("/")[0])}

        stage_root = _temp_root(ws, m)
        try:
            stage_repo = stage_root / "repo"
            stage_discovery = stage_root / "discovery"
            stage_tools = stage_root / "tools"
            stage_out = stage_root / "out"
            stage_host = stage_root / "host"
            for d in (stage_out, stage_host):
                d.mkdir(parents=True, exist_ok=True)
            _stage_repo(ws, base_rev, stage_repo, allow_paths=m["allow_paths"])
            trace_tool = _stage_tools(stage_tools)
            manifest, parents_text, discovery_text = _stage_discovery(
                ws, m, cutoff, items, task_ids, attempt_ids, round_ids, forbidden, parents, stage_discovery)
            target.mkdir(parents=True, exist_ok=True)
            (target / "manifest.json").write_bytes((stage_discovery / "manifest.json").read_bytes())

            prompt_text = render_prompt(
                manifest, stage_discovery, trace_tool, stage_repo, stage_out, parents_text, discovery_text)
            prompt_file = stage_tools / "prompt.md"
            prompt_file.write_text(prompt_text, encoding="utf-8")

            base, args = drive.connectors_off(h, base, args, stage_repo)
            copy = stage_host / f"{h.name}.meta.json" if h.copies else None
            scratch = stage_host / f"{h.name}.meta.scratch" if h.scratch else None
            prefix, hide = _meta_sandbox(
                ws, m, h, base, args, stage_root, stage_repo, stage_discovery, stage_tools, stage_out, copy, scratch)
            env = _analyst_env(h, stage_repo, stage_discovery, stage_out, trace_tool, hide)
            task = {"id": target.name, "attempt": 1, "role": "meta_analyst",
                    "prompt_file": str(prompt_file), "prompt": f"Read {prompt_file} and follow it exactly."}
            words = drive.first_words(h, task)
            cmd = [*prefix, *drive.command(h, base, args, words)]
            if sys.platform.startswith("linux"):
                drive.guard_self()

            out_log, err_log = stage_host / "analyst.out", stage_host / "analyst.err"
            timed_out = False
            with open(out_log, "xb") as fo, open(err_log, "xb") as fe:
                try:
                    p = subprocess.Popen(cmd, cwd=stage_repo, stdout=fo, stderr=fe, env=env,
                                         stdin=subprocess.DEVNULL, start_new_session=True)
                except OSError as e:
                    raise HamError(f"cannot start analyst agent {base[0]!r}: {e}") from None
                try:
                    p.wait(timeout=limit)
                except subprocess.TimeoutExpired:
                    timed_out = True
                finally:
                    drive.end_tree(p.pid)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        p.wait(timeout=10)
            if timed_out or p.returncode != 0:
                tail = defuse(err_log.read_text(errors="replace")[-1000:].strip())
                why = f"timed out after {limit:g}s" if timed_out else f"exited {p.returncode}"
                msg = f"analyst agent {why}" + (f": {tail}" if tail else "")
                out(msg)
                return {"ok": False, "folder": str(target), "manifest": str(target / "manifest.json"),
                        "error": msg, "patch": None}
            try:
                prop_bytes, patch_bytes, proposal = _collect_output(stage_out, known, forbidden, stage_host)
            except (HamError, OSError, ValueError) as e:
                msg = f"invalid analyst output: {e}"
                out(msg)
                return {"ok": False, "folder": str(target), "manifest": str(target / "manifest.json"),
                        "error": msg, "patch": None}
            (target / "proposal.json").write_bytes(prop_bytes)
            (target / "patch.diff").write_bytes(patch_bytes)
            out(f"proposal written to {target} (patch {proposal.sha[:12]}): run `ham meta run {target}` to score it")
            return {"ok": True, "folder": str(target), "manifest": str(target / "manifest.json"),
                    "error": None, "patch": proposal.sha}
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
