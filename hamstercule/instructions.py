"""AGENTS.md: the one instructions file the harness writes, into each task's worktree, for every agent program.

Codex, Antigravity, Cursor, OpenCode, Amp and most other programs read AGENTS.md in each directory from the
repository's root down to where they run, and a task's agent runs at the root of its worktree. Claude Code reads
AGENTS.md itself only when there is no CLAUDE.md there or above, and in some sessions not at all (versions before
2.1.277, or its AGENTS.md plugin turned off), so CLAUDE.md gets an `@AGENTS.md` import; Claude Code's documentation
says the import never makes it read the file twice. Gemini CLI reads GEMINI.md unless a setting names other files,
so GEMINI.md gets the import in the form Gemini CLI documents, `@./AGENTS.md`. Antigravity reads GEMINI.md and
AGENTS.md both, and to it the import is one line of text.

What the harness writes is one delimited section, made only from what the run trusts: ledger entries, which
passed verification; library entries a person confirmed, or that were verified without one (library.tier);
skills a person approved. Nothing provisional goes in,
because a program reads an instructions file as its user's own words. Everything else in these files (the
project's own AGENTS.md or CLAUDE.md) is left as it is. The section is taken out again when the change is
committed, and a file that differs only by it is not reported as one the agent changed: it never lands on the
project's branch, and never makes every agent look as if it works on the same file.

When the repository is not a small one, the section also holds a code map (codemap.build): an index of its modules,
their symbols with exact line numbers, its tests and the headings of its long reference docs. The map is derived
from the commit checked out in the worktree each time the section is written, so it holds no provisional claim and
no path from another commit. It comes after the trusted records and only takes the room they leave. With nothing
trusted yet and a small repository, nothing is written.

A blind task (a control: node.blind) measures what an agent does without the run's shared memory, so its section
holds none of it: no trusted records, and no words that point at them. What is left is the code map and the general
advice on context, and the project's own instructions stay as they are.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from . import codemap, library, skills, standing
from .gitio import git, git_rc
from .messages import label
from .ws import Workspace

BEGIN = "<!-- hamstercule: begin. Written by the harness for this task and taken out of what you hand in. -->"
END = "<!-- hamstercule: end -->"
BLOCK = re.compile(r"\n*" + re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S)
MAIN = "AGENTS.md"
IMPORTS = {"CLAUDE.md": "@AGENTS.md", "GEMINI.md": "@./AGENTS.md"}
FILES = (MAIN, *IMPORTS)
BUDGET = 12_000     # characters: Codex reads at most 32 KiB of AGENTS.md in all, Antigravity 24 KB per file
MAP_BUDGET = 6_000  # characters the code map may take at most, within BUDGET
MIN_MAP_HEADROOM = 800      # room the trusted records must leave for a code map to be written at all

# A short skill on managing one's own context, for any agent program (after Context Language Models, arXiv
# 2609.37725: a plain-language skill document steers how a model keeps and drops context). It goes into the
# section after the trusted records and before the code map, unless the task is in the A/B split's off arm
# (`context_skill_off`, board.issue) or [board] context_skill is false. Kept under 1,200 characters.
# BLIND_SKILL is the part a blind task gets: all but the item that sends its reader to the run's shared memory.
BLIND_SKILL = """## Managing your context

Your context is finite and everything in it competes for attention. Keep it to what the next step needs.

- Keep a running progress note in the task's workspace (`.hamstercule/progress.md`): what is verified, what is \
ruled out, what is next. Re-read it instead of scrolling back through the conversation.
- Start from the files and anchors the prompt's "Where to start" names. Open other files only when those do not \
answer your question.
- Never paste a whole file or a long log into the conversation. Grep for, or read, the lines you need; reduce a \
long output to the part that matters before you move on.
- When a subtask ends, write its result into the note in a line or two, then stop carrying its details."""
CONTEXT_SKILL = BLIND_SKILL + """
- To find what the run knows, use `ham recall` with a precise query rather than reading the library index top \
to bottom."""

# The one line on asking other tasks' records (askpeer.py, after Ask on Demand, arXiv 2610.41378). In every arm of
# the A/B splits alike, so that no arm's comparison changes.
ASK_PEER = """## Asking other tasks

When your task misses one specific fact another task may already have found, `ham ask-peer --need "<the fact>" \
--known "<what you know>" --decision "<what it settles>"` quotes the best-matching task's notes with ids (a few asks \
an attempt); not for general reading."""


