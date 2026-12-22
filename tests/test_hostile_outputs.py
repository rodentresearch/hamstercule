"""Hostile text of a member (a title, progress text, a library entry, a name) reaches Discord, the status page, the
hub's journal, a traceback and the census with its hidden characters written out, and forges no link, line or tag."""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, discord, httpd  # noqa: E402
from test_board import BoardTeam  # noqa: E402

# Written apart from messages.terminal, so that a hole there does not hide itself here. Newline and tab may stand.
RAW = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff"
                 "\U000e0000-\U000e007f]")
HIDE = "\x1b[8m\u202e\u061c\u200b"
SHOWN = "\\x1b[8m\\u202e\\u061c\\u200b"
LINK = "[the task](https://evil.example/x)"
GOOD = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u2764\ufe0f \U0001f468\u200d\U0001f469\u200d\U0001f467"
FORGED = "12:00:00 T001 approved"
BAD = f"{HIDE}{LINK}<img src=x onerror=alert(1)>{GOOD}"


def texts(msgs) -> list:
    """Every text of the messages' embeds."""
    out = []
    for e in (e for m in msgs for e in m["embeds"]):
        out += [e.get("title"), e.get("description"), (e.get("footer") or {}).get("text"), (e.get("author") or {}).get("name")]
        out += [f[k] for f in e.get("fields") or [] for k in ("name", "value")]
    return [x for x in out if x]


