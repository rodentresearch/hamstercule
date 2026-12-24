"""`ham meta`: is a proposed patch to the harness any better, and may it go on the board? Opt-in: `[meta] enabled`.

A proposal is a folder somebody already wrote: `patch.diff`, against ham/main, and `proposal.json`, why it should help.
`run` carries it through everything that could refuse it and stops at the first step that does: the safety gate
(meta_safety), replay on the validation split (meta_replay, Tier A then Tier B), the Pareto archive (meta_pareto), one
use of the holdout, and `meta.promote`. Nothing here writes to ham/main: "board_pr" posts a task that is given to
nobody before a person approves it, and the change made of it goes the way of every other.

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
import statistics
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from . import board, context, meta_replay, meta_safety
from .gates import HoldoutExhausted
from .gitio import git, read_blobs, rev
from .messages import label
from .meta_pareto import HarnessVariant, ParetoArchive
from .metrics import LOG_NAME
from .ws import WS, HamError, globbed, when

SELECTOR = "hamstercule/context.py"
NAMES = {name: key for key, name in meta_replay.SETTINGS.items()}   # context.py's name of a setting: the replay's
# Who posts a promoted patch. No agent can have a name with a space in it (Hub.invite), and an agent the roster does not
# know is a newcomer (standing.stage), so its tasks, and the changes made for them, wait for the run's owner.
POSTER = "ham meta"
MAX_WORDS = 4000            # characters of a proposal's own words, its evidence included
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
    if m["promote"] == "board_pr":
        if hub is None:
            raise HamError('meta.promote = "board_pr" needs a shared run, whose board takes the patch (`ham hub init`)')
        if _outdated(ws, hub):
            raise HamError("the hub that serves this run was started before config.toml was last changed, and a hub "
                           "reads it once: it may not know that a patch has to wait for you. Restart it, then run this "
                           "again")

    old, new, code, diff = _measured(ws, base, p.patch, tree)
    p = replace(p, patch=diff, sha=hashlib.sha256(diff.encode()).hexdigest())
    split = splits(ws, m)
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
    plain = lambda s: {k: v if isinstance(v, str) or v % 1 else int(v) for k, v in s.items()}   # noqa: E731  3.0 is 3
    same = json.dumps([plain(old.settings), plain(new.settings), {k: v for k, v in texts.items() if v[0] != v[1]}],
                      sort_keys=True)
    vid = res["id"] = "H" + hashlib.sha256(same.encode()).hexdigest()[:8]
    # What was measured on other tasks, or with other code in the selector, says nothing here: that is another archive.
    basis = hashlib.sha256(f"{split.summary()['validation']['sha256']} {code}".encode()).hexdigest()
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
    text = _text(vid, p, base, tree, files, what, f"{_gain(was, now)}, over {result['n']} tasks")
    res["task"] = tid = _post(ws, hub, basis, vid, what, text, files)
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
    full = board.proposals_full(ws, board.load(ws)) if m["promote"] == "board_pr" else 0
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

def _selector(data) -> tuple:
    """(settings, the rest) of one version of context.py: the four values a replay takes, each assigned once and as a
    plain value, and a dump of all its other code, without comments. Parsed as Python would, never run."""
    code, got = ast.parse(data), {}
    for node in code.body:
        to = node.targets if isinstance(node, ast.Assign) else []
        key = NAMES.get(to[0].id) if len(to) == 1 and isinstance(to[0], ast.Name) else None
        if key and key not in got:          # assigned again, it stays in the rest, where it shows
            got[key], node.value = ast.literal_eval(node.value), ast.Constant(None)
    if len(got) < len(NAMES) or not all(isinstance(v, (int, float, str)) for v in got.values()):
        raise ValueError(f"each of {', '.join(NAMES)} must be set to a number or a text, on a line of its own")
    return got, ast.dump(code)


def _measured(ws, base, patch, tree) -> tuple:
    """(old, new, code, diff). The harness at `base` and with the patch, as far as a replay scores it: the selector's
    `settings` and the prompt templates (`prompts`, {path: text}), read from the files' text. `code` stands for the rest
    of the selector, which both have. `diff` is the patch as git writes it, without what a proposal may have around it
    (a commit's message, its author), which no check has read. Refused when the patch changes anything else, or nothing
    that a gain could come from."""
    with tempfile.TemporaryDirectory(prefix="ham-meta-") as tmp:
        if meta_safety._apply(ws.root, tmp, base, patch)[0] != tree:
            raise HamError("the patch gave another tree than the one the safety gate judged")
        changed = {f.path: f.new for f in meta_safety._touched(tmp, base, tree)}
        diff = git(tmp, "diff-tree", "-p", "--text", "--no-renames", "--no-ext-diff", "--no-textconv",
                   f"{base}^{{tree}}", tree, raw=True)
    scored = lambda path: path == SELECTOR or globbed([meta_safety.PROMPTS], path)      # noqa: E731
    rows = git(ws.root, "ls-tree", "-r", "-z", base, "--", SELECTOR, "hamstercule/prompts/", raw=True).split("\0")
    ids = {path: about.split()[2] for about, _, path in (r.partition("\t") for r in rows if r) if scored(path)}
    blobs = read_blobs(ws.root, ids.values())
    old = {path: blobs[sha] for path, sha in ids.items()}
    if SELECTOR not in old:
        raise HamError(f"this project has no {SELECTOR}: `ham meta` scores patches to Hamstercule itself")
    odd = meta_safety._ID.sub("an id", ", ".join(path for path in changed if not scored(path)))
    if odd:
        raise Refused(TIER_A, f"it cannot score a change to {odd}, so nothing would show that it is better")
    try:
        was, rest = _selector(old[SELECTOR])
        running = _selector(Path(context.__file__).read_bytes())[1]
    except UNREADABLE as e:
        raise HamError(f"cannot read the settings in {SELECTOR} as it is: {e}")
    if running != rest:
        raise HamError(f"this hub runs another version of {SELECTOR} than the one the patch is against. The replay "
                       "would score code that nobody proposes: bring the hub and ham/main to the same version first")
    new = {**old, **changed}
    try:
        now, left = _selector(new[SELECTOR])
    except UNREADABLE as e:
        raise Refused(TIER_A, f"it cannot read the settings in {SELECTOR} with the patch: {e}") from None
    if left != rest:
        raise Refused(TIER_A, f"it can score {', '.join(NAMES)} in {SELECTOR}, and the patch changes more of its code")
    if now == was:
        raise Refused(TIER_A, f"it finds a gain only in {', '.join(NAMES)} of {SELECTOR}, and the patch leaves them as "
                              "they are")

    def prompts(files):
        return {k: v.decode(errors="replace") for k, v in files.items() if k != SELECTOR and v is not None}
    return (SimpleNamespace(settings=was, prompts=prompts(old)), SimpleNamespace(settings=now, prompts=prompts(new)),
            hashlib.sha256(rest.encode()).hexdigest(), diff)


def _change(old, new) -> list:
    """What a patch changes, in a few words each."""
    return [f"{name} {old.settings[key]} to {new.settings[key]}" for name, key in NAMES.items()
            if old.settings[key] != new.settings[key]] + [
        path for path in sorted({*old.prompts, *new.prompts}) if old.prompts.get(path) != new.prompts.get(path)]


def _numbers(result, side) -> dict:
    """One side of a replay: what the archive ranks (quality, efficiency, robustness) and what a person reads. Of the
    prompts' length only what the patch adds is a cost here: the rest changes on ham/main from one variant to the next,
    and would make a later one look worse, or better, than it is."""
    shown = {k: statistics.fmean(result["pairs"][k][side]) for k in ("precision", "recall", "chars_per_task")}
    added = result["prompts"]["chars"]["delta"] if result["prompts"] and side == "candidate" else [0]
    return {**result["metrics"][side], **shown, "efficiency": -(shown["chars_per_task"] + statistics.fmean(added))}


def _gain(was, now) -> str:
    return (f"precision {was['precision']:.2f} to {now['precision']:.2f}, "
            f"recall {was['recall']:.2f} to {now['recall']:.2f}, "
            f"{was['chars_per_task']:,.0f} to {now['chars_per_task']:,.0f} characters picked per task, "
            f"weakest slice {was['robustness']:.2f} to {now['robustness']:.2f}")


# --------------------------------------------------------------------------- the splits

def history(ws, folders) -> list:
    """What this run has settled (meta_replay.settled_items), each landed task with what its agent used where one of
    `folders` has a log of it that can be read. Of several it is the longest of the last attempt, which has more than
    one if it was given out again or its agent's session was resumed. Claude Code's logs and Antigravity's."""
    logs = [(int(m[1]), f.stat().st_size, f) for d in folders for f in ws.abs(d).glob("T*.json")
            if (m := LOG_NAME.fullmatch(f.name)) and os.access(f, os.R_OK)]
    last = {f.name.partition(".")[0]: f for *_, f in sorted(logs)}
    agy = [f for f in last.values() if b'"step_update"' in f.read_bytes()]          # in a string its quotes are escaped
    items = meta_replay.settled_items(ws, [f for f in last.values() if f not in agy])
    cases = {i["id"]: i["case"] for i in meta_replay.settled_items(ws, agy, "agy") if "case" in i} if agy else {}
    return [{**i, "case": cases[i["id"]]} if i["id"] in cases else i for i in items]


def splits(ws, m):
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
        few = [name for name, lo, hi in (("the validation split", a, b), ("the holdout", b, math.inf))
               if sum("case" in i for i in items if lo <= i["t"] < hi) < m["min_val_tasks"]]
        if few:
            raise HamError(f"too few tasks can be replayed in {' and in '.join(few)}: meta.min_val_tasks = "
                           f"{m['min_val_tasks']} each. A task counts once it has landed and meta.logs has its agent's "
                           "log")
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
        if d.get("posted_by") != POSTER or not d["title"].startswith(f"Harness patch {vid}:"):
            continue
        if item["state"] in ("failed", "canceled"):
            raise Refused(BOARD, f"{vid} was on it as {tid}, which is {item['state']}: `ham task reopen {tid}` takes "
                                 "it up again")
        if item.get("outcome") != "no change":
            raise Refused(BOARD, f"{vid} is on it already, as {tid} ({item['state']})")


def _text(vid, p, base, tree, files, what, gain) -> str:
    """The posted task's text. The patch is applied from its file, whose sha256 is in the text and so in what a person
    approves: in the text itself a fence tag, which prompt templates have, would reach an agent rewritten."""
    file = f"{WS}/meta/{vid}.diff"
    why = "\n".join(f"> {ln}".rstrip() for ln in p.hypothesis.splitlines())       # quoted: it is no step of the task
    cites = "".join(f"\n> - {label(e['id'], 40)}: {label(e.get('finding'), 500)}" for e in p.evidence)
    head = ("A patch to Hamstercule itself. `ham meta run` scored it, and it did better than what is on ham/main. "
            "Apply it and hand that in, with nothing added. In the root of the repository:\n\n"
            f"1. Check that the sha256 of `{file}` is `{p.sha}`.\n"
            f"2. Check that `git diff {base} HEAD -- {shlex.join(files)}` prints nothing: what was scored is the patch "
            "on these files as they were then.\n"
            f"3. Run `git apply {file}`.\n\n"
            "If one of them comes out otherwise, change nothing and say so under `## No change` in the report: a patch "
            "somebody reworked, or one beside other changes, would have to be scored again.\n\n"
            f"What it changes: {', '.join(what)}.\n\nWhy, in the words of whoever proposed it:\n\n{why}\n"
            + (f"\nWhat they rest it on:\n{cites}\n" if cites else "")
            + f"\nHow it did (against {base[:12]}; with the patch, tree {tree[:12]}):\n\n"
            f"- replay on the validation split, before to after: {gain}\n"
            "- it imports, and passes the security and fence tests, inside the [runner] wrap\n"
            "- holdout: passed. Which tasks are in it, and how each came out, is told to nobody\n")
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", p.patch)), default=0))
    shown = f"\nThe patch, to read:\n\n{fence}diff\n{p.patch}{fence}\n"
    return head + (shown if len(head) + len(shown) <= board.MAX_TEXT else
                   f"\nThe patch is too long to show here ({p.patch.count(chr(10))} lines): read it in `{file}`.\n")


def _post(ws, hub, basis, vid, what, text, files) -> str:
    """Put the patch on the board as a task that waits for a person; gives its id."""
    cfg = ws.cfg["board"]
    check = next((c for c in (cfg["hot_check"], cfg["required_check"]) if c in cfg["checks"]), None)
    title = f"Harness patch {vid}: {', '.join(what)}"[:board.MAX_TITLE]
    with ws.lock():
        st = board.load(ws)
        tid = board.post(ws, st, title, text, "do", check, by=POSTER, approved=False, now=hub.clock(), scope=files,
                         difficulty="easy")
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
    return (f"discovery, before {_day(a)}: {len(s.discovery)} tasks and attempts; validation, from there to {_day(b)}: "
            f"{len(s.validation)}, of which {ready} can be replayed; holdout, after that: {s.holdout_count}")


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
