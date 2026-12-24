"""Workspace: the on-disk state every agent shares (.hamstercule/ in the target repository)."""
from __future__ import annotations

import contextlib
import copy
import datetime
import fcntl
import glob
import hashlib
import json
import math
import os
import pickle
import re
import stat
import threading
import time
import tomllib
from pathlib import Path

WS = ".hamstercule"
_GUARD = threading.Lock()   # guards the two tables below only; never held while waiting on a workspace's flock
_LOCKS: dict = {}           # workspace directory -> the in-process lock for it (one per directory, re-entrant)
_HELD: dict = {}            # workspace directory -> [its open .lock fd, how deeply this process holds it]
_FILES: dict = {}           # path -> ((mtime_ns, size, inode), a pickled copy of what the file holds)
_LINES: dict = {}           # path -> (inode, bytes parsed, parsed lines, a pickled copy of them)
_CACHE = threading.Lock()   # guards _FILES and _LINES: hub threads read and write them at once
MAX_CACHED = 512            # files kept in each cache; the oldest is dropped past that

DEFAULTS = {
    "problem": {"name": "", "mode": "max"},
    "eval": {"cmd": "", "score_regex": "", "score_json": "", "timeout": 900, "min_delta": 0.0, "compute": "", "vram_gb": 0,
             "protected": [], "copy_champion": True, "confirm": 1, "noise_gate": False, "noise_confidence": 0.95,
             "noise_samples": 5, "final_cmd": "", "final_budget": 0, "heldout_cmd": "",
             "heldout_margin": 0.0, "surprise": 3.0, "private_on_hub": False},
    "round": {"provers": 3, "solo_verifiers": 1,
              "lenses": ["reproduction and validity", "methodology, leakage and scope"],
              "max_ledger_entries": 4, "retries": 1, "link": [],
              "prove_deadline_minutes": 0, "explore": 1, "spread": 4, "islands": 0, "family_bandit": False, "control": "",
              "independent_dead_ends": False, "audit_percent": 0, "audit_runs_per_day": 0, "audit_tolerance": 0.0,
              "blind_pair_percent": 0, "revisit_percent": 0, "gap_limit": 0.0, "min_comparisons": 5,
              "skip_repeats": False, "repeat_similarity": 0.95},
    "ablation": {"enabled": False, "surface": "auto", "granularity": "semantic", "max_blocks": 8, "max_evals": 12,
                 "max_seconds": 1800, "eval_timeout": 0, "keep_margin": 0.0, "drop_tolerance": 0.0,
                 "prune_harmful": True, "confirm_pruned": True, "heldout_pruned": True, "min_blocks": 2,
                 "allow_satisfy": False, "max_ledger_entries": 4},
    "budget": {"rounds": 6, "calls": 150, "stall_rounds": 2, "survey": ["internal", "external"]},
    "limits": {"prover_minutes": 45, "verifier_minutes": 20},
    "models": {
        "orchestrator": {"model": "sonnet", "codex_model": "gpt-6-luna", "agy_model": "flash", "effort": "low"},
    },
    "team": {"remote": "origin", "lease_slack": 2.0, "lease_floor_minutes": 30, "max_expiries": 3,
             "solo_fallback_minutes": 30, "unclaimed_halt_hours": 48, "max_file_mb": 20, "blob_quota_mb": 500,
             "max_push_mb": 512, "max_requests": 24, "poll_seconds": 30,
             "setup_cmd": "", "token_days": 30, "beat_minutes": 15, "stall_minutes": 90, "messages_per_hour": 30,
             "max_leases": 4, "self_update": True,
             "public_status": False, "publish_seconds": 0.5, "spread_seconds": 15,
             "progress_per_hour": 40, "allow_unverified": False, "trust_tailscale_headers": False},
    "board": {"do_minutes": 45, "research_minutes": 30, "retries": 2, "copies": 2,
              "check_timeout": 900, "checks": {}, "proposals_per_day": 6, "max_open": 8, "triage": True,
              "min_ready": 2, "triage_minutes": 30, "triage_max": 5, "max_rework": 3,
              "intake": False, "intake_max": 10, "approval": False, "hold_newcomers": True, "hold_days": 7, "orchestrate": True, "steer_max": 3, "batch": 8, "parallel": 1, "hot": [], "hot_check": "", "required_check": "", "max_proposed": 20,
              "guarded": ["**/conftest.py", "**/pytest.ini", "**/tox.ini", "**/noxfile.py", "**/setup.cfg",
                          "**/jest.config.*", "**/vitest.config.*", "**/vitest.workspace.*", "**/.mocharc*",
                          ".github/workflows/**"],
              "tests": ["tests/**", "**/test_*.py", "**/*_test.py", "**/*.test.*", "**/*.spec.*"], "weakened": "note",
              "effort": {"easy": "medium", "hard": "high"},
              "acceptance_after": 5, "acceptance_range": [0.5, 2.0],
              "seed_files": 5, "seed_symbols": 3, "seed_ab": False, "codemap": True, "codemap_ab": False,
              "context_skill": True, "context_skill_ab": False, "context": False, "context_ab": False,
              "feed": False, "feed_ab": False, "airlock": False,
              "dispatch": {"enabled": False, "soft_reserve_seconds": 60, "bandit": False, "affinity": {}},
              "review_gate": {"enabled": False, "on_hot": True, "on_hard": False, "wait_alternate_seconds": 120},
              "topology": {"enabled": False, "multi_file_threshold": 3, "min_subagents": 2, "max_subagents": 6}},
    "runner": {"wrap": "", "require_wrap": False},
    "compute": {"dockerfile": "", "image": "", "host_wait_minutes": 5, "node_seconds_per_day": 0, "node_jobs": 0},
    "meta": {"enabled": False, "allow_paths": ["hamstercule/context.py", "hamstercule/prompts/*.md"],
             "discovery_before": "", "val_before": "",
             "logs": [".hamstercule/logs", ".hamstercule/local/node/.ham-node/logs"], "min_val_tasks": 10,
             "bootstrap_samples": 2000, "bootstrap_alpha": 0.05, "max_pareto_size": 12,
             "holdout_dir": ".hamstercule/local/meta-holdout", "holdout_max_uses": 3, "promote": "archive_only"},
    "autonomy": {"mode": "full", "review_online_window_seconds": 180, "plan_tries": 3},
    "loop": {"tracks": 3, "max_loops": 5, "max_build": 6},
    "scout": {"every_hours": 24, "after_tasks": 10, "topics": [], "x_accounts": [], "subreddits": [], "max_finds": 5,
              "since_days": 14},
    "lessons": {"per_task": 3, "retire_margin": 3},
    "drive": {"claude": "claude", "args": [], "task_timeout": 10800,
              "stream": True, "loop_repeats": 3, "loop_window": 5, "resume": True, "steer": True,
              "activity_events": 200, "result_grace": 300},
}


