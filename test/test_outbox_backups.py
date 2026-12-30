#!/usr/bin/env python3
"""The copies of the outbox lists: one before each write that changes a list, private files, no copy on a failure, and
which copies stay after a burst of quick writes."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, LivingBase  # noqa: E402

sys.path.insert(0, str(HERE.parent / "lib"))

LISTS = ("ledger", "approvals", "holds")
# The disk is full only for what is written into backups/, or the process is killed there.
DISK = r'''
import errno, os, signal
how = os.environ.get("COPY_FAILS")
opened, mine = os.open, set()
def watch(path, flags, *a, **k):
    fd = opened(path, flags, *a, **k)
    mine.discard(fd)
    if k.get("dir_fd") is not None and flags & os.O_CREAT:
        mine.add(fd)
    return fd
sync = os.fsync
def fsync(fd):
    if fd in mine:
        if how == "full":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        os.kill(os.getpid(), signal.SIGKILL)
    return sync(fd)
if how:
    os.open, os.fsync = watch, fsync
'''


class Copies(LivingBase):
    def setUp(self):
        super().setUp()
        self.kept = self.odir / "backups"

    def copies(self, kind=""):
        return sorted(p.name for p in self.kept.glob(kind + "*.copy")) if self.kept.is_dir() else []

    def lists(self):
        return json.loads(self.fleet("backups", "--json"))["backups"]

    def python(self, code, *args, rc=0, **env):
        """Code in the outbox module itself, as test code or a sub-module would call it."""
        run = "import sys; sys.path.insert(0, %r); import fleet_outbox as o\n" % str(HERE.parent / "lib")
        p = subprocess.run([sys.executable, "-c", run + code, *args], env=dict(self.env, **env), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, encoding="utf-8", timeout=120)
        self.assertEqual(p.returncode, rc, p.stderr)
        return p

    def failing(self, how):
        folder = self.root / "disk"
        folder.mkdir(exist_ok=True)
        (folder / "sitecustomize.py").write_text(DISK)
        return {"PYTHONPATH": str(folder), "COPY_FAILS": how}

    def test_each_write_that_changes_a_list_copies_what_was_there(self):
        self.ready("d1")
        old = (self.odir / "ledger.json").read_bytes()
        self.fleet("snooze", "d1", "30")
        self.assertIn(old, [(self.kept / n).read_bytes() for n in self.copies("ledger")])
        self.fleet("unsnooze", "d1")
        self.approve("d1")
        before = (self.odir / "approvals.jsonl").read_bytes()
        self.answer_with("no idea", 3)
        self.send("d1")
        self.assertIn(before, [(self.kept / n).read_bytes() for n in self.copies("approvals")])
        holds = (self.odir / "holds.json").read_bytes()
        self.ready("d2", thread="t-2", chat="Lee")
        self.fleet("copy", "d2")
        self.assertIn(holds, [(self.kept / n).read_bytes() for n in self.copies("holds")])
        rows = self.lists()
        self.assertEqual({r["list"] for r in rows}, set(LISTS))
        for r in rows:
            self.assertEqual(set(r), {"copy", "list", "at", "bytes", "rows"})
            self.assertEqual(r["bytes"], (self.kept / r["copy"]).stat().st_size)
            self.assertIsInstance(r["rows"], int)

    def test_the_other_writers_of_approvals_copy_first_too(self):
        path = self.odir / "approvals.jsonl"
        cases = {
            "several rows": "with o.Locked(): o.record_approvals([{'id': 'x', 'approval': 'p', 'used': False}, "
                            "{'id': 'x', 'approval': 'q', 'used': False}])",
            "one row": "with o.Locked(): o.record_approval({'id': 'x', 'approval': 'r', 'used': False})",
            "a takeover": "o.void_for_takeover('DECIDE')",
            "a snooze": "with o.Locked(): o.snooze.void_unused('d1', o.approval_history()[0])",
            "a repair": "o.cmd_repair_approvals(None)"}
        self.ready("d1")
        for name, code in cases.items():
            with self.subTest(name):
                path.write_text('{"id": "d1", "approval": "%s", "used": false}\n' % name.replace(" ", "-")
                                + ('{"id": "d1", "torn' if name == "a repair" else ""))
                old = path.read_bytes()
                self.python(code)
                self.assertNotEqual(path.read_bytes(), old)
                self.assertIn(old, [(self.kept / n).read_bytes() for n in self.copies("approvals")])

    def test_a_write_that_changes_nothing_makes_no_copy(self):
        self.ready("d1")
        for code in ("with o.Locked(): o.save_ledger(o.load_ledger())",) * 2:
            had, old = self.copies(), (self.odir / "ledger.json").read_bytes()
            self.python(code)
            self.assertEqual((self.odir / "ledger.json").read_bytes(), old)
            self.assertEqual(self.copies(), had)

    def test_the_same_content_as_the_newest_copy_is_not_copied_again(self):
        self.ready("d1")
        self.python("p = o.LEDGER; o.backup.before(p); o.backup.before(p)")
        self.assertEqual(len(self.copies("ledger")), len({n.rsplit("-", 1)[1] for n in self.copies("ledger")}))

    def test_folder_and_files_are_private_even_when_the_original_is_not(self):
        self.ready("d1")
        os.chmod(self.odir / "ledger.json", 0o644)
        self.kept.chmod(0o755)
        self.python("import os; os.umask(0)\nwith o.Locked():\n  d = o.load_ledger(); d['d1']['topic'] = 'x'; o.save_ledger(d)")
        self.assertEqual(stat.S_IMODE(self.kept.stat().st_mode), 0o700)
        self.assertTrue(self.copies())
        for name in self.copies():
            self.assertEqual(stat.S_IMODE((self.kept / name).stat().st_mode), 0o600)

    def test_a_full_disk_costs_the_copy_and_one_warning_not_the_write(self):
        self.ready("d1")
        had = self.copies()
        p = self.python("for n in range(3):\n  with o.Locked():\n    d = o.load_ledger(); d['d1']['topic'] = 't%d' % n; "
                        "o.save_ledger(d)", **self.failing("full"))
        self.assertEqual(p.stderr.count("WARN"), 1)
        self.assertEqual(len(p.stderr.strip().splitlines()), 1)
        self.assertEqual(self.row("d1")["topic"], "t2")
        self.assertEqual(self.copies(), had)
        self.assertEqual([x for x in os.listdir(self.kept) if x.startswith(".")], [])

    def test_a_nearly_full_disk_is_left_to_the_write(self):
        self.ready("d1")
        n = len(list((self.odir / "backups").iterdir()))
        size = (self.odir / "ledger.json").stat().st_size
        for short, more in ((1, 0), (0, 1)):
            with self.subTest(short=short):
                self.python("import types; b = o.backup; free = 2 * %d + b.SPARE - %d; "
                            "b.os.fstatvfs = lambda fd: types.SimpleNamespace(f_bavail=free, f_frsize=1); "
                            "b.before(o.LEDGER)" % (size, short))
                self.assertEqual(len(list((self.odir / "backups").iterdir())), n + more)

    def test_a_crash_mid_copy_leaves_no_partial_copy_and_the_old_list(self):
        self.ready("d1")
        had, old = self.lists(), (self.odir / "ledger.json").read_bytes()
        self.python("with o.Locked():\n  d = o.load_ledger(); d['d1']['topic'] = 'new'; o.save_ledger(d)", rc=-9,
                    **self.failing("kill"))
        self.assertEqual((self.odir / "ledger.json").read_bytes(), old)
        self.assertEqual(self.lists(), had)
        self.assertTrue([x for x in os.listdir(self.kept) if x.startswith(".new-")])  # control: it died mid-copy
        self.fleet("snooze", "d1", "30")  # and the next write goes on
        self.assertEqual(len(self.lists()), len(had) + 1)

    def test_whatever_stands_in_the_folders_place_the_write_goes_on(self):
        self.ready("d1")
        away = self.root / "away"
        away.mkdir()
        self.python("import shutil; shutil.rmtree(o.os.path.join(o.ODIR, 'backups'))")
        for n, put in enumerate((lambda: self.kept.write_text("a file"), lambda: self.kept.symlink_to(away))):
            with self.subTest(n):
                put()
                p = self.python("with o.Locked():\n  d = o.load_ledger(); d['d1']['topic'] = '%d'; o.save_ledger(d)" % n)
                self.assertEqual(p.stderr.count("WARN no backup of ledger.json"), 1)
                self.assertEqual(self.row("d1")["topic"], str(n))
                self.assertEqual(os.listdir(away), [])
                self.kept.unlink()

    def test_copies_are_never_read_as_live_data(self):
        self.ready("d1", text="A plain line.\n")
        self.lane("DECIDE", role="decide")
        self.lane("OUTBOX", role="outbox")
        paths = [("ll", "--json"), ("ll",), ("status",), ("switches",), ("show", "d1"), ("log",), ("cards", "--json")]

        def seen():
            out = [self.fleet(*x, rc=None, desk="decide" if x[0] in ("cards", "status") else None) for x in paths]
            return [re.sub(r"\d+[smh]\b", "", x) for x in out] + [self.tick()]
        seen()
        # copies that look right in every way, with drafts, approvals and holds of their own
        ledger = json.dumps({"decoy": dict(self.row("d1"), id="decoy", state="delivery-unclear", approval="ap-decoy",
                                           createdAt="2020-01-01T00:00:00Z")}).encode()
        approvals = b'{"id": "d1", "approval": "ap-decoy", "used": true, "version": "v", "fingerprint": "f", "number": 77}\n'
        body = {"ledger": ledger, "approvals": approvals, "holds": b"[]"}
        for kind in LISTS:
            (self.kept / self.name(kind, body[kind])).write_bytes(body[kind])
        self.assertEqual(sum(r["rows"] or 0 for r in self.lists() if "20260101" in r["copy"]), 2)  # control: they are good
        for text in seen():
            self.assertNotIn("decoy", text)
            self.assertNotIn("77", re.findall(r"^Send card: (\d+)", text, re.M))
        self.assertEqual(self.row("d1")["state"], "verified")
        self.approve("d1")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)
        out = subprocess.run([self.argv()[0], "export", str(self.root / "out.tar")], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=90).stdout
        self.assertTrue((self.root / "out.tar").exists() or b"decoy" not in out, out)
        for p in self.root.glob("out*"):
            self.assertNotIn(b"decoy", p.read_bytes())
        shown = self.fleet("backups")
        self.assertNotIn("A plain line", shown)
        self.assertNotIn("decoy", shown)

    def test_the_good_copy_is_still_there_after_200_quick_writes(self):
        self.ready("good-1")
        good = (self.odir / "ledger.json").read_bytes()
        self.later(90)
        self.python("with o.Locked():\n  for n in range(200):\n    o.save_ledger(o.living.Ledger({'made-up': {'id': 'made-up', "
                    "'state': 'drafted', 'chat': 'c', 'topic': str(n)}}))")
        self.assertEqual(set(self.ledger()), {"made-up"})
        self.assertLess(len(self.copies("ledger")), 80)
        kept = [n for n in self.copies("ledger") if (self.kept / n).read_bytes() == good]
        self.assertEqual(len(kept), 1)
        self.fleet("restore", kept[0], "--apply", desk="human", **self.restore_on())
        self.assertEqual(self.row("good-1")["state"], "dropped")  # there again, and closed as every open draft
        self.assertIn("made-up", self.ledger())

    def test_a_write_of_the_same_bytes_doesnt_make_the_content_look_new(self):
        self.ready("d1")
        good = (self.odir / "ledger.json").read_bytes()
        self.later(3600)
        self.python("with o.Locked(): o.save_ledger(o.load_ledger())")  # changes nothing, but the file's time is new
        self.assertEqual((self.odir / "ledger.json").read_bytes(), good)
        self.fleet("snooze", "d1", "30")
        newest = sorted(self.copies("ledger"))[-1]
        self.assertEqual((self.kept / newest).read_bytes(), good)
        self.assertGreaterEqual(int(newest.split("Z-")[1].split("-")[0]), 3600 * 1000)

    def later(self, seconds):
        """That much time goes by: every copy, and the list written after it, is that much older."""
        for n in self.copies():
            kind, at, rest = n.split("-", 2)
            then = datetime.datetime.strptime(at, "%Y%m%dT%H%M%S.%fZ") - datetime.timedelta(seconds=seconds)
            os.rename(self.kept / n, self.kept / ("%s-%sZ-%s" % (kind, then.strftime("%Y%m%dT%H%M%S.%f"), rest)))

    @staticmethod
    def name(kind, data, at="20260101T000000.000000", stood=5):
        return "%s-%sZ-%d-%s.copy" % (kind, at, stood, hashlib.sha256(data).hexdigest()[:16])


class Plan(unittest.TestCase):
    """Which copies go, with made-up times: at and now are microseconds, stood is milliseconds."""
    NOW = 1_800_000_000 * 10 ** 6

    def setUp(self):
        import fleet_outbox_backup
        self.b = fleet_outbox_backup

    def make(self, *ages_and_stood, size=100):
        return [{"name": "c%04d" % n, "at": self.NOW - int(age * 1e6), "stood": int(stood * 1000), "size": size}
                for n, (age, stood) in enumerate(ages_and_stood)]

    def stay(self, entries, **kw):
        gone = self.b.plan(entries, self.NOW, **kw)
        return [e["name"] for e in entries if e["name"] not in gone]

    def each_write(self, ages_and_stood, **kw):
        """As in real life: the plan runs after every copy."""
        have = []
        for e in self.make(*ages_and_stood):
            have.append(e)
            gone = self.b.plan(have, e["at"], **kw)
            have = [x for x in have if x["name"] not in gone]
        return [e["name"] for e in have]

    def test_the_newest_stay(self):
        names = self.stay(self.make(*[(1000 - n, 1) for n in range(300)]))
        self.assertEqual(names[-20:], ["c%04d" % n for n in range(280, 300)])
        self.assertLess(len(names), 40)

    def test_a_burst_never_pushes_out_what_stood_before_it(self):
        for before in (.5, 5, 60, 3600):  # also when the writes before the burst came quickly themselves
            normal = [(40 * before - n * before + 100, before) for n in range(30)]
            for burst in (21, 200, 1000):
                with self.subTest(before=before, burst=burst):
                    names = self.each_write(normal + [(90 - n * .05, .05) for n in range(burst)])
                    self.assertLessEqual({"c%04d" % n for n in range(11, 30)}, set(names))  # not only the last one
                    self.assertLess(len(names), 90)

    def test_normal_writes_after_a_burst_leave_the_copies_an_hour_and_a_day_apart(self):
        good = [(3 * 3600, 7200)]
        names = self.each_write(good + [(2.9 * 3600 - n * .1, .1) for n in range(200)] + [(9000 - n * 60, 60) for n in range(140)])
        self.assertIn("c0000", names)
        hourly = self.each_write([(3600 * (40 - n), 3600) for n in range(40)] + [(60 - n, 3601) for n in range(30)])
        self.assertGreaterEqual(len([n for n in hourly if n < "c0040"]), 22)
        daily = self.each_write([(86400 * (30 - n), 86400) for n in range(30)] + [(60 - n, 86401) for n in range(30)])
        self.assertGreaterEqual(len([n for n in daily if n < "c0030"]), 13)
        self.assertNotIn("c0001", daily)

    def test_over_the_size_limit_the_burst_goes_first_and_the_spaced_ones_last(self):
        ages = [(3600 * (6 - n), 3600) for n in range(4)] + [(60 - n * .1, .1) for n in range(100)]
        spaced = ["c0000", "c0001", "c0002", "c0003"]
        for limit in (2400, 1000, 700):
            names = self.stay(self.make(*ages), limit=limit)
            self.assertLessEqual(len(names) * 100, limit)
            self.assertEqual([n for n in names if n < "c0004"], spaced)
            self.assertEqual(names[-1], "c0103")  # the newest
        self.assertEqual(self.stay(self.make(*ages), limit=1)[-2:], ["c0003", "c0103"])  # the last before the burst
        self.assertEqual(len(self.stay(self.make(*ages), limit=1)), self.b.FLOOR)


if __name__ == "__main__":
    unittest.main()