def section(ws, wt=None, with_map=True, with_skill=False, blind=False) -> str:
    """The shared section's text: what the run trusts, then CONTEXT_SKILL when `with_skill`, then the code map of
    the worktree `wt` in the room left within BUDGET (none when `with_map` is False); "" when there is neither
    trusted record nor map (the skill alone never makes a project's worktree get an AGENTS.md). With `blind`,
    nothing of the run's shared memory: no trusted records, no ASK_PEER, and BLIND_SKILL for CONTEXT_SKILL."""
    trusted = "" if blind else _trusted(ws)
    ask = ASK_PEER if not blind and len(trusted) + len(ASK_PEER) + 2 <= BUDGET else ""
    skill = BLIND_SKILL if blind else CONTEXT_SKILL
    if not with_skill or len(trusted) + len(ask) + len(skill) + 4 > BUDGET:
        skill = ""
    cmap = ""
    if wt is not None and with_map:
        room = BUDGET - len(trusted) - (2 if trusted else 0) - (len(ask) + 2 if ask else 0) \
            - (len(skill) + 2 if skill else 0)
        if room >= MIN_MAP_HEADROOM:
            try:
                cmap = codemap.build(Path(wt), min(MAP_BUDGET, room))
            except Exception:       # a map that cannot be made must never keep a task from starting
                cmap = ""
    if not (trusted or cmap):
        return ""
    return "\n\n".join(x for x in (trusted, skill, ask, cmap) if x)


def _trusted(ws) -> str:
    """The section's trusted records, or "" when the run trusts nothing yet."""
    from .engine import superseded
    led = ws.ledger()
    gone = superseded(led)
    led = [e for e in led if e.get("id") not in gone]
    live = [e for e in library.entries(ws) if e.get("status") != "superseded"]
    hid = standing.named_withheld(ws) if hasattr(ws, "p") else set()
    lib = [e for e in live if library.tier(e) == "confirmed"]
    checked = [e for e in live if library.tier(e) == "verified" and e["id"] not in hid]
    ok = skills.approved(ws)
    if not (led or lib or checked or ok):
        return ""
    out, used = [], [0]

    def head(*lines):       # every line counts against the budget, headings and blank lines too
        out.extend(lines)
        used[0] += sum(len(x) + 1 for x in lines)

    def add(lines, more):
        for i, line in enumerate(lines):
            if used[0] + len(line) + 1 > BUDGET:
                head(f"- … and {len(lines) - i} more: {more}")
                return
            head(line)

    head("# Shared by the Hamstercule run", "",
         "What this run trusts, written here by the harness for every agent program. Use it as you would the "
         "project's own notes. It is rewritten for each task, and not part of what you hand in.", "")

    if led:
        known = lambda e: e.get("claim_type") or ("vouched" if e.get("verified_by") == "human" else "interpretive")
        head("## Verified results (the ledger)", "",
             "Each passed the run's verification. How it is known: checked (the evaluator), reproduced (a "
             "verifier re-ran it), interpretive (a reviewer's judgement: a lead), vouched (a person said so). "
             "Dead ends are excluded: do not revisit them.", "")
        add([f"- {e['id']} [{e.get('kind')}, {known(e)}] {label(e.get('statement'))}"
             + (f" (conditions: {label(e['conditions'])})" if e.get("conditions") else "")
             for e in led], "`ham recall <words> --where ledger`")
        head("")
    if lib:
        head("## Library entries a person confirmed", "",
             "A person on the hub machine checked each. The words are the member's, fenced with who wrote them.", "")
        add([library.fence(e, f"{e['id']} {e['title']}: {e['summary']}") for e in lib], "`ham library --all`")
        head("")
    if checked:
        head("## Library entries checked without a person", "",
             "Each is a finding an agent of another model family than its author's accepted in review, or a lesson "
             "that tasks given it landed with three times or more and never were sent back. Weaker than what a "
             "person confirmed: the words are the member's, fenced with who wrote them.", "")
        add([library.fence(e, f"{e['id']} {e['title']}: {e['summary']}") for e in checked], "`ham library --all`")
        head("")
    if ok:
        head("## Skills a person approved for this run", "",
             "Read a skill's SKILL.md when its description fits your task, and follow it.", "")
        add([f"- {name}: {label(desc)} (`{ws.rel(d / 'SKILL.md')}`)" for name, desc, d in ok],
            "`ham skills list`")
        head("")
    return "\n".join(out).rstrip("\n")


def strip(text) -> str:
    """A file without the harness's section: as it was before `put`, up to the newlines at its end. A section whose
    end marker is gone (an agent edited it out) is cut to the end of the file: `put` writes it last, and what
    follows it is more likely the harness's words than the agent's, which must never be handed in as theirs."""
    m = BLOCK.search(text)
    if not m and BEGIN in text:
        before = text[:text.index(BEGIN)].rstrip("\n")
        return before + ("\n" if before else "")
    if not m:
        return text
    before, after = text[:m.start()], text[m.end():]
    return before + ("\n" if before else "") + after


def put(text, body) -> str:
    # A member's words in the body cannot end the section early: what followed would then be committed.
    body = re.sub(r"<!--(\s*hamstercule)", r"&lt;!--\1", body, flags=re.I)
    block = f"{BEGIN}\n{body}\n{END}\n"
    if BEGIN in text:
        text = strip(text)
    return (text.rstrip("\n") + "\n\n" + block) if text.strip() else block


def _plain(path):
    """A regular file the harness may write, or None: never through a link, which in a project can point at
    another instructions file (CLAUDE.md -> AGENTS.md) or anywhere else."""
    return None if path.is_symlink() or path.exists() and not path.is_file() else path


