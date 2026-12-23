"""Whose changes wait for the run's owner before anything is done with them.

A person who came by a link (`ham hub link`) is a newcomer until the owner vouches for them. A change a newcomer made,
or that anyone made for a task a newcomer's words are behind (they posted it, shared the idea it was made from, asked
about it, flagged its check, answered a question it builds on, or are named in the plan it comes from), is not merged,
checked or landed until the owner lets that one hand-in through (`ham task release`) or vouches for the person (`ham hub
vouch`). A task a newcomer posts is given to nobody's agent until the owner approves its text (`ham task approve`) or
vouches (`hold_tasks`): it would be done unattended on somebody else's machine. A newcomer's notes wait too (`hold`),
also those on their own tasks, which would else change what the owner approved, and are delivered once their person is
trusted (`let_in`). Their library entries are withheld from every planner but a triage, from the event stream and from
ham/state (`withheld`, `announce`), until then or until a person confirms the entry. All of it is done on the hub machine
only: no message a member can send reaches `release` or `vouch`. No number of landed changes ends the stage, since a few
harmless ones would then buy the right to land a harmful one.

Worked out from the hub's files (team.json, people.json, the board) each time it is asked, never cached."""
from __future__ import annotations

import json
import re

from .ws import HamError

WAITING = ("checking", "integrating")       # the states of a change that `board.work` would merge, check or land
MOST_POSTED = 3         # unfinished tasks one newcomer may have posted, all their agents together
MOST_WAITING = 2        # changes that wait for the owner, and tasks held, one newcomer may have: all their agents together
# Characters that show as nothing, or as a space, though Python calls them printable: Hangul fillers, the braille
# blank, the combining joiner and the variation selectors.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
                     "\U000e0100-\U000e01ef]")


def visible(text, keep="\n\t") -> str:
    """Text a stranger wrote, safe to print at a terminal: control, escape, bidirectional and invisible characters
    are written out (`\\x1b`, `\\u202e`), all but those in `keep`."""
    def one(ch):
        if ch in keep or ch.isprintable() and not _UNSEEN.match(ch):
            return ch
        n = ord(ch)
        return f"\\x{n:02x}" if n < 0x100 else f"\\u{n:04x}" if n < 0x10000 else f"\\U{n:08x}"
    text = str(text)
    return text if text.isascii() and text.isprintable() else "".join(map(one, text))


def on(hub) -> bool:
    """`board.hold_newcomers`. Off for the stand-in hubs of tests, which have no people to ask about."""
    return hasattr(hub, "people") and hasattr(hub, "team") and bool(hub.ws.cfg["board"].get("hold_newcomers", True))


def person_stage(p) -> str:
    """The stage of a person's entry in people.json, whether or not the rule is on."""
    if not p.get("hold"):
        return "trusted"
    return "gone" if p.get("removed") else "trusted" if p.get("vouched") else "newcomer"


def stage(hub, node, team=None, people=None) -> str:
    """trusted | newcomer | gone, for the person behind an agent. An agent the roster does not know is a newcomer."""
    if node in (None, "human", "hub", "local") or not on(hub):
        return "trusted"
    m = (hub.team() if team is None else team)["members"].get(node)
    if m is None:
        return "newcomer"
    if not m.get("person"):             # the owner made its key: there is no entry to look up
        return "trusted"
    return person_stage((hub.people() if people is None else people).get(m.get("person")) or {})


def strangers(ws) -> set:
    """The agents whose person is a newcomer or was removed; none with the rule off or without a list of people. It
    takes a workspace, so that code with no hub at hand can ask; only the hub machine's has the list."""
    if not ws.cfg["board"].get("hold_newcomers", True):
        return set()
    people = ws.read_json(ws.p("local", "people.json"), {}) or {}
    members = ((ws.team() if people else None) or {}).get("members") or {}
    return {n for n, m in members.items()
            if m.get("person") and person_stage(people.get(m["person"]) or {}) != "trusted"}


def authors(e) -> list:
    """The agents whose words a library entry holds: who shared it, and those behind it (`library.share`)."""
    return [e.get("by"), *(e.get("behind") or [])]


def _from_strangers(ws) -> list:
    """[(entry, the newcomers it comes from)]. With no newcomer the library is not read."""
    from . import library
    bad = strangers(ws)
    return [(e, who) for e in library.entries(ws) if (who := bad.intersection(authors(e)))] if bad else []


