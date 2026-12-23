"""A compute job's upload counts against its owner's blob quota until the job ends, and goes soon after (T049)."""
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]

from hamstercule import library  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
from test_board import BoardTeam  # noqa: E402

DAY = 86400


class JobUploads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = BoardTeam(tmp.name, names=("alice", "bob"))
        self.addCleanup(self.t.close)
        self.ws, self.broker, self.alice = self.t.hub.ws, self.t.hub.compute, self.t.nodes["alice"]
        self.ws.cfg["team"]["blob_quota_mb"] = 1
        self.ws.p("local", "cluster.toml").write_text('[executors.box]\nagent = "x"\nhost = "h"\ncpus = 4\n')

    def send(self, sha):
        return self.alice.http("POST", "/v1/compute/jobs", {"cmd": "true", "tar": sha})["job"]

    def beat(self, *finished):
        return self.broker.beat("box", {"load": 0, "free_ram_gb": 64, "cpus": 4}, finished)

    def end(self, jid, **result):
        for _ in range(5):
            if self.broker.get(jid)["state"] != "queued":
                break
            self.beat()
        self.assertEqual(self.broker.get(jid)["state"], "placed")
        self.beat({"id": jid, "exit": 0, **result})

    def there(self, sha):
        return library.blob_path(self.ws, sha).exists()

    def collect(self, later=0):
        self.t.clock += later
        with self.ws.lock():
            return library.collect(self.ws, self.t.clock)

    def owner(self):
        return self.t.hub.owner(self.t.hub.team(), "alice")

    def test_jobs_one_after_another_never_fill_the_quota(self):
        for i in range(5):                                      # 3 MB in all, of 1 MB allowed
            sha = self.alice.put_blob(bytes([i]) * 600_000)
            jid = self.send(sha)
            with self.assertRaisesRegex(HamError, "stop counting when the job ends"):
                self.alice.put_blob(b"x" * 600_000)             # while the job lives, its files count
            self.end(jid)
            self.assertEqual(library.used(self.ws, self.owner()), 0)
            self.t.clock += library.SPENT_GRACE + 1
            self.beat()                                         # any later beat removes them
            self.assertFalse(self.there(sha))
        self.assertEqual(len(self.broker.load()["jobs"]), 5)    # the jobs themselves stay

    def test_files_another_job_uses_stay_until_that_one_ends(self):
        sha = self.alice.put_blob(b"shared")
        a, b = self.send(sha), self.send(sha)
        self.end(a)
        self.collect(2 * DAY)
        self.assertEqual(self.alice.get_blob(sha), b"shared")
        for _ in range(5):
            if self.broker.get(b)["state"] == "placed":
                break
            self.beat()
        self.beat({"id": b, "exit": None, "nospace": True, "error": "no space left"})      # back in the queue
        self.assertTrue(self.broker.get(b)["requeued"])
        self.collect(2 * DAY)
        self.assertEqual(self.alice.get_blob(sha), b"shared")
        self.broker.cancel(b, "alice")
        self.assertEqual(library.used(self.ws, self.owner()), 0)
        self.assertEqual(self.collect(library.SPENT_GRACE + 1), 1)

    def test_an_upload_whose_job_is_not_sent_yet_outlives_a_finished_job_with_the_same_files(self):
        for put in (self.alice.put_blob, lambda data: library.put_blob(self.ws, data)):    # a node's, the hub's own
            for again_first in (True, False):                   # uploaded again before the first job ends, or after
                with self.subTest(again_first=again_first):
                    sha = put(b"same")
                    a = self.send(sha)
                    if again_first:
                        put(b"same")
                    self.end(a)
                    if not again_first:
                        put(b"same")
                    self.collect(3600)
                    self.beat()
                    self.assertTrue(self.there(sha))
                    self.end(self.send(sha))
                    self.assertEqual(self.collect(library.SPENT_GRACE + 1), 1)

    def test_outputs_are_fetched_after_the_input_is_gone(self):
        sha, out = self.alice.put_blob(b"input"), self.t.nodes["bob"].put_blob(b"output")
        jid = self.send(sha)
        self.end(jid, outputs={"o.txt": out})
        self.collect(2 * DAY)
        self.assertFalse(self.there(sha))
        with self.ws.lock():                                    # as a job of a task: what `ham compute fetch` reads
            st = self.broker.load()
            st["jobs"][jid]["task"] = "T001.do"
            self.broker.save(st)
        self.assertEqual([j["outputs"] for j in self.broker.kept("T001.do")], [{"o.txt": out}])
        self.assertEqual(self.alice.get_blob(out), b"output")

    def test_attachments_stay_and_an_unused_upload_has_its_day(self):
        kept, unused = self.alice.put_blob(b"kept"), self.alice.put_blob(b"unused")
        with self.ws.lock():
            library.share(self.ws, "note", "with a file", "x", by="alice",
                          attachments=[{"name": "a.bin", "sha256": kept}])
        self.end(self.send(kept))                               # a job used the entry's file too
        self.assertEqual(self.collect(DAY - 60), 0)
        self.assertTrue(self.there(unused))
        self.assertEqual(self.collect(120), 1)
        self.assertEqual((self.there(kept), self.there(unused)), (True, False))

    def test_a_refused_upload_leaves_what_a_job_not_sent_yet_waits_for(self):
        self.alice.put_blob(b"x" * 600_000)
        sha = library.put_blob(self.ws, b"y" * 600_000)         # the hub's own, for a job it is about to send
        with contextlib.suppress(HamError):
            self.alice.put_blob(b"y" * 600_000)
        self.assertTrue(self.there(sha))


if __name__ == "__main__":
    unittest.main()
