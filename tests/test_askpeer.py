"""Ask on demand: an agent at work asks the run one targeted question, and the hub answers from the one other
task whose records match it best, quoted with ids (askpeer.py, Hub.on_peer)."""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import askpeer, messages  # noqa: E402
from test_board import BoardTeam  # noqa: E402


class AskPeer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = BoardTeam(self.tmp.name)
        self.addCleanup(self.t.close)

    def test_the_best_peer_answers_with_ids_never_the_asker_and_four_asks_are_one_too_many(self):
        t = self.t
        ids = [t.post(f"add op {i}", check="tests") for i in range(4)]
        t.hub.cycle(now=t.clock)
        alice = t.nodes["alice"]
        task = alice.next(1)["tasks"][0]
        tid, mine = task["id"], task["id"].split(".")[0]
        a, b, c = [i for i in ids if i != mine][:3]
        ws = t.hub.ws
        messages.append(ws, a, "bob", "note", "The flaky checkout came from the sparse index: git config "
                        "index.sparse false fixed the stale lockfile in the worktree.", t.clock)
        ws.event("progress", task=f"{a}.do", text="Found the lockfile race: two fetches at once leave index.lock.")
        messages.append(ws, b, "carol", "note", "Discord webhook titles are cut at 100 characters.", t.clock)
        ws.event("progress", task=f"{c}.do", text="The census counts tokens per call, not per segment.")
        messages.append(ws, mine, "alice", "note", "lockfile lockfile sparse index stale worktree checkout", t.clock)
        messages.append(ws, "team", "bob", "note", "lockfile sparse index stale worktree", t.clock)
        lease = lambda: alice.cfg["leases"][tid]["lease"]
        ask = lambda need, decision="": alice.send("peer", {"task": tid, "lease": lease(), "need": need,
                                                            "known": "", "decision": decision})

        got = ask("why is the worktree lockfile stale", "keep the sparse index or turn it off")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["peer"], a)
        self.assertIn(f"{a}/#1", got["ids"])
        self.assertTrue(all(i.startswith(a) for i in got["ids"]), got["ids"])
        self.assertIn(f"<{messages.FENCE}>", got["text"])
        self.assertIn("index.sparse false", got["text"])
        self.assertNotIn(mine, " ".join(got["ids"]))

        got = ask("quantum chromodynamics lattice gluon", "renormalisation scheme")
        self.assertEqual((got["ok"], got["peer"], got["ids"], got["text"]), (True, None, [], askpeer.NONE))

        self.assertTrue(ask("discord webhook titles")["ok"])
        got = ask("census tokens per call")
        self.assertFalse(got["ok"])
        self.assertIn("ask_peer_max", got["error"])
        asks = [e for e in ws.read_jsonl(ws.p("events.jsonl")) if e["event"] == "peer_ask"]
        self.assertEqual([e["peer"] for e in asks], [a, None, b])
        self.assertEqual(set(asks[0]) >= {"task", "need", "decision", "peer", "ids", "chars"}, True)
        self.assertLessEqual(asks[0]["chars"], askpeer.CHARS)


if __name__ == "__main__":
    unittest.main()
