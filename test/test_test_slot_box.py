"""The box check and `fleet test-slot run-many` (bin/fleet-test-slot, test/run_all.py, bin/fleet-release-gate; issue
#1232): nothing new starts while the box is short of memory or too busy, one test always goes on, a gate that runs is
left alone, and many commands side by side stay inside one slot.

Every box here is made up: FLEET_TEST_BOX_READING names a file with its numbers, so no case needs or makes a full one.
"""
import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SLOT = os.path.join(ROOT, "bin", "fleet-test-slot")
GATE = os.path.join(ROOT, "bin", "fleet-release-gate")
ROOM = {"free_gb": 60, "total_gb": 128, "load": 3, "cores": 18}
NO_MEMORY = dict(ROOM, free_gb=5)
NO_CPU = dict(ROOM, load=80)


def wait_for(pred, secs=30):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def load_slot():
    """The tool as a module of its own, so each test has a fresh cache and a fresh list of what was said."""
    loader = importlib.machinery.SourceFileLoader("slot_under_test", SLOT)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("slot_under_test", loader))
    with mock.patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(mod)
    return mod


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="test_slot_box."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.reading = os.path.join(self.tmp, "box.json")
        self.box(ROOM)

    def box(self, numbers):
        text = numbers if isinstance(numbers, str) else json.dumps(numbers)
        Path(self.reading + ".new").write_text(text)
        os.replace(self.reading + ".new", self.reading)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FLEET_", "TMUX", "STUB_", "TAFK_GATE_")) and k not in ("GITHUB_ACTIONS", "CI")}
        env.update(FLEET_STATE=self.state, FLEET_TEST_BOX_READING=self.reading, FLEET_TEST_SLOTS="1", HOME=self.tmp,
                   XDG_CACHE_HOME=os.path.join(self.tmp, "cache"), FLEET_TMUX_SOCKET="slot-box-none-%d" % os.getpid())
        env.update(extra)
        return env

    def slot(self, *args, stdin="", timeout=90, **extra):
        return subprocess.run([sys.executable, SLOT, *args], env=self.env(**extra), capture_output=True, text=True,
                              timeout=timeout, input=stdin, cwd=self.tmp)

    def start(self, name, *argv, cwd=None, **extra):
        """-> (process, a function that reads what it has said so far)."""
        log = Path(self.tmp, name + ".out")
        with log.open("w") as f:
            p = subprocess.Popen([sys.executable, *argv], env=self.env(**extra), stdin=subprocess.DEVNULL, stdout=f,
                                 stderr=f, cwd=cwd or self.tmp)

        def stop():
            if p.poll() is None:
                p.terminate()
            p.wait(timeout=60)
        self.addCleanup(stop)
        return p, log.read_text

    def full_pipe(self):
        """-> (its read end, its write end, how much is in it)."""
        r, w = os.pipe()
        os.set_blocking(w, False)
        filled = 0
        for size in (512, 1):
            with contextlib.suppress(BlockingIOError):
                while True:
                    filled += os.write(w, b"x" * size)
        return r, w, filled

    def held(self):
        return json.loads(self.slot("status", "--json").stdout)["held"]


