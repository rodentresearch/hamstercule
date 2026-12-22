"""Whose changes wait for the run's owner before anything is done with them.

A person who came by a link (`ham hub link`) is a newcomer until the owner vouches for them. A change a newcomer made,
or that anyone made for a task a newcomer posted, is not merged, checked or landed until the owner lets that one
hand-in through (`ham task release`) or vouches for the person (`ham hub vouch`). Both are done on the hub machine
only: no message a member can send reaches `release` or `vouch`. No number of landed changes ends the stage, since a
few harmless ones would then buy the right to land a harmful one.

Worked out from the hub's files (team.json, people.json, the board) each time it is asked, never cached."""
from __future__ import annotations

import re

from .ws import HamError

WAITING = ("checking", "integrating")       # the states of a change that `board.work` would merge, check or land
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
    return person_stage((hub.people() if people is None else people).get(m.get("person")) or {})


def poster(item, d):
    """Who asked for a change: whoever asked for it later, if a task was taken over so, else the task's poster."""
    return item.get("asked_by_node") or d.get("posted_by")


def verdict(hub, item, d) -> str:
    """go | wait | gone: may this change be merged, checked and landed? The poster counts beside the maker, since a
    newcomer can ask for harm in a task's text and have a trusted agent write it. A release is of one commit."""
    if not on(hub):
        return "go"
    team, people = hub.team(), hub.people()
    made = stage(hub, item.get("by"), team, people)
    if made == "gone":
        return "gone"
    if item.get("sub") and item["sub"] in (item.get("released") or []):
        return "go"
    return "go" if made == "trusted" and stage(hub, poster(item, d), team, people) == "trusted" else "wait"


def because(hub, item, d) -> list:
    """Whom a waiting change waits for, its maker first: [(agent, person's id or None, stage, "made"/"posted")]."""
    team, people = hub.team(), hub.people()
    out = []
    for node, did in ((item.get("by"), "made"), (poster(item, d), "posted")):
        at = stage(hub, node, team, people)
        if at != "trusted":
            out.append((node, (team["members"].get(node) or {}).get("person"), at, did))
    return out


def waiting(hub, st) -> list:
    """The ids of the changes that wait for the owner now."""
    from . import board
    return [i for i, x in sorted(st["items"].items()) if x["state"] in WAITING
            and verdict(hub, x, board.descriptor(hub.ws, i) or {}) == "wait"]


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
