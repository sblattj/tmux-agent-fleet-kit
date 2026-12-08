"""A decisions-store write failure must leave the previous snapshot readable."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest


LIB = Path(__file__).resolve().parents[1] / "lib"
ORIGINAL = b'{"id": "Q1", "status": "open"}\n{"id": "Q2", "status": "open"}\n'
WRITER = """
import errno, os, resource, signal, sys
sys.path.insert(0, sys.argv[1])
import fleet_mesh as mesh

mode = sys.argv[2]
if mode in ("error", "kill"):
    if mode == "kill":
        def die(signum, frame):
            os.kill(os.getpid(), signal.SIGKILL)
        signal.signal(signal.SIGXFSZ, die)
    else:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))

if mode in ("commit-kill", "commit-error", "marker-error", "marker-kill", "rollback-kill"):
    import fleet_decision_store as store
    inode = os.stat(mesh._decisions_path()).st_ino
    write = store._write
    if mode == "rollback-kill":
        sync = store._sync
        rollback = False
        def fail_after_trim(stream):
            global rollback
            stat = os.fstat(stream.fileno())
            if stat.st_ino == inode and stat.st_size > 4096 and not rollback:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) == b"\\n":
                    stream.seek(-2, os.SEEK_END)
                    if stream.read(1) == b"}":
                        rollback = True
                        raise OSError(errno.ENOSPC, "injected after truncating away the marker")
            sync(stream)
        store._sync = fail_after_trim
    def interrupt(stream, offset, data):
        if mode == "rollback-kill" and rollback and offset == 0 and os.fstat(stream.fileno()).st_ino == inode:
            write(stream, offset, data[:32])
            os.kill(os.getpid(), signal.SIGKILL)
        writing_marker = offset != 0 and mode.startswith("marker")
        writing_snapshot = offset == 0 and mode.startswith("commit")
        if (writing_marker or writing_snapshot) and os.fstat(stream.fileno()).st_ino == inode and len(data) > 4096:
            write(stream, offset, data[:4096])
            if mode.endswith("kill"):
                os.kill(os.getpid(), signal.SIGKILL)
            raise OSError(errno.ENOSPC, "injected while overwriting the store")
        return write(stream, offset, data)
    store._write = interrupt

def grow(row):
    row["answer"] = "x" * (1024 * 1024)
try:
    mesh.update_decision("Q1", grow)
except OSError as exc:
    expected = {"error": errno.EFBIG, "commit-error": errno.ENOSPC, "marker-error": errno.ENOSPC}
    if exc.errno != expected.get(mode):
        raise
    sys.exit(19)
"""


class AtomicDecisionStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name) / "decisions.jsonl"
        self.store.write_bytes(ORIGINAL)
        self.env = dict(os.environ, FLEET_STATE=self.temp.name)

    def write(self, mode):
        return subprocess.run(
            [sys.executable, "-c", WRITER, str(LIB), mode],
            env=self.env, capture_output=True, text=True, timeout=15,
        )

    def test_partial_write_error_keeps_original(self):
        run = self.write("error")
        self.assertEqual(run.returncode, 19, run.stderr)
        self.assertEqual(self.store.read_bytes(), ORIGINAL)

    def test_kill_during_partial_write_keeps_original(self):
        run = self.write("kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        self.assertEqual(self.store.read_bytes(), ORIGINAL)

    def start_reader(self, mode=False):
        reader = """
import builtins, errno, json, sys
sys.path.insert(0, sys.argv[1])
import fleet_mesh as mesh
if sys.argv[2] == "audit":
    import fleet_decision_store as store
    overwrite = store._overwrite
    def audited(stream, snapshot):
        with open(mesh._decisions_path() + ".repairs", "ab") as audit:
            audit.write(b"repaired\\n")
        overwrite(stream, snapshot)
    store._overwrite = audited
if sys.argv[2] == "True":
    real_open = builtins.open
    def guarded_open(path, mode="r", *args, **kwargs):
        if path == mesh._decisions_path() + ".lock":
            raise OSError(errno.ENOSPC, "test unavailable sidecar lock")
        if path == mesh._decisions_path() and "+" in mode:
            raise OSError(errno.EROFS, "test read-only store")
        return real_open(path, mode, *args, **kwargs)
    mesh.open = guarded_open
print(json.dumps(mesh.decisions()))
"""
        return subprocess.Popen(
            [sys.executable, "-c", reader, str(LIB), str(mode)],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def finish_reader(self, process):
        stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, stderr)
        return json.loads(stdout)

    def read(self, read_only=False):
        return self.finish_reader(self.start_reader(read_only))

    def test_marker_error_and_interrupted_marker_leave_old_rows(self):
        for mode, code in (("marker-error", 19), ("marker-kill", -signal.SIGKILL)):
            with self.subTest(mode=mode):
                run = self.write(mode)
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertEqual(self.read(), [json.loads(line) for line in ORIGINAL.splitlines()])
                self.assertEqual(self.store.read_bytes(), ORIGINAL)
                self.assertFalse(self.store.with_suffix(".jsonl.pending").exists())

    def test_pr_loop_reads_recovery_without_changing_store(self):
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        torn = self.store.read_bytes()
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); import fleet_pr_loop as loop; "
             "assert loop.open_calls(['Q1', 'Q2']) == ['Q1', 'Q2']",
             str(LIB)],
            env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store.read_bytes(), torn)

    def test_store_readers_see_recovered_snapshot(self):
        self.store.write_bytes(
            b'{"id":"Q1","from":"lane-a","status":"open"}\n'
            b'{"id":"Q2","from":"lane-b","status":"open"}\n'
        )
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        torn = self.store.read_bytes()
        pending = self.store.with_suffix(".jsonl.pending")
        journal = pending.read_bytes()
        probe = """