class BoxCheck(Case):
    def test_a_full_box_waits_and_a_freed_one_goes_on(self):
        for name, full, said in (("memory", NO_MEMORY, "waiting for room on this box: 5.0 GB of memory free, the limit is 20.5 GB"),
                                 ("load", NO_CPU, "waiting for room on this box: load 80.0, the limit is 36")):
            with self.subTest(name):
                self.box(full)
                ran = os.path.join(self.tmp, "ran-" + name)
                p, out = self.start(name, SLOT, "run", "--wait", "60", "--", "touch", ran)
                self.assertTrue(wait_for(lambda: said in out()), out())
                time.sleep(1.5)  # three more tries
                self.assertEqual((self.held(), os.path.exists(ran), p.poll()), ({}, False, None), out())
                self.box(ROOM)
                self.assertEqual(p.wait(timeout=30), 0, out())
                self.assertTrue(os.path.exists(ran))
                self.assertEqual(out().count("waiting for"), 1, out())

    def test_the_bound_ends_it_plainly(self):
        self.box(NO_MEMORY)
        t0 = time.monotonic()
        p = self.slot("run", "--wait", "2", "--", "touch", os.path.join(self.tmp, "ran"))
        self.assertGreaterEqual(time.monotonic() - t0, 2)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("BUSY: the box is full: 5.0 GB of memory free, the limit is 20.5 GB after 2s", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "ran")))
        p = self.slot("take", "--holder", "a", "--wait", "0")
        self.assertEqual((p.returncode, p.stdout.splitlines()[0]),
                         (3, "BUSY: the box is full: 5.0 GB of memory free, the limit is 20.5 GB"))
        self.assertEqual(self.held(), {})

    def test_what_is_held_or_no_slot_is_never_checked(self):
        me = str(os.getpid())
        self.assertEqual(self.slot("take", "--holder", "a", "--pid", me).returncode, 0)
        self.box(dict(NO_MEMORY, load=80))
        again = self.slot("take", "--holder", "a", "--pid", me)
        self.assertEqual(again.returncode, 0, again.stdout)
        inside = self.slot("run", "--wait", "0", "--holder", "a", "--", "echo", "inside", FLEET_TEST_SLOT="1")
        self.assertIn("inside", inside.stdout, inside.stderr)
        lock = self.slot("run", "--no-slot", "--lock", "one", "--wait", "0", "--", "echo", "locked")
        self.assertIn("locked", lock.stdout, lock.stderr)
        other = self.slot("take", "--holder", "b", "--pid", me)
        self.assertIn("BUSY: all 1 slots held", other.stdout, "who holds them matters more than the box")

    def test_a_run_that_has_its_slot_goes_on_when_the_box_fills(self):
        go = os.path.join(self.tmp, "go")
        p, out = self.start("one", SLOT, "run", "--", "sh", "-c", f"until [ -e {go} ]; do sleep 0.05; done; echo finished")
        self.assertTrue(wait_for(lambda: "SLOT 1/1" in out()), out())
        self.box(NO_MEMORY)
        time.sleep(1)
        Path(go).touch()
        self.assertEqual(p.wait(timeout=30), 0, out())
        self.assertIn("finished", out())

    def test_a_reading_that_fails_or_makes_no_sense_is_as_before_plus_one_line(self):
        memory, load = "free memory can't be read, going on without that check", "the load can't be read, going on without that check"
        for bad, lines in (("{not json", [memory, load]), (dict(ROOM, free_gb="x"), [memory]), (dict(ROOM, free_gb=-1), [memory]),
                           (dict(ROOM, free_gb=500), [memory]), ('{"free_gb": NaN, "total_gb": 128, "load": Infinity}', [memory, load]),
                           (dict(ROOM, total_gb=None), [memory]), (dict(ROOM, load=None), [load])):
            with self.subTest(bad=bad):
                self.box(bad)
                p = self.slot("run", "--wait", "0", "--", "echo", "ran")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("ran", p.stdout)
                self.assertEqual(p.stderr.splitlines(), ["test-slot: " + x for x in lines])
        self.box(dict(NO_CPU, free_gb=None))
        self.assertEqual(self.slot("take", "--holder", "a").returncode, 3, "one bad number doesn't switch the other check off")

    def test_the_limits_and_the_way_back(self):
        slot = load_slot()
        clean = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        for total, cores, free, load in ((128, 18, 20.48, 36), (8, 4, 1.28, 8), (4, 2, 1, 4), (512, 64, 24, 128)):
            with self.subTest(total=total), mock.patch.dict(os.environ, clean, clear=True), \
                    mock.patch.object(slot, "read_box", lambda: {"free_gb": total / 2, "total_gb": total, "load": 0, "cores": cores}):
                b = slot.look_at_box()
                self.assertAlmostEqual(b["min_free_gb"], free)
                self.assertEqual((b["max_load"], b["memory"], b["load"]), (load, "", ""))
        for full, extra, rc in ((NO_MEMORY, {"FLEET_TEST_MIN_FREE_GB": "4"}, 0), (NO_MEMORY, {"FLEET_TEST_MIN_FREE_GB": "0"}, 0),
                                (ROOM, {"FLEET_TEST_MIN_FREE_GB": "70"}, 3), (NO_CPU, {"FLEET_TEST_MAX_LOAD": "90"}, 0),
                                (NO_CPU, {"FLEET_TEST_MAX_LOAD": "0"}, 0), (ROOM, {"FLEET_TEST_MAX_LOAD": "2"}, 3),
                                (dict(NO_MEMORY, load=80), {"FLEET_TEST_BOX_CHECK": "off"}, 0),
                                (NO_MEMORY, {"FLEET_TEST_MIN_FREE_GB": "lots"}, 3)):
            with self.subTest(extra=extra):
                self.box(full)
                p = self.slot("run", "--wait", "0", "--", "true", **extra)
                self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        self.assertIn("FLEET_TEST_MIN_FREE_GB='lots' is not a number of 0 or more, using the default", p.stderr)

    def test_a_second_slot_comes_two_seconds_after_the_first(self):
        me, t0 = str(os.getpid()), time.monotonic()
        self.assertEqual(self.slot("take", "--holder", "a", "--pid", me, "--slots", "2").returncode, 0)
        p = self.slot("take", "--holder", "b", "--pid", me, "--slots", "2")  # no --wait, and still no BUSY
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        started = sorted(r["started"] for r in self.held().values())
        self.assertGreaterEqual(started[1] - started[0], 2)
        self.assertLess(time.monotonic() - t0, 30)

    def test_the_gap_counts_a_slot_above_the_callers_number_too(self):
        d, me = os.path.join(self.state, "test-slots"), str(os.getpid())
        os.makedirs(d)
        Path(d, "slot-2.json").write_text(json.dumps({"holder": "a", "pid": os.getpid(), "started": time.time(), "ttl": 600}))
        p = self.slot("take", "--holder", "b", "--pid", me, "--slots", "1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        held = self.held()
        self.assertGreaterEqual(held["1"]["started"] - held["2"]["started"], 2)

    def test_a_waiter_gets_the_slot_count_of_the_moment_it_goes_on(self):
        slot = load_slot()
        room = {"off": False, "free_gb": 14, "total_gb": 16, "load1": 1, "min_free_gb": 2.6, "max_load": 32, "memory": "", "load": ""}
        full = dict(room, free_gb=2, memory="2.0 GB of memory free, the limit is 2.6 GB")
        loader = importlib.machinery.SourceFileLoader("gate_under_test", GATE)
        gate = importlib.util.module_from_spec(importlib.util.spec_from_loader("gate_under_test", loader))
        with mock.patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(gate)
        a = mock.Mock(slots=None, wait=30, holder="a", ttl=600, note="")
        for name in ("take", "gate"):
            with self.subTest(name), mock.patch.dict(os.environ, self.env(FLEET_TEST_SLOTS=""), clear=True), \
                    mock.patch.object(slot, "cores", lambda: 16), mock.patch.object(slot.sys, "platform", "linux"), \
                    mock.patch.object(slot, "box", mock.Mock(side_effect=[full, full] + [room] * 50)), \
                    mock.patch.object(gate, "slot_lib", lambda: slot), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                if name == "take":
                    ok, n, k, x, why = slot.take_slot(a, os.getpid())
                    self.assertEqual((ok, n, x["jobs"]), (True, 3, 5), why)
                else:
                    _, k, took = gate.take_gate_slot("0123456789abcdef", 30, [])
                    self.assertEqual((took, os.environ["FLEET_TEST_SLOT_JOBS"]), (True, "5"))
                slot.free_slot(slot.state_dir(), k=k)

    def test_waiters_keep_their_order_when_the_slot_count_grows(self):
        slot = load_slot()
        b = {"off": False, "free_gb": 5, "total_gb": 16, "load1": 1, "min_free_gb": 2.6, "max_load": 32, "memory": "", "load": ""}
        with mock.patch.dict(os.environ, self.env(FLEET_TEST_SLOTS=""), clear=True), \
                mock.patch.object(slot, "cores", lambda: 16), mock.patch.object(slot.sys, "platform", "linux"), \
                mock.patch.object(slot, "START_GAP", 0):
            d, me = slot.state_dir(), os.getpid()

            def ask(who, ticket, slots=None):
                return slot.try_take(d, slot.slot_count(slots, b), who, me, 600, "", ticket, b)[0]
            self.assertEqual(ask("holder", None), 1)
            small, first, second = slot.Ticket(d, 1), slot.Ticket(d), slot.Ticket(d)
            self.assertEqual([ask("small", small, 1), ask("first", first), ask("second", second)], [None] * 3)
            b["free_gb"] = 9  # two slots now, and the second asks before the first does
            self.assertIsNone(ask("second", second))
            self.assertEqual(ask("first", first), 2, "the one that set --slots 1 keeps slot 2 from nobody")
            b["free_gb"] = 13
            self.assertEqual(ask("second", second), 3)

    def test_a_gap_that_ends_while_we_look_is_no_busy(self):
        slot = load_slot()
        clock, real = [1000.0], slot.try_take

        def slow(*args):
            got = real(*args)
            clock[0] = max(clock[0], 1002.1)
            return got
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(FLEET_TEST_SLOTS="2"), clear=True), mock.patch.object(slot, "now", lambda: clock[0]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            me = ["--pid", str(os.getpid())]
            self.assertEqual(slot.main(["take", "--holder", "a", *me]), 0)
            clock[0] = 1001.9
            with mock.patch.object(slot, "try_take", slow):
                self.assertEqual(slot.main(["take", "--holder", "b", *me]), 0, out.getvalue())

    def test_a_stop_ends_a_wait_for_a_lock_or_a_reader(self):
        self.assertEqual(self.slot("lock", "one", "--holder", "a", "--pid", str(os.getpid())).returncode, 0)
        for args in (["--lock", "one"], ["--lock-any", "one"]):
            with self.subTest(args):
                p, out = self.start("waits", SLOT, "run", "--no-slot", *args, "--wait", "60", "--", "true")
                self.assertTrue(wait_for(lambda: "waiting for" in out()), out())
                p.send_signal(signal.SIGTERM)
                self.assertEqual(p.wait(timeout=20), 143, out())
        for blocking in (True, False):
            with self.subTest(blocking=blocking):
                r, w, _ = self.full_pipe()
                self.addCleanup(os.close, r)
                os.set_blocking(w, blocking)
                p = subprocess.Popen([sys.executable, SLOT, "run", "--no-slot", "--lock", "two", "--", "true"], env=self.env(),
                                     cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.DEVNULL)
                self.addCleanup(p.wait)
                self.addCleanup(p.kill)
                os.close(w)
                lock = os.path.join(self.state, "test-slots", "lock-two.json")
                self.assertTrue(wait_for(lambda: os.path.exists(lock)))
                p.send_signal(signal.SIGTERM)
                self.assertEqual(p.wait(timeout=20), 143)
                self.assertFalse(os.path.exists(lock))

    def test_ctrl_c_stops_the_script_around_a_wait_too(self):
        self.assertEqual(self.slot("take", "--slots", "1", "--holder", "a", "--pid", str(os.getpid())).returncode, 0)
        self.assertEqual(self.slot("lock", "one", "--holder", "a", "--pid", str(os.getpid())).returncode, 0)
        for args in ("take --slots 1", "lock one"):
            with self.subTest(args):
                log = Path(self.tmp, "script.log")
                with open(log, "wb") as f:
                    p = subprocess.Popen(["bash", "-c", f'"$0" "$1" {args} --holder b --wait 60; echo WENT ON', sys.executable, SLOT],
                                         env=self.env(), cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=f, stderr=f,
                                         start_new_session=True,
                                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
                self.addCleanup(p.wait)
                self.addCleanup(p.kill)
                self.assertTrue(wait_for(lambda: "waiting for" in log.read_text()), log.read_text())
                os.killpg(p.pid, signal.SIGINT)  # as a terminal does
                self.assertEqual(p.wait(timeout=20), -signal.SIGINT, log.read_text())
                self.assertNotIn("WENT ON", log.read_text())
                self.assertNotIn("Traceback", log.read_text())
                self.assertEqual([n for n in os.listdir(os.path.join(self.state, "test-slots")) if n.startswith("wait-")], [])

    def test_a_closed_error_output_changes_no_exit_code(self):
        for args, code in ((["lock", "bad name"], 1), (["run"], 1), (["no-such-command"], 2), (["take", "--slots", "x"], 2)):
            with self.subTest(args):
                r, w = os.pipe()
                os.close(r)
                p = subprocess.run([sys.executable, SLOT, *args], env=self.env(), cwd=self.tmp, stdout=subprocess.PIPE, stderr=w)
                os.close(w)
                self.assertEqual((p.returncode, p.stdout), (code, b""))
                self.assertNotEqual(self.slot(*args).stderr, "", "said when somebody reads")

    def test_a_full_pipe_loses_nothing(self):
        r, w, filled = self.full_pipe()
        p = subprocess.Popen([sys.executable, SLOT, "run", "--no-slot", "--lock", "one", "--", "sh", "-c", "echo result; exit 7"],
                             env=self.env(), cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.stderr.close)
        os.close(w)
        lock = os.path.join(self.state, "test-slots", "lock-one.json")
        self.assertTrue(wait_for(lambda: os.path.exists(lock)))
        time.sleep(0.5)  # it stands before the full pipe
        with open(r, "rb") as f:
            said = f.read()[filled:].decode()
        self.assertEqual((p.wait(timeout=30), p.stderr.read()), (7, ""))
        self.assertRegex(said, r"\Atest-slot: LOCK one holder=\S+\nresult\n\Z")

    def test_a_pipe_another_writer_fills_first_loses_nothing(self):
        slot, real, full = load_slot(), os.write, [True, False, True]

        def write(fd, data):
            if full and full.pop(0):  # select said there is room, and by now there is none
                raise BlockingIOError(errno.EAGAIN, "full")
            return real(fd, data[:5])
        path = os.path.join(self.tmp, "said")
        with open(path, "w") as f, mock.patch.object(sys, "stdout", f), mock.patch.object(slot.os, "write", write):
            slot.write_out("one line")
        self.assertEqual((Path(path).read_text(), full), ("one line\n", []))

    def test_a_closed_output_changes_no_exit_code(self):
        def closed(*args):
            r, w = os.pipe()
            os.close(r)
            p = subprocess.run([sys.executable, SLOT, *args], env=self.env(), cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=w,
                               stderr=subprocess.PIPE, text=True, timeout=60)
            os.close(w)
            self.assertEqual(p.stderr, "")
            return p.returncode
        self.assertEqual(closed("run", "--no-slot", "--lock", "one", "--", "sh", "-c", "exit 7"), 7)
        self.assertEqual(closed("run", "--no-slot", "--lock-any", "one,two", "--", "sh", "-c", "exit 7"), 7)
        self.assertEqual(closed("run", "--no-slot", "--", "no-such-command"), 127)
        me = str(os.getpid())
        self.assertEqual(closed("lock", "one", "--holder", "a", "--pid", me), 0)
        self.assertEqual(closed("lock", "one", "--holder", "b", "--pid", me), 3)
        self.assertEqual(closed("unlock", "one", "--holder", "a"), 0)
        self.assertEqual(closed("take", "--holder", "a", "--pid", me), 0)
        self.assertEqual(closed("take", "--holder", "b", "--pid", me), 3)
        self.assertEqual(closed("status"), 0)
        self.assertEqual(closed("status", "--json"), 0)
        self.assertEqual(closed("done", "--holder", "a"), 0)

    def test_one_try_goes_by_one_reading(self):
        slot = load_slot()
        with mock.patch.dict(os.environ, self.env(), clear=True), mock.patch.object(slot, "box") as later:
            full = {"off": False, "free_gb": 5, "load1": 3, "min_free_gb": 20.5, "max_load": 36, "memory": "5 GB free", "load": ""}
            later.return_value = dict(full, free_gb=60, memory="")
            self.assertEqual(slot.try_take(slot.state_dir(), 1, "a", None, 60, "", None, full), (None, {}))

    def test_waiters_keep_their_order_on_a_full_box(self):
        self.box(NO_MEMORY)
        order = os.path.join(self.tmp, "order")
        runs = []
        for who in ("first", "second"):
            p, out = self.start(who, SLOT, "run", "--holder", who, "--wait", "60", "--", "sh", "-c", f"echo {who} >> {order}")
            self.assertTrue(wait_for(lambda: "waiting for room" in out()), out())
            runs.append(p)
        self.box(ROOM)
        self.assertEqual([p.wait(timeout=60) for p in runs], [0, 0])
        self.assertEqual(Path(order).read_text().split(), ["first", "second"])

    def test_a_waiter_the_box_holds_back_keeps_no_slot_from_a_caller_with_room(self):
        self.box(NO_MEMORY)
        p, out = self.start("ahead", SLOT, "run", "--holder", "ahead", "--wait", "60", "--", "true")
        self.assertTrue(wait_for(lambda: "waiting for room" in out()), out())
        for extra in ({"FLEET_TEST_BOX_CHECK": "off"}, {"FLEET_TEST_MIN_FREE_GB": "4"}):
            with self.subTest(extra=extra):
                late = self.slot("run", "--holder", "late", "--wait", "0", "--", "echo", "ran", **extra)
                self.assertEqual(late.returncode, 0, late.stdout + late.stderr)
        self.assertIsNone(p.poll(), out())
        slot = load_slot()
        b = {"off": False, "free_gb": 60, "load1": 3}
        w = {"box": {"min_free_gb": 20.5, "max_load": 36, "full": "5 GB free"}}
        self.assertFalse(slot.box_blocks(w, b), "room again: the one that waits goes first, also before its next look")
        self.assertTrue(slot.box_blocks(w, dict(b, free_gb=5)))
        self.assertTrue(slot.box_blocks(w, dict(b, load1=40)))
        self.assertFalse(slot.box_blocks({}, dict(b, free_gb=5)), "a ticket of an older version")
        self.box(ROOM)
        self.assertEqual(p.wait(timeout=60), 0, out())

    def test_nohup_stays_nohup(self):
        go = os.path.join(self.tmp, "go")
        wait = f"until [ -e {go} ]; do sleep 0.05; done"
        for argv in (["run", "--", "sh", "-c", wait], ["run-many", "--out", os.path.join(self.tmp, "nohup"), "-"]):
            with self.subTest(argv[0]):
                p = subprocess.Popen(["sh", "-c", 'trap "" HUP; exec "$@"', "sh", sys.executable, SLOT, *argv], env=self.env(),
                                     cwd=self.tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                self.addCleanup(p.wait)
                p.stdin.write(f"sh -c '{wait}'\n")
                p.stdin.close()
                self.assertTrue(wait_for(self.held))
                p.send_signal(signal.SIGHUP)
                time.sleep(1)
                Path(go).touch()
                said = p.stdout.read()
                p.stdout.close()
                self.assertEqual(p.wait(timeout=30), 0, said)
                os.remove(go)

    def test_status_shows_the_box(self):
        self.box(NO_MEMORY)
        self.assertIn("box: full, 5.0 GB of memory free (limit 20.5 GB), load 3.0 (limit 36)", self.slot("status").stdout)
        self.assertEqual(json.loads(self.slot("status", "--json").stdout)["box"]["free_gb"], 5)
        self.assertIn("box: not checked", self.slot("status", FLEET_TEST_BOX_CHECK="off").stdout)

    def test_file_cache_counts_as_free_on_macos(self):
        slot = load_slot()
        text = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:    65536.\nPages active:   900000.\n"
                "Pages inactive:   800000.\nPages speculative:   1000.\nFile-backed pages:   131072.\nAnonymous pages:   99.\n")
        done = subprocess.CompletedProcess([], 0, stdout=text)
        real = open

        def no_proc(path, *a, **k):
            if path == "/proc/meminfo":
                raise FileNotFoundError(path)
            return real(path, *a, **k)
        with mock.patch.object(slot, "open", no_proc, create=True), mock.patch.object(slot.subprocess, "run", return_value=done), \
                mock.patch.dict(os.environ, FLEET_TEST_BOX_CHECK=""):  # a CI machine's run has it off
            self.assertEqual(slot.avail_mem_gb(), 3.0)
            with mock.patch.dict(os.environ, FLEET_TEST_BOX_CHECK="off"):  # as before: free, inactive and speculative
                self.assertAlmostEqual(slot.avail_mem_gb(), (65536 + 800000 + 1000) * 16384 / 1024 ** 3)
            done.stdout = "Pages free: 1."
            self.assertIsNone(slot.avail_mem_gb())

    def test_memavailable_on_linux(self):
        slot = load_slot()
        text = io.StringIO("MemTotal:  16000000 kB\nMemFree:  100 kB\nMemAvailable:  3145728 kB\n")
        with mock.patch.object(slot, "open", return_value=text, create=True):
            self.assertEqual(slot.avail_mem_gb(), 3.0)

    def test_this_box_can_be_read(self):
        slot = load_slot()
        with mock.patch.dict(os.environ):
            os.environ.pop("FLEET_TEST_BOX_READING", None)
            r = slot.read_box()
        self.assertTrue(0 < r["free_gb"] < r["total_gb"], r)
        self.assertGreaterEqual(r["load"], 0)


class RunAll(Case):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, HERE)
        self.addCleanup(sys.path.remove, HERE)
        import run_all
        self.run_all = run_all

    def test_short_memory_means_one_at_a_time_never_none(self):
        low = ["5 GB free"]
        w = self.run_all.Width(8, cores=18, load=lambda: 3, short=lambda: low[0])
        self.assertEqual((w.allowed(), w.why), (1, "5 GB free"))
        w.other = 50
        self.assertTrue(w.quiet(1), "no wait for a quiet box first: one test goes on")
        low[0] = ""
        self.assertEqual((w.allowed(), w.quiet(8)), (8, True))

    def test_narrow_and_named_runs_look_at_the_memory_too(self):
        with mock.patch.dict(os.environ, FLEET_TEST_BOX_READING=self.reading, FLEET_TEST_BOX_CHECK=""):
            os.environ.pop("GITHUB_ACTIONS", None)
            self.box(NO_MEMORY)
            self.assertEqual([self.run_all.load_width(n).allowed() for n in (2, 4, 8)], [1, 1, 1])
            self.assertIsNone(self.run_all.load_width(1))
            self.box(NO_CPU)
            with mock.patch.object(os, "getloadavg", lambda: (80, 80, 80)):
                self.assertEqual([self.run_all.load_width(n).allowed() for n in (2, 4, 8)], [2, 4, 4], "the load keeps its own floor")
            os.environ["FLEET_TEST_BOX_CHECK"] = "off"
            self.box(NO_MEMORY)
            self.assertIsNone(self.run_all.load_width(4))
            self.assertEqual(self.run_all.load_width(8).short(), "")

    def test_a_ci_machine_and_a_gate_older_than_the_check_are_left_alone(self):
        def check(holder, **extra):
            api = {"inherited_slot": lambda *_: (1, {"holder": holder, "jobs": 4}), "state_dir": str, "default_holder": str}
            with mock.patch.dict(os.environ, self.env(**extra), clear=True), \
                    mock.patch.object(self.run_all.runpy, "run_path", lambda _: api):
                self.assertEqual(self.run_all.admit_parallel(8), 4)
                return os.environ.get("FLEET_TEST_BOX_CHECK")
        self.assertIsNone(check("lane"))
        self.assertEqual(check("lane", TAFK_GATE_REPO="/repo"), "off", "every gate says this to each of its legs")
        self.assertEqual(check("lane", CI="true"), "off")
        self.assertEqual(check("lane", CI="true", FLEET_TEST_BOX_CHECK="on"), "on")
        # with no slot it can verify the runner takes one of its own: off by then, or the gate's leg waits for room
        for extra, want in (({}, None), ({"TAFK_GATE_REPO": "/repo"}, "off")):
            said = []
            api = {"inherited_slot": lambda *_: (None, None), "state_dir": str, "default_holder": str}

            def execv(*_):
                said.append(os.environ.get("FLEET_TEST_BOX_CHECK"))
                raise InterruptedError
            with mock.patch.dict(os.environ, self.env(**extra), clear=True), mock.patch.object(os, "execv", execv), \
                    mock.patch.object(self.run_all.runpy, "run_path", lambda _: api):
                self.assertRaises(InterruptedError, self.run_all.admit_parallel, 8)
            self.assertEqual(said, [want])

    def test_a_named_run_goes_on_one_by_one_and_widens_when_memory_comes_back(self):
        root = Path(self.tmp, "kit")
        for d in ("test", "bin", "lib", "up"):
            (root / d).mkdir(parents=True)
        shutil.copy(SLOT, root / "bin")
        shutil.copy(os.path.join(ROOT, "lib", "fleet_state_guard.py"), root / "lib")
        shutil.copy(os.path.join(HERE, "run_all.py"), root / "test")
        names = [f"test_p{i}.sh" for i in range(6)]
        for i, n in enumerate(names):
            (root / "test" / n).write_text(f'touch "$UP/{i}"\nuntil [ -e "$UP/go" ] || [ -e "$UP/go{i}" ]; do [ "$SECONDS" -lt 60 ] || '
                                           f'exit 1; sleep 0.05; done\nrm "$UP/{i}"\n')
        up = lambda: sorted(p.name for p in (root / "up").iterdir() if p.name.isdigit())  # noqa: E731
        p, out = self.start("named", SLOT, "run", "--", sys.executable, str(root / "test" / "run_all.py"), "-j", "3",
                            "-o", str(root / "out"), *names, UP=str(root / "up"), FLEET_TEST_MAX_LOAD="0")
        self.addCleanup((root / "up" / "go").touch)
        self.assertTrue(wait_for(lambda: len(up()) == min(3, os.cpu_count())), out())
        self.box(NO_MEMORY)
        time.sleep(1.2)  # the cache of a second
        first = up()
        for i in first:
            (root / "up" / ("go" + i)).touch()
        self.assertTrue(wait_for(lambda: len(up()) == 1 and up()[0] not in first), out())
        time.sleep(1)
        self.assertEqual(len(up()), 1, "one goes on, a second one waits")
        self.box(ROOM)
        self.assertTrue(wait_for(lambda: len(up()) == min(3, os.cpu_count())), out())
        (root / "up" / "go").touch()
        self.assertEqual(p.wait(timeout=60), 0, out())
        self.assertIn("run_all: 1 at once now (5.0 GB of memory free, the limit is 20.5 GB)", out())


class Gate(Case):
    LEG = """#!/bin/bash
printf '%s' "$FLEET_TEST_BOX_CHECK" > "$STUB_OUT/LEG.check"
: > "$STUB_OUT/LEG.started"
i=0; while [ ! -e "$STUB_OUT/go" ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i+1)); done
env -u FLEET_TEST_SLOT "$STUB_PY" "$STUB_SLOT" run --holder leg-LEG --slots 9 --wait 0 -- true || exit 1
echo "GATE-LEG LEG PASS $1 1s"
"""

    def setUp(self):
        super().setUp()
        self.repo, self.out = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "out")
        os.makedirs(self.repo)
        os.makedirs(self.out)
        Path(self.repo, "README").write_text("scratch\n")
        for args in (["init", "-q", "-b", "main"], ["add", "README"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "one"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)
        self.legs = {"STUB_OUT": self.out, "STUB_PY": sys.executable, "STUB_SLOT": SLOT}
        for leg in ("mac", "linux"):
            p = Path(self.tmp, leg + ".sh")
            p.write_text(self.LEG.replace("LEG.", leg + ".").replace("leg-LEG", "leg-" + leg).replace("GATE-LEG LEG", "GATE-LEG " + leg))
            p.chmod(0o755)
            self.legs[f"FLEET_RELEASE_GATE_{leg.upper()}_LEG"] = str(p)

    def started(self, leg):
        return os.path.exists(os.path.join(self.out, leg + ".started"))

    def test_a_running_gate_is_neither_stopped_nor_held_up(self):
        p, out = self.start("gate", GATE, "run", cwd=self.repo, **self.legs)
        self.assertTrue(wait_for(lambda: self.started("mac") and self.started("linux")), out())
        self.box(dict(NO_MEMORY, load=200))
        time.sleep(1.5)
        self.assertIsNone(p.poll(), out())
        Path(self.out, "go").touch()  # each leg now takes a slot of its own on the full box, without any wait
        self.assertEqual(p.wait(timeout=60), 0, out())
        self.assertRegex(out(), r"(?m)^GATE PASS ")
        self.assertEqual([Path(self.out, leg + ".check").read_text() for leg in ("mac", "linux")], ["off", "off"])

    def test_a_gate_that_has_not_started_waits_for_room_and_goes_first(self):
        self.box(NO_MEMORY)
        Path(self.out, "go").touch()
        p, out = self.start("gate", GATE, "run", cwd=self.repo, **self.legs)
        self.assertTrue(wait_for(lambda: "waiting for room on this box: 5.0 GB" in out()), out())
        self.assertFalse(self.started("mac"))
        late, late_out = self.start("late", SLOT, "run", "--holder", "late", "--wait", "90", "--", "true")
        self.assertTrue(wait_for(lambda: "waiting for room" in late_out()), late_out())
        self.box(ROOM)
        self.assertEqual(p.wait(timeout=90), 0, out())
        self.assertEqual(late.wait(timeout=90), 0, late_out())
        self.assertLess(os.path.getmtime(os.path.join(self.out, "mac.started")), os.path.getmtime(os.path.join(self.tmp, "late.out")))

    def test_a_gate_whose_time_ends_in_the_gap_still_gets_its_slot(self):
        me = str(os.getpid())
        Path(self.out, "go").touch()
        self.assertEqual(self.slot("take", "--holder", "a", "--pid", me, "--slots", "2").returncode, 0)
        loader = importlib.machinery.SourceFileLoader("gate_under_test", GATE)
        gate = importlib.util.module_from_spec(importlib.util.spec_from_loader("gate_under_test", loader))
        with mock.patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(gate)
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(FLEET_TEST_SLOTS="2"), clear=True), contextlib.redirect_stdout(out):
            _, k, took = gate.take_gate_slot("0123456789abcdef", 0, [])
            self.assertEqual((k, took), (2, True), out.getvalue())
            os.environ.update(FLEET_TEST_SLOT="1", FLEET_TEST_SLOT_JOBS="1", FLEET_NAME="a")  # in a's slot, with part of its share
            _, k, took = gate.take_gate_slot("0123456789abcdef", 0, [])
            self.assertEqual((k, took, os.environ["FLEET_TEST_SLOT_JOBS"]), (1, False, "1"), out.getvalue())
            self.assertIn("jobs=1 (inherited)", out.getvalue())

    def test_a_gate_that_gets_no_room_says_so(self):
        self.box(NO_MEMORY)
        p, out = self.start("gate", GATE, "run", "--timeout", "2", cwd=self.repo, **self.legs)
        self.assertNotEqual(p.wait(timeout=60), 0, out())
        self.assertIn("test-slot: BUSY: the box is full: 5.0 GB of memory free, the limit is 20.5 GB", out())
        self.assertFalse(self.started("mac"))