def from_strangers(ws) -> dict:
    """{entry id: the newcomers it comes from}: they shared it, or it holds their words under another name (an answer
    to their question, their canceled task)."""
    return {e["id"]: who for e, who in _from_strangers(ws)}


def withheld(ws) -> set:
    """The ids of the library entries that wait for the owner: a newcomer's, but for those a person confirmed."""
    from . import library
    return {e["id"] for e, _ in _from_strangers(ws) if library.trust(e) != "confirmed"}


def named_withheld(ws) -> set:
    """The same ids on any machine. A member's has no list of people and no copy of these entries: there they are what
    the hub last published (`announce`). The hub machine never reads that file, which is stale until its next sweep."""
    if ws.p("local", "people.json").exists():
        return withheld(ws)
    ids = ws.read_json(ws.p("library", "withheld.json"), [])
    return {i for i in ids if isinstance(i, str)} if isinstance(ids, list) else set()


# Roles whose answer becomes tasks or directions. Not a triage's (`steward`): what it makes is traced, and waits.
PLANNERS = {"planner", "reviewer", "brainstormer", "architect", "analyst", "scout", "intake", "orchestrator"}


def plans(rec, d) -> bool:
    """Is this lease one whose answer becomes tasks? `d`: the board task's descriptor, None for a round's. An R&D loop's
    research and test are done by workers, and its next stage is planned from their reports."""
    return rec.get("role") in PLANNERS or (
        rec.get("role") == "worker" and ((d or {}).get("loop") or {}).get("stage") in ("research", "test"))


# An entry's or a task's id in a text. Not `\b`: that misses the id in `_K012_`.
_NAMED = re.compile(r"(?<![A-Za-z0-9])[KT][0-9]{3,}(?![0-9])")


def ids_in(text) -> set:
    """The ids of library entries and board tasks that a text names."""
    return set(_NAMED.findall(str(text or "")))


def kept_from(hub, member) -> set:
    """The ids of the entries this member is not shown now: all that are withheld while it holds a planning task."""
    from . import board
    hid = withheld(hub.ws)
    held = [r for r in hub.ws.tasks().values() if r.get("node") == member and r["state"] == "leased"] if hid else []
    return hid if any(plans(r, board.descriptor(hub.ws, r["item"]) if r.get("item") else None) for r in held) else set()


def _tell(ws, to, said, now):
    """The hub's own words about something held, on a thread and in the log, where `ham inbox` reads."""
    from . import messages
    m = messages.append(ws, to, "hub", "held", said, now)
    ws.event("message", id=m["id"], node="hub", owner="hub", thread=to, text=said)


def _announced(ws) -> dict:
    """What `announce` did last: the `ids` withheld then, the people the maintainers were `told` of, and the entries
    shared since (`new`)."""
    return {"ids": [], "told": [], "new": [], **(ws.read_json(ws.p("local", "withheld.json")) or {})}


def note_entry(ws, entry_id):
    """An entry was withheld as it was shared: `announce` knows of it, also if its author is trusted before the next
    sweep. The caller holds the lock."""
    was = _announced(ws)
    ws.write_json(ws.p("local", "withheld.json"), {**was, "new": [*was["new"], entry_id]})


def announce(hub, now):
    """When what is withheld changed: publish the ids, write the index again, tell the maintainers of each person whose
    entry is withheld for the first time, and announce the entries that were let in. Its own state is saved last, so
    that an error halfway is done again."""
    from . import library
    ws = hub.ws
    with ws.lock():
        was, ids = _announced(ws), sorted(withheld(ws))
        if ids == was["ids"] and not was["new"]:
            return
        ws.write_json(ws.p("library", "withheld.json"), ids)
        ws.write_text(ws.p("library", "INDEX.md"), library.index(ws))
        told = list(was["told"])
        if ids:
            team, people, whose = hub.team(), hub.people(), from_strangers(ws)
            for i in ids:
                for node in sorted(whose[i]):
                    who = team["members"][node]["person"]
                    if who in told:
                        continue
                    told.append(who)
                    gone = (people.get(who) or {}).get("removed")
                    _tell(ws, "to-maintainers",
                          f"Library entry {i} holds words of {node} ({who}), " + ("who was removed from the run" if gone
                          else "a newcomer") + ". It waits for the run's owner, and so will others of theirs: only a triage "
                          "uses them, and a change for a task it makes of one waits too. On the hub machine "
                          f"`ham read {i}` shows it, and these let it in: "
                          + ("" if gone else f"ham hub vouch {who} (all of theirs, now and later) or ")
                          + f"ham library confirm {i} (this one)", now)
        ws.event("entries_withheld", ids=ids)           # also what makes the hub publish the files above
        for e in library.entries(ws):
            if e["id"] in {*was["ids"], *was["new"]} - set(ids) and e["status"] == "open" and e["kind"] != library.LESSON:
                library.heard(ws, e)
        ws.write_json(ws.p("local", "withheld.json"), {"ids": ids, "told": told, "new": []})


