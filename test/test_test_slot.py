"""fleet test-slot (bin/fleet-test-slot, issue #675): N test slots with a -j share each, exclusive locks for shared
test resources, who holds what, stale holders taken over, and `run` freeing everything when its command ends.

Every case uses its own mktemp FLEET_STATE and drops the calling fleet's FLEET_* vars; nothing here starts tmux.
"""
import fcntl
import json
import math
import os
from pathlib import Path
import runpy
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
FLEET = os.path.join(ROOT, "bin", "fleet")


def wait_for(pred, secs=20):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class TestSlot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_test_slot.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.dir = os.path.join(self.state, "test-slots")

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k != "GITHUB_ACTIONS"}
        env.update(FLEET_STATE=self.state, FLEET_TEST_BOX_CHECK="off")  # test_test_slot_box.py turns it on
        env.update(extra)
        return env

    def slot(self, *args, timeout=60, **extra):
        return subprocess.run([sys.executable, SLOT, *args], env=self.env(**extra), capture_output=True, text=True,
                              timeout=timeout)

    def status(self):
        p = self.slot("status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_direct_parallel_runners_share_admission(self):
        # #867: a full run and a named run race for one slot. Hold the first
        # file until the second runner explicitly reports waiting or enters.
        root = Path(self.tmp)
        tests = root / "test"
        tests.mkdir()
        (root / "bin").mkdir()
        shutil.copy(SLOT, root / "bin")
        (root / "lib").mkdir()
        shutil.copy(Path(HERE).parent / "lib" / "fleet_state_guard.py", root / "lib")
        runner = tests / "run_all.py"
        shutil.copy(Path(HERE) / runner.name, runner)
        (tests / "test_probe.sh").write_text("""
set -eu
touch "$PROBE/entered-$WHO"
until [ -e "$PROBE/release" ]; do
    [ "$SECONDS" -lt 45 ] || exit 1
    sleep 0.05
done
""")

        def start(who, *args):
            env = self.env(FLEET_TEST_SLOTS="1", HOME=self.tmp, XDG_CACHE_HOME=self.tmp,
                           PROBE=self.tmp, WHO=who)
            log = root / who
            with log.open("w") as f:
                proc = subprocess.Popen([sys.executable, str(runner), "-j", "2", "-o", str(root / (who + "-out")),
                                         *args], env=env, stdout=f, stderr=f)
            self.addCleanup(proc.wait, timeout=60)
            return proc, log

        first, one = start("one")
        try:
            self.assertTrue(wait_for(lambda: (root / "entered-one").exists()), one.read_text())
            listing, listed = start("listing", "--list")
            self.assertEqual(listing.wait(timeout=20), 0, listed.read_text())
            self.assertEqual(listed.read_text().strip(), "test_probe.sh")
            cancelled, log = start("cancelled")
            self.assertTrue(wait_for(lambda: "waiting for" in log.read_text()), log.read_text())
            cancelled.terminate()
            self.assertEqual(cancelled.wait(timeout=10), 143, log.read_text())
            self.assertFalse((root / "entered-cancelled").exists())
            second, two = start("two", "test_probe.sh")
            self.assertTrue(wait_for(lambda: "waiting for" in two.read_text() or (root / "entered-two").exists()
                                     or second.poll() is not None), two.read_text())
            self.assertFalse((root / "entered-two").exists(), two.read_text())
            self.assertIn("waiting for", two.read_text())
            self.assertEqual(len(self.status()["held"]), 1)
        finally:
            (root / "release").touch()
        self.assertEqual(first.wait(timeout=60), 0, one.read_text())
        self.assertEqual(second.wait(timeout=60), 0, two.read_text())
        self.assertTrue((root / "entered-two").exists())
        self.assertEqual(self.status()["held"], {})

        # The outer slot must be reused even when the gate assigns a smaller share.
        nested = self.slot("run", "--", "env", "FLEET_TEST_SLOT_JOBS=1", sys.executable,
                           str(runner), "-j", "2", "-o", str(root / "nested-out"),
                           FLEET_TEST_SLOTS="1", HOME=self.tmp, XDG_CACHE_HOME=self.tmp,
                           PROBE=self.tmp, WHO="nested")
        self.assertEqual(nested.returncode, 0, nested.stderr)
        self.assertIn("-j 1,", nested.stdout)
        self.assertTrue((root / "entered-nested").exists())
        self.assertEqual(self.status()["held"], {})

    def test_load_cap(self):
        cap = runpy.run_path(os.path.join(HERE, "run_all.py"))["load_cap"]
        self.assertEqual(cap(16, 18, 12.5), 5)
        self.assertEqual(cap(16, 18, 80), 4, "one busy moment never makes the whole run serial")
        self.assertEqual(cap(4, 3, 2.4), 4)
        self.assertEqual(cap(2, 18, 80), 2, "the floor never exceeds what was asked for or the slot's share")
        self.assertEqual(cap(1, 18, 0), 1)
        self.assertEqual(cap(4, 18, 0), 4)

    def test_github_runner_keeps_its_workflows_width(self):
        # a fresh 3-core macOS runner, still busy from its tool install: the workflow's -j 4 stands and no slot is taken
        admit = runpy.run_path(os.path.join(HERE, "run_all.py"))["admit_parallel"]
        inherited = {"FLEET_TEST_SLOT": "1", "FLEET_TEST_SLOT_JOBS": "8"}
        with mock.patch.object(os, "getloadavg", return_value=(9.0, 9.0, 9.0)), \
                mock.patch.object(os, "cpu_count", return_value=3), \
                mock.patch.object(os, "execv", side_effect=AssertionError("went for a slot of its own")):
            with mock.patch.dict(os.environ, self.env(GITHUB_ACTIONS="true"), clear=True):
                self.assertEqual(admit(4), 4)
                self.assertFalse(os.path.exists(self.dir), "no slot dir touched")
            # control: off GitHub, inside a slot this process holds, the same ask gets the slot's share, at most 8
            take = self.slot("take", "--slots", "1", "--holder", "lane-a", "--pid", str(os.getpid()))
            self.assertEqual(take.returncode, 0, take.stderr)
            with mock.patch.dict(os.environ, self.env(FLEET_NAME="lane-a", **inherited), clear=True):
                self.assertEqual(admit(16), min(8, self.status()["held"]["1"]["jobs"]))

    def test_take_hands_out_n_slots_then_busy_lists_holders(self):
        a = self.slot("take", "--slots", "2", "--holder", "lane-a")
        self.assertEqual(a.returncode, 0, a.stderr)
        self.assertRegex(a.stdout, r"^SLOT 1/2 holder=lane-a jobs=\d+$")
        again = self.slot("take", "--slots", "2", "--holder", "lane-a")
        self.assertEqual(again.stdout, a.stdout, "a holder that already holds a slot gets the same one")
        self.assertRegex(self.slot("take", "--slots", "2", "--holder", "lane-b").stdout, r"^SLOT 2/2 holder=lane-b")
        c = self.slot("take", "--slots", "2", "--holder", "lane-c")
        self.assertEqual(c.returncode, 3, c.stdout)
        self.assertIn("BUSY: all 2 slots held", c.stdout)
        self.assertIn("slot 1: holder=lane-a", c.stdout)
        self.assertIn("slot 2: holder=lane-b", c.stdout)
        st = self.status()
        self.assertEqual({k: v["holder"] for k, v in st["held"].items()}, {"1": "lane-a", "2": "lane-b"})
        text = self.slot("status", "--slots", "2").stdout
        self.assertIn("test slots: 2/2 held", text)
        self.assertIn("slot 2: holder=lane-b", text)

    def test_done_frees_and_a_waiting_take_gets_the_slot(self):
        self.slot("take", "--slots", "1", "--holder", "first")
        # the waiter's stderr goes to a file, so the test frees the slot only once the waiter has said it waits:
        # slot-1.json is the first holder's and exists before the waiter starts (#735)
        errf = os.path.join(self.tmp, "waiter.err")
        with open(errf, "w") as ef:
            w = subprocess.Popen([sys.executable, SLOT, "take", "--slots", "1", "--holder", "second", "--wait", "30"],
                                 env=self.env(), stdout=subprocess.PIPE, stderr=ef, text=True)
        self.addCleanup(lambda: w.poll() is None and w.kill())

        def said_wait():
            with open(errf) as f:
                return "waiting for one of 1 test slots" in f.read()
        self.assertTrue(wait_for(lambda: w.poll() is None and said_wait()))
        d = self.slot("done", "--holder", "first")
        self.assertEqual(d.returncode, 0, d.stdout)
        self.assertIn("FREED slot 1 holder=first", d.stdout)
        out, _ = w.communicate(timeout=30)
        with open(errf) as f:
            err = f.read()
        self.assertEqual(w.returncode, 0, out + err)
        self.assertIn("SLOT 1/1 holder=second", out)
        self.assertIn("waiting for one of 1 test slots", err)
        self.assertEqual(self.slot("done", "--holder", "nobody").returncode, 1)

    def waiter(self, name, *args, slots="1", cmd="take"):
        """A process queued for a slot: returned once it has said it waits, so waiters start in a known order."""
        out, err = (os.path.join(self.tmp, f"{name}.{x}") for x in ("out", "err"))
        with open(out, "w") as o, open(err, "w") as e:
            p = subprocess.Popen([sys.executable, SLOT, cmd, "--slots", slots, "--holder", name, "--wait", "120", *args],
                                 env=self.env(), stdout=o, stderr=e)

        def stop():
            if p.poll() is None:
                p.kill()
            p.wait()
        self.addCleanup(stop)
        self.assertTrue(wait_for(lambda: p.poll() is not None or "waiting for one of" in Path(err).read_text()))
        self.assertIsNone(p.poll(), Path(out).read_text() + Path(err).read_text())
        return p

    def suspend(self, p):
        """Stop a waiter between two polls: one stopped while it holds the mutex would hang every later call."""
        def stopped_outside_the_mutex():
            p.send_signal(signal.SIGSTOP)
            self.assertTrue(wait_for(lambda: subprocess.run(["ps", "-o", "stat=", "-p", str(p.pid)], text=True,
                                                            capture_output=True).stdout.strip().startswith("T")))
            fd = os.open(os.path.join(self.dir, ".mutex"), os.O_RDWR)
            try:
                for _ in range(20):  # another waiter holds it for a moment only; a stopped one, for good
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return True
                    except BlockingIOError:
                        time.sleep(0.05)
            finally:
                os.close(fd)
            p.send_signal(signal.SIGCONT)
            return False
        self.assertTrue(wait_for(stopped_outside_the_mutex))

    def holder(self, k="1"):
        return self.status()["held"].get(k, {}).get("holder")

    def queue(self):
        return [w["holder"] for w in self.status()["waiting"]]

    def test_waiters_get_the_slot_in_the_order_they_asked(self):
        """issue #885: the slot frees while every waiter is between two polls (stopped here, so it is certain), and a
        new caller asks first: it is not its turn. Then the waiters are served first come, first served."""
        self.slot("take", "--slots", "1", "--holder", "first")
        names = ["w1", "w2", "w3", "w4"]
        procs = [self.waiter(n) for n in names]
        for p in procs:
            self.suspend(p)
        self.slot("done", "--holder", "first")
        late = self.slot("take", "--slots", "1", "--holder", "late")
        self.assertEqual(late.returncode, 3, "a new caller passed four waiters: " + late.stdout)
        for p in reversed(procs):  # the last waiter polls first
            p.send_signal(signal.SIGCONT)
        order = []
        for _ in names:
            self.assertTrue(wait_for(lambda: self.holder() is not None), order)
            order.append(self.holder())
            self.slot("done", "--slot", "1")
        self.assertEqual(order, names)
        self.assertEqual([p.wait(timeout=20) for p in procs], [0] * 4)
        self.assertEqual(os.listdir(self.dir), [".mutex"], "nothing left behind")

    def test_a_later_waiter_never_passes_an_earlier_one(self):
        """issue #885: the slot frees while both waiters are between two polls, and only the second one polls."""
        self.slot("take", "--slots", "1", "--holder", "first")
        procs = [self.waiter(n) for n in ("w1", "w2")]
        for p in procs:
            self.suspend(p)
        self.slot("done", "--holder", "first")
        resumed = time.time()
        procs[1].send_signal(signal.SIGCONT)

        def polled():  # w2 took the slot, or refreshed its place in the queue twice since it resumed
            if self.holder():
                return True
            for n in os.listdir(self.dir):
                if n.startswith("wait-") and json.loads(Path(self.dir, n).read_text())["holder"] == "w2":
                    return os.stat(os.path.join(self.dir, n)).st_mtime > resumed + 0.6
        self.assertTrue(wait_for(polled))
        self.assertIsNone(self.holder(), "w2 was served before w1")
        procs[0].send_signal(signal.SIGCONT)
        self.assertTrue(wait_for(lambda: self.holder() is not None))
        self.assertEqual(self.holder(), "w1")

    def test_status_shows_the_queue_in_order(self):
        self.assertEqual(self.queue(), [])
        self.assertIn("waiting: none", self.slot("status", "--slots", "1").stdout)
        self.slot("take", "--slots", "1", "--holder", "first")
        a = self.waiter("w1", "--note", "suite a")
        self.waiter("w2")
        self.assertEqual(self.queue(), ["w1", "w2"])
        self.assertEqual(self.status()["waiting"][0]["pid"], a.pid)
        text = self.slot("status", "--slots", "1").stdout
        self.assertRegex(text, r"waiting: 2, first come, first served\n  1\. holder=w1 .*note='suite a'\n  2\. holder=w2 ")
        busy = self.slot("take", "--slots", "1", "--holder", "late")
        self.assertRegex(busy.stdout, r"BUSY: all 1 slots held\n  slot 1: holder=first .*\n  waiting 1: holder=w1 ")
        self.assertEqual(self.queue(), ["w1", "w2"], "a take that does not wait joins no queue")

    def test_a_dead_cancelled_or_timed_out_waiter_does_not_block_the_queue(self):
        self.slot("take", "--slots", "1", "--holder", "first")
        dead = self.waiter("dead")
        cancelled = self.waiter("cancelled", "--", "true", cmd="run")
        self.assertEqual(self.slot("take", "--slots", "1", "--holder", "gives-up", "--wait", "1").returncode, 3)
        self.waiter("alive")
        self.assertEqual(self.queue(), ["dead", "cancelled", "alive"], "one that timed out left the queue")
        cancelled.terminate()
        self.assertEqual(cancelled.wait(timeout=20), 128 + signal.SIGTERM)
        self.assertEqual(self.queue(), ["dead", "alive"], "a cancelled run left the queue")
        dead.kill()
        dead.wait()
        self.slot("done", "--holder", "first")
        self.assertTrue(wait_for(lambda: self.holder() == "alive"), self.status())
        self.assertEqual(self.queue(), [])

    def test_a_waiter_that_stopped_polling_is_passed_but_keeps_its_place(self):
        self.slot("take", "--slots", "1", "--holder", "first")
        stuck = self.waiter("stuck")
        self.waiter("next")
        self.suspend(stuck)
        for n in os.listdir(self.dir):
            if n.startswith("wait-") and json.loads(Path(self.dir, n).read_text())["holder"] == "stuck":
                os.utime(os.path.join(self.dir, n), (time.time() - 300,) * 2)  # its last poll was 5 minutes ago
        self.assertIn("not polling", self.slot("status", "--slots", "1").stdout)
        self.slot("done", "--holder", "first")
        self.assertTrue(wait_for(lambda: self.holder() == "next"), self.status())
        self.waiter("later")
        stuck.send_signal(signal.SIGCONT)
        self.assertTrue(wait_for(lambda: not any(w["stale"] for w in self.status()["waiting"])))
        self.assertEqual(self.queue(), ["stuck", "later"])
        self.slot("done", "--holder", "next")
        self.assertTrue(wait_for(lambda: self.holder() == "stuck"), self.status())

    def test_a_waiter_holds_back_only_the_slots_it_can_use(self):
        """A waiter limited to slot 1 does not keep a later caller off slot 2, and one free slot per waiter is kept."""
        self.slot("take", "--slots", "1", "--holder", "first")
        w = self.waiter("only-1")
        p = self.slot("take", "--slots", "2", "--holder", "two")
        self.assertIn("SLOT 2/2 holder=two", p.stdout)
        self.suspend(w)
        self.slot("done", "--holder", "first")
        p = self.slot("take", "--slots", "2", "--holder", "three")
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("BUSY: every free slot of 2 goes to a waiter ahead", p.stdout)
        self.assertIn("SLOT 2/2 holder=two", self.slot("take", "--slots", "2", "--holder", "two").stdout,
                      "a holder gets its own slot back, queue or not")
        w.send_signal(signal.SIGCONT)
        self.assertTrue(wait_for(lambda: self.holder() == "only-1"), self.status())

    def test_a_slot_whose_pid_is_gone_is_taken_over(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.assertEqual(self.slot("take", "--slots", "1", "--holder", "gone", "--pid", str(dead.pid)).returncode, 0)
        self.assertIn("STALE (pid", self.slot("status", "--slots", "1").stdout)
        p = self.slot("take", "--slots", "1", "--holder", "next")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("SLOT 1/1 holder=next", p.stdout)

    def test_a_slot_past_its_ttl_is_taken_over(self):
        self.slot("take", "--slots", "1", "--holder", "old", "--ttl", "60")
        path = os.path.join(self.dir, "slot-1.json")
        with open(path) as f:
            rec = json.load(f)
        rec["started"] -= 120
        with open(path, "w") as f:
            json.dump(rec, f)
        self.assertEqual(self.slot("take", "--slots", "1", "--holder", "new").returncode, 0)
        with open(path) as f:
            self.assertEqual(json.load(f)["holder"], "new")

    def test_racing_takers_never_share_a_slot(self):
        procs = [subprocess.Popen([sys.executable, SLOT, "take", "--slots", "3", "--holder", f"h{i}"],
                                  env=self.env(), stdout=subprocess.PIPE, text=True) for i in range(12)]
        outs = [(p.communicate(timeout=60)[0], p.returncode) for p in procs]
        got = [o.split()[1] for o, rc in outs if rc == 0]
        self.assertEqual(sorted(got), ["1/3", "2/3", "3/3"], outs)
        self.assertEqual(sum(1 for _, rc in outs if rc == 3), 9)

    def test_slot_count_and_jobs_share(self):
        cores = os.cpu_count() or 1
        p = self.slot("take", "--holder", "x", FLEET_TEST_SLOTS="2")
        self.assertRegex(p.stdout, rf"^SLOT 1/2 holder=x jobs={max(1, min(cores // 2, 16))}$")
        st = self.status()
        self.assertGreaterEqual(st["slots"], 1, "auto-sized N is at least 1")
        self.assertEqual(st["cores"], cores)

    def test_lock_is_exclusive_and_only_its_holder_unlocks(self):
        self.assertEqual(self.slot("lock", "orbstack", "--holder", "gate-1").stdout.strip(), "LOCK orbstack holder=gate-1")
        b = self.slot("lock", "orbstack", "--holder", "gate-2")
        self.assertEqual(b.returncode, 3)
        self.assertIn("BUSY: lock orbstack held by holder=gate-1", b.stdout)
        self.assertEqual(self.slot("unlock", "orbstack", "--holder", "gate-2").returncode, 1)
        self.assertEqual(self.slot("lock", "port:8080", "--holder", "gate-2").returncode, 0)
        self.assertIn("port:8080: holder=gate-2", self.slot("status").stdout)
        self.assertEqual(self.slot("unlock", "orbstack", "--holder", "gate-1").returncode, 0)
        self.assertEqual(self.slot("lock", "orbstack", "--holder", "gate-2").returncode, 0)
        self.assertNotEqual(self.slot("lock", "../x", "--holder", "h").returncode, 0)

    def test_run_exports_the_slot_and_frees_it_with_the_commands_code(self):
        p = self.slot("run", "--slots", "2", "--holder", "r", "--lock", "browser", "--",
                      "sh", "-c", 'echo "slot=$FLEET_TEST_SLOT jobs=$FLEET_TEST_SLOT_JOBS"; exit 7')
        self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"(?m)^slot=1 jobs=\d+$")
        st = self.status()
        self.assertEqual((st["held"], st["locks"]), ({}, {}), "run frees its slot and lock")
        k = self.slot("run", "--holder", "r", "--", "sh", "-c", "kill -9 $$")
        self.assertEqual(k.returncode, -9, "run dies by the signal its command died by")
        self.assertEqual(self.status()["held"], {})

    def test_run_queues_on_a_held_lock_then_runs(self):
        go = os.path.join(self.tmp, "go")
        first = subprocess.Popen([sys.executable, SLOT, "run", "--no-slot", "--lock", "orbstack", "--holder", "one",
                                  "--", sys.executable, "-c",
                                  "import os,sys,time\nend=time.time()+30\n"
                                  "while not os.path.exists(sys.argv[1]) and time.time()<end: time.sleep(0.05)", go],
                                 env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.dir, "lock-orbstack.json"))))
        second = subprocess.Popen([sys.executable, SLOT, "run", "--no-slot", "--lock", "orbstack", "--holder", "two",
                                   "--wait", "30", "--", "echo", "ran-second"],
                                  env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: second.poll() is None and second.kill())
        self.assertTrue(wait_for(lambda: second.poll() is None and "holder=one" in self.slot("status").stdout))
        self.assertIsNone(second.poll(), "the second run waits while the lock is held")
        open(go, "w").close()
        out, _ = second.communicate(timeout=30)
        self.assertEqual(second.returncode, 0, out)
        self.assertIn("waiting for lock orbstack", out)
        self.assertIn("ran-second", out)
        self.assertEqual(first.wait(30), 0)

    def test_run_under_an_inherited_slot_reuses_it(self):
        """issue #861: a run inside another run (FLEET_TEST_SLOT set by an ancestor that holds it) takes no second
        slot, keeps the slot's jobs share, and leaves the slot held when it ends; the outer run frees it."""
        probe = os.path.join(self.tmp, "inner.json")
        inner = (f"{sys.executable} {SLOT} run --slots 3 --holder inner -- "
                 f"sh -c '{sys.executable} {SLOT} status --json > {probe}; echo inner=$FLEET_TEST_SLOT/$FLEET_TEST_SLOT_JOBS'; "
                 f"{sys.executable} {SLOT} status --json > {probe}.after")
        p = self.slot("run", "--slots", "3", "--holder", "outer", "--", "sh", "-c",
                      'echo outer=$FLEET_TEST_SLOT/$FLEET_TEST_SLOT_JOBS; ' + inner)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        outer = [l for l in p.stdout.splitlines() if l.startswith("outer=")][0][len("outer="):]
        self.assertIn(f"inner={outer}", p.stdout, "the inner command sees the outer slot and its jobs share")
        self.assertIn("(inherited)", p.stdout)
        with open(probe) as f:
            held = json.load(f)["held"]
        self.assertEqual(sorted(held), ["1"], f"one slot held while the inner run runs: {held}")
        self.assertEqual(held["1"]["holder"], "outer")
        with open(probe + ".after") as f:
            self.assertEqual(sorted(json.load(f)["held"]), ["1"], "the inner run leaves the outer slot held")
        self.assertEqual(self.status()["held"], {}, "the outer run frees it")

    def test_run_reuses_an_inherited_slot_its_own_holder_took(self):
        """issue #861: a lane that took a slot with `take` (no pid) and exports FLEET_TEST_SLOT gets it back from run."""
        t = self.slot("take", "--slots", "2", "--holder", "lane-a")
        self.assertEqual(t.returncode, 0, t.stdout)
        p = self.slot("run", "--slots", "2", "--holder", "lane-a", "--", "sh", "-c",
                      f"{sys.executable} {SLOT} status --json", FLEET_TEST_SLOT="1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(sorted(json.loads(p.stdout[p.stdout.index("{"):])["held"]), ["1"])
        self.assertEqual(sorted(self.status()["held"]), ["1"], "run does not free a slot it did not take")

    def test_run_ignores_an_inherited_slot_it_does_not_share(self):
        """issue #861: FLEET_TEST_SLOT naming a slot another lane holds (not an ancestor, not this holder), or a free
        one, is not a slot this run holds: it takes its own."""
        self.slot("take", "--slots", "3", "--holder", "other")
        for k in ("1", "3"):
            p = self.slot("run", "--slots", "3", "--holder", "me", "--", "sh", "-c", 'echo slot=$FLEET_TEST_SLOT',
                          FLEET_TEST_SLOT=k)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("slot=2", p.stdout, f"FLEET_TEST_SLOT={k}")
            self.assertNotIn("(inherited)", p.stdout)

    def test_run_gives_up_after_wait(self):
        self.slot("lock", "browser", "--holder", "other")
        p = self.slot("run", "--no-slot", "--lock", "browser", "--wait", "1", "--holder", "me", "--", "true")
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("BUSY: lock browser held by holder=other", p.stdout)

    def test_fleet_dispatch(self):
        p = subprocess.run(["bash", FLEET, "test-slot", "status", "--slots", "3"], env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("test slots: 0/3 held", p.stdout)
        self.assertTrue(os.path.isdir(self.dir), "state lives under $FLEET_STATE/test-slots")


class Mac:
    """A made-up Mac with 18 cores: a clock the test moves, and a load average that follows what runs the way the
    real one does (one-minute decay). `other(t)` is other lanes' work, `leg(t)` the gate's Linux leg, in runnable
    threads; each of the run's own tests adds `per_test(t)`."""

    def __init__(self, run_all, start, other=lambda t: 0, leg=lambda t: 0, per_test=lambda t: 1.6, workers=0, jobs=8,
                 cores=18):
        self.t, self.value, self.running, self.said = 0.0, float(start), 0, []
        self.other, self.leg, self.per_test, self.run_all = other, leg, per_test, run_all
        self.width = run_all.Width(jobs, cores=cores, load=lambda: self.value, clock=lambda: self.t, leg_workers=workers,
                                   leg_up=lambda: self.leg(self.t) > 0)

    def sleep(self, secs):
        end = self.t + secs
        while self.t < end:
            dt = min(5.0, end - self.t)
            k = math.exp(-dt / 60)
            now = self.other(self.t) + self.leg(self.t) + self.running * self.per_test(self.t)
            self.value = self.value * k + now * (1 - k)
            self.t += dt

    def wait(self):
        self.run_all.wait_quiet(self.width, say=self.said.append, sleep=self.sleep, clock=lambda: self.t)
        return self.t

    def run(self, secs):
        """Tests of about 15 s with a full queue: -> how many ran at once, every 15 s."""
        out, end = [], self.t + secs
        while self.t < end:
            for _ in range(self.running):
                self.width.end()
            self.running = 0
            while self.running < self.width.allowed():
                self.width.begin()
                self.running += 1
            out.append(self.running)
            self.sleep(15)
        return out


class LoadWidth(unittest.TestCase):
    """#611: how many tests run at once follows the load other work makes, looked at again before each test."""

    def setUp(self):
        sys.path.insert(0, HERE)
        self.addCleanup(sys.path.remove, HERE)
        import run_all
        self.run_all = run_all

    def test_a_busy_moment_is_waited_out(self):
        mac = Mac(self.run_all, start=49)
        waited = mac.wait()
        self.assertTrue(30 < waited < 180, waited)
        self.assertEqual(set(mac.run(1800)), {8})
        self.assertEqual(len(mac.said), 2, mac.said)  # that it waits, and how that ended
        quiet = Mac(self.run_all, start=6)
        self.assertEqual((quiet.wait(), quiet.said), (0, []), "a quiet Mac starts at once and says nothing")

    def test_a_small_mac_at_rest_never_waits(self):
        for cores, idle in ((8, 0.3), (8, 2.5), (10, 3.0), (12, 3.5)):
            with self.subTest(cores=cores, idle=idle):
                mac = Mac(self.run_all, start=idle, other=lambda t: idle, cores=cores)
                self.assertEqual((mac.wait(), mac.said), (0, []))
        busy = Mac(self.run_all, start=9, other=lambda t: 9 if t < 200 else 0, cores=8)
        self.assertTrue(200 < busy.wait() < 400, "control: a busy one still waits")

    def test_a_mac_that_stays_busy_starts_at_four_after_ten_minutes_and_goes_back_to_eight(self):
        mac = Mac(self.run_all, start=30, other=lambda t: 30 if t < 1500 else 0)
        self.assertTrue(600 <= mac.wait() <= 610, mac.t)
        busy = mac.run(1500 - mac.t)
        self.assertEqual(set(busy), {4}, "other work holds it at the floor")
        after = mac.run(1800)
        self.assertEqual(after[0], 4)
        self.assertEqual(set(after[12:]), {8}, "back to 8 within three minutes of the other work's end")

    def test_its_own_tests_never_slow_it_down(self):
        # 8 tests made a load of 7 to 20 on the real Mac; the old rule turns the median, 13, into 5 at once
        mac = Mac(self.run_all, start=6, per_test=lambda t: 1.6 + 0.8 * math.sin(t / 97))
        mac.wait()
        seen, loads = [], []
        for _ in range(240):
            seen += mac.run(15)
            loads.append(mac.value)
        self.assertGreater(max(loads), 15)
        self.assertLess(self.run_all.load_cap(8, 18, max(loads)), 5, "control: the bare load says 4")
        self.assertEqual(set(seen), {8})

    def test_the_gates_other_leg_is_no_reason_to_wait_or_slow_down(self):
        leg = dict(start=6, leg=lambda t: 12)
        mac = Mac(self.run_all, workers=8, **leg)
        self.assertEqual(mac.wait(), 0)
        self.assertEqual(set(mac.run(3600)), {8})
        control = Mac(self.run_all, workers=0, **leg)
        self.assertLess(min(control.run(3600)), 8, "control: the same load from someone else does count")

    def test_an_ended_leg_stops_excusing_load(self):
        mac = Mac(self.run_all, start=6, workers=8, leg=lambda t: 12 if t < 1200 else 0,
                  other=lambda t: 0 if t < 1200 else 20)
        self.assertEqual(set(mac.run(1200)), {8})
        self.assertEqual(set(mac.run(1200)[20:]), {4})

    def test_tests_that_mostly_wait_never_hide_much_other_work(self):
        # 1.5 a test is too much for these, so some of the other work passes for the run's own; the cost is bounded
        for per_test in (0, 0.5, 1.0):
            for other in range(0, 41, 2):
                mac = Mac(self.run_all, start=other, other=lambda t: other, per_test=lambda t: per_test)
                seen = mac.run(3600)[120:]
                with self.subTest(per_test=per_test, other=other):
                    if max(seen) > 4:
                        self.assertLess(other + per_test * max(seen), 22.5)
        mac = Mac(self.run_all, start=6, other=lambda t: 20 if t > 900 else 0, per_test=lambda t: 0.5)
        self.assertEqual(set(mac.run(900)), {8})
        self.assertEqual(set(mac.run(1800)[40:]), {4}, "20 of other work beside 8 waiting tests brings it down to 4")

    def test_never_more_than_eight_nor_the_share_nor_less_than_four(self):
        for jobs, start, want in ((8, 0, 8), (6, 0, 6), (8, 500, 4), (5, 500, 4)):
            with self.subTest(jobs=jobs, start=start):
                self.assertEqual(Mac(self.run_all, start=start, jobs=jobs).width.allowed(), want)
        self.assertEqual(self.run_all.MAX_JOBS, 8)

    def test_no_load_reading_keeps_the_width(self):
        def broken():
            raise OSError
        self.assertEqual(self.run_all.Width(8, cores=18, load=broken, clock=lambda: 0.0).allowed(), 8)

    def test_only_a_run_with_a_slot_and_room_above_the_floor_looks_at_the_load(self):
        make = self.run_all.load_width
        with mock.patch.dict(os.environ, {"FLEET_TEST_SLOT_OTHER_LEG": "8"}):
            os.environ.pop("GITHUB_ACTIONS", None)
            self.assertEqual(make(8).leg_workers, 8)
            with mock.patch.dict(os.environ, FLEET_TEST_BOX_CHECK="off"):
                self.assertIsNone(make(4), "at the floor the load trims nothing, and nobody looks at the memory")
            os.environ["GITHUB_ACTIONS"] = "true"
            self.assertIsNone(make(8))

    def test_the_other_leg_is_seen_only_while_it_works_in_its_vm_for_this_commit(self):
        d = self.dir()
        script, orb, sha = os.path.join(d, "release_gate_linux_leg.sh"), os.path.join(d, "orb"), "ab" * 20
        os.symlink(shutil.which("bash"), orb)  # not sleep: on some Linux that is one binary that goes by its name
        with open(script, "w") as f:  # first it waits for a suite lock, then an orb client runs under it
            f.write(f"touch {d}/waiting\nread -r _\n{orb} -c 'while :; do sleep 1; done' & echo $! > {d}/pid\nwait\n")
        p = subprocess.Popen(["bash", script, sha, "logs"], stdin=subprocess.PIPE)
        self.addCleanup(p.stdin.close)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertTrue(wait_for(lambda: os.path.exists(f"{d}/waiting")))
        self.assertFalse(self.run_all.linux_leg_up(sha), "a leg that waits for its lock makes no load")
        p.stdin.write(b"go\n")
        p.stdin.flush()
        self.addCleanup(lambda: os.path.exists(f"{d}/pid") and subprocess.run(["kill", Path(f"{d}/pid").read_text().strip()],
                                                                              stderr=subprocess.DEVNULL))
        self.assertTrue(wait_for(lambda: self.run_all.linux_leg_up(sha)))
        self.assertFalse(self.run_all.linux_leg_up("cd" * 20))
        p.kill()
        p.wait()
        self.assertFalse(self.run_all.linux_leg_up(sha))

    def dir(self):
        d = tempfile.mkdtemp(prefix="test_load_width.")
        self.addCleanup(shutil.rmtree, d, True)
        return d

    # The real scripts, start to end, both on a made-up machine with 18 cores (a CI runner has 4, and the slot shares
    # those out). The clock runs 60 times as fast and the load comes from a file the test writes.
    DRIVER = """
import os, subprocess, sys, threading, time
real, path = time.monotonic, sys.argv[1]
time.monotonic = lambda: real() * 60
os.cpu_count = lambda: 18
def load():
    with open(os.environ["LOAD_FILE"]) as f:
        return (float(f.read()), 0, 0)
os.getloadavg = load
sys.path.insert(0, os.path.dirname(path))
sys.argv = [path] + sys.argv[2:]
sys.path.insert(0, os.path.join(os.path.dirname(path), "..", "bin"))
with open(path) as f:
    code = compile(f.read(), path, "exec")
main = sys.modules["__main__"]
main.__file__ = path
exec(code, main.__dict__)
"""

    def set_load(self, root, load):
        """The runner may read the file at any moment, so it never sees a half-written one."""
        (root / "load.new").write_text(str(load))
        os.replace(root / "load.new", root / "load")

    def start(self, load, *args, names=20, **extra):
        root = Path(self.dir())
        (root / "test").mkdir()
        (root / "bin").mkdir()
        (root / "up").mkdir()
        shutil.copy(SLOT, root / "bin")
        (root / "lib").mkdir()
        shutil.copy(Path(HERE).parent / "lib" / "fleet_state_guard.py", root / "lib")
        shutil.copy(Path(HERE) / "run_all.py", root / "test")
        (root / "driver.py").write_text(self.DRIVER)
        self.set_load(root, load)
        for i in range(names):
            (root / "test" / f"test_p{i:02}.sh").write_text(
                f'touch "$UP/{i}"\nuntil [ -e "$UP/go" ] || [ -e "$UP/go{i}" ]; do [ "$SECONDS" -lt 60 ] || exit 1; sleep 0.05; done\n'
                f'rm "$UP/{i}"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k != "GITHUB_ACTIONS"}
        env.update(FLEET_STATE=str(root / "state"), FLEET_TEST_BOX_CHECK="off", FLEET_TEST_SLOTS="1", HOME=str(root), XDG_CACHE_HOME=str(root / "cache"),
                   UP=str(root / "up"), LOAD_FILE=str(root / "load"), **extra)
        log = root / "log"
        with log.open("w") as f:
            p = subprocess.Popen([sys.executable, str(root / "driver.py"), SLOT, "run", "--", sys.executable, str(root / "driver.py"),
                                  str(root / "test" / "run_all.py"), "-o", str(root / "out"), *args],
                                 env=env, stdout=f, stderr=f, start_new_session=True)

        def stop():
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=30)
        self.addCleanup(stop)
        up = lambda: len([n for n in os.listdir(root / "up") if n.isdigit()])
        return root, p, log, up

    def test_the_script_waits_starts_at_four_and_goes_back_to_eight(self):
        root, p, log, up = self.start(60, "-j", "16")
        self.assertTrue(wait_for(lambda: "waiting for a quiet Mac" in log.read_text()), log.read_text())
        self.assertEqual(up(), 0, "no test starts while it waits")
        self.assertTrue(wait_for(lambda: up() >= 4, 40), log.read_text())
        time.sleep(1)  # a minute on its clock: a fifth test would have started
        self.assertEqual(up(), 4, log.read_text())
        self.set_load(root, 3)
        self.assertTrue(wait_for(lambda: up() >= 8), "no test ended, and there is room again\n" + log.read_text())
        time.sleep(1)
        self.assertEqual(up(), 8, "-j 16 still means 8\n" + log.read_text())
        self.assertRegex(log.read_text(), r"run_all: 8 at once now \(load 3\.0, own tests [0-9.]+, other work [0-9.]+\)")
        (root / "up" / "go").touch()
        self.assertEqual(p.wait(timeout=60), 0, log.read_text())
        self.assertIn("20/20 files passed", log.read_text())

    def test_a_named_run_does_not_wait_and_a_stop_ends_the_wait(self):
        root, p, log, up = self.start(60, "-j", "8", "test_p01", "test_p02")
        self.assertTrue(wait_for(lambda: up() == 2), log.read_text())
        self.assertNotIn("waiting", log.read_text())
        (root / "up" / "go").touch()
        self.assertEqual(p.wait(timeout=60), 0, log.read_text())
        root, p, log, up = self.start(60, "-j", "8")
        self.assertTrue(wait_for(lambda: "waiting for a quiet Mac" in log.read_text()), log.read_text())
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=20)
        self.assertEqual(up(), 0)
        self.assertIn("20 not started", log.read_text())

    def test_a_slow_file_is_split_for_the_full_width_even_on_a_busy_start(self):
        root, p, log, up = self.start(60, "-j", "8", "test_big", names=0)
        p.wait(timeout=60)  # nothing of that name yet: only the tree is wanted
        (root / "test" / "__init__.py").touch()
        (root / "test" / "test_big.py").write_text("import unittest\nclass T(unittest.TestCase):\n" + "".join(
            f"    def test_{i}(self): pass\n" for i in range(12)))
        (root / "test" / "ci_times.tsv").write_text("test_big.py\t400\n")
        (root / "test" / "ci_times_linux.tsv").write_text("test_big.py\t400\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k != "GITHUB_ACTIONS"}
        env.update(FLEET_STATE=str(root / "state"), FLEET_TEST_BOX_CHECK="off", FLEET_TEST_SLOTS="1", HOME=str(root), XDG_CACHE_HOME=str(root / "cache"),
                   LOAD_FILE=str(root / "load"))
        r = subprocess.run([sys.executable, str(root / "driver.py"), SLOT, "run", "--", sys.executable, str(root / "driver.py"),
                            str(root / "test" / "run_all.py"), "-j", "8", "-o", str(root / "out2"), "test_big"], env=env,
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 files (8 runs,", r.stdout)


if __name__ == "__main__":
    unittest.main()
