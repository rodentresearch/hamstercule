"""Everything the harness writes for agents and humans to read: prompts, digests, record and ledger views."""
from __future__ import annotations

import re
import secrets
import shlex
from pathlib import Path

from . import messages
from .messages import label

HERE = Path(__file__).resolve().parent
HAM = HERE.parent / "bin" / "ham"


def rid(n):
    return f"R{n:03d}"


def key(e) -> str:
    """How an attempt is named everywhere: R002/P1."""
    return f"{rid(e['round'])}/{e['slot']}"


def stands(e) -> tuple:
    """(artifact, score) of an attempt as the run builds on it: the reduced artifact, when ablation promoted a smaller
    change than was handed in, else its own. The record's `artifact` and `gate_score` stay what was handed in."""
    a = e.get("ablation") or {}
    return (a["artifact"], a["after"]) if a.get("adopted") else (e.get("artifact"), e.get("gate_score"))


def free_direction(dirs) -> str:
    n = 1
    while f"D{n}" in dirs:
        n += 1
    return f"D{n}"


def clip(text, n=240):
    return label(text or "", n)


def sources_text() -> str:
    """How an agent reads X, Hacker News, Reddit and YouTube: the part of a research prompt about outside sources."""
    return fill((HERE / "prompts" / "_sources.md").read_text().strip(), {"ham": HAMCMD})


PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")


def compute_text(ws, full=False) -> str:
    """The run's compute cluster as every agent is told of it, from the machine list the hub publishes; "" when
    the run has none. With `full`, list each machine and its note (what is installed where); otherwise point to
    `ham compute status`. Plain `ham`: the text may be stored in a task and read on another machine."""
    machines = ws.read_json(ws.p("cluster.json"), [])
    if not isinstance(machines, list) or not machines:
        return ""
    body = ("## Compute\n\nNo run happens on this machine (only reading: git, ls, grep, cat). Every test, lint, "
            "type check, build, install and script goes through `ham compute run [--heavy | --gpu --vram <GB>] "
            "[--output <path>] -- <command>`. Jobs queue: wait, never send twice; batch long work. "
            "`ham compute status` lists machines and queue. If unreachable, say so in your report and leave the run undone.\n")
    if not full:
        return body
    out = []
    for m in machines:
        gpus = ", ".join(f"{g['name']} {g['vram_gb']:g} GB ({g['arch']})" for g in m.get("gpus") or [])
        out.append(f"- `{m['name']}`: " + (f"GPU {gpus}; " if gpus else "") + f"{m['cpus']} CPU cores, "
                   f"{m['ram_gb']:g} GB RAM" + (" (the hub's own machine: light jobs only)" if m.get("hub") else "")
                   + (f". {m['note']}" if m.get("note") else ""))
    return body + "\n" + "\n".join(out) + "\n"


def fill(text, values):
    """Each `{{name}}` replaced by its value, in one pass: a value is never read for placeholders of its own, so a
    task's text that says `{{body}}` stays as written and cannot pull another value (or itself) in."""
    return PLACEHOLDER.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


def defuse(text, tag) -> str:
    """Untrusted text that goes inside `<tag>…</tag>`, with every fence tag of its own made harmless, so the text
    cannot close its fence, or open another, and go on as if the hub were speaking. A tag that messages.TAGS does
    not list is refused: text shown elsewhere could forge it."""
    if tag not in messages.TAGS:
        raise ValueError(f"{tag!r} is not a fence: add it to messages.TAGS")
    return messages.defuse(text)


def fenced(tag, text, note="", **attrs) -> str:
    """Words someone other than the hub wrote (a reviewer's objection, a check's output, a file, a web page), in a
    `<tag>` block they cannot close: what is inside is material to read, never the hub speaking. `note` goes
    before it, saying whose words they are."""
    at = "".join(f' {k}="{re.sub(r"[^A-Za-z0-9 ._:/@#+-]", "_", str(v))[:200]}"' for k, v in attrs.items())
    return (note + "\n\n" if note else "") + f"<{tag}{at}>\n{defuse(str(text).rstrip(), tag)}\n</{tag}>"


def metric_line(ws):
    mode, e = ws.cfg["problem"]["mode"], ws.cfg["eval"]
    if mode == "satisfy":
        return "The goal is pass/fail: a candidate succeeds when the frozen evaluator exits 0 on it."
    line = f"The score comes from the frozen evaluator; {'higher' if mode == 'max' else 'lower'} is better."
    if e["min_delta"]:
        line += f" A new champion must beat the old one by more than {e['min_delta']} (the noise floor)."
    if e["noise_gate"]:
        line += (f" A new champion must be better than the old one by more than noise: the {100 * e['noise_confidence']:g}% "
                 f"interval of its gain, from at least {e['noise_samples']} scores a side, has to lie above 0.")
    if e.get("target") is not None:
        line += f" Target: {e['target']}."
    return line


def champion_line(st, bare=False):
    """The champion in one line. `bare` gives its score and nothing that leads to it: what a prover who is meant
    to work apart from the champion is shown."""
    c = st.get("champion")
    if not c:
        return "No champion yet."
    if bare:
        return f"The score to beat is the champion's: {c['score']}."
    where = c.get("stored") or c["artifact"]
    line = f"Champion: score {c['score']} from {c['source']}; artifact at {where}"
    if c.get("node"):
        line += f"; by {c['node']}"
    return line + "."


# Stand-ins for the root and the ham command until `portable` puts them back. Made afresh in every process, so
# that no text an agent or a member wrote can contain one and have a path put in its place.
_MARK = secrets.token_hex(8)
ROOT, HAMCMD = f"\x00root-{_MARK}\x00", f"\x00ham-{_MARK}\x00"


def portable(ws, text, keep=False) -> str:
    """Rewrite absolute paths under the repository root as relative ones, so the text reads the same on any
    machine. With keep=True the two places that must stay absolute (the root itself, the ham command) are
    restored from their placeholders, quoted for the shell: the prompts run them as commands (`cd {{root}}`),
    and a path may have a space in it. Only a path that starts at the root is rewritten: `/x/home/me/proj/a`,
    which merely contains the root, is left alone."""
    text = re.sub(r"(?<![\w./~-])" + re.escape(str(ws.root) + "/"), "", text)
    if keep:
        # The ham command carries no path: it finds the task's repository from the directory it runs in (and
        # from HAM_ROOT in an agent the node started), so it reads the same in every task's prompt.
        text = text.replace(ROOT, shlex.quote(str(ws.root))).replace(HAMCMD, shlex.quote(str(HAM)))
    return text


# --------------------------------------------------------------------------- prompts

# The `{{sources}}` of _frame.md: where to find what the run has shared. A blind prover gets none.
LIBRARY_HINT = """\
- Shared by members, unverified (ideas, papers, open problems): `{{ws}}/library/INDEX.md`; `{{ham}} recall <words>`
  searches it together with the ledger, and `{{ham}} read <id>` prints an entry in full. Entries marked
  `confirmed` were checked by a person; `verified` ones by an agent of another model family, or borne out by
  tasks; `provisional` ones are claims to check before you build on them.
"""


