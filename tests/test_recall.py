"""`ham recall`: a few entries, ranked by relevance plus how much later work built on them, none superseded."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hamstercule import engine, library, messages  # noqa: E402


class Recall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        self.ws = engine.init(root, "p", "none", "")

    def share(self, title, text="", now=0, **kw):
        return library.share(self.ws, "finding", title, text=text, summary=title, by="sam", now=now, **kw)["id"]

    def ids(self, query, **kw):
        return [f["id"] for f in library.recall(self.ws, query, **kw)]

    def test_cited_entry_outranks_an_equally_relevant_one_and_an_unrelated_one_never_shows(self):
        a = self.share("widget tuning results", "the widget tuning sweep", now=1)
        b = self.share("widget tuning results", "the widget tuning sweep", now=2)
        far = self.share("zeppelin hangar sizes", "hangars", now=3)
        self.assertEqual(self.ids("widget tuning"), [a, b])          # no weight: equal relevance, older id first
        self.share("built on it", "more", now=4, links=[b, far])
        self.share("and again", "more", now=5, links=[far])
        messages.append(self.ws, "T001", "alice", "note", f"used {far} and {b}", 6)
        w = library.weights(self.ws)
        self.assertGreater(w[b], w[a])
        self.assertEqual(w[a], 0.0)
        self.assertEqual(self.ids("widget tuning"), [b, a])
        self.assertNotIn(far, self.ids("widget tuning"))               # however often cited
        hit = library.recall(self.ws, "widget tuning")[0]
        self.assertEqual((hit["relevance"], hit["trust"]), (1.0, "provisional"))
        self.assertEqual(len(library.recall(self.ws, "more", n=1)), 1)

    def test_weight_follows_the_update_and_decays(self):
        a = self.share("first", now=1)
        b = self.share("second", now=2)
        self.share("cites a", now=3, links=[a])
        self.share("cites b", now=4, links=[b])
        w = library.weights(self.ws)
        self.assertAlmostEqual(w[a], library.ALPHA * library.GAMMA)
        self.assertAlmostEqual(w[b], library.ALPHA)
        library.mark(self.ws, a, "adopted", task="T004")             # a task that took it up cites it too
        self.assertGreater(library.weights(self.ws)[a], library.ALPHA * library.GAMMA)

    def test_an_adoption_is_dated_when_it_happened_and_an_old_one_at_its_entry(self):
        a = self.share("first", now=1)
        b = self.share("second", now=2)
        self.share("cites b", now=3, links=[b])
        library.mark(self.ws, a, "adopted", task="T004")
        (rec,) = library.get(self.ws, a)["adopted_by"]
        self.assertIsInstance(rec["t"], int)
        self.assertGreater(rec["t"], 3)
        self.assertEqual(library.get(self.ws, a)["t"], 1)          # the entry's own time is untouched
        late = library.weights(self.ws)[a]
        self.assertAlmostEqual(late, library.ALPHA)                 # adopted after the link to b: no decay yet
        e = library.get(self.ws, a)
        e["adopted_by"] = [{"task": "T004"}]                        # a record written before adoptions had a time
        self.ws.write_json(library.path(self.ws, a), e)
        self.assertAlmostEqual(library.weights(self.ws)[a], library.ALPHA * library.GAMMA)   # timed at the entry's t

    def test_only_lessons_the_agent_used_are_credited_and_a_used_entry_is_cited(self):
        import types
        from hamstercule import board, hub
        les = [library.share(self.ws, library.LESSON, f"lesson {i}", text="x", summary="s", by="sam", now=1,
                             lesson=True)["id"] for i in range(3)]
        cited = self.share("a finding", now=1)
        h = types.SimpleNamespace(ws=self.ws)
        rec = {"item": "T050", "lessons": les[:2]}
        used = hub.Hub.context_used(h, "T050.do", 1, rec, {"used": [les[0], cited, "T012", "bad id"],
                                                             "shown": les[:2] + [cited]}, 9)
        self.assertEqual(used, [les[0], cited, "T012"])
        (ev,) = [e for e in self.ws.read_jsonl(self.ws.p("events.jsonl")) if e.get("event") == "context_used"]
        self.assertEqual((ev["task"], ev["attempt"], ev["used"]), ("T050.do", 1, used))
        self.assertGreater(library.weights(self.ws)[cited], 0)         # a used K-id is a citation of it
        self.assertEqual(library.weights(self.ws)[les[2]], 0)
        d = {"title": "t"}
        board.learned(self.ws, "T050", {"briefed": les[:2], "used": used}, d, 10, True)
        counts = lambda i: (lambda e: (e["helped"], e["hurt"], e["seen"]))(library.get(self.ws, i))  # noqa: E731
        self.assertEqual((counts(les[0]), counts(les[1])), ((1, 0, 1), (0, 0, 2)))   # shown, unused: only seen
        board.learned(self.ws, "T051", {"briefed": les[1:]}, d, 11, False)     # no `used`: tallied as before
        self.assertEqual((counts(les[1]), counts(les[2])), ((0, 1, 2), (0, 1, 1)))
        self.assertIsNone(hub.Hub.context_used(h, "T051.do", 1, rec, {}, 12))     # an older node says nothing

    def test_superseded_entry_is_replaced_by_its_successor_unless_all(self):
        old = self.share("gear ratio estimate", "the gear ratio is 3.1", now=1)
        new = self.share("revised drive numbers", "corrected after the bench run", now=2, supersedes=[old])
        found = library.recall(self.ws, "gear ratio")
        self.assertEqual([f["id"] for f in found], [new])
        self.assertEqual(found[0]["replaces"], [old])
        every = library.recall(self.ws, "gear ratio", every=True)
        self.assertEqual([f["id"] for f in every], [old])
        self.assertEqual(every[0]["superseded_by"], new)


if __name__ == "__main__":
    unittest.main()
