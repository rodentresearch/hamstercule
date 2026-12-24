"""Atomic replacement of the node's state copy during Node.materialise(dest, clean=True)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("HAM_NO_ASK", "1")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hamstercule import node as nodemod  # noqa: E402
from hamstercule.ws import WS, HamError, Workspace  # noqa: E402


def tmpdir(test) -> Path:
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def make_node(test) -> nodemod.Node:
    proj = tmpdir(test)
    (proj / ".ham-node").mkdir()
    (proj / ".ham-node" / "node.json").write_text(
        json.dumps({"name": "n1", "remote": "origin", "hub": "http://127.0.0.1:9", "token": "x", "harness": "claude"})
    )
    return nodemod.Node(proj)


def make_tar(name: str, extra_files: int = 0) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        def add_file(rel: str, data: bytes):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        di = tarfile.TarInfo(WS)
        di.type = tarfile.DIRTYPE
        di.mode = 0o755
        tf.addfile(di)
        add_file(f"{WS}/config.toml", f'[problem]\nname = "{name}"\n'.encode())
        add_file(f"{WS}/version.txt", f"{name}\n".encode())
        for i in range(extra_files):
            add_file(f"{WS}/board/T{i:03d}.json", json.dumps({"id": f"T{i:03d}", "version": name}).encode())
    return buf.getvalue()


def leftovers(dest: Path) -> list[str]:
    return sorted(p.name for p in dest.iterdir() if p.name.startswith((f"{WS}.tmp.", f"{WS}.old.")))


class StateSwap(unittest.TestCase):
    def test_reader_never_sees_missing_or_partial_state_during_refresh(self):
        n = make_node(self)
        state = n.dir / "state"
        tars = [make_tar("v1", extra_files=80), make_tar("v2", extra_files=80)]
        n.materialise(state, clean=True, tar=tars[0])

        stop = threading.Event()
        errors = []
        reads = 0

        def reader():
            nonlocal reads
            while not stop.is_set():
                try:
                    ws = Workspace(state)
                    name = ws.cfg["problem"]["name"]
                    if name not in ("v1", "v2"):
                        errors.append(f"unexpected name: {name!r}")
                    reads += 1
                except Exception as e:
                    errors.append(f"{type(e).__name__}: {e}")

        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(40):
                n.materialise(state, clean=True, tar=tars[i % 2])
        finally:
            stop.set()
            t.join(timeout=10)

        self.assertGreater(reads, 0)
        self.assertEqual(errors, [])
        self.assertEqual(leftovers(state), [])

    def test_failed_refresh_keeps_old_copy_and_leaves_no_folders(self):
        n = make_node(self)
        state = n.dir / "state"
        n.materialise(state, clean=True, tar=make_tar("old", extra_files=10))

        real_unpack = nodemod.unpack

        def half_fail(data, dest):
            p = Path(dest) / WS
            p.mkdir(parents=True, exist_ok=True)
            (p / "partial.txt").write_text("half")
            raise HamError("boom halfway")

        with patch.object(nodemod, "unpack", half_fail):
            with self.assertRaises(HamError):
                n.materialise(state, clean=True, tar=make_tar("new"))

        self.assertEqual(Workspace(state).cfg["problem"]["name"], "old")
        self.assertEqual(leftovers(state), [])

        # Truncated archive and archive missing .hamstercule leave old state intact too.
        with self.assertRaises(HamError):
            n.materialise(state, clean=True, tar=b"not a tar")
        self.assertEqual(Workspace(state).cfg["problem"]["name"], "old")

        empty_buf = io.BytesIO()
        with tarfile.open(fileobj=empty_buf, mode="w:"):
            pass
        with self.assertRaises(HamError):
            n.materialise(state, clean=True, tar=empty_buf.getvalue())
        self.assertEqual(Workspace(state).cfg["problem"]["name"], "old")
        self.assertEqual(leftovers(state), [])

        # Sanity: real unpack works again after failures.
        with patch.object(nodemod, "unpack", real_unpack):
            ws = n.materialise(state, clean=True, tar=make_tar("recovered"))
        self.assertEqual(ws.cfg["problem"]["name"], "recovered")
        self.assertEqual(leftovers(state), [])

    def test_local_only_files_are_dropped_with_clean_and_kept_without_clean(self):
        n = make_node(self)
        state = n.dir / "state"
        n.materialise(state, clean=True, tar=make_tar("v1"))
        (state / WS / "local_only.txt").write_text("drop me")
        (state / "outside.txt").write_text("keep me")

        ws = n.materialise(state, clean=False, tar=make_tar("v2"))
        self.assertEqual(ws.cfg["problem"]["name"], "v2")
        self.assertTrue((state / WS / "local_only.txt").exists())

        ws = n.materialise(state, clean=True, tar=make_tar("v3"))
        self.assertEqual(ws.cfg["problem"]["name"], "v3")
        self.assertFalse((state / WS / "local_only.txt").exists())
        self.assertEqual((state / "outside.txt").read_text(), "keep me")
        self.assertEqual(leftovers(state), [])

    def test_repairs_and_cleans_leftovers_from_interrupted_refresh(self):
        n = make_node(self)
        state = n.dir / "state"
        n.materialise(state, clean=True, tar=make_tar("v1"))
        (state / f"{WS}.tmp.99999.1.deadbeef").mkdir()
        (state / f"{WS}.tmp.99999.1.deadbeef" / "junk").write_text("x")
        (state / f"{WS}.old.99999.1.cafebabe").mkdir()
        (state / f"{WS}.old.99999.1.cafebabe" / "old").write_text("y")

        ws = n.materialise(state, clean=True, tar=make_tar("v2"))
        self.assertEqual(ws.cfg["problem"]["name"], "v2")
        self.assertEqual(leftovers(state), [])

        # If a fallback swap was killed between its two renames, restore the old copy before unpacking.
        old_backup = state / f"{WS}.old.88888.1.feedface"
        os.rename(state / WS, old_backup)
        with self.assertRaises(HamError):
            n.materialise(state, clean=True, tar=b"bad tar")
        self.assertEqual(Workspace(state).cfg["problem"]["name"], "v2")
        self.assertEqual(leftovers(state), [])

    def test_two_processes_refreshing_concurrently_leave_valid_state_and_no_leftovers(self):
        n = make_node(self)
        state = n.dir / "state"
        n.materialise(state, clean=True, tar=make_tar("seed", extra_files=40))

        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from pathlib import Path; "
            "from hamstercule import node as nodemod; "
            "import tests.test_state_swap as t; "
            "n = nodemod.Node(Path(sys.argv[2])); "
            "tar = t.make_tar(sys.argv[3], extra_files=40); "
            "[n.materialise(n.dir / 'state', clean=True, tar=tar) for _ in range(15)]"
        )
        repo = str(HERE.parent)
        procs = [
            subprocess.Popen([sys.executable, "-c", script, repo, str(n.proj), name],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for name in ("procA", "procB")
        ]
        errors = []
        while any(p.poll() is None for p in procs):
            try:
                name = Workspace(state).cfg["problem"]["name"]
                if name not in ("seed", "procA", "procB"):
                    errors.append(f"unexpected name: {name!r}")
            except Exception as e:
                errors.append(f"{type(e).__name__}: {e}")

        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, msg=f"stdout={out}\nstderr={err}")
        self.assertEqual(errors, [])
        self.assertIn(Workspace(state).cfg["problem"]["name"], ("procA", "procB"))
        self.assertEqual(leftovers(state), [])

    def test_fallback_swap_replaces_and_rolls_back_on_error(self):
        n = make_node(self)
        state = n.dir / "state"
        n.materialise(state, clean=True, tar=make_tar("v1"))
        with patch.object(nodemod, "_exchange_paths", return_value=False):
            ws = n.materialise(state, clean=True, tar=make_tar("v2"))
        self.assertEqual(ws.cfg["problem"]["name"], "v2")
        self.assertEqual(leftovers(state), [])

        real_rename = os.rename
        calls = 0

        def fail_second(src, dst):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("rename failed")
            return real_rename(src, dst)

        with patch.object(nodemod, "_exchange_paths", return_value=False):
            with patch.object(os, "rename", side_effect=fail_second):
                with self.assertRaises(OSError):
                    n.materialise(state, clean=True, tar=make_tar("v3"))
        self.assertEqual(Workspace(state).cfg["problem"]["name"], "v2")
        self.assertEqual(leftovers(state), [])


if __name__ == "__main__":
    unittest.main()