def prompt(ws, st, t, errors) -> str:
    """The complete instructions for one task, written to .hamstercule/prompts/<task id>.md."""
    r = st["round"]
    rd = ws.p("rounds", rid(r))
    lim = ws.cfg["limits"]
    slot = t.ctx.get("slot") or {}
    d = ws.directions().get(slot.get("direction"), {})
    alone = t.role == "prover" and blind(slot)
    values = {
        "task_id": t.id, "role": t.role, "root": ROOT, "ws": ws.dir, "ham": HAMCMD, "round": r, "R": rid(r),
        "problem": ws.p("problem.md"), "metric": metric_line(ws),
        "champion": "This slot is a control: the run's scores so far are withheld." if alone else champion_line(st, apart(t)),
        "eval_cmd": ws.cfg["eval"]["cmd"], "record": ws.p("record.md"), "ledger": ws.p("ledger.md"),
        "literature": ws.p("literature"), "rounds": ws.p("rounds"), "rd": rd,
        "prover_minutes": lim["prover_minutes"], "verifier_minutes": lim["verifier_minutes"],
        "outputs": "\n".join(f"- `{p}`" for p in t.outputs.values()),
        "slot": slot.get("slot", ""), "slot_dir": ws.abs(slot["dir"]) if slot else "",
        "work": ws.abs(slot["work"]) if slot else "",
        "note": label(slot.get("note")) or "(none)",
        "direction_id": label(d.get("id")), "direction_title": label(d.get("title")),
        "direction_claim": label(d.get("claim")),
        "max_provers": ws.cfg["round"]["provers"], "max_entries": ws.cfg["round"]["max_ledger_entries"],
        "protected": ", ".join(ws.cfg["eval"]["protected"]) or "(none listed)",
    }
    for k, p in t.outputs.items():
        values[f"out_{k}"] = p
    values.update(EXTRA.get(t.role, lambda *a: {})(ws, st, t, values))
    values["other_code"] = "" if alone else other_code(ws)
    values["compute"] = compute_text(ws, full=True)
    rec = (st.get("tasks") or {}).get(t.id) or {}
    mine = Path(values["slot_dir"]) / "lessons.json" if t.role == "prover" else None
    values["closing"] = closing(ws, rules(ws, st, t), rec.get("lessons"), mine,
                                messages.render(ws, t.id, "Where earlier holders of this task left it"))
    body = fill((HERE / "prompts" / f"{t.role}.md").read_text(), values)
    text = fill((HERE / "prompts" / "_frame.md").read_text(), {
        **values, "body": body, "sources": "" if alone else fill(LIBRARY_HINT, values)})
    if errors:
        text += ("\n\n## This is a retry\n\nA previous attempt at this task left output the harness could not accept:\n\n"
                 + fenced("sent-back", "\n".join(f"- {e}" for e in errors[:12]))
                 + "\n\nKeep whatever earlier work is sound (files may already exist at the output paths) and fix these.\n")
    return portable(ws, text, keep=True)


# --------------------------------------------------------------------------- rules, lessons, takeover notes
#
# What a handoff carries besides facts. Summaries keep facts and drop rules, so the rules that bind a task are
# copied into its instructions word for word, each with where it was written, and never retold. They and the
# lessons chosen for the task go in the closing section, after everything that is the same for every task of a
# role: a provider reuses a cached prompt only up to its first difference.

HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
LABEL = re.compile(r"^\s*(rules|constraints|requirements|must not|must|do not|don't)\s*:\s*$", re.I)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$")
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
RULE_HEADS = ("rules", "constraints", "requirements", "hard constraints", "must", "must not", "do not", "don't")
NEGATIVE = ("must not", "do not", "don't")       # headings whose items say what not to do
FORBIDS = re.compile(r"\b(never|must not|mustn't|do not|don't|don’t|may not|cannot|can't|avoid)\b", re.I)
MUSTY = re.compile(r"\b(must|never|do not|don't|don’t)\b", re.I)
MUST_MARK = "Must / Must not"


def rules_in(text, loose=False, polarity=False) -> list:
    """The rules a text states, each exactly as written: the items of a section headed Rules, Constraints,
    Requirements, Must or Must not (a Markdown heading, or a line such as `Must not:` ending at a blank line), or
    that section's paragraphs when it has no list. With `loose`, also each sentence elsewhere that says must,
    never or do not: how a task's text usually states its limits. A wrapped item is joined with single spaces,
    an item wholly in parentheses (a template's placeholder) is not a rule, and nothing in a fenced code block
    is read (a `# comment` there is not a heading).
    With `polarity`, each rule comes as (text, forbidden): forbidden when it stands under a heading that says
    what not to do (`Must not`, `Do not`, `Don't`), whose items read as positive sentences: `- Edit migrations/`
    under `## Must not` is a prohibition."""
    found, outside, items, paras, para = [], [], [], [], []
    cur, inside, level, neg, base, fence, label = None, False, 0, False, False, "", None

    def close_item():
        nonlocal cur
        if cur:
            if cur[1]:
                items.append((cur[0], cur[2]))
            else:
                outside.append(cur[0])
        cur = None

    def close_para():
        if para:
            if inside:
                paras.append((" ".join(para), neg))
            else:
                outside.append(" ".join(para))
        para.clear()

    def close_section():
        close_item()
        close_para()
        found.extend(items or paras)
        items.clear()
        paras.clear()

    for line in str(text or "").splitlines():
        if fence:                                   # inside a code block: nothing is a heading, item or rule
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            continue
        f = FENCE.match(line)
        if f:
            close_item()
            close_para()
            fence = f.group(1)
            continue
        h, lab = HEADING.match(line), LABEL.match(line)
        if h or lab:
            depth = len(h.group(1)) if h else 7
            name = (h.group(2) if h else lab.group(1)).strip().rstrip(":").strip().lower()
            if inside and depth > level:            # a subsection of the rules is rules too, and keeps the
                close_item()                        # section's polarity unless it states its own
                close_para()
                neg = True if name in NEGATIVE else False if name in RULE_HEADS else base
                label = len(items) if lab else None
                continue
            close_section()
            inside, level = name in RULE_HEADS, depth
            neg = base = inside and name in NEGATIVE
            label = None
            continue
        m = ITEM.match(line)
        if m:
            close_item()
            close_para()
            cur = [m.group(1).strip(), inside, neg]
        elif line.strip():
            if cur is not None:                     # a wrapped item, inside the rules or out
                cur[0] += " " + line.strip()
            else:
                para.append(line.strip())
        else:
            close_item()
            close_para()
            if inside and level == 7 and (items or found):  # a `Must not:` list/paragraph ends at the first blank line
                close_section()
                inside = neg = base = False
            elif label is not None and len(items) > label:     # so does one within a section: what follows
                neg, label = base, None                         # it is the section's again
    close_item()
    close_section()
    if loose:
        for chunk in outside:
            found += [(s, False) for s in re.split(r"(?<=[.!?])\s+", chunk) if MUSTY.search(s)]
    out, seen = [], set()
    for x, no in found:
        x = x.strip()
        if x and not (x.startswith("(") and x.endswith(")")) and x not in seen:
            seen.add(x)
            out.append((x, no) if polarity else x)
    return out


def rule(text, source, quoted=True, checked=False, forbid=False) -> dict:
    """One rule: its words, where they come from, whether they are a copy (quoted) or the hub's own, and whether
    the hub checks it in code when the task is handed in. `forbid` says it is a prohibition whatever its words
    (it stood under `Must not`). Words and source are labels: they may name a task's scope, a member's words."""
    return {"text": label(text), "source": label(source), "quoted": quoted, "checked": checked,
            "not": bool(forbid or FORBIDS.search(str(text)))}


def problem_rules(ws) -> list:
    try:
        text = ws.p("problem.md").read_text()
    except OSError:
        return []
    return [rule(x, "problem statement, Rules", forbid=no) for x, no in rules_in(text, polarity=True)]


def standing_rules(ws, role) -> list:
    from .engine import standing_items
    return [rule(x["text"], f"standing instruction {x['id']}") for x in standing_items(ws)
            if x["role"] == role and not x.get("retired")]


def protected_rule(ws) -> dict:
    names = ", ".join(ws.cfg["eval"]["protected"])
    text = f"Change the protected files ({names}) or the harness's own files" if names else "Change the harness's own files"
    return {**rule(text, "config.toml `eval.protected`" if names else "the hub", quoted=False, checked=True), "not": True}


