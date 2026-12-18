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