def poster(item, d):
    """Who asked for a change: whoever asked for it later, if a task was taken over so, else the task's poster."""
    return item.get("asked_by_node") or d.get("posted_by")


def askers(item, d) -> list:
    """Everyone whose words ask for a change, each once: the task's poster, and whoever's idea, question or flag is
    behind it (`record`)."""
    every = (d.get("posted_by"), item.get("asked_by_node"), *(item.get("also_asked") or []))
    return list(dict.fromkeys(n for n in every if n))


def record(hub, item, d, nodes) -> bool:
    """Write down that these agents' words are behind a task, if their person came by a link: also one vouched for by
    now, so that an undo brings the wait back. Nobody written down before is overwritten, since a change waits for
    each of them. Did that change the item? The caller holds the lock and saves the board."""
    if not on(hub):
        return False
    team, people, moved = hub.team(), hub.people(), False
    for node in nodes:
        who = (team["members"].get(node) or {}).get("person")
        if node in askers(item, d) or not (people.get(who) or {}).get("hold"):
            continue
        if not item.get("asked_by_node") and stage(hub, d.get("posted_by"), team, people) == "trusted":
            item["asked_by_node"] = node
        else:
            item["also_asked"] = [*(item.get("also_asked") or []), node]
        moved = True
    return moved


def trace(hub, st) -> bool:
    """Write down whose words are behind the tasks that planners made (`planned`: all but triages), and behind the parts
    of split tasks. Did that change the board? The caller holds the lock and saves `st`.

    A task made from a library entry is asked for by the entry's `authors`. When the plan named no source, by every
    newcomer whose idea, problem or finding was open when the triage ran, since any of them may be what it used."""
    from . import board, library, messages
    if not on(hub) or not any(p.get("hold") for p in hub.people().values()):
        return False
    ws, moved = hub.ws, False
    triages = {i: x for i, x in st["items"].items() if x["state"] == "completed" and x.get("made")
               and (board.descriptor(ws, i) or {}).get("kind") == "triage"}
    todo = [i for i, x in triages.items() if not x.get("traced")]
    every, bad = (library.entries(ws), strangers(ws)) if todo else ([], set())
    takers = lambda e: {a.get("task") for a in e.get("adopted_by") or []}
    for i in todo:
        done = triages[i].get("done", 0)
        # What this triage took up or closed was open when it ran, and so was what a later one did: with the rule
        # off for a while, a triage is traced long after it ran.
        since = {j: x for j, x in st["items"].items() if x["state"] == "completed" and x.get("done", 0) >= done
                 and (board.descriptor(ws, j) or {}).get("kind") == "triage"}
        made = {t for x in since.values() for t in x.get("made") or []}
        plans = [ws.read_json(ws.p("board", j, "plan.json")) or {} for j in since]
        closed = {str(c.get("id")) for p in plans for c in p.get("close") or [] if isinstance(c, dict)}
        open_then = [e for e in every if e["kind"] in ("idea", "problem", "finding") and e["t"] <= done
                     and (e["status"] == "open" or e["id"] in closed or takers(e) & made)]
        for t in triages[i]["made"]:
            item, d = st["items"].get(t), board.descriptor(ws, t) or {}
            if item is None:
                continue
            named = [e for e in every if t in takers(e)]
            behind = named or open_then
            record(hub, item, d, [n for e in behind for n in authors(e)])
            ids = ", ".join(e["id"] for e in behind if not bad.isdisjoint(authors(e)))
            if ids:
                messages.append(ws, t, "hub", "note", f"A change for this task waits for the run's owner. Newcomers' "
                                f"library entries behind it: {ids}" + (" (it was made from them)." if named else
                                " (open when a triage made it without naming a source)."), hub.clock())
        triages[i]["traced"] = moved = True
    moved |= planned(hub, st)
    moved |= built_on(hub, st)
    for i, x in sorted(st["items"].items()):        # board.split gives the parts the poster only
        for part in x.get("split") or []:
            if part in st["items"]:
                moved |= record(hub, st["items"][part], board.descriptor(ws, part) or {},
                                askers(x, board.descriptor(ws, i) or {}))
    return moved