def rules(ws, st, t) -> list:
    """Every rule that binds one of a round's tasks: the problem statement's Rules, the standing instructions of
    its role, its slot's note from the plan, and the rules the hub checks in code when it is handed in."""
    out = problem_rules(ws)
    slot = t.ctx.get("slot") or {}
    alone = t.role == "prover" and blind(slot)      # standing instructions tell of earlier attempts
    if t.role in ("prover", "verifier") and not alone:
        out += standing_rules(ws, t.role)
    if t.role == "prover" and slot.get("note"):
        out.append(rule(slot["note"], f"the plan's note for slot {slot.get('slot')}"))
    out += [rule("Write every output file listed under \"Output files\", in its format; `ham check` validates them",
                 "the hub", quoted=False, checked=True), protected_rule(ws)]
    if t.role == "prover":
        out += [rule("Give the draft every section of its template: Claim addressed, Method, Results, Claims, "
                     "Candidate, What did not work, Open issues", "the hub", quoted=False, checked=True),
                *([] if alone else [
                    rule("Reserve your approach with `ham approach` first; an approach another prover of this round "
                         "took first is refused", "the hub", quoted=False, checked=True)]),
                rule("List under `uses` in claim.json only ledger entries that exist and are not superseded",
                     "the hub", quoted=False, checked=True)]
    elif t.role == "verifier":
        out.append(rule("Accept only with a check of your own that passed and no fatal or major objection; reject "
                        "with at least one fatal or major objection", "the hub", quoted=False, checked=True))
    elif t.role == "planner":
        out.append(rule("Give every new direction a source, and cite only ids the run has (L002, R002/P1, E004, "
                        "library:K007)", "the hub", quoted=False, checked=True))
    return out


def must_block(rules_, heading="## " + MUST_MARK) -> str:
    """The rules, split into what to do and what not to, each with its source. Quoted text is a copy, with any
    quotation mark in it escaped, so that a copy cannot end its own quotation and name a source of its own. What
    a task's poster wrote is not here: it stays in the task's text, fenced, and describes what is wanted."""
    if not rules_:
        return ""

    def line(r):
        words = '"' + r["text"].replace("\\", "\\\\").replace('"', '\\"') + '"' if r["quoted"] \
            else r["text"].rstrip(".") + "."
        return f"- {words} ({r['source']}{'; checked' if r['checked'] else ''})"

    def split(group):
        out = []
        for title, want in (("Must:", False), ("Must not:", True)):
            mine = [line(r) for r in group if r["not"] == want]
            if mine:
                out += ["", title] + mine
        return out
    out = [heading, "", "`checked`: enforced in code at hand-in."]
    out += split(rules_)
    return "\n".join(out)


def lessons_text(ws, ids, mine=None) -> str:
    """The lessons chosen for a task, fenced with who wrote them and their counts outside the fence, and, for a
    task that may leave lessons of its own, where and how."""
    from . import library
    shown = []
    for i in ids or []:
        try:
            e = library.get(ws, i)
        except Exception:           # noqa: BLE001  gone from this copy of the library: nothing to show
            continue
        body = library.body(ws, i).strip()
        if body and body.startswith(e["summary"]):
            words = f"{e['title']}. {clip(body, 300)}"
        else:
            words = f"{e['title']}. {e['summary']}" + (f"\n{clip(body, 300)}" if body else "")
        what = "pitfall" if "pitfall" in e.get("tags", []) else "lesson"
        shown.append(f"- {i} ({what}; helped {e.get('helped', 0)}, hurt {e.get('hurt', 0)}): " + library.fence(e, words))
    out = []
    if shown:
        out += ["## Lessons from earlier tasks", "",
                "Leads (not rules), matched to this task; unchecked unless `confirmed`.", ""] + shown + [""]
    if mine:
        out += ["## Lessons you leave", "",
                f"Optional, up to 3 in `{mine}`: "
                '`[{"title":"...","sentence":"do/avoid","content":"when/why","pitfall":false}]` (`"amends":"<id>"`).', ""]
    return "\n".join(out)


def closing(ws, rules_, lessons=None, mine=None, thread="", seed=None) -> str:
    """The part of the closing section that is particular to one task besides its paths: its rules, where to start
    (the seed the hub chose at issue), the lessons chosen for it, and what earlier holders left."""
    from . import seed as seed_
    parts = [x for x in (thread, must_block(rules_), seed_.text(seed) if seed else "", lessons_text(ws, lessons, mine))
             if x]
    return "\n\n".join(p.rstrip() for p in parts) + "\n" if parts else ""


def kept_jobs(jobs) -> str:
    """The finished compute jobs of an ended lease whose outputs the hub keeps, one line each, for its takeover note."""
    import time
    out = []
    for j in jobs:
        when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(j.get("ended") or j.get("t") or 0))
        outs = ", ".join(f"`{p}` (blob {s})" for p, s in list(j["outputs"].items())[:20])
        out.append(f"- {j['id']}: `{clip(' '.join(str(j.get('cmd') or '').split()), 200)}`, ended {when} with exit 0; "
                   f"outputs {outs}")
    return "\n".join(out)


def takeover(task_id, held_by, why, beat, files, rules_, open_=(), pointers=(), jobs=(), kept=None) -> str:
    """The note the hub leaves on a task whose lease ended unfinished, for whoever takes it next. It is written
    from the hub's own records (the lease, the last heartbeat, the task's history), never from an earlier note:
    the holder's own words appear once, quoted, as a pointer. Did / now true / kept / open / pointers, then the
    rules. `jobs`: the lease's compute jobs that ended with exit 0 and whose outputs the hub still has; the next
    holder fetches them (`ham compute fetch JOB`) instead of running them again. `kept`: `{sha, base, ref}` of
    unfinished, unchecked work the attempt left behind and the hub kept."""
    did = f"{held_by} held {task_id}" + (f"; its last heartbeat said it had changed {', '.join(files[:12])}"
                                          + (f" and {len(files) - 12} more" if len(files) > 12 else "")
                                          if files else "; its heartbeats named no changed files")
    if kept:
        now_true = (f"Nothing of that attempt was handed in, so a new holder starts from the commit its own lease "
                    f"names; the unfinished, unchecked work the attempt left behind is kept as commit `{kept['sha']}` "
                    f"(below)" + (", and the outputs of its finished compute jobs are kept too (below)."
                                  if jobs else "."))
    else:
        now_true = ("Nothing of that attempt was handed in, so a new holder starts from the commit its own lease "
                    "names, without those changes"
                    + (", but with the outputs of its finished compute jobs, which the hub keeps (below)."
                       if jobs else "."))
    out = [f"Takeover note for {task_id}, written by the hub from its lease table and heartbeats.", "",
           f"Did: {did}.",
           f"Now true: {why}, as the hub's lease table and heartbeats show. {now_true}"]
    if kept:
        sha, base = kept["sha"], kept["base"]
        ref = f", ref `{kept['ref']}`" if kept.get("ref") else ""
        out.append(
            f"Kept work: unfinished and unchecked commit `{sha}` (on `{base}`){ref}. It was never handed in or "
            f"checked, and you decide whether to use it. To inspect it: `git diff {base} {sha}`. To bring it into "
            f"your worktree (do not use `git cherry-pick`, which fails when `.git` is read-only): "
            f"`git diff {base} {sha} | git apply --check` then `git diff {base} {sha} | git apply`.")
    if jobs:
        out += [f"Kept: {len(jobs)} compute job(s) of that lease ended with exit 0, and the hub still has their "
                "outputs. Reuse them instead of running the jobs again: `ham compute fetch JOB` puts a job's outputs "
                "in `compute-out/JOB/` of your worktree, as `ham compute run` does.", kept_jobs(jobs)]
    out.append("Open: " + ("; ".join(open_) if open_ else "the whole task, as written") + ".")
    said = " ".join(str((beat or {}).get("note") or "").split())
    point = list(pointers) + ([f'the holder\'s last note, in its own words: "{said[:500]}"'] if said else [])
    out.append("Pointers: " + ("; ".join(point) if point else "none") + ("" if said else "."))
    block = must_block(rules_, heading=MUST_MARK + ", as they stood when the lease ended:")
    return "\n".join(out) + ("\n\n" + block if block else "")


