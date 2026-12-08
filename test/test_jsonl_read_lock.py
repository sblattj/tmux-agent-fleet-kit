#!/usr/bin/env python3
"""jsonl readers wait for a writer that holds the store's LOCK_EX (issue #307).

Stdlib only, throwaway FLEET_STATE. A child process takes LOCK_EX on the store exactly as the product writers do
(fleet_mesh._append_line, _with_decisions, fleet_side._flock_rw), stops halfway through its write, and says so; the
parent then reads through the real readers. Unlocked, they returned the half state: a fragment of an inbox line that
the cursor then skipped for good, or an empty decisions.jsonl. Locked, they wait and see the whole write.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

HOLDER = r"""
import fcntl, sys, time
path, mode, first, rest = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
f = open(path, mode)
fcntl.flock(f.fileno(), fcntl.LOCK_EX)
if mode == "r+":
    f.seek(0)
    f.truncate()
f.write(first)
f.flush()
print("half", flush=True)
time.sleep(0.6)
f.write(rest)
f.flush()
fcntl.flock(f.fileno(), fcntl.LOCK_UN)
"""


class ReadLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fleet-read-lock-")
        self.old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.tmp
        import fleet_mesh
        self.mesh = fleet_mesh

    def tearDown(self):
        if self.old is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def hold(self, path, mode, first, rest):
        """Start a writer that holds LOCK_EX with only `first` written; returns once it is parked mid-write."""
        p = subprocess.Popen([sys.executable, "-c", HOLDER, path, mode, first, rest], stdout=subprocess.PIPE,
                             text=True)
        self.addCleanup(p.wait, 10)
        self.assertEqual(p.stdout.readline().strip(), "half")
        self.addCleanup(p.stdout.close)
        return p

    def test_inbox_cursor_never_skips_a_half_written_line(self):
        path = os.path.join(self.tmp, "inbox", "L.jsonl")
        os.makedirs(os.path.dirname(path))
        msg = json.dumps({"id": "m1", "from": "R", "text": "x" * 200})
        self.hold(path, "a", msg[:50], msg[50:] + "\n")
        t0 = time.monotonic()
        got = self.mesh.read_inbox("L")
        self.assertGreater(time.monotonic() - t0, 0.3, "read_inbox did not wait for the writer's lock")
        self.assertEqual(got, [json.loads(msg)])
        self.assertEqual(self.mesh.read_inbox("L"), [], "cursor must sit after the one whole line")

    def test_decisions_rewrite_in_place_never_reads_empty(self):
        path = os.path.join(self.tmp, "decisions.jsonl")
        rows = [{"id": "Q%d" % i, "status": "open", "question": "q%d" % i} for i in range(1, 4)]
        body = "".join(json.dumps(r) + "\n" for r in rows)
        with open(path, "w") as f:
            f.write(body)
        self.hold(path, "r+", "", body)  # truncated, nothing written back yet
        self.assertEqual([d["id"] for d in self.mesh.decisions()], ["Q1", "Q2", "Q3"])

    def test_ui_calls_and_revisions_readers_wait_too(self):
        import fleet_revisions
        import fleet_ui_calls
        path = os.path.join(self.tmp, "decisions.jsonl")
        body = json.dumps({"id": "Q1", "status": "open", "question": "q"}) + "\n"
        with open(path, "w") as f:
            f.write(body)
        self.hold(path, "r+", "", body)
        ctx = SimpleNamespace(mesh=self.mesh, path=lambda name: os.path.join(self.tmp, name))
        self.assertEqual([r["id"] for r in fleet_ui_calls.open_rows(ctx)], ["Q1"])
        self.hold(path, "r+", "", body)
        self.assertEqual([r["id"] for r in fleet_revisions._jsonl(path)], ["Q1"])


if __name__ == "__main__":
    unittest.main()