def _words(ws, path) -> str:
    """What an agent wrote in a plan's file. Of JSON the strings, unescaped: an id after a line break is `\\nK012` in the
    file, which reads as another word."""
    if path.suffix != ".json":
        return path.read_text(errors="replace") if path.exists() else ""
    out, todo = [], [ws.read_json(path)]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            todo += [*x, *x.values()]
        elif isinstance(x, list):
            todo += x
        elif isinstance(x, str):
            out.append(x)
    return "\n".join(out)


# The file in which each stage of an R&D loop hands in what the later ones are planned from.
_STAGE_FILES = {"brainstorm": "brainstorm.json", "research": "report.md", "blueprint": "blueprint.json",
                "feedback": "feedback.json"}


def planned(hub, st) -> bool:
    """Write down, once a task, whose words are behind the tasks that the planners other than a triage made: a round, an
    intake, an orchestrator's split and an R&D loop. They are the authors of each library entry the plan names, who asked
    for each task it names and, for a loop's build, who made or asked for a stage it was planned from. Only a name
    counts, not an entry that was merely open: one newcomer's idea would then make every plan wait. Did that change the
    board? For `trace`, which has seen to the lock and that somebody came by a link."""
    from . import board, library, messages
    ws, desc, stages, plans_of = hub.ws, {i: board.descriptor(hub.ws, i) or {} for i in st["items"]}, {}, {}
    for i, x in st["items"].items():
        d = desc[i]
        if d.get("loop"):
            stages.setdefault(tuple(d["loop"].get(k) for k in ("n", "track", "stage")), []).append(i)
        if d.get("kind") == "intake":
            made, f = x.get("made"), ws.p("board", i, "intake.json")
        elif d.get("kind") == "steer" and x["state"] == "completed":
            made, f = (st["items"].get(d.get("target")) or {}).get("split"), ws.p("board", i, "decision.json")
            if made and (ws.read_json(f) or {}).get("action") != "split":       # an earlier answer about that task
                continue
        else:
            continue
        for t in made or []:
            plans_of.setdefault(t, []).append(f)
    todo = []
    for i, x in st["items"].items():
        if x.get("planned"):
            continue
        files, lo, before = list(plans_of.get(i, [])), desc[i].get("loop") or {}, []
        if x.get("round"):
            files.append(ws.p("rounds", x["round"], "plan.json"))
        if lo.get("stage") == "build":
            n, track = lo["n"], lo.get("track")
            before = [j for key in (*((m, None, s) for m in range(1, n) for s in ("brainstorm", "feedback")),
                                    (n, None, "brainstorm"), (n, track, "research"), (n, track, "blueprint"))
                      for j in stages.get(key, [])]
            files += [ws.p("board", j, _STAGE_FILES[desc[j]["loop"]["stage"]]) for j in before]
        if files:
            todo.append((i, files, before))
    if not todo:
        return False
    lib, bad = {e["id"]: e for e in library.entries(ws)}, strangers(ws)
    for i, files, before in sorted(todo, key=lambda x: (len(x[0]), x[0])):      # a task before those that name it
        behind = {}
        for k in sorted(ids_in("\n".join(_words(ws, f) for f in files)) - {i}):
            if k in lib:
                behind[k] = authors(lib[k])
            elif k in st["items"]:
                behind[k] = [st["items"][k].get("by"), *askers(st["items"][k], desc[k])]
        for j in before:
            behind[j] = [st["items"][j].get("by"), *askers(st["items"][j], desc[j])]
        record(hub, st["items"][i], desc[i], [n for who in behind.values() for n in who])
        ids = ", ".join(k for k, who in behind.items() if not bad.isdisjoint(who))
        if ids:
            messages.append(ws, i, "hub", "note", "A change for this task waits for the run's owner. Newcomers' library "
                            f"entries and tasks behind the plan it was made from: {ids}.", hub.clock())
        st["items"][i]["planned"] = True
    return True