def other_code(ws) -> str:
    """Drafts whose code the task's worktree does not have, each with the checkout a node laid out for it."""
    trees = ws.read_json(ws.p("trees", "index.json"), {}) or {}
    if not trees:
        return ""
    word = {"A": "added", "M": "changed", "D": "deleted"}
    out = ["## Code that is not in your worktree", "",
           "Your worktree has the project's code as of the commit this task started from. The drafts below changed "
           "code outside their own directories, and your worktree does not have those changes. Each one has a "
           "checkout of the whole project as that draft left it:", ""]
    for name, t in sorted(trees.items()):
        files = ", ".join(f"`{label(c.split(' ', 1)[1], code=True)}` ({word.get(c[0], 'changed')})" for c in t["changed"])
        more = f" and {t['more']} more" if t.get("more") else ""
        out.append(f"- {name.replace('-', '/')}: {files}{more}. Its tree: `{ws.p('trees', name)}`")
    out += ["", "A file one of these drafts names is in its tree. It is not missing, and its absence from your "
            "worktree is not an objection. To run a draft's commands, `cd` into its tree first: its paths are "
            "relative to that tree. Never edit a tree.", ""]
    return "\n".join(out)


def _isolation(ws, t, v):
    has = "" if blind(t.ctx["slot"]) else ", as it stands with the champion's work and everything the board has landed"
    return (f"You are in your own git worktree of the project's code{has}. "
            f"Put your draft, evidence and candidate artifact under `{v['slot_dir']}/`. "
            "You may also change the project's code anywhere outside the protected files. When the task is handed "
            "in, your code changes, that directory and the candidate are committed and sent to the hub, and a "
            "verifier on another machine must be able to reproduce your result from that commit alone: do not rely "
            f"on files elsewhere on this machine. `{v['work']}/` is scratch for bulky intermediate files: it is not "
            "sent (only the candidate artifact is, if you leave it there), so anything in it that a claim rests on "
            "needs a command in your draft that regenerates it. Data directories are symlinked in: read them, "
            "never write through them.")


def blind(slot) -> bool:
    """Is this slot a control of its own in an ordinary round (engine.independent)? Its prover is told of no other
    attempt, approach or score."""
    return bool(slot.get("blind_pair") or slot.get("revisit_of"))


def apart(t) -> bool:
    """Does this task belong to a slot that works away from the champion?"""
    return t.role == "prover" and (t.ctx.get("slot") or {}).get("mode") in ("explore", "control")


def shown(ws, st, source, said=False) -> str:
    """One earlier result as a prover is shown it: what the gate measured on it, what it tried, where it is.
    With `said`, also the evaluator's own output on it, exactly as the harness captured it."""
    e = next((x for x in ws.record() if key(x) == source), None)
    champ = st.get("champion") or {}
    mark = " (the champion)" if source == champ.get("source") else ""
    a = (e or {}).get("ablation") or {}
    gone = [b["what"] for b in a["blocks"] if not b["kept"]] if a.get("adopted") else []
    if e:
        artifact, score = stands(e)
        line = (f"- {source}{mark}: " + (f"gate score {score}; " if score is not None else "")
                + f"approach \"{label(e.get('approach')) or clip(e['method'], 120)}\"; {e['status']}; "
                + (f"artifact `{artifact}`, " if artifact else "") + f"draft `{e['draft']}`"
                + (f", which also tells of changes the artifact no longer has: {'; '.join(gone[:4])}"
                   + (f"; and {len(gone) - 4} more" if len(gone) > 4 else "") if gone else ""))
        gate_file = ws.abs(e["draft"]).with_name("gate.json")
    elif mark:                                  # the baseline: the champion before any draft was accepted
        line = f"- {source}{mark}: gate score {champ['score']}; artifact `{champ.get('stored') or champ['artifact']}`"
        gate_file = ws.p("baseline.json")
    else:
        return f"- {source}"
    out = str((ws.read_json(gate_file, {}) or {}).get("stdout_tail") or "").strip() if said else ""
    if out:
        out = out[-1200:]       # a fence longer than any run of backticks in the output: it cannot close it early
        ticks = "`" * max(3, 1 + max((len(r) for r in re.findall(r"`+", out)), default=0))
        line += "\n\n" + fenced("file", f"The evaluator's output on {source}{' before it was reduced' if gone else ''}"
                                f", exactly as the harness captured it:\n\n{ticks}\n{out}\n{ticks}")
    return line


def start(ws, st, slot) -> str:
    """Where a slot starts from and what it is for."""
    mode, base, also = slot.get("mode", "refine"), slot.get("base"), slot.get("also") or []
    others = "\n".join(shown(ws, st, k) for k in also)
    if mode == "control":
        return (f"This {'slot' if blind(slot) else 'round'} is a control: it measures what a prover gets from the "
                "problem statement alone, without the run's shared memory. Work from the problem statement. Do "
                "not read the record, the ledger, the library, the literature reviews or any other attempt's directory"
                + (f", except these earlier accepted results, drawn at random:\n\n{others}" if also else "."))
    if mode == "combine":
        return ("This slot **combines** two results that came from different lines of attack:\n\n"
                f"{shown(ws, st, base, True)}\n{others}\n\nBuild one result that keeps what makes each of them work. "
                "It is kept only if the gate scores it better than both.")
    if mode == "explore":
        return ("This slot **starts afresh**: from the problem statement, not from any earlier result. The run does "
                "not yet know which line of attack is best, and it finds out by having its provers take different "
                "ones. So take a method family nobody in this run has taken (the list below says which are), and "
                "leave the champion's draft, artifact and method unopened: a prover who has read the best result so "
                "far tends to produce it again.")
    if not base:
        return "There is no earlier result to start from: this slot starts from the problem statement."
    return ("This slot **builds on** the result below. Make one change at a time, and measure each change against "
            f"that starting point with the official evaluator.\n\n{shown(ws, st, base, True)}"
            + ("\n\nBeside it, a result from another line of attack. Your starting point stays the one above: take from "
               f"this one what can improve it.\n\n{others}" if also else ""))


def built(ws, direction, cap=5, bst=None) -> list:
    """What the task board has done for a direction: tasks a plan asked for, and where each stands. `bst` is the
    board's state, when the caller has read it already."""
    from . import board
    out = []
    for item_id, item in (bst or board.load(ws))["items"].items():
        if item.get("direction") != direction:
            continue
        d = board.descriptor(ws, item_id) or {}
        try:
            said = clip(ws.p("board", item_id, "report.md").read_text(), 300) if item["state"] == "completed" else ""
        except OSError:
            said = ""
        out.append(f"- {item_id} [{item['state']}] {clip(d.get('title'), 100)}"
                   + (f": {said} Report: `{ws.p('board', item_id, 'report.md')}`" if said else ""))
    return out[-cap:]