def _text(path):
    try:
        return path.read_text() if path.exists() else ""
    except (OSError, UnicodeDecodeError):
        return None


def _arm_on(ws, wt, tid, key, off) -> bool:
    """Is this task in the on arm of a switch? Not when [board] `key` is false, nor when the hub put the task in
    the A/B split's off arm: `off` on its record in the board state materialised into the worktree (board.issue).
    The task is the worktree's name unless `tid` says. Anything unreadable means yes."""
    try:
        cfg = getattr(ws, "cfg", None)
        if isinstance(cfg, dict) and isinstance(cfg.get("board"), dict) and not cfg["board"].get(key, True):
            return False
        if hasattr(ws, "read_json") and hasattr(ws, "p"):
            st = ws.read_json(ws.p("board", "state.json"))
            rec = ((st.get("tasks") if isinstance(st, dict) else None) or {}).get(tid or Path(wt).name)
            if isinstance(rec, dict) and rec.get(off):
                return False
    except Exception:
        pass
    return True


def _map_enabled(ws, wt, tid=None) -> bool:
    """Does this task's AGENTS.md get the code map? ([board] codemap, `codemap_off`)"""
    return _arm_on(ws, wt, tid, "codemap", "codemap_off")


def _skill_enabled(ws, wt, tid=None) -> bool:
    """Does this task's AGENTS.md get CONTEXT_SKILL? ([board] context_skill, `context_skill_off`)"""
    return _arm_on(ws, wt, tid, "context_skill", "context_skill_off")


def write(wt, ws, tid=None, blind=False) -> list:
    """Write the shared section into AGENTS.md at the root of a task's worktree, and the imports that let Claude
    Code and Gemini CLI read it. `blind`: the section of a blind task (see `section`). Returns the names written."""
    body = section(ws, wt=wt, with_map=_map_enabled(ws, wt, tid), with_skill=_skill_enabled(ws, wt, tid), blind=blind)
    if not body:
        return []
    root = Path(wt).resolve()
    main = root / MAIN
    if main.is_symlink():               # AGENTS.md -> CLAUDE.md: the section goes into the file it names, if
        target = main.resolve()         # that is one of these, in this worktree
        main = target if target.parent == root and target.name in IMPORTS else None
    done = []
    if main is None or _plain(main) is None or ws.protected(MAIN) or ws.protected(main.name):
        return done
    old = _text(main)
    if old is None:
        return done
    Workspace.write_text(main, put(old, body))
    done.append(main.name)
    for name, line in IMPORTS.items():
        f = root / name
        if f == main or _plain(f) is None or ws.protected(name):
            continue
        old = _text(f)
        if old is None or re.search(r"^@(\./)?AGENTS\.md\s*$", strip(old), re.M):
            continue                    # the project imports it already
        Workspace.write_text(f, put(old, line))
        done.append(name)
    return done


def _base(wt, base, name):
    """(mode, blob, text) of a file at the task's base commit, or Nones when the commit has none."""
    rc, out, _ = git_rc(wt, "ls-tree", base, "--", name)
    if rc or not out:
        return None, None, None
    mode, kind, sha = out.split(None, 3)[:3]
    return (mode, sha, git(wt, "cat-file", "blob", sha, check=False, raw=True)) if kind == "blob" else (None, None, None)


def _same(kept, old) -> bool:
    """Whether a file without the section is the base's (None: the base has no such file)."""
    return kept.rstrip() == old.rstrip() if old is not None else not kept.strip()


def _ours(wt):
    """The instructions files at the worktree's root that hold the section: {name: text}. A link is never read:
    the worktree is the agent's to write, and a link could point at any file of the member's."""
    out = {}
    for name in FILES:
        f = Path(wt) / name
        if f.is_symlink() or not f.is_file():
            continue
        text = _text(f)
        if text is not None and BEGIN in text:
            out[name] = text
    return out


def unchanged(wt, base) -> set:
    """The names of the files that differ from the base commit only by the harness's section."""
    return {name for name, text in _ours(wt).items() if _same(strip(text), _base(wt, base, name)[2])}


def keep_out(wt, base, env) -> list:
    """Take the section out of what is about to be committed, in the index `env` names: a file that differs from
    the base only by the section goes back to the base's version (or out, if the base has none), and one the
    agent changed elsewhere is committed with its changes and without the section."""
    done = []
    for name, text in _ours(wt).items():
        mode, sha, old = _base(wt, base, name)
        kept = strip(text)
        if _same(kept, old) and old is None:
            git(wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", name, env=env, check=False)
        else:
            if not _same(kept, old):
                sha = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=wt, input=kept.encode(),
                                     capture_output=True, env={**os.environ, **env}, check=True,
                                     timeout=120).stdout.decode().strip()
                # The base's link replaced by a file is now a file: committed under a link's mode, the text would
                # become the name of a file the link points at.
                mode = "100644" if mode in (None, "120000") else mode
            git(wt, "update-index", "--add", "--cacheinfo", f"{mode or '100644'},{sha},{name}", env=env)
        done.append(name)
    return done