def built_on(hub, st) -> bool:
    """Write down whose words are behind the unfinished changes that build on an answer: the tasks such a change waits
    for, and those its text names, that ended with a report and no landed change. A landed one was let through by the
    owner. What was asked of the task it waits for or names counts too, so a chain of answers is followed. Asked at each
    step, since an answer may come at any time before the change. Did that change the board? For `trace`."""
    from . import board, messages
    ws, moved, bad = hub.ws, False, strangers(hub.ws)
    for i, x in sorted(st["items"].items(), key=lambda kv: (len(kv[0]), kv[0])):
        d = board.descriptor(ws, i) or {}
        if d.get("kind") not in board.POSTABLE:         # the stages of a loop and the like: `planned` sees to those
            continue
        if x["state"] in board.SETTLED and (x["state"] != "completed" or x.get("landed")):
            continue
        waits = {board.current(st, t) for t in d.get("deps") or [] if t not in x.get("waived", [])}
        behind = {}
        for t in sorted((waits | ids_in(f"{d.get('title')}\n{d.get('body')}")) - {i}):
            other = st["items"].get(t)
            if other and other["state"] == "completed" and not other.get("landed"):
                behind[t] = [other.get("by"), *askers(other, board.descriptor(ws, t) or {})]
        had = set(askers(x, d))
        if not record(hub, x, d, [n for who in behind.values() for n in who if n]):
            continue
        moved = True
        ids = ", ".join(t for t, who in behind.items() if not bad.isdisjoint(set(who) - had))
        if ids and d["kind"] == "do" and x["state"] not in board.SETTLED:
            messages.append(ws, i, "hub", "note", "A change for this task waits for the run's owner. It builds on what "
                            f"newcomers answered or asked in: {ids}.", hub.clock())
    return moved


def behind_any(ws, st, ids) -> bool:
    """Is a newcomer behind one of these tasks of a plan? Yes too while that is not worked out (`planned`), as in the
    first pass after the rule was turned on. A released change does not count: its task's plan was not released."""
    from . import board
    bad = strangers(ws)
    return bool(bad) and any(not st["items"][i].get("planned")
                             or not bad.isdisjoint(askers(st["items"][i], board.descriptor(ws, i) or {})) for i in ids)


def verdict(hub, item, d, team=None, people=None) -> str:
    """go | wait | gone: may this change be merged, checked and landed? All who asked for it count beside the maker,
    since a newcomer can ask for harm in words and have a trusted agent write it. A release is of one commit."""
    if not on(hub):
        return "go"
    team, people = hub.team() if team is None else team, hub.people() if people is None else people
    made = stage(hub, item.get("by"), team, people)
    if made == "gone":
        return "gone"
    if item.get("sub") and item["sub"] in (item.get("released") or []):
        return "go"
    asked = all(stage(hub, n, team, people) == "trusted" for n in askers(item, d))
    return "go" if made == "trusted" and asked else "wait"


def because(hub, item, d) -> list:
    """Whom a waiting change waits for, its maker first: [(agent, person's id or None, stage, "made"/"posted")].
    "posted" is said of all who asked for it (`askers`)."""
    team, people = hub.team(), hub.people()
    out = []
    for node, did in ((item.get("by"), "made"), *((n, "posted") for n in askers(item, d))):
        at = stage(hub, node, team, people)
        if at != "trusted":
            out.append((node, (team["members"].get(node) or {}).get("person"), at, did))
    return out


def agents(team, node) -> set:
    """An agent and every other agent of its person."""
    who = (team["members"].get(node) or {}).get("person")
    return {node} | {n for n, m in team["members"].items() if who and m.get("person") == who}


def hold_tasks(hub, st, now) -> bool:
    """Keep every task a newcomer posted from being handed out until a person approves it (`let_on`, board.approve) or
    its poster is trusted: also one posted before the rule was on, or before its poster's vouch was undone. One that is
    held already at work is left to whoever holds it. Did that change the board? The caller holds the lock and saves
    `st`; board.step then lets in what is no longer held."""
    from . import board
    team, people, moved = None, None, False
    for i, x in sorted(st["items"].items()):
        if not (x["state"] == "proposed" and x.get("held_task") or x["state"] == "open" and not x.get("let_on")):
            continue
        by = (board.descriptor(hub.ws, i) or {}).get("posted_by")
        if by in (None, "human", "hub") and not x.get("held_task"):
            continue
        if team is None:
            team = hub.team() if hasattr(hub, "team") else {}
            people = hub.people() if hasattr(hub, "people") else {}
        known = stage(hub, by, team, people)
        who = (team.get("members", {}).get(by) or {}).get("person")
        removed = bool((people.get(who) or {}).get("removed"))
        if x.get("held_task"):
            if known == "trusted" and not removed:
                x.pop("held_task")
                x["why"] = []
                moved = True
            continue
        if known == "trusted" or (st["tasks"].get(f"{i}.do") or {}).get("state") in ("leased", "submitted"):
            continue
        hold_task(hub, st, i, by, now, team)
        moved = True
    return moved