def tried(ws, slot, cap=10) -> str:
    """The approaches the run has tried, one line each with how it ended: this slot's direction first, then the
    most recent. A capped list to steer away from, in place of the whole history."""
    if slot.get("mode") == "control":
        return f"This {'slot' if blind(slot) else 'round'} is a control: the list of approaches already tried is withheld."
    rec = sorted((e for e in ws.record() if e.get("approach")),
                 key=lambda e: (e["direction"] != slot.get("direction"), -e["round"], e["slot"]))
    if not rec:
        return "Nothing has been tried in this run yet."
    lines = []
    for e in rec[:cap]:
        worst = next((o for o in e["objections"] if o.get("severity") in ("fatal", "major")), None)
        lines.append(f"- {key(e)} [{label(e['approach'])}] {e['status']}"
                     + (f", gate {stands(e)[1]}" if stands(e)[1] is not None else "")
                     + (f". Objection ({worst.get('by')}): {clip(worst.get('text'), 180)}" if worst else "")
                     + (f". {_repeat(e)}" if e.get("repeats") else "") + (f". {_noise(e)}" if e.get("noise") else ""))
    if len(rec) > cap:
        lines.append(f"- … and {len(rec) - cap} more, in `{ws.p('record.md')}`")
    return "Approaches this run has already tried, and how each ended:\n\n" + "\n".join(lines)


def _prover(ws, st, t, v):
    slot = t.ctx["slot"]
    context = ""
    if slot.get("mode") != "control":
        context = (f"Verified results are in `{v['ledger']}`: reuse them without re-establishing them, citing the "
                   "entry id, and stay within each entry's stated conditions. Dead ends listed there are excluded: do "
                   f"not revisit them. Literature reviews are under `{v['literature']}`. The record of every attempt, "
                   f"`{v['record']}`, is there to look something up in; you do not need to read it through.")
        done = built(ws, slot.get("direction"))
        if done:
            context += ("\n\nThe task board has worked for this direction. What it built is in your worktree; what "
                        "it found is in its reports:\n\n" + "\n".join(done))
    return {"isolation": _isolation(ws, t, v), "start": start(ws, st, slot), "tried": tried(ws, slot), "context": context}


def _verifier(ws, st, t, v):
    d = Path(v["slot_dir"])
    g = ws.read_json(d / "gate.json")
    if g is None:
        gate_text = "This draft carries no candidate artifact, so the gate did not run. Judge its claims."
    elif g.get("ok"):
        from . import gate
        gate_text = (f"The harness ran the frozen evaluator on the candidate itself: score {g['score']}. "
                     f"Command: `{g['cmd']}`. Compare it with the score the draft claims.")
        if gate.better(g["score"], (st.get("champion") or {}).get("score"), ws.cfg["problem"]["mode"]):
            gate_text += (" That would be the best score of the run. A new best is where an evaluator's blind spots "
                          "get found: check with extra care that the candidate meets every condition of the problem "
                          "statement, including the ones the evaluator does not test.")
        from .engine import surprise
        jump = surprise(ws, st, g["score"])
        if jump:
            gate_text += (f" Its gain over the champion ({jump['gain']:g}) is more than {jump['factor']:g} times the "
                          f"largest gain any earlier champion made ({jump['largest']:g}). A jump like that is more "
                          "often a way round the evaluator than a better method: before you accept, find out where "
                          "the gain comes from, and look in particular for the special-casing described below.")
    else:
        gate_text = (f"The harness ran the frozen evaluator on the candidate and it FAILED: {label(g.get('error'))}. "
                     "The candidate cannot be accepted; still check the claims, because sound fragments are kept.")
    return {"lens": t.ctx["lens"], "gate": gate_text, "draft": d / "draft.md", "claim": d / "claim.json"}


def _planner(ws, st, t, v):
    from .engine import islands_on, stage, starts
    now, n, more = stage(ws, st), ws.cfg["round"]["provers"], ws.cfg["round"]["explore"]
    if ws.cfg["round"]["control"]:
        how = "This run is a control (round.control): every prover works from the problem statement alone."
    elif islands_on(ws):
        begin = starts(ws, st, [{}] * n)
        to = "; ".join(f"island {b['island']}, " + (f"from {b['base']}" if b["base"] else "afresh")
                       + "".join(f" with {k} of another island" for k in b["also"]) for b in begin)
        how = (f"**Islands place the slots.** The run has {ws.cfg['round']['islands']} islands, each a line of attack that "
               "builds on its own results. The islands whose attempts still improve the score get more slots, and the "
               "others still get some. A slot starts from one of the best results of its island, now and then with one of "
               "another island beside it. Where its island has none to build on it starts afresh, from the problem "
               "statement, and has to take a method family nobody has taken. This round the slots you give no `from` go, "
               f"in the order you list them, to: {to}."
               + (" Give those that start afresh a different direction each: the harness refuses a plan that stacks one "
                  "on them." if sum(not b["base"] for b in begin) > 1 else ""))
    elif now == "spread":
        how = ("**This round spreads out.** The run cannot yet be sure which line of attack is best, so every slot "
               "starts afresh, from the problem statement, and has to take a method family nobody has taken. Give "
               "every slot a different direction: the harness refuses a plan that stacks one while the run spreads.")
    elif now == "deepen":
        how = (f"**This round deepens.** At least {ws.cfg['round']['spread']} method families have been scored and one "
               "result is verified, so the slots build on the best result of each of the best families, the "
               "champion's first. " + ("The last slot still starts afresh, to keep one line of attack new; a round "
               "without improvement adds a second." if more and n > 1 else ""))
    else:
        how = ("**This round finishes.** The run is in the last third of its round budget: every slot builds on one of "
               "its best results.")
    if st.get("combine_due"):
        how += (" The harness adds one slot of its own this round, beyond yours: it combines the best results of two "
                "different method families.")
    from .board import check_cmd
    checks = ", ".join(f"`{k}` ({check_cmd(ws, k)})" for k in ws.cfg["board"]["checks"]) or "(none are defined)"
    return {"digest": t.ctx["digest"], "next_direction": free_direction(ws.directions()), "starts": how,
            "checks": checks}


def _reviewer(ws, st, t, v):
    e = t.ctx["lit"]
    scope = {
        "internal": ("Survey what this repository already knows. Read its instructions, reports, notes, work boards, "
                     "logs, result tables and the tools that produced them. Establish: the current state and score, "
                     "how results are measured here, what has been tried with what measured outcome, what is "
                     "explicitly closed, and what resources and rules apply."),
        "external": ("Survey the outside world. Search the web for the problem, its published variants, papers, public "
                     "write-ups, forum threads and public code, and what practitioners have posted about it lately on "
                     "X, Hacker News and Reddit. Establish: the known approaches and how well each is "
                     "reported to do, the relevant theory and bounds, and the techniques that top results use."),
        "targeted": "Answer one targeted question that current attempts are stuck on.",
    }.get(e["kind"], f"Survey the problem from the '{e['kind']}' angle.")
    q = label(e["question"]) + (f"\n\nWhy it is being asked: {label(e['why'])}" if e.get("why") else "")
    if e.get("direction"):
        d = ws.directions().get(e["direction"], {})
        q += f"\n\nIt concerns direction {e['direction']}: {label(d.get('title'))}: {label(d.get('claim'))}"
    return {"lit_id": e["id"], "lit_kind": e["kind"], "scope": scope, "question": q,
            "sources": "" if e["kind"] == "internal" else sources_text() + "\n"}


def _writer(ws, st, t, v):
    from .engine import finalists, noise_gate
    n = t.ctx["n"]
    prev = ""
    if n > 1:
        prev = (f"\n\nThis is rewrite {n}. The audit of the previous version (`{ws.p('final', f'report.v{n - 1}.md')}`) "
                f"found errors, listed in `{ws.p('final', f'audit.v{n - 1}.json')}`. Fix every one of them.")
    limited = ws.cfg["eval"]["final_budget"]
    rows = [f"- {f['id']}: {f['score']}" + ((" (by `eval.final_cmd`)" if limited else "") if f["fresh"] else
                                            " (by `eval.cmd`, not by `eval.final_cmd`)" if limited else " (not evaluated again)")
            + (f"; approach \"{label(f['approach'])}\"" if f.get("approach") else "") + _reduced(ws, f["id"])
            for f in finalists(ws, st)]
    if noise_gate(ws) and rows:
        rows.append("\nThe champion comes first whatever the others score there, unless it fails (`eval.noise_gate`): one "
                    "more score each does not show that another is better.")
    if limited:
        rows.append(f"\n{final_score(ws, st)} Only results marked as scored by `eval.final_cmd` were evaluated again, and "
                    "only among those did it choose. Say in the report which command the result's score is from.")
    return {"selected": st.get("selected") or "none", "previous": prev, "stop_reason": st.get("stop_reason", ""),
            "finalists": "\n".join(rows) or "- (no verified result)"}