class HamError(Exception):
    pass


# The tables whose settings are known by name (`[board.dispatch]`), unlike `[board.checks]`, where the owner names them.
_TABLES = (("board", "dispatch"), ("board", "review_gate"), ("board", "topology"))

# section.key -> (a whole number?, least, greatest or None): the numbers a config.toml may give. 0 is "off" or
# "unlimited" wherever the key says so; booleans are never numbers.
_BOUNDS = {
    ("eval", "noise_confidence"): (False, 0.5, 0.999),
    ("eval", "noise_samples"): (True, 2, None),
    ("eval", "final_budget"): (True, 0, None),
    ("round", "islands"): (True, 0, None),
    ("round", "audit_percent"): (True, 0, 100),
    ("round", "audit_runs_per_day"): (True, 0, None),
    ("round", "audit_tolerance"): (False, 0, None),
    ("round", "blind_pair_percent"): (True, 0, 100),
    ("round", "revisit_percent"): (True, 0, 100),
    ("round", "gap_limit"): (False, 0, None),
    ("round", "min_comparisons"): (True, 2, None),
    ("round", "repeat_similarity"): (False, 0, 1),
    ("ablation", "max_blocks"): (True, 1, 64),
    ("ablation", "max_evals"): (True, 1, 128),
    ("ablation", "max_seconds"): (True, 0, None),
    ("ablation", "eval_timeout"): (True, 0, None),
    ("ablation", "keep_margin"): (False, 0, None),
    ("ablation", "drop_tolerance"): (False, 0, None),
    ("ablation", "min_blocks"): (True, 2, 64),
    ("ablation", "max_ledger_entries"): (True, 0, 16),
    ("compute", "node_seconds_per_day"): (True, 0, None),
    ("compute", "node_jobs"): (True, 0, None),
    ("meta", "min_val_tasks"): (True, 2, None),
    ("meta", "bootstrap_samples"): (True, 100, 100_000),
    ("meta", "bootstrap_alpha"): (False, 0.001, 0.5),
    ("meta", "max_pareto_size"): (True, 2, 64),
    ("meta", "holdout_max_uses"): (True, 1, None),
    ("board", "dispatch", "soft_reserve_seconds"): (False, 0, 86400),
    ("board", "review_gate", "wait_alternate_seconds"): (False, 0, 86400),
    ("board", "topology", "multi_file_threshold"): (True, 2, None),
    ("board", "topology", "min_subagents"): (True, 1, None),
    ("board", "topology", "max_subagents"): (True, 1, None),
}