def hold_task(hub, st, item_id, by, now, team=None):
    """One task begins to wait for the owner: the maintainers are told of it, without its words, and its poster that
    nothing is wrong. The caller holds the lock and saves `st`."""
    from . import messages
    ws, team = hub.ws, hub.team() if team is None else team
    st["tasks"].pop(f"{item_id}.do", None)
    st["items"][item_id].update(state="proposed", approved=None, held_task=True)
    who = (team["members"].get(by) or {}).get("person")
    ws.event("task_held", task=item_id, by=by)
    messages.append(ws, item_id, "hub", "held", "Nothing is wrong with this task. A newcomer posted it, so it is given to "
                    "nobody's agent until the run's owner has read it. It then opens by itself.", now)
    _tell(ws, "to-maintainers", f"{item_id}, posted by {by} ({who}), a newcomer, waits for the run's owner: it is given to "
          f"nobody's agent. On the hub machine `ham task show {item_id}` shows it, and `ham task approve {item_id}` or "
          f"`ham hub vouch {who}` lets it on.", now)


def held_tasks(st) -> list:
    """The ids of the posted tasks that wait for the owner."""
    return [i for i, x in sorted(st["items"].items()) if x["state"] == "proposed" and x.get("held_task")]


def no_supersede(hub, node, ids) -> str:
    """Why a newcomer's library entry may not replace these, or "". A replaced entry leaves the index while the one that
    replaces it is withheld, so a stranger could make anything the run knows disappear."""
    from . import library
    if node not in strangers(hub.ws):
        return ""
    of = agents(hub.team(), node)
    mine = {e["id"] for e in library.entries(hub.ws) if e.get("by") in of}
    others = [str(i)[:40] for i in ids if not isinstance(i, str) or i not in mine]
    return "" if not others else (
        f"supersedes {', '.join(others)}: until the run's owner vouches for you, an entry of yours may replace only "
        "your own. Share it as a new entry that links to the other (`--link`) and say what it corrects")


GAVE_BACK = "a newcomer's agent gave it back; what it said waits for the run's owner"


def holds(hub, node) -> bool:
    """Do this agent's words wait for the owner now? Those about a task its person posted too: the owner approves the
    task as it reads then, and a later note would reach whoever does it."""
    return on(hub) and node in strangers(hub.ws)


def _held(ws):
    return ws.p("local", "held_notes.jsonl")


def _lines(notes) -> str:
    """As ASCII: an owner prints this file, and raw escapes or U+202E in it would act on their terminal."""
    return "".join(json.dumps(x) + "\n" for x in notes)


def hold(hub, node, thread, kind, text, now, task=None) -> str:
    """Keep a newcomer's note on the hub machine until they are trusted (`let_in`), and log that, without the words,
    since the log is published. At the first note of a person that waits, the owner and the sender are told, in the
    hub's own words. Returns the note's id."""
    from . import messages
    ws = hub.ws
    with ws.lock():
        notes, last = ws.read_jsonl(_held(ws)), ws.p("local", "held_last.json")
        n = 1 + max([int((ws.read_json(last) or {}).get("n") or 0), *(int(x["id"][5:]) for x in notes)])
        ws.write_json(last, {"n": n})           # no number comes twice, also after its note was delivered
        nid = f"held#{n}"
        note = {"id": nid, "from": node, "thread": thread, "kind": kind, "text": str(text)[:messages.MAX_CHARS],
                "t": now, "task": task}
        ws.write_text(_held(ws), _lines([*notes, note]), mode=0o600)
        ws.event("note_held", id=nid, node=node, thread=thread)
        team = hub.team()
        if not any(x["from"] in agents(team, node) for x in notes):
            who = (team["members"].get(node) or {}).get("person")
            for to, said in (
                    ("to-maintainers",
                     f"Notes by {node} ({who}), a newcomer, wait for the run's owner: nobody else is shown them. They are "
                     "listed on the hub machine by `ham hub notes`, later ones too. To have them all delivered, there "
                     f"too: ham hub vouch {who}"),
                    (messages.to_owner(messages.owner(team, node)),
                     "Nothing is wrong. You are new here, so the notes your agents send wait on the hub, and so do the "
                     "reasons they give a task back with. They are delivered by themselves once the run's owner has "
                     "vouched for you.")):
                _tell(ws, to, said, now)
    return nid