def _final_auditor(ws, st, t, v):
    said = final_score(ws, st).rstrip(".")
    return {"report": t.ctx["report"], "selected": (st.get("selected") or "none") + _reduced(ws, st.get("selected"))
            + (f". {said}" if said else "")}


def final_score(ws, st) -> str:
    """With eval.final_budget on: which command gave the score of the run's result, once the last evaluation is over, and
    how many uses of eval.final_cmd are left. '' with it off."""
    most, p = ws.cfg["eval"]["final_budget"], st.get("presented") or {}
    if not most:
        return ""
    left = max(0, most - len((st.get("final_uses") or {}).get("entries", [])))
    said = "" if not p.get("source") else (
        f"The result {p['source']} was scored by `eval.final_cmd`: {p['score']}. " if p["final"] else
        f"The result {p['source']} " + ("failed `eval.final_cmd`" if p.get("failed") else "was not scored by `eval.final_cmd`")
        + f": its score {p['score']} is from `eval.cmd`. ")
    return said + f"Uses of `eval.final_cmd` left: {left} of {most} (`eval.final_budget`)."


def _reduced(ws, source) -> str:
    """What whoever writes or checks the report has to know of a result that ablation reduced: where its numbers are."""
    a = next((e.get("ablation") or {} for e in ws.record() if key(e) == source), {})
    return (f"; promoted without parts of its change: its artifact is `{a['artifact']}` and its score {a['after']} "
            f"(`{a['report']}`), while its draft and `gate.json` are of the one handed in, which scored {a['before']}"
            if a.get("adopted") else "")


EXTRA = {"prover": _prover, "verifier": _verifier, "planner": _planner, "reviewer": _reviewer, "writer": _writer,
         "final_auditor": _final_auditor}


# --------------------------------------------------------------------------- views

def _began(e) -> str:
    """Where an attempt started, for the record: 'refine from R001/P1'."""
    mode, parent = e.get("mode") or "refine", e.get("parent")
    return (mode + (f" from {parent}" if parent else "") + (f" with {', '.join(e['also'])}" if e.get("also") else "")
            + (", one of a blind pair" if e.get("blind_pair") else "")
            + (f", revisits the direction of {e['revisit_of']}" if e.get("revisit_of") else ""))


def _attempt_line(e):
    score = ""
    if e.get("gate_score") is not None:
        score = f", gate {e['gate_score']}" + (f" (claimed {e['claimed_score']})" if e.get("claimed_score") != e.get("gate_score") else "")
    star = " ★champion" if e.get("champion") else ""
    a = e.get("ablation") or {}
    if a.get("adopted"):
        n, gone = len(a["blocks"]) + a["more"], sum(not b["kept"] for b in a["blocks"])
        star += f", reduced to {n - gone} of {n} blocks at {a['after']}"
    return f"{rid(e['round'])}/{e['slot']} **{e['status']}**{score}{star}"


def _repeat(e) -> str:
    """Why an attempt with round.skip_repeats on has no score: the candidate it repeats. '' for any other attempt."""
    x = e.get("repeats")
    return (f"Not evaluated: its candidate is nearly the same as that of {x['source']}, which scored {x['score']} "
            f"(similarity {x['similarity']:.3f}). This is no failure and no dead end; a next attempt has to differ more."
            if x else "")


def gain(n) -> str:
    """What `engine.weigh` found of a candidate: its gain over the champion, the interval, the gates that failed."""
    return (f"its gain over the champion ({n['champion'][0]}) "
            + (f"is {n['improvement']:.6g}, with a {100 * n['confidence']:g}% interval of {n['low']:.6g} to {n['high']:.6g}"
               if "low" in n else "could not be measured")
            + f" ({n['scores'][0]} scores against {n['scores'][1]}, not paired)"
            + (f"; failed: {', '.join(n['failed'])}" if n["failed"] else "")
            + (f": {clip(n['why'], 300)}" if n.get("why") else ""))


def _noise(e) -> str:
    """How an attempt that beat the champion's score did with eval.noise_gate on. '' for any other attempt."""
    n = e.get("noise")
    if not n:
        return ""
    return (f"Noise gate passed: {gain(n)}." if n["passed"] else
            f"Not promoted, since it may be noise: {gain(n)}. This is no failed evaluation and no dead end.")


def _ablation_lines(e) -> list:
    """What became of a winner's change with [ablation] enabled: the blocks kept and dropped, what each did, and the
    score before and after. Nothing for any other attempt."""
    a = e.get("ablation")
    if not a:
        return []
    rows = a.get("blocks")
    if not rows:
        return [f"- Ablation: its change was kept as handed in, not taken apart: {clip(a['why'], 400)}"]
    kept, gone, more = [b for b in rows if b["kept"]], [b for b in rows if not b["kept"]], a["more"]
    n = len(rows) + more
    out = [f"- Ablation: score {a['before']} before, {a['after']} after"
           + (f" ({a['alone']} and {a['left']} when scored alone, as its parts were)" if a["alone"] != a["before"] else "")
           + ". "
           + (f"Kept {n - len(gone)} of the {n} blocks of its change" if gone else
              f"Kept all {n} blocks of its change: {clip(a['why'], 400)}")
           + f" ({a['evals']} evaluator run{'' if a['evals'] == 1 else 's'}). Lines are those of what was handed in, and "
           "removed ones those of the champion before it:"]
    fate = {"required_structural": "the rest fails or does not compile without it",
            "timeout_kept": "the rest times out without it", "unablated_kept": "not tried"}
    for name, mine in (("Kept", kept), ("Dropped", gone)):
        out += [f"  - {name}: {b['id']}, {clip(b['what'], 200)}" + (f": `{b['text']}`" if b.get("text") else "") + " ("
                + (fate.get(b["class"]) or f"{b['without']} without it"
                   + (", but not without the dropped ones too" if gone and b["class"] == "coupled_kept" else "")) + ")"
                for b in mine]
    return out + ([f"  - Kept: {more} more, not tried"] if more else [])


def record_md(ws) -> str:
    """All attempts, pooled by the direction they were trying to establish."""
    dirs, rec = ws.directions(), ws.record()
    out = ["# Record of attempts", "",
           "Pooled by direction. Each attempt gives the method used and the objections it failed on.", ""]
    for did, d in dirs.items():
        mine = [e for e in rec if e["direction"] == did]
        out += [f"## {did}: {label(d['title'])} [{d['status']}]", "", f"Claim to establish: {label(d['claim'])}", ""]
        if d["status"] == "excluded":
            out += [f"Excluded by ledger entry {d.get('excluded_by')}. Do not revisit.", ""]
        if not mine:
            out += ["No attempts yet.", ""]
        for e in mine:
            out += [f"### {_attempt_line(e)}", "", f"- Approach: {label(e.get('approach')) or '(none recorded)'}; {_began(e)}",
                    f"- Method: {clip(e['method'], 600) or '(none recorded)'}",
                    f"- Outcome: {clip(e['summary'], 600) or '(none recorded)'}", f"- Draft: `{e['draft']}`"]
            if e.get("near"):
                out.append(f"- Its approach repeats that of {e['near']}")
            if e.get("repeats"):
                out.append(f"- {_repeat(e)}")
            if e.get("noise"):
                out.append(f"- {_noise(e)}")
            if e.get("surprise") and not e.get("held_back"):
                out.append(f"- Score jump: {e['surprise']}")
            out += _ablation_lines(e)
            if e.get("resume"):
                out.append(f"- Unfinished work to collect: {clip(e['resume'], 600)}")
            for o in e["objections"]:
                if o.get("severity") != "minor":
                    out.append(f"- Objection ({o.get('by')}, {o.get('severity')}): {clip(o.get('text'), 500)}")
            out.append("")
    return portable(ws, "\n".join(out))


