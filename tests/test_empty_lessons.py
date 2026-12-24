"""Failed checks leave no empty lesson, and existing ones are no longer offered."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, library, messages  # noqa: E402
from hamstercule.gitio import IDENT, git  # noqa: E402
from test_board import board_project  # noqa: E402
from test_team import sh  # noqa: E402


class EmptyLessons(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.ws, _ = board_project(self.tmp, board={"triage": False, "max_rework": 3})

    def _commit(self, base, *edits):
        root = self.ws.root
        env = {"GIT_INDEX_FILE": str(self.tmp / "idx"), **IDENT}
        git(root, "read-tree", base, env=env)
        for name, text in edits:
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=text.encode(),
                                  capture_output=True).stdout.decode().strip()
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=env)
        return git(root, "commit-tree", git(root, "write-tree", env=env), "-p", base, "-m", "edit", env=env)

    def _apply(self, item_id, res, now=100):
        with self.ws.lock():
            st = board.load(self.ws)
            item = st["items"][item_id]
            snap = dict(item)
            board.record(type("H", (), {"ws": self.ws, "root": self.ws.root})(), self.ws, st, item_id, item, snap, res,
                         now)
            board.save(self.ws, st)

    def _item(self, title, edits=(), briefed=()):
        base = sh(self.ws.root, "rev-parse", "HEAD")
        sh(self.ws.root, "update-ref", board.MAIN, base)
        sub = self._commit(base, *edits) if edits else base
        with self.ws.lock():
            st = board.load(self.ws)
            item_id = board.post(self.ws, st, title, "x", "do", "tests", (), "human", True, 0)
            st["items"][item_id].update(state="checking", attempt=1, sub=sub, base=base, by="alice")
            if briefed:
                st["items"][item_id]["briefed"] = list(briefed)
            board.save(self.ws, st)
        return item_id, base, sub

    def test_failed_check_leaves_no_lesson_but_keeps_thread_and_tally(self):
        given = library.share(self.ws, "lesson", "keep it small", summary="Keep changes small.",
                              by="alice", now=1, lesson=True)["id"]
        item_id, base, sub = self._item("add mul", (("A.md", "a\n"),), briefed=(given,))
        res = {"state": "open", "cand": sub, "main_at": base,
               "why": ["the check `tests` failed (exit 1)"],
               "check": {"name": "tests", "cmd": "true", "ok": False, "exit": 1}}
        self._apply(item_id, res, now=10)
        self.assertEqual([e["id"] for e in library.entries(self.ws)], [given])
        self.assertEqual(library.get(self.ws, given)["hurt"], 1)
        notes = [m for m in messages.read(self.ws, item_id) if m["kind"] == "sent-back"]
        self.assertEqual([m["text"] for m in notes], ["the check `tests` failed (exit 1)"])

    def test_changed_nothing_still_leaves_a_lesson(self):
        item_id, base, sub = self._item("add mul")
        res = {"state": "open", "cand": sub, "main_at": base, "merge": "nothing",
               "why": ["the change makes no difference to ham/main"]}
        self._apply(item_id, res, now=10)
        pits = [e for e in library.entries(self.ws) if "pitfall" in e.get("tags", [])]
        self.assertEqual(len(pits), 1)
        self.assertEqual(pits[0]["title"], "add mul: changed nothing")
        self.assertEqual(pits[0]["summary"], "the change makes no difference to ham/main")

    def test_pick_skips_existing_hub_empty_check_lessons_but_keeps_others(self):
        [old] = library.learn(
            self.ws,
            [library.pitfall(
                "add mul", "failed its check `tests`",
                "The check `tests` failed (exit 1) on the change merged onto the integration branch. "
                "Run it on the merged result before handing in.")],
            "T001.do", library.hub_origin(self.ws, "T001.do"), "hub", "hub", 1)
        [timed] = library.learn(
            self.ws,
            [library.pitfall(
                "add div", "failed its check `tests`",
                "The check `tests` failed (timed out after 600s) on the change merged onto the integration branch. "
                "Run it on the merged result before handing in.")],
            "T002.do", library.hub_origin(self.ws, "T002.do"), "hub", "hub", 2)
        [agent] = library.learn(
            self.ws,
            [{"title": "add mul note",
              "sentence": "The check `tests` failed (exit 1) on the change merged onto the integration branch.",
              "content": "Real note from an agent.", "pitfall": True}],
            "T003.do", library.origin(self.ws, None, "alice", "T003.do"), "alice", "alice", 3)
        [nothing] = library.learn(
            self.ws,
            [library.pitfall("add mul", "changed nothing", "the change makes no difference to ham/main")],
            "T004.do", library.hub_origin(self.ws, "T004.do"), "hub", "hub", 4)
        # Entries are kept in the library, never deleted.
        ids = {e["id"] for e in library.entries(self.ws)}
        self.assertTrue({old, timed, agent, nothing}.issubset(ids))
        picked = library.pick(self.ws, "add mul add div tests", 2)
        self.assertNotIn(old, picked)
        self.assertNotIn(timed, picked)
        self.assertEqual(set(picked), {agent, nothing})


if __name__ == "__main__":
    unittest.main()