def held_notes(hub, pid=None) -> list:
    """The notes that wait for the owner, by person: [(person's id or None, their entry, their notes oldest first)],
    whoever has waited longest first; only those of person `pid`, if given. It only reads."""
    team, people, by = hub.team(), hub.people(), {}
    for x in sorted(hub.ws.read_jsonl(_held(hub.ws)), key=lambda x: x["t"]):
        who = (team["members"].get(x["from"]) or {}).get("person")
        if pid is None or who == pid:
            by.setdefault(who, []).append(x)
    return [(who, people.get(who) or {}, notes) for who, notes in by.items()]


def let_in(hub, now) -> int:
    """Deliver, in order, every held note whose author is trusted by now: vouched for, invited by their exact login,
    or the rule is off. Dated now, since a prompt with picked context leaves out the notes before its pick. A
    removed person's notes stay, also with the rule off. Returns how many were delivered."""
    from . import messages
    ws = hub.ws
    with ws.lock():
        notes = ws.read_jsonl(_held(ws))
        if not notes:
            return 0
        team, people, done = hub.team(), hub.people(), set()

        def free(node):
            who = (team["members"].get(node) or {}).get("person")
            return stage(hub, node, team, people) == "trusted" and not (people.get(who) or {}).get("removed")
        try:
            for x in notes:
                if free(x["from"]):
                    owner = messages.owner(team, x["from"])
                    m = messages.append(ws, x["thread"], x["from"], x["kind"], x["text"], now, owner, task=x.get("task"))
                    done.add(x["id"])
                    ws.event("message", id=m["id"], node=x["from"], owner=owner, thread=x["thread"], text=x["text"],
                             **({"task": x["task"]} if x.get("task") else {}))
        finally:        # after an error halfway, those delivered are not delivered again
            if done:
                ws.write_text(_held(ws), _lines(x for x in notes if x["id"] not in done))
    return len(done)


def no_post(hub, st, node, body) -> str:
    """Why a newcomer may not post this task, or ""."""
    from . import board
    if node not in strangers(hub.ws):
        return ""
    for k in ("duplicates", "supersedes"):              # both put the proposal's words on that task's thread
        if body.get(k):
            return f"{k}: until the run's owner vouches for you, leave {k} out"
    of = agents(hub.team(), node)
    live = [i for i, x in sorted(st["items"].items()) if x["state"] in (*board.LIVE, "proposed")
            and (board.descriptor(hub.ws, i) or {}).get("posted_by") in of]
    return "" if len(live) < MOST_POSTED else (
        f"not added: {len(live)} tasks you posted are not finished ({', '.join(live)}), and a newcomer has at most "
        f"{MOST_POSTED}, all their agents together, until the run's owner vouches for them. Post it again once one is "
        "finished or canceled")


def waiting(hub, st, node=None, team=None, people=None) -> list:
    """The ids of the changes that wait for the owner now: all, or those made by the agents of `node`'s person."""
    from . import board
    team = hub.team() if team is None else team
    people = hub.people() if people is None else people
    of = None if node is None else agents(team, node)
    return [i for i, x in sorted(st["items"].items()) if x["state"] in WAITING and (of is None or x.get("by") in of)
            and verdict(hub, x, board.descriptor(hub.ws, i) or {}, team, people) == "wait"]


def under_way(hub, st, node, team=None, people=None) -> tuple:
    """(changes of `node`'s person that wait for the owner, tasks their agents hold now). A task handed in that the
    board has not taken up yet is still held: it is no waiting change so far."""
    team = hub.team() if team is None else team
    of = agents(team, node)
    return (len(waiting(hub, st, node, team, people)),
            sum(1 for r in st["tasks"].values() if r["state"] in ("leased", "submitted") and r.get("node") in of))


def no_compute(hub, by) -> str:
    """Why this agent may send no job to the compute cluster, or ""."""
    return "" if by == "hub" or stage(hub, by) == "trusted" else (
        "the run's owner has not vouched for you yet, so you send no job to the compute cluster: run it on your own "
        "machine, or say in the report what should be run")