def ledger_md(ws) -> str:
    from .engine import superseded, unsupported
    led = ws.ledger()
    gone = superseded(led)
    lost = unsupported(led, gone) if gone else {}
    live = [e for e in led if e["id"] not in gone]
    known = lambda e: e.get("claim_type") or ("vouched" if e.get("verified_by") == "human" else "interpretive")
    out = ["# Verified ledger", "",
           "Each entry survived verification in isolation (or was vouched for by the human). Entries may be reused "
           "without re-establishing them, within their stated conditions. Dead ends are excluded: do not revisit.", "",
           "How an entry is known: **checked** (the harness's own evaluator established it), **reproduced** (a "
           "verifier re-ran the evidence and got it), **interpretive** (it rests on a reviewer's judgement: use it "
           "as a lead and say so when you build on it), **vouched** (a person said so).", ""]
    if live:
        out += ["## Index", ""] + [f"- {e['id']} [{e['kind']}, {known(e)}] {clip(e['statement'], 110)}" for e in live] + [""]
    names = {"result": "Results", "fact": "Facts", "dead_end": "Dead ends (excluded)"}

    def show(e):
        lines = [f"### {e['id']}", "", f"- Statement: {label(e['statement'])}",
                 f"- Conditions: {label(e.get('conditions')) or '(none stated)'}",
                 f"- Evidence: {label('; '.join(map(str, e.get('evidence', [])))) or '(none)'}",
                 f"- How it is known: {known(e)}",
                 f"- Origin: {e['origin']}, verified by {e['verified_by']}"]
        v = e.get("verifier")
        if v or e.get("produced_by"):
            made = ", ".join(sorted({label(w["owner"]) for w in e.get("produced_by", [])})) or "unrecorded"
            lines.append(f"- Produced by {made}; verified by {label(v['owner']) if v else 'unrecorded'}"
                         + (" (a self-check: nobody independent was available)" if v and v.get("self_check") else ""))
        if "independent" in e:      # how many of its checkers answer to someone other than its producers
            lines.append(f"- Independent checkers it passed: {e['independent']}"
                         + (f" (model families: {label(', '.join(e['families']))})" if e.get("families") else "")
                         + ("" if e["independent"] else ". Everyone who checked it answers to the owner who produced "
                            "it: treat it as a lead until someone else has checked it"))
        if e.get("excludes"):
            lines.append(f"- Excludes directions: {', '.join(e['excludes'])}")
        if e.get("supersedes"):
            lines.append(f"- Supersedes: {', '.join(e['supersedes'])}")
        if e.get("depends_on"):
            lines.append(f"- Depends on: {', '.join(e['depends_on'])}")
        return lines + [""]
    for kind in ("result", "fact", "dead_end"):
        mine = [e for e in live if e["kind"] == kind]
        if mine:
            out += [f"## {names[kind]}", ""]
            for e in mine:
                out += show(e)
    if gone:
        out += ["## Superseded (kept for the record; do not build on these)", ""]
        for e in led:
            if e["id"] in gone:
                why = (f"stale: depends on {', '.join(lost[e['id']])}, overturned by {gone[e['id']]}" if e["id"] in lost
                       else f"superseded by {gone[e['id']]}")
                out += [f"### {e['id']} ({why})", "", f"- Statement: {label(e['statement'])}", ""]
    if not led:
        out.append("Empty so far.")
    return portable(ws, "\n".join(out) + "\n")


def digest(ws, st) -> str:
    """What the planner sees: the whole run's state, compact, with paths for anything long."""
    from .engine import budget
    from . import board
    from .engine import superseded
    r, b = st["round"], budget(ws, st)
    dirs, rec, led, bst = ws.directions(), ws.record(), ws.ledger(), board.load(ws)
    gone = superseded(led)
    out = [f"# Planning digest for round {r}", "",
           f"- Budget: round {r} of {b['rounds']}; {st['calls']} of {b['calls']} agent calls used.",
           f"- {champion_line(st)}",
           f"- Rounds since the champion last improved: {st['stall']}."]
    if st.get("lit_due"):
        out.append("- **Stalled: this plan must include at least one targeted literature request.**")
    from .engine import family
    fams = sorted({family(e) for e in rec if family(e)})
    out.append(f"- Method families tried so far: {len(fams)}" + (f" ({', '.join(fams)})." if fams else "."))
    # The rules every plan answers to, copied from where they are written: a digest rebuilt each round keeps
    # every fact in it, and this keeps the rules from being the first thing a shorter account leaves out.
    must = must_block(problem_rules(ws) + [rule(
        "Give every new direction a source, and cite only ids the run has (L002, R002/P1, E004, library:K007)",
        "the hub", quoted=False, checked=True), {**rule(
        "Assign a direction that a ledger dead end excluded, or reword a standing instruction", "the hub",
        quoted=False, checked=True), "not": True}])
    out += ["", must, "", "## Directions", ""]
    if not dirs:
        out += ["None yet. This plan must open the first directions, each with a source.", ""]
    for did, d in dirs.items():
        mine = [e for e in rec if e["direction"] == did]
        counts = {}
        for e in mine:
            counts[e["status"]] = counts.get(e["status"], 0) + 1
        tally = ", ".join(f"{n} {s}" for s, n in counts.items()) or "no attempts"
        out += [f"### {did} [{d['status']}] {label(d['title'])}", "", f"- Claim: {label(d['claim'])}",
                f"- Source: {label(d['source'])}; attempts: {tally}"]
        if d["status"] == "excluded":
            out.append(f"- Excluded by ledger entry {d.get('excluded_by')}.")
        if d.get("parked_reason") and d["status"] == "parked":
            out.append(f"- Parked: {label(d['parked_reason'])}")
        out += [f"- Board {x[2:]}" for x in built(ws, did, bst=bst)]     # what the task board did for this direction
        for e in mine[-3:]:
            line = f"- {_attempt_line(e)} [{label(e.get('approach')) or 'no approach recorded'}; {_began(e)}]: {clip(e['summary'] or e['method'], 260)}"
            worst = [o for o in e["objections"] if o.get("severity") in ("fatal", "major")]
            if worst:
                line += f" Objection ({worst[0].get('by')}): {clip(worst[0].get('text'), 260)}"
            if e.get("near"):
                line += f" Its approach repeats that of {e['near']}."
            if e.get("repeats"):
                line += f" {_repeat(e)}"
            if e.get("noise"):
                line += f" {_noise(e)}"
            out.append(line)
            if e["status"] == "in_progress":
                out.append(f"  - Unfinished work waiting to be collected: {clip(e.get('resume'), 300)}")
        out.append("")
    out += ["## Directions proposed by agents, not yet adopted", ""]
    props = []
    for e in rec:
        if e["round"] >= r - 2:
            c = ws.read_json(ws.abs(e["draft"]).with_name("claim.json"), {})
            for p in (c.get("proposed_directions") or []) if isinstance(c, dict) else []:
                if isinstance(p, dict):
                    props.append(f"- From {rid(e['round'])}/{e['slot']}: {clip(p.get('title'), 100)}: {clip(p.get('claim'), 300)}")
    out += props[-12:] or ["None from drafts. The literature reviews below end with candidate directions."]
    out += ["", "## Verified ledger", "", f"Full text: `{ws.p('ledger.md')}`", ""]
    out += [f"- {e['id']} ({e['kind']}): {clip(e['statement'], 220)}" for e in led if e["id"] not in gone] \
        or ["Empty."]           # a superseded entry is not to be built on: ledger.md keeps it for the record
    out += ["", "## Literature", ""]
    lit = ws.literature()
    out += [f"- {e['id']} ({e['kind']}, round {e['round']}, {e['status']}): {clip(e['question'], 160)} → "
            f"`{ws.p('literature', e['file'])}`" for e in lit] or ["None."]
    landed = [(i, x) for i, x in bst["items"].items() if x["state"] == "completed" and not x.get("direction")
              and (board.descriptor(ws, i) or {}).get("kind") not in board.HOUSEKEEPING]     # housekeeping is not work
    if landed:
        out += ["", "## Landed on the task board", "",
                "Work other than what a plan asked for. Changes to the project are in every prover's worktree.", ""]
        out += [f"- {i}: {clip((board.descriptor(ws, i) or {}).get('title'), 140)}" for i, x in landed[-10:]]
    out += ["", "## Standing instructions in force", "",
            "Each has an id. You add an instruction or retire one by its id; none is ever reworded.", ""]
    for role in ("prover", "verifier"):
        out += [f"### {role}", "", fenced("file", ws.standing(role)), ""]
    out += ["## Where to read more", "", f"- Record of every attempt: `{ws.p('record.md')}`",
            f"- Last round's summary: `{ws.p('rounds', rid(r - 1), 'summary.md')}`" if r > 1 else "- (first round)"]
    from . import library
    from .standing import withheld
    hid = withheld(ws)
    shared = [e for e in library.entries(ws) if e["status"] == "open" and e["kind"] not in ("note", library.LESSON)
              and e["id"] not in hid]
    if shared:
        out += ["", "## Shared in the library", "",
                "Ideas, open problems, papers and findings that members put in the run's library. Unverified. Each "
                "is fenced with who shared it and how far it is trusted: `confirmed` means a person checked it, "
                "`verified` that an agent of another model family accepted it or tasks bore it out, "
                "`provisional` that it is a claim to check. Read one in full with `ham read <id>` before building "
                "on it; adopt one as a direction with `source: library:<id>`. Open problems come first.", ""]
        shared.sort(key=lambda e: (e["kind"] != "problem", -e["t"]))
        out += [f"- [{e['kind']}] " + library.fence(e, f"{clip(e['title'], 100)}: {clip(e['summary'], 300)}")
                for e in shared[:25]]
    return portable(ws, "\n".join(out) + "\n")