class RunMany(Case):
    # touches up/<name>, lives until up/go or up/go<name>, and notes how many lived at once
    WORK = """import os, sys, time
up, me = sys.argv[1], sys.argv[2]
open(os.path.join(up, "on-" + me), "w").close()
with open(os.path.join(up, "log"), "a") as f:
    f.write("%s %s %f\\n" % (me, os.environ.get("FLEET_TEST_SLOT_JOBS"), time.time()))
end = time.time() + 60
while time.time() < end and not any(os.path.exists(os.path.join(up, n)) for n in ("go", "go" + me)):
    time.sleep(0.02)
os.remove(os.path.join(up, "on-" + me))
"""

    def setUp(self):
        super().setUp()
        self.up = os.path.join(self.tmp, "up")
        os.makedirs(self.up)
        self.work = os.path.join(self.tmp, "work.py")
        Path(self.work).write_text(self.WORK)
        self.out = os.path.join(self.tmp, "results")
        self.addCleanup(self.go)

    def go(self, which=""):
        Path(self.up, "go" + which).touch()

    def live(self):
        return sorted(n[3:] for n in os.listdir(self.up) if n.startswith("on-"))

    def started(self):
        log = Path(self.up, "log")
        return [l.split() for l in log.read_text().splitlines()] if log.exists() else []

    def list(self, *lines):
        Path(self.tmp, "list").write_text("\n".join(lines) + "\n")
        return os.path.join(self.tmp, "list")

    def workers(self, n):
        return self.list(*(f"{sys.executable} {self.work} {self.up} w{i}" for i in range(n)))

    def many(self, *args, outer=(), **extra):
        """run-many inside a slot of 8, whatever the cores of this box."""
        d = os.path.join(self.state, "test-slots")
        os.makedirs(d, exist_ok=True)
        now = time.time()
        Path(d, "slot-1.json").write_text(json.dumps({"holder": "me", "pid": os.getpid(), "ttl": 600, "started": now,
                                                      "renewed": now, "note": "", "jobs": 8, "slots": 1}))
        return ["run-many", "--holder", "me", "--out", self.out, *args], dict(
            {"FLEET_TEST_SLOT": "1", "FLEET_TEST_SLOT_JOBS": "8"}, **extra)

    def verdicts(self):
        try:
            return [r["verdict"] for r in json.loads(Path(self.out, "results.json").read_text()).values()]
        except FileNotFoundError:
            return []

    def begin(self, name, *args, **extra):
        argv, env = self.many(*args, **extra)
        return self.start(name, SLOT, *argv, **env)

    def finish(self, *args, stdin="", **extra):
        argv, env = self.many(*args, **extra)
        return self.slot(*argv, stdin=stdin, **env)

    def most_at_once(self, p, out):
        most = 0
        while p.poll() is None:
            live = self.live()
            most = max(most, len(live))
            if live:
                self.go(live[0])
            time.sleep(0.02)
        self.assertEqual(p.returncode, 0, out())
        return most

    def test_never_more_than_j_nor_the_share(self):
        for name, args, extra, want, share in (("j", ["-j", "3"], {}, 3, "2"), ("share", ["-j", "20"], {"FLEET_TEST_SLOT_JOBS": "2"}, 2, "1")):
            with self.subTest(name):
                shutil.rmtree(self.out, True)
                shutil.rmtree(self.up)
                os.makedirs(self.up)
                p, out = self.begin(name, *args, self.workers(9), **extra)
                self.assertTrue(wait_for(lambda: len(self.live()) == want), out())
                time.sleep(0.5)
                self.assertEqual(self.most_at_once(p, out), want)
                self.assertEqual({j for _, j, _ in self.started()}, {share}, "what one command may run itself")
                self.assertIn("run-many: PASS 9/9 passed, 0 failed, 0 timed out", out())

    def test_it_takes_one_slot_and_frees_it(self):
        p, out = self.start("own", SLOT, "run-many", "--holder", "x", "--out", self.out, self.workers(2))
        self.assertTrue(wait_for(self.live), out())
        self.assertEqual([r["holder"] for r in self.held().values()], ["x"])
        self.go()
        self.assertEqual(p.wait(timeout=30), 0, out())
        self.assertEqual(self.held(), {})
        self.box(NO_MEMORY)
        p = self.slot("run-many", "--wait", "1", self.workers(2))
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("test-slot run-many: BUSY: the box is full: 5.0 GB", p.stdout)

    def test_a_full_box_runs_one_at_a_time_and_a_freed_one_more(self):
        self.box(NO_MEMORY)
        p, out = self.begin("full", "-j", "3", self.workers(6))
        for _ in range(2):
            self.assertTrue(wait_for(lambda: len(self.live()) == 1), out())
            time.sleep(1.2)
            self.assertEqual(len(self.live()), 1, out())
            n, me = len(self.started()), self.live()[0]
            self.go(me)
            self.assertTrue(wait_for(lambda: len(self.started()) == n + 1), "one always goes on")
        self.assertIn("run-many: the box is full: 5.0 GB of memory free, the limit is 20.5 GB. No new command starts while "
                      "one runs (1 running, 5 to go)", out())
        self.box(ROOM)
        self.assertTrue(wait_for(lambda: len(self.live()) == 3), out())
        self.go()
        self.assertEqual(p.wait(timeout=30), 0, out())

    def test_four_start_at_once_and_each_wider_step_waits_two_seconds(self):
        p, out = self.begin("ramp", "-j", "6", self.workers(7))
        self.assertTrue(wait_for(lambda: len(self.live()) == 6), out())
        # a log is made right before its command starts and stays empty here, so a slow start of Python doesn't count
        at = sorted(x.stat().st_mtime for x in Path(self.out).glob("*.log"))
        self.assertLess(at[3] - at[0], 1.9)
        self.assertGreater(at[4] - at[3], 1.9)
        self.assertGreater(at[5] - at[4], 1.9)
        self.go(self.live()[0])
        self.assertTrue(wait_for(lambda: len(self.started()) == 7), out())
        t0 = os.path.getmtime(next(Path(self.out).glob("results.json")))  # written when the first one ended
        self.assertLess(max(x.stat().st_mtime for x in Path(self.out).glob("*.log")) - t0, 1.5,
                        "one that takes a finished one's place waits for nothing")
        self.go()
        self.assertEqual(p.wait(timeout=30), 0, out())

    def test_its_own_fresh_starts_count_as_load(self):
        self.box(dict(ROOM, load=33.5))  # the limit is 36, and the average shows nothing of what starts now
        p, out = self.begin("fresh", "-j", "6", self.workers(6))
        self.assertTrue(wait_for(lambda: "the box is full: load" in out()), out())
        self.assertIn("(3 running, 3 to go)", out())
        self.box(ROOM)
        self.go()
        self.assertEqual(p.wait(timeout=60), 0, out())

    def test_words_arrive_as_written_and_no_shell_runs_them(self):
        show = os.path.join(self.tmp, "show.py")
        Path(show).write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        p = self.finish("-", stdin=f"# a comment\n\n{sys.executable} {show} 'a b' \"c; d\" e\\ f '$HOME' '*' x=1 a#b é\n"
                        f"  sh -c 'echo one | tr a-z A-Z; exit 0'\n")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        logs = [Path(self.out, n).read_text() for n in sorted(os.listdir(self.out)) if n.endswith(".log")]
        self.assertEqual(json.loads(logs[0]), ["a b", "c; d", "e f", "$HOME", "*", "x=1", "a#b", "é"])
        self.assertEqual(logs[1], "ONE\n")
        self.assertRegex(p.stdout, r"(?m)^PASS    line 3 \(rc=0, [\d.]+s\): ")

    def test_what_only_a_shell_understands_is_refused_before_anything_starts(self):
        ran = os.path.join(self.tmp, "ran")
        for bad in ("echo $HOME", 'echo "$HOME"', "echo `id`", "echo a | cat", "echo a; echo b", "echo a && echo b", "echo a > f",
                    "cat < f", "(echo a)", "echo a[12]", "echo {a,b}", "ls *.py", "ls a?", "~/bin/x", "echo ~/x", "A=1 echo a", "echo a # note", "echo 'open",
                    'echo "\\$HOME"'):
            with self.subTest(bad):
                p = self.finish("-", stdin=f"touch {ran}\n{bad}\n")
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("run-many: line 2: ", p.stdout)
                self.assertFalse(os.path.exists(ran))
        self.assertEqual(self.finish("-", stdin="# nothing\n").returncode, 2)
        self.assertEqual(self.finish(os.path.join(self.tmp, "gone")).returncode, 2)

    def test_verdicts_and_a_rerun_that_skips_what_is_finished(self):
        count = os.path.join(self.tmp, "count")
        lines = [f"sh -c 'echo {n} >> {count}; {cmd}'" for n, cmd in (("good", "exit 0"), ("bad", "exit 7"), ("twin", "true"), ("twin", "true"))]
        p = self.finish("-j", "1", self.list(*lines, "no-such-command-here x"))
        self.assertEqual(p.returncode, 1, p.stdout)
        for want in (r"^PASS    line 1 \(rc=0", r"^FAIL    line 2 \(rc=7", r"^PASS    line 3 ", r"^PASS    line 4 ", r"^FAIL    line 5 \(rc=127",
                     r"^run-many: FAIL 3/5 passed, 2 failed, 0 timed out"):
            self.assertRegex(p.stdout, "(?m)" + want)
        runs = lambda: Path(count).read_text().split()  # noqa: E731
        self.assertEqual(runs(), ["good", "bad", "twin", "twin"])
        p = self.finish(self.list("no-such-command-here x", *reversed(lines), f"sh -c 'echo new >> {count}'"))  # moved and one more
        self.assertEqual(p.returncode, 1, "an earlier failure still counts\n" + p.stdout)
        self.assertEqual(runs()[4:], ["new"])
        self.assertRegex(p.stdout, r"(?m)^FAIL    line 4 \(rc=7, [\d.]+s, from the earlier run\)")
        self.assertIn("5 from the earlier run", p.stdout)
        p = self.finish("--failed-too", self.list(*lines))
        self.assertEqual(runs()[5:], ["bad"], p.stdout)

    def test_a_time_limit_stops_the_whole_group_and_nothing_else(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        pids = os.path.join(self.tmp, "pids")
        stubborn = f"sh -c 'trap \"\" TERM; (trap \"\" TERM; echo $(exec sh -c \"echo \\$PPID\") >> {pids}; while [ -e {pids} ]; do sleep 0.1; done) & echo $$ >> {pids}; while [ -e {pids} ]; do sleep 0.1; done'"
        left = f"sh -c 'sleep 300 & echo $! >> {pids}'"
        p = self.finish("--timeout", "2", "--grace", "1", "-j", "3", self.list(stubborn, left, "sh -c 'sleep 3; true'", "true"))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"(?m)^TIMEOUT line 1 \(rc=-9")
        self.assertRegex(p.stdout, r"(?m)^PASS    line 2 ")
        self.assertRegex(p.stdout, r"(?m)^TIMEOUT line 3 ")
        self.assertIn("run-many: FAIL 2/4 passed, 0 failed, 2 timed out", p.stdout)
        got = Path(pids).read_text().split()
        self.assertEqual(len(got), 3)
        self.assertEqual([x for x in got if alive(x)], [])
        self.assertIsNone(bystander.poll())

    def test_a_stop_ends_its_own_children_and_the_rerun_does_the_rest(self):
        bystander = subprocess.Popen([sys.executable, self.work, self.up, "other"])
        self.addCleanup(bystander.wait)
        argv = ["run-many", "--holder", "x", "-j", "2", "--out", self.out, self.workers(5)]
        p, out = self.start("stop", SLOT, *argv)
        want = min(2, os.cpu_count())
        self.assertTrue(wait_for(lambda: len(self.live()) == want + 1), out())
        self.go("w0")
        self.assertTrue(wait_for(lambda: "PASS    line 1" in out() and len(self.live()) == want + 1), out())
        kids = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
        self.assertEqual(len(kids), want)
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=30), 143, out())
        self.assertEqual([k for k in kids if alive(k)], [])
        self.assertIsNone(bystander.poll())
        self.assertEqual(self.held(), {})
        self.assertEqual(out().count("STOPPED line"), want, out())
        self.assertIn("4 not finished", out())
        self.assertIn(f"--out {self.out} runs what is not finished", out())
        self.go()
        again = self.slot(*argv)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual([who for who, _, _ in self.started()].count("w0"), 1)
        self.assertIn("run-many: PASS 5/5 passed, 0 failed, 0 timed out, 1 from the earlier run", again.stdout)

    def test_a_slot_command_inside_keeps_the_smaller_share(self):
        show = f"{sys.executable} {SLOT} run --holder me -- sh -c 'echo share=$FLEET_TEST_SLOT_JOBS'"
        p = self.finish("-j", "4", self.list(show, "true", "true", "true"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        log = next(Path(self.out).glob("001-*.log")).read_text()
        self.assertIn("share=2\n", log)

    def test_a_stop_while_commands_fail_to_start(self):
        slot = load_slot()
        job = slot.Job(1, ["no-such-command-here"], 1)
        job.start(self.tmp, self.env())
        job.end(1, "STOPPED")
        self.assertEqual((job.poll(1), job.rc, job.verdict), (True, 127, "FAIL"))

    def test_one_that_ended_in_time_keeps_its_verdict(self):
        slot = load_slot()
        for verdict in ("TIMEOUT", "STOPPED"):
            job = slot.Job(1, ["true"], 1)
            job.start(self.tmp, self.env())
            os.waitid(os.P_PID, job.p.pid, os.WEXITED | os.WNOWAIT)  # over, and run-many hasn't looked yet
            job.end(1, verdict)
            self.assertTrue(wait_for(lambda: job.poll(1)))
            self.assertEqual((job.rc, job.verdict), (0, "PASS"))

    def test_one_that_even_kill_does_not_end_is_given_up(self):
        slot = load_slot()
        job = slot.Job(1, ["x"], 1)
        job.t0, job.p = time.monotonic() - 99, mock.Mock(pid=1, poll=lambda: None)
        with mock.patch.object(slot.os, "killpg"):
            job.end(0, "TIMEOUT")
            self.assertFalse(job.poll(0))
            job.kill_at -= 31
            self.assertTrue(job.poll(0))
        self.assertEqual((job.rc, job.verdict), (-9, "TIMEOUT"))

    def test_a_closed_error_output_ends_nothing(self):
        code = f"import runpy; say = runpy.run_path({SLOT!r})['tell_once']; say('one'); say('two'); print('went on')"
        r, w = os.pipe()
        os.close(r)
        p = subprocess.run([sys.executable, "-c", code], env=self.env(), stdout=subprocess.PIPE, stderr=w, text=True)
        os.close(w)
        self.assertEqual((p.returncode, p.stdout), (0, "went on\n"))

    def closed(self, kind, *args, slot=True, **extra):
        """run-many whose output nobody reads: a closed pipe, a terminal that is gone, or closed from the start."""
        argv, env = self.many(*args, **extra) if slot else (["run-many", "--out", self.out, *args], extra)
        r, w = pty.openpty() if kind == "terminal" else os.pipe()
        os.close(r)
        shut = ["sh", "-c", 'exec "$@" >&-', "sh"] if kind == "start" else []
        p = subprocess.run([*shut, sys.executable, SLOT, *argv], env=self.env(**env), cwd=self.tmp, stdin=subprocess.DEVNULL,
                           stdout=w, stderr=subprocess.PIPE, text=True, timeout=60)
        os.close(w)
        return p.returncode, p.stderr

    def test_a_closed_output_ends_nothing(self):
        for kind in ("pipe", "terminal", "start"):
            with self.subTest(kind):
                shutil.rmtree(self.out, True)
                self.assertEqual(self.closed(kind, "-j", "1", self.list("true", "true", "sh -c 'exit 3'")), (1, ""))
                got = json.loads(Path(self.out, "results.json").read_text())
                self.assertEqual(sorted(r["verdict"] for r in got.values()), ["FAIL", "PASS", "PASS"])

    def test_a_closed_output_keeps_the_exit_code(self):
        self.assertEqual(self.closed("pipe", self.list("echo $HOME")), (2, ""))
        self.box(NO_MEMORY)
        for kind in ("pipe", "terminal", "start"):
            with self.subTest(kind):
                code, err = self.closed(kind, "--wait", "0", self.list("true"), slot=False)
                self.assertEqual(code, 3, err)
                self.assertNotIn("Traceback", err)

    def test_a_reader_that_stalls_holds_up_no_time_limit_and_no_stop(self):
        pids, go = os.path.join(self.tmp, "pids"), os.path.join(self.tmp, "stay")
        Path(go).touch()
        work = f"sh -c 'echo $$ >> {pids}; while [ -e {go} ]; do sleep 0.1; done'"
        for blocking in (True, False):
            for how in ("limit", "stop"):
                with self.subTest(blocking=blocking, how=how):
                    shutil.rmtree(self.out, True)
                    Path(pids).write_text("")
                    argv, env = self.many("--grace", "1", "--timeout", "1" if how == "limit" else "600", self.list(work))
                    r, w, _ = self.full_pipe()
                    self.addCleanup(os.close, r)
                    os.set_blocking(w, blocking)
                    p = subprocess.Popen([sys.executable, SLOT, *argv], env=self.env(**env), cwd=self.tmp,
                                         stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.DEVNULL)
                    self.addCleanup(p.wait)
                    self.addCleanup(p.kill)
                    os.close(w)
                    if how == "stop":
                        self.assertTrue(wait_for(lambda: Path(pids).read_text().strip()))
                        p.send_signal(signal.SIGTERM)
                        self.assertEqual(p.wait(timeout=30), 143)
                    else:
                        self.assertTrue(wait_for(lambda: self.verdicts() == ["TIMEOUT"]))
                    pid = Path(pids).read_text().strip()  # none when a slow box stopped it before its first line
                    self.assertTrue(not pid or wait_for(lambda: not alive(pid)), "its command goes on")

    def test_ctrl_c_ends_the_last_wait_for_a_reader_that_stalls(self):
        argv, env = self.many(self.list("true"))
        r, w, _ = self.full_pipe()
        self.addCleanup(os.close, r)
        os.set_blocking(w, True)
        p = subprocess.Popen([sys.executable, SLOT, *argv], env=self.env(**env), cwd=self.tmp, stdin=subprocess.DEVNULL,
                             stdout=w, stderr=w, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        os.close(w)
        self.assertTrue(wait_for(lambda: self.verdicts() == ["PASS"]))
        for _ in range(4):  # the first may come while its last command is still being booked
            p.send_signal(signal.SIGINT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=8)
                break
        self.assertIn(p.returncode, (130, -signal.SIGINT))

    def test_a_list_from_a_closed_input_is_refused(self):
        argv, env = self.many("-")
        p = subprocess.run(["sh", "-c", 'exec "$@" <&-', "sh", sys.executable, SLOT, *argv], env=self.env(**env), cwd=self.tmp,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stderr), (2, ""))
        self.assertIn("standard input is closed", p.stdout)

    def test_a_stopped_rerun_keeps_no_old_verdict(self):
        log, script = os.path.join(self.tmp, "runs"), os.path.join(self.tmp, "thrice")
        Path(script).write_text(f"echo run >> {log}; case $(wc -l < {log} | tr -d ' ') in 1) exit 7;; 2) sleep 60;; esac\n")
        args = self.list(f"sh {script}")
        self.assertEqual(self.finish(args).returncode, 1)
        p, out = self.begin("again", "--failed-too", args)
        self.assertTrue(wait_for(lambda: len(Path(log).read_text().split()) == 2), out())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=60), 143, out())
        self.assertIn("runs what is not finished", out())
        p = self.finish(args)  # what it advised
        self.assertEqual((p.returncode, len(Path(log).read_text().split())), (0, 3), p.stdout + p.stderr)

    def test_a_command_the_box_had_no_process_for_is_not_judged(self):
        slot = load_slot()
        for code, verdict in ((errno.EAGAIN, "STOPPED"), (errno.ENOMEM, "STOPPED"), (errno.ENOENT, "FAIL")):
            with self.subTest(code=code), mock.patch.object(slot.subprocess, "Popen", side_effect=OSError(code, "no")):
                job = slot.Job(1, ["true"], 1)
                job.start(self.tmp, self.env())
                self.assertEqual((job.rc, job.verdict), (127, verdict))
        args, real = self.list("true"), subprocess.Popen
        argv, env = self.many(args)
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(**env), clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(out, "reconfigure", lambda **_k: None, create=True):
            def popen(words, *a, **k):
                if words == ["true"]:
                    raise OSError(errno.EAGAIN, "no process")
                return real(words, *a, **k)
            with mock.patch.object(slot.subprocess, "Popen", popen):
                self.assertEqual(slot.main(argv), 1)
        self.assertIn("1 not finished", out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.out, "results.json")))
        p = self.finish(args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("from the earlier run", p.stdout)

    def test_a_write_error_leaves_nothing_of_an_inner_run_many(self):
        pids = os.path.join(self.tmp, "pids")
        Path(self.tmp, "inner").write_text(f"sh -c 'trap \"\" TERM; echo $$ >> {pids}; while [ -e {pids} ]; do sleep 0.1; done'\n")
        inner = f"{sys.executable} {SLOT} run-many --holder me --out {self.tmp}/in {self.tmp}/inner"
        quick = f"sh -c 'until [ -s {pids} ]; do sleep 0.1; done; mkdir {self.out}/results.json'"  # so it can't be written
        p, out = self.begin("outer", "--grace", "12", self.list(inner, quick))
        self.assertEqual(p.wait(timeout=60), 1, out())
        self.assertIn("run-many: stopped, cannot write", out())
        got = Path(pids).read_text().split()
        self.assertEqual((len(got), [x for x in got if alive(x)]), (1, []))

    def test_a_limit_no_time_reaches_is_refused(self):
        for limit in ("--timeout", "--grace"):
            for x in ("nan", "inf", "-1"):
                with self.subTest(limit=limit, x=x):
                    p = self.finish(f"{limit}={x}", self.list("true"))
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("must be above 0", p.stdout)

    def test_a_stop_leaves_a_timeout_a_timeout(self):
        slot = load_slot()
        job = slot.Job(1, ["x"], 1)
        job.t0, job.p = time.monotonic() - 99, mock.Mock(pid=1, poll=lambda: None)
        with mock.patch.object(slot.os, "killpg"):
            job.end(4, "TIMEOUT")
            job.end(4, "STOPPED")
        self.assertEqual(job.verdict, "TIMEOUT")

    def test_a_run_many_inside_another_leaves_nothing_behind(self):
        pids = os.path.join(self.tmp, "pids")
        Path(self.tmp, "inner").write_text(f"sh -c 'trap \"\" TERM; echo $$ >> {pids}; while [ -e {pids} ]; do sleep 0.1; done'\n")
        inner = f"{sys.executable} {SLOT} run-many --holder me --grace 4 --out {self.tmp}/in {self.tmp}/inner"
        p, out = self.begin("outer", "--grace", "4", self.list(inner))
        self.assertTrue(wait_for(lambda: os.path.exists(pids) and Path(pids).read_text().strip()), out())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=60), 143, out())
        got = Path(pids).read_text().split()
        self.assertEqual((len(got), [x for x in got if alive(x)]), (1, []))

    def test_one_folder_serves_one_run_and_damage_is_said(self):
        p, out = self.begin("a", self.workers(1))
        self.assertTrue(wait_for(self.live), out())
        second = self.finish(self.workers(1))
        self.assertEqual(second.returncode, 2, second.stdout)
        self.assertIn("another run-many works in", second.stdout)
        self.go()
        self.assertEqual(p.wait(timeout=30), 0, out())
        for bad in ("{", "[]", "{}", '{"x": 1}', '{"x": {"verdict": "?", "rc": 0, "secs": 1, "log": "x"}}',
                    '{"x": {"verdict": "PASS", "rc": 0, "secs": "x", "log": "x"}}', '{"x": {"verdict": "PASS", "rc": 0, "secs": 1, "log": 1}}'):
            with self.subTest(bad):
                Path(self.out, "results.json").write_text(bad)
                p2 = self.finish(self.workers(1))
                self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
                self.assertIn("is damaged", p2.stdout)


if __name__ == "__main__":
    unittest.main()