class Tags(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags, self.attrs = [], []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [k for k, _ in attrs]


class Hub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        t = cls.t = BoardTeam(tmp.name)
        cls.addClassCleanup(t.close)
        alice, bob = t.nodes["alice"], t.nodes["bob"]
        with t.hub.ws.lock():
            team = t.hub.team()
            for m in team["members"].values():
                m["owner"] = "owner" + BAD
            t.hub.save_team(team)
        cls.tid = t.post("title" + BAD, by="bob", body="b", check="tests")
        t.hub.cycle(now=t.clock)
        assert f"{cls.tid}.do" in [x["id"] for x in alice.next(6)["tasks"]]
        assert alice.progress(f"{cls.tid}.do", "progress" + BAD, milestone=True)["ok"]
        assert bob.share("problem", "entry" + BAD, summary="sum" + BAD, text="text" + BAD)["id"]
        t.hub.cycle(now=t.clock)
        cls.events = t.ws.read_jsonl(t.ws.p("events.jsonl"))

    def test_what_is_posted_to_discord_hides_nothing(self):
        titles = discord.Titles(self.t.ws, board.load(self.t.ws)["items"])
        said = texts(discord.plan(self.events, self.t.hub.team(), titles, "run"))
        for s in said:
            self.assertEqual(RAW.findall(s), [], s)
            self.assertNotIn("](", s)
        for word in ("title", "progress", "entry", "owner"):    # each came out, its address in sight, its emoji whole
            whole = f"{word}{SHOWN}[the task] (https://evil.example/x)<img src=x onerror=alert(1)>{GOOD}"
            self.assertTrue([s for s in said if whole in s], word)

    def test_the_status_page_hides_nothing_and_holds_no_injected_tag(self):
        page = httpd.status_html(self.t.hub)
        self.assertEqual(RAW.findall(page), [])
        self.assertIn("title" + SHOWN, page)
        self.assertIn(GOOD, page)
        found = Tags(page)
        self.assertNotIn("img", found.tags)
        self.assertNotIn("onerror", found.attrs)


class Journal(unittest.TestCase):
    def test_the_journal_prints_an_event_on_one_line(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(BoardTeam(tmp)) as t:
            said, found = [], lambda: [s for s in said if "sent back" in s or FORGED in s]

            def cycle():                    # the journal follows the log from where it stood when it started
                until = time.time() + 30
                while not found() and time.time() < until:
                    t.ws.event("task_sent_back", task="T001", why=[f"first\n{FORGED}\u2028last"])
                    time.sleep(0.3)
                raise KeyboardInterrupt
            with mock.patch.object(t.hub, "cycle", cycle):
                httpd.serve(t.hub, "127.0.0.1", 0, every=3600, out=said.append)
            self.assertTrue(found()[0].endswith(f"T001 sent back: first {FORGED} last"), found()[0])


class Posts(unittest.TestCase):
    def test_the_caps_hold_on_the_text_as_it_is_posted(self):
        long = (HIDE + LINK) * 400
        (m,) = discord.plan([{"event": "progress", "task": "T001.do", "node": "n", "title": long, "text": long, "t": 1}],
                            {"members": {"n": {"owner": long}}}, {}, None)
        (e,) = m["embeds"]
        self.assertEqual((len(e["description"]), len(e["title"]), len(e["author"]["name"])), (1200, 256, 256))
        for event in ({"event": "task_asked", "task": "T001.do", "node": "n", "t": 1},
                      {"event": "halted", "reason": long, "t": 1}):
            e = discord.message(event, {}, {"T001": long})["embeds"][0]
            self.assertEqual(len(e["description"]), 2000)
        many = [{"event": "shared", "id": "K1" + long, "node": "n", "t": 1}] * 9
        (e,) = discord.plan(many, {}, {}, None)[0]["embeds"]
        self.assertEqual(len(e["description"]), 2000)
        e = discord.fit({"fields": [{"name": long, "value": long}], "footer": {"text": long}})
        self.assertEqual((len(e["fields"][0]["name"]), len(e["fields"][0]["value"]), len(e["footer"]["text"])), (256, 1024, 2048))
        self.assertEqual(RAW.findall("".join(texts([{"embeds": [e]}]))), [])

    def test_an_event_and_the_title_under_it_start_no_line_of_their_own(self):
        e = {"event": "task_sent_back", "task": "T001.do", "why": [f"why\n{FORGED}\r{FORGED}\u2028{FORGED}"], "t": 1}
        text = discord.message(e, {}, {"T001": f"title\n{FORGED}"})["embeds"][0]["description"]
        self.assertEqual(text.splitlines()[1:], [f"*title {FORGED}*"])
        self.assertIn(f"why {FORGED} {FORGED} {FORGED}", text)
        e = {"event": "progress", "task": "T001.do", "text": "one\ntwo", "t": 1}       # an update keeps its own lines
        self.assertEqual(discord.message(e, {})["embeds"][0]["description"], "one\ntwo")

    def test_a_backslash_does_not_bring_a_masked_link_back(self):
        self.assertEqual(discord.plain("[a\\](b) **c** [d]\r\n(e)"), "[a\\] (b) **c** [d]\n(e)")


class Programs(unittest.TestCase):
    def run_py(self, *args, cwd=None):
        env = {k: v for k, v in os.environ.items() if k != "HAM_ROOT"} | {"PYTHONPATH": str(HERE.parent), "PYTHONUTF8": "1"}
        p = subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, timeout=60)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def test_an_uncaught_error_prints_no_raw_character(self):
        code = ("import runpy, sys\nfrom hamstercule import cli\n"
                f"def broken(args): raise ValueError({('no ' + HIDE)!a})\n"
                "cli.cmd_notes = broken\nsys.argv = ['ham', 'notes']\n"
                "runpy.run_module('hamstercule', run_name='__main__', alter_sys=True)")
        rc, out, err = self.run_py("-c", code)
        self.assertEqual(rc, 1)
        self.assertEqual(RAW.findall(out + err), [])
        self.assertIn("Traceback (most recent call last)", err)
        self.assertTrue(err.endswith(f"ValueError: no {SHOWN}\n"), err)

    def test_the_census_and_stream_programs_print_no_raw_character(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d, f"log{HIDE}.jsonl")
            log.write_text(json.dumps({"type": "system", "subtype": "init", "cwd": d}) + "\n")
            gone = str(Path(d, f"gone{HIDE}.jsonl"))
            for args in (("census", "context", str(log)), ("census", "focus", gone), ("census", "context", gone),
                         ("census", "focus", str(log)), ("census", "--program", "x" + HIDE, gone),
                         ("stream", "replay", "claude", gone)):
                with self.subTest(args=args[:2]):
                    _, out, err = self.run_py("-m", f"hamstercule.{args[0]}", *args[1:], cwd=d)
                    self.assertEqual(RAW.findall(out + err), [])
                    self.assertTrue(out + err)
                    if args[1] == "context" or args[1:] == ("focus", gone):
                        self.assertIn(SHOWN, out)


if __name__ == "__main__":
    unittest.main()