import json, os, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from fleet_doctor import read_calls
from fleet_revisions import all_rows
from fleet_ui_lanes import _waiting_on
from fleet_calls_table import display_rows
from fleet_decisions_doctor import backup
import fleet_pr_lanes
from contextlib import nullcontext
from pathlib import Path

state = os.environ["FLEET_STATE"]
ctx = SimpleNamespace(path=lambda name: os.path.join(state, name))
reader = sys.argv[2]
if reader == "doctor":
    rows, why, fix = read_calls()
    assert why is None, why
    assert [row["id"] for row in rows] == ["Q1", "Q2"], rows
elif reader == "revisions":
    assert [row["id"] for row in all_rows(state=state)] == ["Q1", "Q2"]
elif reader == "lanes":
    assert _waiting_on(ctx) == {"lane-a", "lane-b"}
elif reader == "calls":
    warnings = set()
    assert [row["id"] for row in display_rows(warnings)] == ["Q1", "Q2"], warnings
    assert not warnings, warnings
elif reader == "backup":
    saved = Path(backup(), "decisions.jsonl")
    assert [json.loads(line)["id"] for line in saved.read_bytes().splitlines()] == ["Q1", "Q2"]
else:
    fleet_pr_lanes.receipts_quiet = lambda key: nullcontext(False)
    with fleet_pr_lanes.receipts_after_decisions("example/project#1") as (rows, appeared):
        assert [row["id"] for row in rows] == ["Q1", "Q2"]
        assert not appeared
"""
        for reader in ("doctor", "revisions", "lanes", "calls", "backup", "handoff"):
            with self.subTest(reader=reader):
                result = subprocess.run(
                    [sys.executable, "-c", probe, str(LIB), reader],
                    env=self.env, capture_output=True, text=True, timeout=3,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.store.read_bytes(), torn)
                self.assertEqual(pending.read_bytes(), journal)

    def test_kill_during_rollback_after_truncate_recovers(self):
        run = self.write("rollback-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        rows = self.read()
        self.assertEqual([row["id"] for row in rows], ["Q1", "Q2"])
        self.assertEqual(rows[0]["answer"], "x" * (1024 * 1024))

    def test_two_readers_repair_once(self):
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        readers = [self.start_reader("audit") for _ in range(2)]
        for process in readers:
            self.assertEqual(self.finish_reader(process)[0]["answer"], "x" * (1024 * 1024))
        repairs = self.store.with_suffix(".jsonl.repairs")
        self.assertEqual(repairs.read_text(), "repaired\n")

    def test_error_after_staging_restores_original(self):
        inode = self.store.stat().st_ino
        run = self.write("commit-error")
        self.assertEqual(run.returncode, 19, run.stderr)
        self.assertEqual(self.store.read_bytes(), ORIGINAL)
        self.assertEqual(self.store.stat().st_ino, inode)
        self.assertFalse(self.store.with_suffix(".jsonl.pending").exists())

    def test_kill_after_staging_recovers_even_read_only(self):
        inode = self.store.stat().st_ino
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        torn = self.store.read_bytes()
        self.assertNotEqual(torn, ORIGINAL)
        self.assertEqual(self.read(read_only=True)[0]["answer"], "x" * (1024 * 1024))
        self.assertEqual(self.store.read_bytes(), torn)
        self.assertEqual(self.read()[1], {"id": "Q2", "status": "open"})
        self.assertEqual(self.store.stat().st_ino, inode)
        self.assertFalse(self.store.with_suffix(".jsonl.pending").exists())

    def test_legacy_writer_on_open_inode_supersedes_recovery(self):
        import fcntl
        # Acquire the legacy lock only after the interrupted writer exits.
        # Older servers can have the same descriptor open before it starts.
        with self.store.open("r+b") as legacy:
            run = self.write("commit-kill")
            self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
            fcntl.flock(legacy.fileno(), fcntl.LOCK_EX)
            later = ORIGINAL + b'{"id": "Q3", "status": "open"}\n'
            legacy.write(later)
            legacy.truncate()
        self.assertEqual([row["id"] for row in self.read()], ["Q1", "Q2", "Q3"])
        self.assertEqual(self.store.read_bytes(), later)
        self.assertEqual(len(list(Path(self.temp.name).glob("*.pending.conflict-*"))), 1)

    def test_success_replaces_every_row(self):
        run = self.write("success")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            self.store.read_bytes(),
            b'{"id": "Q1", "status": "open", "answer": "' + b"x" * (1024 * 1024)
            + b'"}\n{"id": "Q2", "status": "open"}\n',
        )


if __name__ == "__main__":
    unittest.main()