def fresh(tmp: Path, data: bytes, mode: int = 0o644):
    """Write a new file at `tmp`, never through what is there: in a worktree an agent can write, a link left at the
    temporary name would otherwise send the write to whatever it points at. The file is created with `mode` from
    the start, so a secret is never readable by others, not even for a moment."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), mode)         # the umask may have taken bits away; give exactly what was asked
        f.write(data)


def mode_of(path, default=0o644) -> int:
    """The mode a rewrite of `path` gets: the one it has, so a secret stays private, else `default`."""
    try:
        return os.stat(path).st_mode & 0o777
    except OSError:
        return default


def _tmp_name(path: Path) -> Path:
    """A temporary name next to `path` that no other writer, thread or process, uses at the same moment."""
    return path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp")


def write_private(path, data, mode: int = 0o600):
    """Write a file only its owner may read (a password, a key, a webhook), atomically and never readable by
    others for a moment. Its directory is made private too when this creates it."""
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = _tmp_name(path)
    try:
        fresh(tmp, data.encode() if isinstance(data, str) else data, mode)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _remember(table: dict, key, value):
    """Keep `value` in a bounded cache: past MAX_CACHED entries the oldest goes. The caller holds _CACHE."""
    table.pop(key, None)
    table[key] = value
    while len(table) > MAX_CACHED:
        table.pop(next(iter(table)))


def find_root(start=None) -> Path:
    """The repository whose run a command is about: `-C`, else the nearest one above the current directory, else
    HAM_ROOT (set for every agent the node starts, so a task's `ham` commands still find it outside its worktree)."""
    here = Path(start or os.getcwd()).resolve()
    for d in [here, *here.parents]:
        if (d / WS / "config.toml").exists():
            return d
    env = os.environ.get("HAM_ROOT")
    if env and not start:
        return Path(env).resolve()
    raise HamError(f"no {WS}/config.toml here or in any parent directory; run `ham init` first")


def ws_dir(root) -> Path:
    return Path(root) / WS


def _kind(value) -> str:
    """The kind of value a setting holds, as far as checking a config file needs it."""
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a table"
    return type(value).__name__


def _settings(path, section, table, given) -> dict:
    """One of _TABLES as config.toml gives it, over its defaults. A name it does not have is refused: a misspelt one
    would leave what it was meant to switch on quietly off."""
    default = DEFAULTS[section][table]
    for key, value in given.items():
        if key not in default:
            raise HamError(f"{path}: {section}.{table} has no setting {key!r}; it has {', '.join(default)}")
        if _kind(value) != _kind(default[key]):
            raise HamError(f"{path}: {section}.{table}.{key} must be {_kind(default[key])}, not {_kind(value)}")
    return {**copy.deepcopy(default), **given}


def load_config(path: Path) -> dict:
    try:
        user = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise HamError(f"cannot read {path}: {e}")
    cfg = copy.deepcopy(DEFAULTS)       # a list or table in the defaults must not be shared between workspaces
    for section, values in user.items():
        if section not in cfg or not isinstance(values, dict):
            raise HamError(f"{path}: unknown section [{section}]")
        for key, value in values.items():   # `protected = "eval.py"` would otherwise be read letter by letter
            if section in ("ablation", "meta") and key not in DEFAULTS[section]:
                raise HamError(f"{path}: {section} has no setting {key!r}; it has {', '.join(DEFAULTS[section])}")
            if key in DEFAULTS[section] and _kind(value) != _kind(DEFAULTS[section][key]):
                raise HamError(f"{path}: {section}.{key} must be {_kind(DEFAULTS[section][key])}, "
                               f"not {_kind(value)}")
            if (section, key) in _TABLES:
                values[key] = _settings(path, section, key, value)
        cfg[section].update(values)
    if cfg["problem"]["mode"] not in ("max", "min", "satisfy", "none"):
        raise HamError(f"{path}: problem.mode must be max, min, satisfy or none")
    if cfg["round"]["control"] not in ("", "independent", "random"):
        raise HamError(f'{path}: round.control must be "", "independent" or "random"')
    if cfg["ablation"]["surface"] not in ("auto", "repo", "artifact"):
        raise HamError(f"{path}: ablation.surface must be auto, repo or artifact")
    if cfg["ablation"]["granularity"] not in ("semantic", "hunk", "file"):
        raise HamError(f"{path}: ablation.granularity must be semantic, hunk or file")
    for name, (whole, least, most) in _BOUNDS.items():
        v = cfg
        for part in name:
            v = v[part]
        ok = (_kind(v) == "a number" and (isinstance(v, int) or (not whole and math.isfinite(v)))
              and v >= least and (most is None or v <= most))
        if not ok:
            rng = f"from {least} to {most}" if most is not None else f"of at least {least}"
            raise HamError(f"{path}: {'.'.join(name)} must be a {'whole number' if whole else 'finite number'} {rng}, "
                           f"not {v!r}")
    ev = cfg["eval"]
    if ev["noise_gate"] and cfg["problem"]["mode"] in ("max", "min") and ev["confirm"] < ev["noise_samples"]:
        raise HamError(f"{path}: with eval.noise_gate no candidate could ever be promoted: each is scored eval.confirm = "
                       f"{ev['confirm']} times, and eval.noise_samples asks for {ev['noise_samples']} scores a side")
    if ev["final_budget"] and not ev["final_cmd"].strip():
        raise HamError(f"{path}: eval.final_budget limits how often eval.final_cmd may be used, and no final_cmd is set")
    if cfg["board"]["topology"]["max_subagents"] < cfg["board"]["topology"]["min_subagents"]:
        raise HamError(f"{path}: board.topology.max_subagents must be at least board.topology.min_subagents")
    for kind, families in cfg["board"]["dispatch"]["affinity"].items():
        if not all(isinstance(f, str) for f in (families if isinstance(families, list) else [families])):
            raise HamError(f"{path}: board.dispatch.affinity.{kind} must be a model family or a list of them, "
                           f"not {families!r}")
    _check_meta(path, cfg)
    return cfg


def when(text) -> float | None:
    """A date, or a date and time, as config.toml gives it, in seconds since the epoch: UTC unless it says otherwise,
    so that it means the same on every machine. None for an empty one, ValueError for anything else."""
    if not text.strip():
        return None
    t = datetime.datetime.fromisoformat(text.strip())
    return (t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)).timestamp()