def held_back(hub, st, refs, events) -> set:
    """Of the refs of handed-in commits, {name under refs/ham/kept/: commit}, those the mirror may not have. Each is
    decided by its own commit, not by its task's state: the hand-in may be newer than the last look at the queue,
    and an earlier attempt's commit stays when someone else takes the task over. The caller holds the lock."""
    from . import board
    if not on(hub):
        return set()
    people = hub.people()
    if not any(p.get("hold") for p in people.values()):
        return set()
    team, makers, out = hub.team(), {}, set()
    for e in events():
        if e.get("event") == "submitted":
            makers.setdefault((str(e.get("task")).split(".")[0], e.get("sha")), set()).add(e.get("node"))
    for name, sha in refs.items():
        task = re.split(r"[-.]", name, maxsplit=1)[0]       # T012-add-a-page.2, R003.prove.P1 (hub.task_branch)
        item = st["items"].get(task) or {}
        made = makers.get((task, sha))
        if not made or sha in (item.get("released") or []) or item.get("landed") and item.get("sub") == sha:
            continue
        if any(stage(hub, n, team, people) != "trusted"
               for n in (*made, *askers(item, board.descriptor(hub.ws, task) or {}))):
            out.add(name)
    return out


def private(hub, st) -> list:
    """What stays off ham/state: the files of each library entry that is withheld, and the folders (`board/T###`:
    report, files, lessons) of changes the owner has not let through. Whose files a folder holds is what
    `Hub.on_submit` wrote down (`brought`): the item's `by` and `sub` are older until the board takes a hand-in up, and
    stay so when its report is refused. The caller holds the lock."""
    from . import board
    bad = strangers(hub.ws) if on(hub) else ()
    if not bad:
        return []
    out = [f"library/{i}.{ext}" for i in sorted(withheld(hub.ws)) for ext in ("json", "md")]
    for i, x in sorted(st["items"].items()):
        d = board.descriptor(hub.ws, i) or {}
        last = x.get("brought") or x
        if d.get("kind") == "do" and x["state"] != "completed" and not bad.isdisjoint((last.get("by"), *askers(x, d))) \
                and not (last.get("sub") and last["sub"] in (x.get("released") or [])):
            out.append(f"board/{i}")
    return out


def release(hub, st, item_id, sub=None):
    """The owner lets one hand-in go to its check, bound to its commit. The caller holds the lock and saves `st`."""
    from . import board
    item = st["items"].get(item_id)
    if item is None:
        raise HamError(f"no such task: {item_id}")
    if item["state"] not in WAITING:
        raise HamError(f"{item_id} is {item['state']}: no change of it waits to be released")
    said = verdict(hub, item, board.descriptor(hub.ws, item_id) or {})
    if said == "gone":
        raise HamError(f"whoever made the change of {item_id} was removed from the run: it is dropped, and the task "
                       "opens again")
    if said != "wait":
        raise HamError(f"the change of {item_id} is not held: there is nothing to release")
    if sub is not None and not (len(sub) >= 10 and item["sub"].startswith(sub.lower())):
        raise HamError(f"the change of {item_id} that waits is {item['sub'][:12]}, not {sub}: look at it first, with "
                       f"`ham task show {item_id}`" + (" (give 10 characters of the commit or more)"
                                                       if len(sub) < 10 else ""))
    item["released"] = [*(item.get("released") or []), item["sub"]]
    hub.ws.event("change_released", task=item_id, by="human", sub=item["sub"])


def vouch(hub, ref, undo=False) -> tuple:
    """The owner ends the newcomer stage of one person, or with `undo` brings it back. An undo also reopens every task
    their agents hold: one given to them as someone trusted is not theirs to do any more. The person is only looked
    up: `Hub.add_person` would make an entry, or let a removed person back in. Returns (the person's id, the tasks
    freed)."""
    with hub.ws.lock():
        people = hub.people()
        pid, p = hub.person(ref, people)
        if pid is None:
            raise HamError(f"nobody called {ref!r} in this run: `ham hub people` lists them")
        who = visible(f"{pid} ({p.get('login') or p.get('name')})", "")
        if p.get("removed"):
            raise HamError(f"{who} was removed from this run: `ham hub invite` lets them back in")
        if not p.get("hold"):
            raise HamError(f"{who} is no newcomer: their changes are not held")
        if undo and not p.get("vouched"):
            raise HamError(f"nobody has vouched for {who}: their changes wait for you already")
        if not undo and p.get("vouched"):
            raise HamError(f"{who} was vouched for already: their changes are not held")
        p.pop("vouched", None)
        if not undo:
            p["vouched"] = hub.clock()
        people[pid] = p
        hub.save_people(people)
        hub.ws.event("unvouched" if undo else "vouched", who=pid)
        freed = []
        for agent, m in hub.team()["members"].items() if undo else ():
            if m.get("person") == pid:
                freed += hub.free(agent, why="the run's owner no longer vouches for its person", revoked=False)
    return pid, freed
