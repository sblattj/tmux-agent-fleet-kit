"""A decisions-store write failure must leave the previous snapshot readable."""
import hashlib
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

    def aside(self, kind="pending.unusable-"):
        return sorted(Path(self.temp.name).glob("decisions.jsonl.%s*" % kind))

    def python(self, code):
        return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n"
                               "import fleet_mesh as mesh, fleet_decision_store as store\n" + code, str(LIB)],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def answer(self, before=""):
        return self.python(before + "\nmesh.update_decision('Q2', lambda row: row.update(status='answered'))")

    def journal(self, **changes):
        new = ORIGINAL.replace(b"open", b"done")
        meta = {"token": "ab" * 16, "old_size": len(ORIGINAL), "old": hashlib.sha256(ORIGINAL).hexdigest(),
                "new": hashlib.sha256(new).hexdigest()}
        meta.update(changes)
        return json.dumps(meta).encode() + b"\n" + new

    def test_unusable_recovery_copy_is_set_aside_once(self):
        pending = self.store.with_suffix(".jsonl.pending")
        rows = [json.loads(line) for line in ORIGINAL.splitlines()]
        contents = {
            "empty": b"", "bad JSON": b"{oops", "not UTF-8": b"\xff\xfe\n", "array": b"[]\n" + ORIGINAL,
            "no token": self.journal(token=None), "bad token": self.journal(token="../x"),
            "size is text": self.journal(old_size="x"), "negative size": self.journal(old_size=-5),
            "truncated rows": self.journal()[:-9], "directory": None, "named pipe": None, "unreadable": self.journal(),
        }
        for count, (name, data) in enumerate(contents.items(), 1):
            with self.subTest(name):
                if name == "unreadable" and os.geteuid() == 0:
                    self.skipTest("root can read every file")
                self.store.write_bytes(ORIGINAL)
                if name == "directory":
                    pending.mkdir()
                elif name == "named pipe":
                    os.mkfifo(pending)
                else:
                    pending.write_bytes(data)
                    pending.chmod(0 if name == "unreadable" else 0o600)
                before = set(self.aside())
                self.assertEqual(self.read(), rows)
                self.assertFalse(os.path.lexists(pending))
                new = set(self.aside()) - before
                self.assertEqual((len(new), len(self.aside())), (1, count))
                path = new.pop()
                if data is not None:
                    path.chmod(0o600)
                    self.assertEqual(path.read_bytes(), data)
                self.assertEqual(self.store.read_bytes(), ORIGINAL)
                self.assertEqual(self.read(), rows)
                log = (Path(self.temp.name) / "log" / "fleet.log").read_text()
                self.assertEqual(log.count(str(path)), 1)
                run = self.answer()
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual([row["status"] for row in self.read()], ["open", "answered"])
        self.assertEqual(self.aside("torn"), [], "a whole store needs no raw copy")

    def test_a_writer_alone_sets_an_unusable_copy_aside(self):
        self.store.with_suffix(".jsonl.pending").write_bytes(b"")
        run = self.answer()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([row["status"] for row in self.read()], ["open", "answered"])
        self.assertEqual(len(self.aside()), 1)

    def test_a_copy_that_cannot_be_moved_stops_writes_but_not_reads(self):
        fail = """
import os
rename = os.rename
def refuse(old, new):
    if ".unusable-" in str(new):
        raise PermissionError(1, "test rename refused")
    return rename(old, new)
os.rename = refuse
"""
        pending = self.store.with_suffix(".jsonl.pending")
        pending.write_bytes(b"")
        for _ in range(2):
            run = self.python(fail + "print(','.join(row['id'] for row in mesh.decisions()))")
            self.assertEqual((run.returncode, run.stdout.strip()), (0, "Q1,Q2"), run.stderr)
        run = self.answer(fail)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(str(pending), run.stderr)
        self.assertEqual(self.store.read_bytes(), ORIGINAL)
        self.assertEqual(pending.read_bytes(), b"")

    def test_torn_store_with_an_unusable_copy_keeps_its_bytes(self):
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        torn = self.store.read_bytes()
        pending = self.store.with_suffix(".jsonl.pending")
        pending.write_bytes(pending.read_bytes()[:-9])
        damaged = pending.read_bytes()
        full = """
import errno, os
real = os.open
def no_space(path, *args, **kwargs):
    if ".torn" in str(path):
        raise OSError(errno.ENOSPC, "test disk full")
    return real(path, *args, **kwargs)
os.open = no_space
"""
        ask = "\nmesh.append_decision({'question': 'Next?', 'from': 'lane-a', 'status': 'open'})"
        run = self.python(full + "mesh.decisions()")
        self.assertEqual(run.returncode, 0, run.stderr)
        run = self.python(full + ask)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(str(pending), run.stderr)
        self.assertEqual((self.store.read_bytes(), pending.read_bytes()), (torn, damaged))
        self.assertEqual((self.aside(), self.aside("torn")), ([], []))

        self.read()
        self.assertEqual([path.read_bytes() for path in self.aside("torn")], [torn])
        self.assertEqual([path.read_bytes() for path in self.aside()], [damaged])
        self.assertEqual(self.store.read_bytes(), torn)
        run = self.python(ask)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.read()[-1]["question"], "Next?")
        self.assertEqual([path.read_bytes() for path in self.aside("torn")], [torn])

    def test_a_temporary_error_leaves_a_good_copy_in_place(self):
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        run = self.python("""
import errno, os
real = os.open
def busy(path, *args, **kwargs):
    if str(path).endswith(".pending"):
        raise OSError(errno.EMFILE, "test too many open files")
    return real(path, *args, **kwargs)
os.open = busy
mesh.decisions()
""")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.aside(), [])
        self.assertEqual(self.read()[0]["answer"], "x" * (1024 * 1024))

    def test_a_disk_read_error_leaves_the_copy_of_a_torn_store_in_place(self):
        fail = """
import errno, os
real = os.open
def bad_disk(path, *args, **kwargs):
    if str(path).endswith(".pending") and not args[0] & os.O_CREAT:
        raise OSError(errno.EIO, "test disk read error")
    return real(path, *args, **kwargs)
os.open = bad_disk
"""
        run = self.write("commit-kill")
        self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
        pending = self.store.with_suffix(".jsonl.pending")
        torn, good = self.store.read_bytes(), pending.read_bytes()
        run = self.python(fail + "mesh.decisions()")
        self.assertEqual(run.returncode, 0, run.stderr)
        run = self.answer(fail)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(str(pending), run.stderr)
        self.assertEqual((self.store.read_bytes(), pending.read_bytes()), (torn, good))
        self.assertEqual((self.aside(), self.aside("torn")), ([], []))

        pending.write_bytes(good[:-9])  # control: damaged rows are no read error
        self.read()
        self.assertEqual([path.read_bytes() for path in self.aside()], [good[:-9]])

        self.store.write_bytes(torn)
        pending.write_bytes(good)
        rows = self.read()
        self.assertEqual([row["id"] for row in rows], ["Q1", "Q2"])
        self.assertEqual(rows[0]["answer"], "x" * (1024 * 1024))

        pending.write_bytes(self.journal())  # a whole store loses nothing without its copy
        run = self.answer(fail)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(self.aside()), 2)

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