def _check_meta(path, cfg):
    """What the kinds and bounds do not say of [meta] (meta_analyst.py)."""
    m, at = cfg["meta"], {}

    def bad(key, what):
        return HamError(f"{path}: meta.{key} must be {what}, not {m[key]!r}")
    if m["promote"] not in ("archive_only", "board_pr", "ab_arm"):
        raise bad("promote", "archive_only, board_pr or ab_arm")
    for key in ("allow_paths", "logs"):
        if not all(isinstance(x, str) and x.strip() for x in m[key]):
            raise bad(key, "a list of paths")
    for key in ("discovery_before", "val_before"):
        try:
            at[key] = when(m[key])
        except ValueError:
            raise bad(key, "a date like 2026-12-05, or 2026-12-05T14:00 (UTC)") from None
    if None not in at.values() and at["discovery_before"] >= at["val_before"]:
        raise bad("val_before", "later than meta.discovery_before")
    # As the path reads; meta_replay.private_dir also follows links, and asks git, before anything is kept there.
    root, given = Path(os.path.abspath(path)).parent.parent, m["holdout_dir"].strip()
    local, where = root / WS / "local", Path(os.path.normpath(root / given))
    below = where != local and where.is_relative_to(local)
    apart = os.path.isabs(given) and not where.is_relative_to(root) and not root.is_relative_to(where)
    if not (below or apart):
        raise bad("holdout_dir", f"a folder below {WS}/local/, or an absolute path outside the repository")
    if (m["enabled"] and m["promote"] in ("board_pr", "ab_arm")
            and not (cfg["board"]["approval"] or cfg["board"]["hold_newcomers"])):
        raise HamError(f'{path}: meta.promote = "{m["promote"]}" needs board.hold_newcomers or board.approval: '
                       "with both off the hub lets every posted task in by itself, a patch to the harness too")


