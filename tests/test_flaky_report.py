"""Tests that pass only on a retry (`FLAKY (n): ...`) are recorded and shown without blocking landing."""
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, httpd, messages, metrics  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from test_board import Hub, board_project, sh  # noqa: E402
from test_team import Team  # noqa: E402

T065_LINE = ("FLAKY (1): test_board.StandingAgent."
             "test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works")


class Tags(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags, self.attrs = [], []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [k for k, _ in attrs]


class FlakyParsing(unittest.TestCase):
    def test_parses_caps_and_escapes_names(self):
        self.assertEqual(
            board.flaky_names(f"summary\r\n{T065_LINE}\r\nOK\n"),
            ["test_board.StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works"],
        )
        self.assertEqual(board.flaky_names("FLAKY (0): bogus.test\nOK\n"), [])
        self.assertEqual(board.flaky_names("all good\nOK\n"), [])
        self.assertEqual(board.flaky_names("FLAKY (3): a, b, a, c\n"), ["a", "b", "c"])

        many = ", ".join(f"test_mod.t_{i}" for i in range(board.FLAKY_MAX_TESTS + 5))
        parsed = board.flaky_names(f"FLAKY (15): {many}\n")
        self.assertEqual(len(parsed), board.FLAKY_MAX_TESTS)

        long_name = "x" * (board.FLAKY_MAX_NAME + 50)
        self.assertEqual(len(board.flaky_names(f"FLAKY (1): {long_name}\n")[0]), board.FLAKY_MAX_NAME)

        dirty = board.flaky_names("FLAKY (1): \x1b[8m\u202e\u200bt_evil\n")[0]
        self.assertEqual(dirty, "\\x1b[8m\\u202e\\u200bt_evil")


class FlakyReporting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.team = Team(self.tmp.name, names=("alice", "bob"), make=board_project)
        self.addCleanup(self.team.close)
        self.ws = self.team.ws
        board._PASSED.clear()
        board._FAILED.clear()
        board._BASE.clear()
        board._BASE_RUN.clear()

    def changes(self, *files):
        root = self.ws.root
        base = sh(root, "rev-parse", board.MAIN)
        out = []
        for path, text in files:
            env = {"GIT_INDEX_FILE": str(Path(self.tmp.name) / "idx"), **IDENT}
            git(root, "read-tree", base, env=env)
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=text.encode(),
                                  capture_output=True, check=True).stdout.decode().strip()
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            out.append(git(root, "commit-tree", git(root, "write-tree", env=env), "-p", base, "-m", path, env=IDENT))
        return base, out

    def post_checking(self, *files):
        base, subs = self.changes(*files)
        with self.ws.lock():
            st = board.load(self.ws)
            ids = []
            for path, sub in zip((p for p, _ in files), subs):
                tid = board.post(self.ws, st, f"change {path}", "x", "do", "tests", (), "human", True, 0)
                st["items"][tid].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
                ids.append(tid)
            board.save(self.ws, st)
        return ids

    def flaky_events(self):
        return [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e["event"] == "check_flaky"]

    def test_passing_check_reads_log_lands_and_does_not_recount_reused(self):
        (tid,) = self.post_checking(("A.md", "a\n"))
        hub = Hub(self.ws)
        hub.check_runner = lambda h, name, commit: {
            "name": name, "cmd": "python3 check.py", "commit": commit, "ok": True, "exit": 0,
            "log": f"run start\n{T065_LINE}\n" + ("." * 4000) + "\nOK\n",
            "tail": ("." * 2990) + "\nOK\n",
        }
        board.work(hub, 100)

        item = board.load(self.ws)["items"][tid]
        self.assertEqual(item["state"], "completed")
        ev = self.flaky_events()
        self.assertEqual(len(ev), 1)
        expected = "test_board.StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works"
        self.assertEqual(ev[0]["task"], tid)
        self.assertEqual(ev[0]["tasks"], [tid])
        self.assertEqual(ev[0]["name"], "tests")
        self.assertEqual(ev[0]["tests"], [expected])

        saved = self.ws.read_json(self.ws.p("board", tid, "check.1.json"))
        self.assertEqual(saved["flaky"], [expected])
        self.assertNotIn("log", board._PASSED[board.result_key(hub, "tests", item["cand"])])

        notes = [m for m in messages.read(self.ws, tid) if m["kind"] == "check-flaky"]
        self.assertEqual(len(notes), 1)
        self.assertIn(expected, notes[0]["text"])
        self.assertIn("tests", notes[0]["text"])

        # A reused result must not emit another event or note.
        reused = board.checked(hub, "tests", item["cand"], (tid,))
        self.assertTrue(reused.get("reused"))
        self.assertEqual(len(self.flaky_events()), 1)
        self.assertEqual(len([m for m in messages.read(self.ws, tid) if m["kind"] == "check-flaky"]), 1)

    def test_failing_check_with_flaky_line_is_not_recorded(self):
        (tid,) = self.post_checking(("BROKEN", "x\n"))
        hub = Hub(self.ws)
        hub.check_runner = lambda h, name, commit: {
            "name": name, "cmd": "python3 check.py", "commit": commit, "ok": False, "exit": 1,
            "tail": f"{T065_LINE}\nFAILED (1)\n",
        }
        board.work(hub, 100)
        self.assertEqual(self.flaky_events(), [])
        self.assertEqual([m for m in messages.read(self.ws, tid) if m["kind"] == "check-flaky"], [])

    def test_batch_reports_for_batch_without_blaming_one_change(self):
        t1, t2 = self.post_checking(("A.md", "a\n"), ("B.md", "b\n"))
        hub = Hub(self.ws)
        hub.check_runner = lambda h, name, commit: {
            "name": name, "cmd": "python3 check.py", "commit": commit, "ok": True, "exit": 0,
            "tail": "FLAKY (1): test_mod.test_race\nOK\n",
        }
        board.work(hub, 100)
        st = board.load(self.ws)
        self.assertEqual([st["items"][t1]["state"], st["items"][t2]["state"]], ["completed", "completed"])

        ev = self.flaky_events()
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0].get("batch"))
        self.assertNotIn("task", ev[0])
        self.assertEqual(ev[0]["tasks"], [t1, t2])
        self.assertEqual(ev[0]["tests"], ["test_mod.test_race"])

        for tid in (t1, t2):
            notes = [m for m in messages.read(self.ws, tid) if m["kind"] == "check-flaky"]
            self.assertEqual(len(notes), 1)
            self.assertIn("batch", notes[0]["text"])
            self.assertIn(t1, notes[0]["text"])
            self.assertIn(t2, notes[0]["text"])
            self.assertIn("not blamed on any single change", notes[0]["text"])

    def test_metrics_and_status_page_rank_and_escape(self):
        # Empty state: status page omits the card.
        self.assertNotIn("id=flaky", httpd.status_html(self.team.hub))
        self.assertEqual(httpd.status_json(self.team.hub)["flaky"], [])

        evil = "\x1b[8m\u202e<img src=x onerror=alert(1)>`</member-notes>"
        (t1,) = self.post_checking(("A.md", "a\n"))
        hub = Hub(self.ws)
        hub.check_runner = lambda h, name, commit: {
            "name": name, "cmd": "python3 check.py", "commit": commit, "ok": True, "exit": 0,
            "tail": f"FLAKY (2): test_common, {evil}\nOK\n",
        }
        board.work(hub, 100)
        (t2,) = self.post_checking(("B.md", "b\n"))
        hub.check_runner = lambda h, name, commit: {
            "name": name, "cmd": "python3 check.py", "commit": commit, "ok": True, "exit": 0,
            "tail": "FLAKY (1): test_common\nOK\n",
        }
        board.work(hub, 200)

        m = metrics.compute(self.ws)
        self.assertEqual(m["flaky_tests"]["events"], 2)
        self.assertEqual([r["test"] for r in m["flaky_tests"]["tests"]], ["test_common", messages.terminal(evil)])
        self.assertEqual([r["count"] for r in m["flaky_tests"]["tests"]], [2, 1])

        txt = metrics.text(m)
        self.assertIn("2x test_common [tests]", txt)
        self.assertNotIn("\x1b", txt)
        self.assertNotIn("\u202e", txt)

        note_rendered = messages.render(self.ws, t1)
        self.assertEqual(note_rendered.count("</member-notes>"), 1)
        self.assertIn("&lt;/member-notes>", note_rendered)

        page = httpd.status_html(self.team.hub)
        self.assertIn("id=flaky", page)
        self.assertIn("test_common", page)
        self.assertIn("\\x1b[8m\\u202e", page)
        self.assertNotIn("\x1b", page)
        self.assertNotIn("\u202e", page)
        tags = Tags(page)
        self.assertNotIn("img", tags.tags)
        self.assertNotIn("onerror", tags.attrs)


if __name__ == "__main__":
    unittest.main()
