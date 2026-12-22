"""Notes between one owner's agents, and the feed: what the team posts, scored for each task at work (feed.py)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from hamstercule import board, context, feed, library, mcp, messages  # noqa: E402
from test_board import BoardTeam  # noqa: E402


class FeedTeam(BoardTeam):
    """alice and bob each at work on a task; `owner` puts both under one person."""

    def __init__(self, tmp, owner=None, cfg=(), tasks=("add mul", "add div"), **kw):
        super().__init__(tmp, **kw)
        for w in (self.ws, self.hub.ws):
            w.cfg["board"].update(dict.fromkeys(cfg, True))
        if owner:
            with self.hub.ws.lock():
                team = self.hub.team()
                for m in team["members"].values():
                    m["owner"] = owner
                self.hub.save_team(team)
        self.ids = [self.post(t, check="tests") for t in tasks]
        self.hub.cycle(now=self.clock)
        self.alice, self.bob = self.nodes["alice"], self.nodes.get("bob")


class Notes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, **kw):
        t = FeedTeam(self.tmp.name, **kw)
        self.addCleanup(t.close)
        return t

    def texts(self, notes):
        return [n["text"] for n in notes]

    def test_one_owners_agents_hear_each_other(self):
        t = self.team(owner="sam")
        a = t.alice.next(1)["tasks"][0]["id"]
        b = t.bob.next(1)["tasks"][0]["id"]
        self.assertTrue(t.bob.message(a.split(".")[0], "div needs mul's sign rule", task=b)["ok"])
        self.assertEqual(self.texts(t.alice.notes(a)), ["div needs mul's sign rule"])
        self.assertTrue(t.bob.message("team", "the tests need python 3.12", task=b)["ok"])
        self.assertEqual(self.texts(t.alice.inbox()), ["div needs mul's sign rule", "the tests need python 3.12"])
        self.assertEqual(t.bob.inbox(), [])                     # nobody hears themselves

    def test_two_tasks_of_one_node_hear_each_other_and_not_themselves(self):
        t = self.team(names=("alice",))
        a, b = [x["id"] for x in t.alice.next(2)["tasks"]]
        item = a.split(".")[0]
        t.alice.message(item, "from the other task", task=b)
        t.alice.message(item, "from this very task", task=a)
        t.alice.message(item, "typed by the person whose clone it is")      # no task: not the agent's own words
        t.alice.message(item, "a task it does not hold", task="T999.do")    # a claim the hub does not take
        self.assertEqual(self.texts(t.alice.notes(a)), ["from the other task", "typed by the person whose clone it is",
                                                       "a task it does not hold"])


class Feed(unittest.TestCase):
    """The feed end to end: a hub, nodes over HTTP, the hook."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, cfg=("feed",), **kw):
        t = FeedTeam(self.tmp.name, cfg=cfg, **kw)
        self.addCleanup(t.close)
        return t

    def at_work(self, t):
        return t.alice.next(1)["tasks"][0]["id"], t.bob.next(1)["tasks"][0]["id"]

    def test_a_post_reaches_the_tasks_it_concerns_and_no_others(self):
        t = self.team(tasks=("Parse nested brackets in the tokenizer", "Draw the revenue histogram"))
        a, b = self.at_work(t)
        t.bob.share("finding", "Tokenizer drops nested brackets", summary="nested brackets lose their depth", task=b)
        t.bob.message("team", "the tokenizer reads nested brackets twice", task=b)
        t.bob.progress(b, "nested brackets in the tokenizer: a dead end with regex", milestone=True)
        t.bob.progress(b, "nested brackets in the tokenizer, a small step")          # no milestone: not a post
        t.bob.message("team", "lunch is at noon on friday", task=b)
        got = t.alice.feed(a)
        self.assertEqual(len(got["posts"]), 3, got["text"])
        for words in ("lose their depth", "reads nested brackets twice", "dead end with regex"):
            self.assertIn(words, got["text"])
        self.assertNotIn("lunch", got["text"])
        self.assertIn('trust="provisional"', got["text"])               # a claim is shown as one
        self.assertEqual(t.bob.feed(b)["posts"], [])                    # none of it is about bob's, or news to him
        self.assertEqual(t.alice.feed(a)["posts"], [])                  # read once
        self.assertEqual([len(e["ids"]) for e in t.events("feed_read")], [3])
        self.assertEqual(sum(1 for e in t.events("feed_routed") if e["to"]), 3)
        self.assertEqual(len(t.events("feed_routed")), 4)

    def test_a_file_the_agent_has_changed_makes_a_post_concern_it(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the revenue histogram"))
        a, b = self.at_work(t)
        say = lambda: t.alice.message("team", "histo/draw.py: the revenue axis is upside down on wide screens", task=a)
        lease = t.bob.cfg["leases"][b]["lease"]
        t.bob.send("beat", {"task": b, "lease": lease, "files": ["histo/draw.py"]})
        say()
        got = t.bob.feed(b)
        self.assertEqual(len(got["posts"]), 1)
        self.assertIn("names `histo/draw.py`", got["text"])

    def test_peeking_or_a_lost_answer_loses_nothing(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the histogram"))
        a, b = self.at_work(t)
        t.bob.message("team", "nested brackets parse badly", task=b)
        self.assertEqual(len(t.alice.feed(a, peek=True)["posts"]), 1)
        self.assertEqual(len(t.alice.http("GET", f"/v1/feed?task={a}")["posts"]), 1)      # fetched, never acknowledged
        self.assertEqual(len(t.alice.feed(a)["posts"]), 1)
        self.assertEqual(t.bob.http("GET", f"/v1/feed?task={a}")["posts"], [])            # not his task to read

    def test_what_replaces_an_entry_reaches_only_those_who_read_it(self):
        t = self.team(tasks=("Parse nested brackets", "Draw nested brackets"))
        a, b = self.at_work(t)
        with t.ws.lock():
            old = library.share(t.ws, "finding", "nested brackets", summary="nested brackets need two passes")["id"]
        t.hub.cycle(now=t.clock)
        self.assertIn("two passes", t.alice.feed(a)["text"])            # alice read it; bob has it waiting
        with t.ws.lock():
            library.share(t.ws, "finding", "zebra", summary="quagga okapi", supersedes=[old])
        t.hub.cycle(now=t.clock)
        got = t.alice.feed(a)["text"]
        self.assertIn(f"REPLACES {old}", got)                           # though its words are not the task's
        self.assertEqual(t.bob.feed(b)["posts"], [])                    # the stale one is gone, and he never saw it

    def test_a_task_leased_late_or_again_catches_up(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the histogram"))
        b = next(x["id"] for x in t.bob.next(1)["tasks"])
        other = next(i for i in t.ids if i != b.split(".")[0])
        words = "nested brackets" if "Parse" in board.descriptor(t.ws, other)["title"] else "histogram"
        t.bob.message("team", f"{words}: mind the depth", task=b)
        t.hub.cycle(now=t.clock)
        a = t.alice.next(1)["tasks"][0]["id"]
        t.hub.cycle(now=t.clock)
        self.assertEqual(len(t.alice.feed(a)["posts"]), 1)
        t.alice.release(a)
        a = t.alice.next(1)["tasks"][0]["id"]
        t.hub.cycle(now=t.clock)
        self.assertEqual(len(t.alice.feed(a)["posts"]), 1)              # a new agent has read nothing yet

    def test_the_hook_says_so_in_one_line_at_most_once_a_minute(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the histogram"))
        a, b = self.at_work(t)
        wt = t.alice.dir / "wt" / a

        def hook():
            (t.alice.var / f"hook.{a}").unlink(missing_ok=True)         # as if its 20 seconds had passed
            call = json.dumps({"cwd": str(wt), "tool_input": {"file_path": str(wt / "calc.py")}})
            out = subprocess.run([str(HERE.parent / "bin" / "ham"), "hook", "--event", "PostToolUse"], input=call,
                                 cwd=wt, capture_output=True, text=True).stdout
            return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

        hook()
        t.bob.message("team", "nested brackets SECRETWORD", task=b)
        said = hook()
        self.assertIn(f"ham feed {a}", said)
        self.assertNotIn("SECRETWORD", said)                            # a line of the harness's own
        self.assertEqual(hook(), "")                                    # said already
        t.bob.message("team", "nested brackets again", task=b)
        self.assertEqual(hook(), "")                                    # new, and within the minute
        top, at = t.alice.cursor(f"fed/{a}")
        t.alice.cursor(f"fed/{a}", [top, at - 61])
        self.assertIn("2 things", hook())
        run = lambda *w: subprocess.run([str(HERE.parent / "bin" / "ham"), *w], cwd=wt, capture_output=True, text=True)
        self.assertIn("ham feed", run("notes", a).stdout)               # and for an agent with no hook
        got = run("feed")
        self.assertIn("SECRETWORD", got.stdout, got.stderr)
        self.assertIn("nothing new", run("feed", a).stdout)

    def test_off_there_is_nothing_and_the_split_hides_half(self):
        t = self.team(cfg=())
        a, b = self.at_work(t)
        t.bob.message("team", "add mul div", task=b)
        self.assertNotIn("feed", t.alice.heard(a))
        self.assertFalse(t.ws.p("local", "feed.json").exists())
        self.assertEqual(t.events("feed_routed"), [])
        self.assertIn("no feed", t.alice.feed(a)["why"])

    def test_the_comparison(self):
        t = self.team(cfg=("feed_ab",), tasks=[f"nested brackets {i}" for i in range(8)], names=("alice", "bob"))
        with t.ws.lock():
            st = board.load(t.ws)
            arms = {i: st["tasks"][f"{i}.do"]["feed"]["on"] for i in t.ids if f"{i}.do" in st["tasks"]}
        self.assertEqual({i for i, on in arms.items() if not on}, {"T001", "T002", "T004", "T007", "T008"})
        with t.ws.lock():                       # one of each side at work
            st = board.load(t.ws)
            for tid, who in (("T003.do", "alice"), ("T001.do", "bob")):
                st["tasks"][tid].update(state="leased", node=who, lease=f"L-{who}",
                                        until=t.clock + 9999, hard=t.clock + 9999)
            board.save(t.ws, st)
        t.alice.message("maintainers", "nested brackets")               # not a post
        with t.ws.lock():
            messages.append(t.ws, "team", "human", "note", "nested brackets", t.clock)
            t.ws.event("message", id="team#1", node="human", thread="team", text="nested brackets")
        t.hub.cycle(now=t.clock)
        e = t.events("feed_routed")[-1]
        self.assertEqual((list(e["to"]), list(e["off"]), e["scored"]), (["T003.do"], ["T001.do"], 2))
        self.assertEqual(len(t.hub.feed("alice", "T003.do")["posts"]), 1)
        self.assertEqual(t.hub.feed("bob", "T001.do")["posts"], [])
        self.assertIsNone(feed.waiting(t.ws, "T001.do", board.load(t.ws)["tasks"]["T001.do"]))
        m = feed.metrics(t.hub.events.read())
        self.assertEqual((m["posts"], m["scored"], m["kept"], m["sent"], m["read"]), (1, 2, 2, 1, 0))
        ab = context.ab(t.ws, "feed")
        self.assertEqual(ab["opened"], {"on": 3, "off": 5})
        self.assertIn("feed A/B", feed.text(m, context.ab_text(ab, "feed")))

    def test_an_agent_over_mcp(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the histogram"))
        a, b = self.at_work(t)
        t.bob.message("team", "nested brackets parse badly", task=b)
        t.hub.cycle(now=t.clock)
        self.assertEqual(mcp.tool_task_beat(t.hub, "alice", a)["feed_waiting"], 1)
        self.assertIn("parse badly", mcp.tool_feed(t.hub, "alice", a)["feed"])
        self.assertNotIn("feed_waiting", mcp.tool_task_beat(t.hub, "alice", a))

    def test_a_full_queue_keeps_the_most_relevant(self):
        t = self.team(tasks=("Parse nested brackets", "Draw the histogram"))
        a, b = self.at_work(t)
        with t.ws.lock():
            for i in range(feed.QUEUE + 5):
                t.ws.event("message", id=f"team#{i}", node="bob", thread="team", text=f"nested filler{i} brackets")
            t.ws.event("message", id="best", node="bob", thread="team", text="Parse nested brackets")
        t.hub.cycle(now=t.clock)
        queue = feed.load(t.ws)["tasks"][a]["queue"]
        self.assertEqual((len(queue), queue[0]["id"]), (feed.QUEUE, "best"))
        self.assertEqual(t.alice.feed(a)["left"], feed.QUEUE - feed.SHOW)


if __name__ == "__main__":
    unittest.main()