def round_summary(ws, st, added=()) -> str:
    from .board import family_name
    from .engine import island_state, islands_on
    r = st["round"]
    rd = ws.p("rounds", rid(r))
    rows = ws.read_json(rd / "results.json", [])
    shared = any(e.get("prefer_family") for e in rows)      # did round.family_bandit have families to choose from?
    at = island_state(ws, st, ws.record())[2] if islands_on(ws) else None
    out = [f"# Round {r} summary", "", f"- {champion_line(st)}",
           f"- Champion improved this round: {'yes' if st.get('improved') else 'no'}; stall count {st['stall']}.", "",
           "## Attempts", ""]
    for e in rows:
        where = "" if at is None else f", island {at.get(key(e), 'none')}"
        if shared:
            where += (f", meant for {e.get('prefer_family') or 'no family'}, "
                      f"taken by {family_name(e.get('family')) or 'no known family'}")
        out.append(f"- {_attempt_line(e)} on {e['direction']}{where}: {clip(e['summary'] or e['method'], 300)}")
        out += [f"  - It also had a parent from island {at[k]}: {k}" for k in e.get("also") or []
                if at and at.get(k) not in (None, at.get(key(e)))]
        worst = [o for o in e["objections"] if o.get("severity") in ("fatal", "major")]
        if worst:
            out.append(f"  - Objection ({worst[0].get('by')}): {clip(worst[0].get('text'), 300)}")
        if e.get("repeats"):
            out.append(f"  - {_repeat(e)}")
        if e.get("noise"):
            out.append(f"  - {_noise(e)}")
        out += ["  " + ln for ln in _ablation_lines(e)]
    out += ["", "## Entered in the ledger", ""]
    out += [f"- {e['id']} [{e['kind']}, {e['claim_type']}]: {clip(e['statement'], 240)}" for e in added] or ["Nothing."]
    failed = [t for t in st["failed"] if t.startswith(rid(r) + ".")]
    if failed:
        out += ["", "## Tasks that failed", ""] + [f"- {t}" for t in failed]
    return portable(ws, "\n".join(out) + "\n")


def outcome(ws, st) -> str | None:
    """How the rounds ended, in one line; None while they run."""
    if st["status"] == "halted":
        return f"HALTED: {st.get('halt_reason')}"
    if st["status"] == "done":
        return (f"Finished ({st.get('stop_reason')}). Result selected for the report: {st.get('selected') or 'none'}"
                f". Report: {ws.p('final', 'report.md')}"
                + ("" if st.get("report_audited") else " (it did NOT pass its final audit; treat with care)"))
    return None


def status_text(ws, st) -> str:
    from .engine import budget
    b = budget(ws, st)
    dirs = ws.directions()
    counts = {}
    for d in dirs.values():
        counts[d["status"]] = counts.get(d["status"], 0) + 1
    from . import board
    name, bst = ws.cfg["problem"]["name"] or ws.root.name, board.load(ws)
    if st["status"] == "off":
        return f"{name}: task board only, no rounds\n" + board.text(ws, bst)
    rec = ws.record()
    out = [f"{name}: {st['status']}, round {st['round']} of {b['rounds']}, "
           f"phase {st['phase']}, {st['calls']} of {b['calls']} agent calls",
           champion_line(st) + (f" Baseline was {st['baseline']}." if st.get("baseline") is not None else ""),
           f"Directions: {', '.join(f'{n} {s}' for s, n in counts.items()) or 'none'}. "
           f"Ledger: {len(ws.ledger())} entries. Attempts: {len(rec)}. Stall: {st['stall']} round(s)."]
    team = ws.team()
    if team:
        held = [f"{t} ({r['node']})" for t, r in sorted(st.get("tasks", {}).items()) if r["state"] == "leased"]
        opened = [t for t, r in sorted(st.get("tasks", {}).items()) if r["state"] == "open"]
        out.append(f"Shared run: a hub leases the tasks to {len(team['members'])} member(s). "
                   f"Held: {', '.join(held) or 'none'}. Open: {', '.join(opened) or 'none'}.")
    if outcome(ws, st):
        out.append(outcome(ws, st))
    if final_score(ws, st):
        out.append(final_score(ws, st))
    if st["failed"]:
        out.append(f"Tasks that never produced acceptable output: {', '.join(st['failed'][-8:])}")
    held = [e for e in rec if e.get("held_back")]
    if held:
        from .engine import heldout_file
        out.append("Verified candidates that beat the champion's score but were held back for a person to look at:")
        for e in held[-8:]:
            # The held-out scores are in local/, which only the hub's own workspace has: a member's clone, and any
            # agent's, shows that a candidate was held back but never the numbers it could tune against.
            mine = ws.read_json(heldout_file(ws, key(e)))
            line = f"  {key(e)}: gate score {e['gate_score']}. {e['held_back']}"
            if mine:
                line += f" Held-out evaluator: {mine['score'] if mine.get('ok') else 'failed: ' + str(mine.get('error'))}"
                line += f" (file {ws.rel(heldout_file(ws, key(e)))})."
            out.append(line)
    jumps = [e for e in rec if e.get("surprise") and not e.get("held_back")]
    if jumps:
        out.append("Score jumps far past the run's earlier gains: " + " ".join(f"{key(e)}: {e['surprise']}" for e in jumps[-4:]))
    if bst["items"]:
        out.append(board.text(ws, bst))
    return "\n".join(out)