def explicit_keys(path: Path) -> dict:
    """The keys a config.toml sets, by section: {section: set(keys)}. {} for a file load_config would refuse."""
    try:
        user = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {sec: set(vals) for sec, vals in user.items() if isinstance(vals, dict)}


_PATTERNS: dict = {}


def norm_pattern(pat: str) -> str:
    """A glob as written in a config, in the form it is matched in: no leading `./` or `/`, no trailing `/` (a
    directory then means everything under it), and no run of `**/**/` that says nothing more than one `**/`."""
    pat = pat.strip()
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.lstrip("/")
    if pat.endswith("/"):
        pat = pat + "**"
    while "**/**/" in pat:
        pat = pat.replace("**/**/", "**/")
    return pat


def _glob_tokens(norm: str) -> list:
    """Compile a normalized glob into linear-time NFA tokens so crafted patterns cannot trigger regex backtracking."""
    toks, i = [], 0
    while i < len(norm):
        if norm.startswith("**/", i):
            toks.append(("dstar_slash", None))
            i += 3
        elif norm.startswith("**", i):
            toks.append(("dstar", None))
            i += 2
        elif norm[i] == "*":
            toks.append(("star", None))
            i += 1
        elif norm[i] == "?":
            toks.append(("q", None))
            i += 1
        elif norm[i] == "[" and "]" in norm[i + 2:]:
            j = norm.index("]", i + 2)
            body = norm[i + 1:j]
            neg = body[:1] in ("!", "^")
            body = body[1:] if neg else body
            try:
                rx = re.compile("[" + ("^" if neg else "") + body.replace("\\", "\\\\") + "]")
            except re.error:
                toks.extend(("lit", ch) for ch in norm[i:j + 1])
            else:
                toks.append(("cls", rx))
            i = j + 1
        else:
            toks.append(("lit", norm[i]))
            i += 1
    return toks


def _glob_match(toks: list, text: str) -> bool:
    """NFA simulation over `_glob_tokens`: guaranteed O(len(toks) * len(text)), never exponential."""
    n = len(toks)

    def advance_eps(states: set) -> set:
        stack = list(states)
        while stack:
            s = stack.pop()
            if isinstance(s, int) and s < n and toks[s][0] in ("dstar_slash", "dstar", "star"):
                if s + 1 not in states:
                    states.add(s + 1)
                    stack.append(s + 1)
        return states

    states = advance_eps({0})
    # For `**/`, track an in-segment state `(s, True)` when consuming chars inside a directory segment until `/`.
    for ch in text:
        nxt = set()
        for st in states:
            if isinstance(st, tuple):
                s = st[0]
                if ch == "/":
                    nxt.add(s)
                    nxt.add(s + 1)
                else:
                    nxt.add((s, True))
                continue
            if st >= n:
                continue
            kind, arg = toks[st]
            if kind == "dstar_slash":
                if ch == "/":
                    nxt.add(st)
                    nxt.add(st + 1)
                else:
                    nxt.add((st, True))
            elif kind == "dstar":
                nxt.add(st)
            elif kind == "star":
                if ch != "/":
                    nxt.add(st)
            elif kind == "q":
                if ch != "/":
                    nxt.add(st + 1)
            elif kind == "cls":
                if arg.fullmatch(ch):
                    nxt.add(st + 1)
            elif kind == "lit":
                if len(arg) == 1 and ch == arg:
                    nxt.add(st + 1)
        states = advance_eps(nxt)
        if not states:
            return False
    return n in states


def _pattern(pat):
    """A glob matcher with the meaning glob.glob(recursive=True) gives it."""
    with _CACHE:
        hit = _PATTERNS.get(pat)
    if hit is not None:
        return hit
    norm = norm_pattern(pat)
    if len(re.findall(r"\*+", norm)) > 1:
        toks = _glob_tokens(norm)
        matcher = lambda rel, _t=toks: _glob_match(_t, rel)
    else:
        out, i = "", 0
        while i < len(norm):
            if norm.startswith("**/", i):
                out, i = out + "(?:[^/]*/)*", i + 3
            elif norm.startswith("**", i):
                out, i = out + ".*", i + 2
            elif norm[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif norm[i] == "?":
                out, i = out + "[^/]", i + 1
            elif norm[i] == "[" and "]" in norm[i + 2:]:
                j = norm.index("]", i + 2)              # `[]abc]`: a ] first in the class is one of its characters
                body = norm[i + 1:j]
                neg = body[:1] in ("!", "^")
                body = body[1:] if neg else body
                out, i = out + "[" + ("^" if neg else "") + body.replace("\\", "\\\\") + "]", j + 1
            else:
                out, i = out + re.escape(norm[i]), i + 1
        try:
            rx = re.compile(out)
        except re.error:                                # `[z-a]`: no file matches a range that is backwards
            rx = re.compile(re.escape(norm))
        matcher = rx.fullmatch
    with _CACHE:
        _remember(_PATTERNS, pat, matcher)
    return matcher


def globbed(patterns, rel) -> bool:
    """Does any of these globs cover this repo-relative path? `*` and `?` stay inside one path component, `**`
    spans any number of them, so `**/conftest.py` covers a conftest.py at any depth, the top included."""
    return any(_pattern(pat)(rel) for pat in patterns or [])


def fingerprint(path: Path) -> dict:
    """Content hash of a file, always read afresh: a size and a modification time can both be put back after an
    edit, so neither can stand in for the content. A link is not followed; its target is what gets hashed, so a
    protected file swapped for a link to another file counts as changed."""
    s = os.lstat(path)
    fp = {"size": s.st_size, "mtime": s.st_mtime_ns}
    h = hashlib.sha256()
    if stat.S_ISLNK(s.st_mode):
        h.update(b"link:" + os.fsencode(os.readlink(path)))
    else:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    fp["sha"] = h.hexdigest()
    return fp


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.dir = ws_dir(self.root)
        self.cfg = load_config(self.dir / "config.toml")
        self.explicit = explicit_keys(self.dir / "config.toml")

    def explicit_key(self, section, key) -> bool:
        """Did config.toml set this key itself, rather than leave it to DEFAULTS? An explicit `false` is a choice."""
        return key in self.explicit.get(section, ())

    # ---- paths and file io -------------------------------------------------
    def p(self, *parts) -> Path:
        return self.dir.joinpath(*map(str, parts))

    def rel(self, path) -> str:
        """Repo-relative form of a path: what gets stored and shown, so state means the same on any machine."""
        if path is None:
            return None
        p = Path(path)
        if not p.is_absolute():
            return p.as_posix()
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(p)

    def abs(self, path) -> Path:
        p = Path(path)
        return p if p.is_absolute() else self.root / p

    def autonomous(self) -> bool:
        """Does this run go on to its end with no person in the loop (`autonomy.mode = "full"`, the default)?
        "supervised" lets work wait for a person where it always did."""
        return str(self.cfg["autonomy"].get("mode") or "full").lower() != "supervised"

    def team(self) -> dict | None:
        """Team roster when a hub runs this workspace; None for a single-player run."""
        return self.read_json(self.p("team.json"))

    @contextlib.contextmanager
    def lock(self):
        """Exclusive, re-entrant lock on the workspace: every command that changes state holds it. One lock per
        directory, not per object (two Workspace objects for one directory in one process would otherwise wait on
        each other's flock), and not one for the whole process: a hub serving two runs does not make one wait on
        the other."""
        key = os.path.realpath(self.dir)
        with _GUARD:
            mine = _LOCKS.setdefault(key, threading.RLock())
        with mine:                          # re-entrant: only the thread holding it touches _HELD[key] below
            held = _HELD.get(key)
            if held is None:
                fd = os.open(self.dir / ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                held = _HELD[key] = [fd, 0]
            held[1] += 1
            try:
                yield
            finally:
                held[1] -= 1
                if held[1] == 0:
                    del _HELD[key]
                    try:
                        fcntl.flock(held[0], fcntl.LOCK_UN)
                    finally:
                        os.close(held[0])

    @staticmethod
    def read_json(path, default=None):
        """A JSON file, parsed. A hub reads the same few files on every request: while a file is unchanged on
        disk (same modification time and size), it comes from a snapshot in memory instead, as a fresh copy the
        caller may change."""
        path = str(path)
        try:
            f = open(path, "rb")
        except OSError:
            return default
        with f:                             # the stat and the read are of one open file: a file replaced between
            try:                            # them cannot be cached under the newer file's key
                st = os.fstat(f.fileno())
                key = (st.st_mtime_ns, st.st_size, st.st_ino)
                with _CACHE:
                    hit = _FILES.get(path)
                if hit and hit[0] == key:
                    return pickle.loads(hit[1])
                obj = json.loads(f.read())
            except (OSError, ValueError):
                return default
        with _CACHE:
            _remember(_FILES, path, (key, pickle.dumps(obj, pickle.HIGHEST_PROTOCOL)))
        return obj

    @staticmethod
    def write_json(path, obj, mode: int | None = None):
        """Write a JSON file, unless it would say exactly what it says already. A new file gets `mode` (0o644 when
        not given); a rewrite keeps the mode the file has, unless `mode` says otherwise."""
        snap = pickle.dumps(obj, pickle.HIGHEST_PROTOCOL)
        key = str(path)
        with _CACHE:
            hit = _FILES.get(key)
        if hit and hit[1] == snap and mode is None:
            try:
                st = os.stat(key)
                if hit[0] == (st.st_mtime_ns, st.st_size, st.st_ino):
                    return
            except OSError:
                pass
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Indented JSON goes through Python's slow pure-Python encoder: the big files a hub rewrites on every request
        # (the lease table, the run's state, the roster) are written compactly, which uses the C one.
        big = len(snap) > 32_768
        data = ((json.dumps(obj, ensure_ascii=False) if big else json.dumps(obj, indent=1, ensure_ascii=False))
                + "\n").encode()
        tmp = _tmp_name(path)
        try:
            fresh(tmp, data, mode if mode is not None else mode_of(path))
            st = os.lstat(tmp)              # the inode and times survive the rename: this is the file's key
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
        with _CACHE:
            _remember(_FILES, key, ((st.st_mtime_ns, st.st_size, st.st_ino), snap))

    @staticmethod
    def write_text(path, text, mode: int | None = None):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_name(path)
        try:
            fresh(tmp, text.encode(), mode if mode is not None else mode_of(path))
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    @staticmethod
    def append_jsonl(path, obj):
        """Add one line. One write of the whole line to a file opened for appending: two writers at once each add
        a whole line, never parts of each other's. A link at the path is not followed."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

    @staticmethod
    def read_jsonl(path) -> list:
        """Every line of a JSONL file, parsed; a line that is not JSON is skipped. The file only ever grows, so
        what was parsed before is kept and only the lines added since are read: a hub reads the same logs on
        every step. The caller gets its own copy and may change it."""
        key = str(path)
        try:
            f = open(key, "rb")
        except OSError:
            return []
        with f:
            st = os.fstat(f.fileno())
            with _CACHE:
                hit = _LINES.get(key)
            if hit and hit[0] == st.st_ino and hit[1] == st.st_size:
                return pickle.loads(hit[3])
            start, out = 0, []
            if hit and hit[0] == st.st_ino and hit[1] < st.st_size:
                start, out = hit[1], list(hit[2])
            f.seek(start)
            data = f.read()
        end = data.rfind(b"\n") + 1        # a line still being written (no newline yet) waits for the next read
        for line in data[:end].splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        snap = pickle.dumps(out, pickle.HIGHEST_PROTOCOL)
        if end or start == 0:
            with _CACHE:
                _remember(_LINES, key, (st.st_ino, start + end, out, snap))
        tail = data[end:]
        if tail.strip():                    # the last line without a newline is still read, just not cached
            with contextlib.suppress(ValueError):
                return pickle.loads(snap) + [json.loads(tail)]
        return pickle.loads(snap)

    # ---- state -------------------------------------------------------------
    def tasks(self) -> dict:
        """The one lease table of the workspace: every task that is or was up for an agent, whichever workflow
        issued it. It is stored with the board; a round's state reads and writes the same table."""
        return (self.read_json(self.p("board", "state.json")) or {}).get("tasks", {})

    def state(self) -> dict:
        st = self.read_json(self.p("state.json"))
        if st is None:
            raise HamError("state.json is missing or corrupt; restore it from git")
        st["tasks"] = self.tasks()
        return st

    def save_state(self, st):
        self.write_json(self.p("state.json"), {k: v for k, v in st.items() if k != "tasks"})
        if "tasks" in st:
            held = self.read_json(self.p("board", "state.json")) or {"version": 1, "items": {}, "blocked": ""}
            held["tasks"] = st["tasks"]
            self.write_json(self.p("board", "state.json"), held)

    def event(self, kind, **kw):
        self.append_jsonl(self.p("events.jsonl"), {"t": int(time.time()), "event": kind, **kw})

    # ---- shared stores -----------------------------------------------------
    def directions(self) -> dict:
        return self.read_json(self.p("directions.json"), {})

    def record(self) -> list:
        """Attempts, one per (round, slot); a later line for the same key replaces an earlier one. A damaged line
        that is JSON but no attempt is skipped."""
        seen = {}
        for e in self.read_jsonl(self.p("record.jsonl")):
            if isinstance(e, dict):
                seen[(e.get("round"), e.get("slot"))] = e
        return list(seen.values())

    def ledger(self) -> list:
        seen = {}
        for e in self.read_jsonl(self.p("ledger.jsonl")):
            seen[e.get("id")] = e
        return list(seen.values())

    def literature(self) -> list:
        return self.read_json(self.p("literature", "index.json"), [])

    def standing(self, role) -> str:
        try:
            text = self.p("standing", f"{role}.md").read_text().strip()
        except OSError:
            text = ""
        return text or "(none yet)"

    # ---- protected files ---------------------------------------------------
    def protected_files(self) -> list[Path]:
        """Every file eval.protected covers, links included (a link is a file someone could swap in)."""
        files = {f for f in (self.dir / "config.toml", self.dir / "problem.md") if f.exists() or f.is_symlink()}
        for pat in self.cfg["eval"]["protected"]:
            for m in glob.glob(str(self.root / norm_pattern(pat)), recursive=True, include_hidden=True):
                if os.path.islink(m) or os.path.isfile(m):
                    files.add(Path(m))
        return sorted(files)

    def protected(self, rel) -> bool:
        """Is this repo-relative path covered by eval.protected? The same reading of a pattern as freezing uses:
        `*` and `?` stay inside one path component, `**` spans any number of them."""
        return globbed(self.cfg["eval"]["protected"], rel)

    def freeze(self) -> dict:
        frozen = {}
        for f in self.protected_files():
            frozen[str(f.relative_to(self.root))] = fingerprint(f)
        self.write_json(self.p("frozen.json"), frozen)
        return frozen

    def tampered(self) -> list[str]:
        """Protected paths that differ from the frozen baseline (changed, added or removed)."""
        frozen = self.read_json(self.p("frozen.json"), {})
        now = {str(f.relative_to(self.root)): f for f in self.protected_files()}
        bad = [f"{rel} (removed)" for rel in frozen if rel not in now]
        for rel, f in now.items():
            if rel not in frozen:
                bad.append(f"{rel} (added)")
                continue
            if fingerprint(f)["sha"] != frozen[rel].get("sha"):
                bad.append(f"{rel} (changed)")
        return bad
