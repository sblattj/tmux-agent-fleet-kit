#!/usr/bin/env python3
"""Issue #1077: a timed wake that fails is heard of (a notice at the first failure and at giving up, one line on top of
fleet ls, fleet tick, the info pane and fleet pause status), and a lane that stays down because its goal waits for the
resume is named. Stand-ins take every notice (Sleep.no_screen); real panes only where a lane has to be there."""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_fleet_sleep as tfs  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

import fleet_burn_pane as bp  # noqa: E402
import fleet_info_views as views  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_restart as fr  # noqa: E402
import fleet_screen_notice as screen  # noqa: E402
import fleet_sleep as fs  # noqa: E402
import fleet_sleep_timer as timer  # noqa: E402
import fleet_wake_fails as fails  # noqa: E402

WHY = "the disk is full"


class Fails(tfs.Sleep):
    def setUp(self):
        super().setUp()
        fails._mem.clear()
        no_host_tick(os.environ, self.box.root)

    def asleep(self, ago=1, **more):
        """A fleet asleep whose time to wake was AGO seconds back."""
        d, _ = fp.begin(fs.WHY)
        fp.update(phase="asleep")
        rec = dict({"id": "s1", "at": fp.stamp(), "since": time.time() - 60, "by": "human", "pauseId": d["id"], "lanes": {},
                    "snapshot": {}, "bootId": fr.boot_id(), "state": "asleep", "until": time.time() - ago}, **more)
        fs.save(rec)
        fails.start()
        return rec

    def fired(self, n=1, **how):
        """The timed wake as the agent runs it, N times, with a wake that fails."""
        out = io.StringIO()
        with mock.patch.object(fs, "wake", **(how or {"side_effect": OSError(WHY)})), contextlib.redirect_stdout(out):
            for _ in range(n):
                self.assertEqual(1, fs.main(["wake", "--fired", "s1"]))
        return out.getvalue()

    def agent_starts(self, sid="s1"):
        with mock.patch.object(timer, "child") as child:
            fs.agent(sid)
        return child.call_count

    def test_a_notice_at_the_first_failure_and_at_giving_up_and_none_between(self):
        self.asleep()
        self.assertIn(WHY, self.fired())
        first = self.notices()
        self.assertEqual((1, 1), (len(first), len(self.notices("tmux"))), first)
        for part in (WHY, "fleet wake"):
            self.assertIn(part, first[0])
            self.assertIn(part, self.notices("tmux")[0])
        self.fired(3)
        self.assertEqual((1, 1), (len(self.notices()), self.agent_starts()))
        self.fired()
        self.assertEqual(2, len(self.notices()))
        for part in (WHY, "fleet wake", "gave up", "5"):
            self.assertIn(part, self.notices()[1])
        self.assertEqual((0, 2), (self.agent_starts(), len(self.notices())))  # nobody tries again, nor says it again

    def test_every_way_to_fail_counts_and_one_that_is_no_failure_does_not(self):
        self.asleep()
        self.fired(return_value=1)
        self.fired(side_effect=SystemExit("another run is at work"))
        self.assertEqual(2, fails.tries("s1"))
        self.assertIn("another run is at work", fails.line())
        with mock.patch.object(fs, "wake", return_value=0):
            self.assertEqual(0, fs.main(["wake", "--fired", "s1"]))
        self.assertEqual(2, fails.tries("s1"))

    def test_a_wake_that_left_another_pause_in_place_did_not_fail(self):
        self.asleep()

        def closed(fired=None):
            fs.close(fs.read_record(), "awake")
            return 1
        self.fired(side_effect=closed)
        self.assertEqual((0, [], None), (fails.tries("s1"), self.notices(), fails.line()))

    def test_the_process_that_waits_gives_up_too_and_shares_the_count(self):
        self.asleep()
        self.fired(2)
        with mock.patch.object(fs, "wake", side_effect=OSError(WHY)) as w, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.waker("s1"))
        self.assertEqual((3, 5, 2), (w.call_count, fails.tries("s1"), len(self.notices())))

    def test_killed_between_the_count_and_the_notice(self):
        self.asleep()
        with mock.patch.object(screen, "show", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fired()
        self.assertEqual(1, fails.tries("s1"))
        self.fired(3)
        with mock.patch.object(screen, "show", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fired()
        self.assertEqual((5, 1), (fails.tries("s1"), len(self.notices())))
        self.assertEqual(0, self.agent_starts())  # it starts no wake, but says what was not said
        self.assertEqual((0, 2), (self.agent_starts(), len(self.notices())))
        self.assertIn("gave up", self.notices()[1])

    def test_a_disk_that_takes_no_count_ends_the_waiting_process_all_the_same(self):
        self.asleep()
        real = fp._write_json

        def full(path, d):
            if path == fails.path():
                raise OSError("no space")
            real(path, d)
        with mock.patch.object(fp, "_write_json", full):
            with mock.patch.object(fs, "wake", side_effect=OSError(WHY)) as w, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(1, fs.waker("s1"))
            self.assertEqual((5, 2), (w.call_count, len(self.notices())))
            fails._mem.clear()
            for _ in range(3):  # a process each minute must not ring each minute, but one that nobody heard of rings once
                fails._mem.clear()
                self.fired()
        self.assertEqual(3, len(self.notices()))
        self.assertIn(WHY, self.notices()[2])

    def test_a_record_that_cannot_be_read(self):
        """fleet wake can't end that one, so the line names what can."""
        self.asleep()
        with open(fs.record_path(), "w") as fh:
            fh.write("{")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.waker("s1"))
        self.assertEqual((5, 2, 0), (fails.tries("s1"), len(self.notices()), self.agent_starts()))
        self.assertIn("run: fleet resume.", fails.line())
        code, out = self.fleet("resume")
        self.assertEqual((0, None), (code, self.pause()), out)
        self.assertIsNone(fails.line())

    def test_the_line_is_on_top_everywhere_until_the_fleet_is_awake(self):
        self.asleep()
        env = {"FLEET_TICK_READONLY": "1"}
        self.assertNotIn("WAKE FAILED", self.fleet("ls")[1] + self.fleet("tick", **env)[1])
        self.fired()
        for lanes in (0, 1):
            if lanes:
                self.ready("ls-lane")
            want = fails.line()
            self.assertRegex(want, "^WAKE FAILED, run: fleet wake. .*%s" % WHY)
            for args in (("ls",), ("tick",)):
                code, out = self.fleet(*args, **env)
                self.assertEqual((0, want), (code, out.splitlines()[0]), out)
                self.assertEqual(1, out.count("WAKE FAILED"), out)
                self.assertIn("PAUSED ", out)
        self.assertIn(want, self.fleet("pause", "status")[1].splitlines())
        self.assertIn(want, self.fleet("sleep", "--status")[1].splitlines())
        p = subprocess.run([tfs.FLEET, "tick", "--json"], env=dict(os.environ, **env), capture_output=True, text=True, timeout=150)
        self.assertEqual(1, len(json.loads(p.stdout)))
        with mock.patch.dict(os.environ, FLEET_INFO_PIECES_OFF="", FLEET_INFO_COST_CMD=""):
            ui = views.UI(bp.ASCII)
            m, st = ui.build(time.time()), ui.new_state()
            for mode in ("simple", "dev"):
                self.assertEqual(mode, st["mode"])
                rows = [ln.replace("\x1b[7m", "") for ln in ui.screen(m, 60, 40, bp.ASCII, st)]
                at = [[i for i, ln in enumerate(rows) if ln.startswith(word)] for word in ("WAKE FAILED, run: fleet wake", "PAUSED")]
                self.assertEqual([1, 1], [len(x) for x in at], rows)
                self.assertLess(at[0][0], at[1][0], rows)
                ui.apply("d", st, m)
        code, out = self.fleet("wake")
        self.assertEqual((0, None), (code, self.pause()), out)
        self.assertNotIn("WAKE FAILED", self.fleet("ls")[1] + self.fleet("tick", **env)[1])

    def test_a_later_pause_and_a_new_time_start_clean(self):
        self.asleep()
        self.fired(5)
        a = fs.parser("sleep").parse_args(["--wait", "1s"])
        a.until = time.time() + 600
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual("s1", fs.begin(a, None)["id"])
        self.assertEqual((0, None), (fails.tries("s1"), fails.line()))
        self.fired()
        fp.lift()
        fp.begin("something else")
        self.assertIsNone(fails.line())

    def test_a_time_that_passed_with_nobody_left_to_wake_it(self):
        """Killed, or a restart where no agent outlives it: no wake failed, and none will come."""
        self.asleep(ago=30)
        self.assertIsNone(fails.line())
        self.asleep(ago=1800, waker={"pid": os.getpid(), "start": fp.start_of(os.getpid())})
        self.assertIsNone(fails.line())  # it is still at it
        rec = self.asleep(ago=3600)
        self.assertRegex(fails.line(), "^WAKE LATE, run: fleet wake. ")
        me = self.other()
        fs.save(dict(rec, runner=me))  # a wake at work, started by hand or by the agent
        self.assertIsNone(fails.line())
        fs.save(dict(rec, runner=dict(me, at=time.time() - 7200)))
        self.assertIsNone(fails.line())  # the Mac slept meanwhile
        fs.save(dict(rec, waker=me, runner=dict(me, mono=fails.clock() - 7200)))  # one that hangs
        self.assertIn("WAKE LATE", fails.line())
        self.assertRegex(fails.line(), "^WAKE LATE, run: fleet wake. .*process %d. has not ended" % me["pid"])
        fs.save(dict(rec, waker=me))  # the Mac slept through the time: it looks again within seconds
        self.assertIsNone(fails.line())
        fs.save(rec)
        with self.at_work():
            self.assertIsNone(fails.line())
        with mock.patch.object(timer, "ours", return_value=[timer.LABEL + "s1"]):  # the Mac was off: the agent is about to start it
            self.assertRegex(fails.line(), "It still does, within minutes.*If this line stays, run: fleet wake$")

    def other(self):
        """A process that is not this one, for the record to name."""
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return {"pid": p.pid, "start": fp.start_of(p.pid), "at": time.time()}

    def at_work(self):
        """Another process holds the run lock, as a fleet restore does."""
        @contextlib.contextmanager
        def held():
            os.makedirs(fr.restart_dir(), exist_ok=True)
            p = subprocess.Popen([sys.executable, "-c", "import fcntl,os,sys\nf=open(sys.argv[1],'a+')\nfcntl.flock(f,2)\n"
                                  "f.write('fleet restore (pid %d)' % os.getpid()); f.flush(); print('held', flush=True)\n"
                                  "sys.stdin.read()\nf.truncate(0)", os.path.join(fr.restart_dir(), ".lock")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            p.stdout.readline()
            try:
                yield
            finally:
                p.communicate("")
        return held()

    def test_no_failure_while_another_run_is_at_work(self):
        """It holds the lock, so this wake could not have it: the fleet comes back all the same."""
        self.asleep()
        with self.at_work():
            self.assertIn("another run is at work", self.fired())
        self.assertEqual((0, []), (fails.tries("s1"), self.notices()))
        self.fired()
        self.assertEqual((1, 1), (fails.tries("s1"), len(self.notices())))

    def test_a_record_that_can_be_read_again_in_time_wakes_as_planned(self):
        rec = self.asleep(ago=-600)
        fp.update(wakeAt=rec["until"])
        with open(fs.record_path(), "w") as fh:
            fh.write("{")
        self.assertEqual((0, 0, []), (self.agent_starts(), fails.tries("s1"), self.notices()))
        self.assertGreater(fs.due("s1")["until"], time.time())
        fs.save(dict(rec, until="soon"))  # a time that is none
        self.assertGreater(fs.due("s1")["until"], time.time())
        fs.save(dict(rec, until=time.time() - 1))
        self.assertEqual(1, self.agent_starts())

    def test_the_tries_are_spread_out_and_both_timers_keep_to_it(self):
        """A disk or tmux in trouble for some minutes must not use them all up."""
        rec = self.asleep(ago=600)
        with mock.patch.dict(os.environ, FLEET_WAKE_RETRY="1"):
            for n, wait in enumerate(fails.WAITS):
                self.fired()
                self.assertAlmostEqual(time.time() + wait, fails.next_at("s1"), delta=30)
                self.assertEqual(0, self.agent_starts())
                fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() - 1))
                self.assertEqual(1, self.agent_starts(), n)
            naps = []

            def nap(s):
                naps.append(s)
                fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() - 1))
            fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() + 100))
            with mock.patch.object(fs.time, "sleep", nap), mock.patch.object(fs, "wake", side_effect=lambda fired: len(naps) - 1) as w:
                self.assertEqual(0, fs.waker("s1"))
            self.assertEqual((1, 1), (len(naps), w.call_count))
        fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() + 90000))  # the clock was set back
        self.assertEqual(1, self.agent_starts())
        fs.save(dict(rec, waker={"pid": os.getpid(), "start": fp.start_of(os.getpid())}))
        fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() - 1))
        self.assertEqual(0, self.agent_starts())  # the process that waits is about to
        fp._write_json(fails.path(), dict(fails.read(), nextAt=time.time() - 300))
        self.assertEqual(1, self.agent_starts())

    def test_one_clock_for_every_process(self):
        """The wake writes the time and another process reads it: Python 3.9 on a Mac has a time.monotonic() for each."""
        before = fails.clock()
        p = subprocess.run([sys.executable, "-c", "import fleet_wake_fails as f; print(f.clock())"], capture_output=True, text=True,
                           cwd=os.path.dirname(fails.__file__), timeout=60)
        self.assertLessEqual(before, float(p.stdout), p.stderr)
        self.assertLessEqual(float(p.stdout), fails.clock())

    def test_a_wake_that_hangs_is_a_failure(self):
        rec = self.asleep(ago=7200)
        me = dict(self.other(), at=time.time() - 7200, mono=fails.clock() - 60)
        fs.save(dict(rec, runner=me, waker=me))
        fp.update(phase="waking")
        lock = os.path.join(fr.restart_dir(), ".lock")
        with self.at_work():
            self.assertEqual((0, 0), (self.agent_starts(), fails.tries("s1")))
            os.utime(lock, (time.time() - 7200,) * 2)
            self.assertEqual((0, 0), (self.agent_starts(), fails.tries("s1")))  # the Mac slept for most of it
            fs.save(dict(rec, waker=me, runner=dict(me, mono=fails.clock() - 7200)))
            self.assertEqual((0, 1, 1), (self.agent_starts(), fails.tries("s1"), len(self.notices())))
        self.assertIn("for over an hour", fails.line())

    def test_a_lock_that_cannot_be_had_and_a_notice_that_nobody_saw(self):
        self.asleep()
        with mock.patch.object(fp, "held_lock", side_effect=OSError("read-only")):
            self.fired()
        self.assertEqual((1, 1), (fails.tries("s1"), len(self.notices())))
        self.asleep()
        with mock.patch.dict(os.environ, FLEET_AUTH_TMUX="/usr/bin/false", FLEET_AUTH_OSASCRIPT="/usr/bin/false"):
            self.assertEqual((False, ["tmux message", "notification"]), screen.show("a", "b", "c"))
            self.assertIn("WARN no notification", self.fired(5))
        self.assertEqual((5, 1), (fails.tries("s1"), len(self.notices())))
        with contextlib.redirect_stdout(io.StringIO()):
            self.agent_starts()
            self.agent_starts()
        self.assertEqual(2, len(self.notices()))

    def test_a_log_on_a_full_disk(self):
        """Both timers print to the state folder's own log."""
        class Full(io.StringIO):
            def flush(self):
                raise OSError(28, "no space")
        real = fp._write_json

        def full(path, d):
            if path == fails.path():
                raise OSError(28, "no space")
            real(path, d)
        for args, tries, notices in ((["wake", "--fired", "s1"], 1, 1), (["sleep", "--waker", "s1"], 5, 2)):
            self.asleep()
            before = len(self.notices())
            with mock.patch.object(fs, "wake", side_effect=OSError(WHY)) as w, contextlib.redirect_stdout(Full()), \
                    mock.patch.object(fp, "_write_json", full):
                self.assertEqual(1, fs.main(args))
            self.assertEqual((tries, notices), (w.call_count, len(self.notices()) - before))
        with open(os.path.join(self.box.root, "a-file"), "w"):
            pass
        p = timer.child(["wake", "--help"], os.path.join(self.box.root, "a-file", "sleep.log"))
        self.assertEqual(0, p.wait(60))

    def test_giving_up_rings_once_when_that_can_not_be_noted(self):
        self.asleep()
        self.fired(4)
        with mock.patch.object(screen, "show", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.fired()
        with mock.patch.object(fp, "_write_json", side_effect=OSError("full")), contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):  # a process each
                self.agent_starts()
                fails._mem.clear()
        self.assertEqual(2, len(self.notices()))

    def test_two_timers_at_once_are_one_try(self):
        rec = self.asleep()
        real = fs.alone_at_last

        @contextlib.contextmanager
        def other_first():
            with real():
                fs.save(dict(rec, runner=dict(self.other(), at=time.time())))
                yield
        with mock.patch.object(fs, "alone_at_last", other_first), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.timed("s1"))
        self.assertEqual((0, []), (fails.tries("s1"), self.notices()))
        fs.save(dict(rec, runner=dict(self.other(), at=time.time() + 1500)))  # the clock was set back since
        with mock.patch.object(fs, "save", side_effect=OSError(WHY)) as save, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.timed("s1"))
        self.assertTrue(save.called)  # it did try
        fails.clear()
        fs.save(rec)
        fp._write_json(fails.path(), {"id": "s1", "tries": 1, "nextAt": time.time() + 50})
        self.assertEqual((1, 1), (fs.timed("s1"), fails.tries("s1")))
        self.assertTrue(fp.on())
        fp._write_json(fails.path(), {"id": "s1", "tries": 1, "nextAt": time.time() - 1})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual((0, None), (fs.timed("s1"), fp.read()))

    def test_late_with_a_record_that_cannot_be_read(self):
        rec = self.asleep(ago=3600)
        fp.update(wakeAt=rec["until"])
        with open(fs.record_path(), "w") as fh:
            fh.write("{")
        self.assertRegex(fails.line(), "^WAKE LATE, run: fleet resume. ")
        fp.update(wakeAt=time.time() - 30)
        self.assertIsNone(fails.line())

    def test_the_agent_goes_on_when_only_the_end_of_a_wake_fails(self):
        """The next sleep is refused until that end is done."""
        self.asleep()
        self.fired(5)
        fp.lift()
        fs.save(dict(fs.read_record(), state="waking"))
        self.assertEqual(1, self.agent_starts())
        fp.begin(fs.WHY)
        fp.update(phase="waking")
        fails.clear()
        with mock.patch.object(fr, "only_one", side_effect=OSError("full")):
            self.assertEqual(1, self.agent_starts())

    def test_it_promises_another_try_only_while_something_is_left_to_do_it(self):
        self.asleep()
        self.fired()
        self.assertIn("Nothing is left that tries again", fails.line())
        with mock.patch.object(timer, "ours", return_value=[timer.LABEL + "s1"]):
            self.assertIn("It tries again by itself", fails.line())

    def test_the_waiting_process_ends_when_only_the_end_of_a_wake_fails(self):
        """The pause is gone and the record can't be closed: the lanes are awake, so no notice."""
        self.asleep()

        def lifted(fired=None):
            fp.lift()
            fs.save(dict(fs.read_record(), state="waking"))
            raise OSError(WHY)
        with mock.patch.object(fs, "wake", side_effect=lifted) as w, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.waker("s1"))
        self.assertEqual((5, [], None), (w.call_count, self.notices(), fails.line()))

    def test_a_count_with_odd_fields(self):
        d = fp.read() or self.asleep() and fp.read()
        for odd in ({}, {"why": 5}, {"told": 7}, {"told": [[1]]}, {"nextAt": 1e30}, {"nextAt": "x"}, {"run": None}, {"at": {}}, {"tries": "x"}):
            fp._write_json(fails.path(), dict({"id": "s1", "pauseId": d["id"], "tries": 2}, **odd))
            self.assertEqual(0 if odd.get("tries") else 2, fails.tries("s1"))
            fails.tell("s1")
            self.assertEqual("tries" in odd, fails.line() is None, odd)
            if fails.read():
                self.assertIn("tries again", fails.text(fails.read(), True))

    def test_text_from_a_failure_is_shown_as_it_is(self):
        """tmux runs #(...) in a message, and AppleScript text could end its quotes."""
        text = 'no #(touch %s) 100%% "x" #{pid}\nnext' % os.path.join(self.box.root, "ran")
        self.assertEqual((True, []), screen.show(text, 'a "title"', "fleet"))
        sent = self.notices("tmux")[0].split("[fleet] ", 1)[1]
        self.assertEqual(" ".join(text.split()), self.box.tmux("display-message", "-p", sent).strip())
        self.assertIn('with title (item 2 of argv)', self.notices()[0])
        self.assertFalse(os.path.exists(os.path.join(self.box.root, "ran")))

    def test_the_lanes_that_did_not_come_back_are_the_reason(self):
        self.ready("back-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        fs.save(dict(rec, id="s1", until=time.time() - 1, bootId="older"))
        self.box.tmux("new-window", "-d", "sleep 1000")
        self.box.tmux("kill-window", "-t", self.pane("back-lane"))
        with mock.patch.object(fr, "fleet", return_value=1), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, fs.main(["wake", "--fired", "s1"]))
        self.assertEqual(1, fails.tries("s1"))
        self.assertRegex(fails.line(), "not back: back-lane")
        self.assertIn("back-lane", self.notices()[0])


class Named(tfs.Sleep):
    def down(self):
        """Asleep, with one lane down whose goal waits for the resume."""
        self.ready("up-lane")
        self.ready("wait-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        os.makedirs(os.path.join(fp.state_dir(), "goal-wait"), exist_ok=True)
        fp._write_json(os.path.join(fp.state_dir(), "goal-wait", "wait-lane.json"),
                       {"name": "wait-lane", "at": fp.stamp(), "resume": True, "goal": "/tmp/g.json", "condition": "/tmp/c.txt"})
        self.box.tmux("kill-window", "-t", self.pane("wait-lane"))
        self.box.patch("wait-lane", status="parked")

    def named(self, out):
        return [ln for ln in out.splitlines() if "not started: wait-lane" in ln and "goal waits for the resume" in ln]

    def test_named_by_the_wake_that_finishes_one_that_was_killed(self):
        self.down()
        for at in ("lifted", "pointed"):
            code, out = self.fleet("wake", FLEET_SLEEP_DIE_AFTER=at)
            self.assertIsNotNone(self.record(), out)
        code, out = self.fleet("wake")
        self.assertEqual((0, 1), (code, len(self.named(out))), out)
        self.assertFalse(self.fact("wait-lane")["paneAlive"])

    def test_named_by_a_restore_run_by_hand(self):
        self.down()
        rec = self.record()
        fp._write_json(fp.record_path(), {"id": "r", "at": rec["at"], "by": "human", "cut": [], "bootId": rec["bootId"],
                                          "lanes": sorted(fr.snapshot().values(), key=lambda x: x["name"])})
        fs.save(dict(rec, runner={"pid": 2 ** 22, "start": "x", "at": 1, "restores": True}))  # a wake killed in its restore
        code, out = self.fleet("restore")
        self.assertEqual((0, 1), (code, len(self.named(out))), out)

    def test_named_once_after_a_computer_restart_and_in_the_status(self):
        self.down()
        self.box.patch("wait-lane", idleParked=True)  # no restore starts it
        fs.save(dict(self.record(), bootId="older"))
        self.box.tmux("new-window", "-d", "sleep 1000")
        self.box.tmux("kill-window", "-t", self.pane("up-lane"))
        out = io.StringIO()

        def back(*args, **kw):  # what the end of a restore does
            fs.tell_before_lift()
            os.unlink(fp.record_path())
            fp.lift()
            return 0
        with mock.patch.object(fr, "fleet", back), contextlib.redirect_stdout(out):
            self.assertEqual(0, fs.wake(), out.getvalue())
        self.assertEqual(1, out.getvalue().count("wait-lane"), out.getvalue())
        self.assertEqual(1, len(self.named(out.getvalue())), out.getvalue())
        self.assertEqual(1, len(self.named(self.fleet("sleep", "--status")[1])))
        self.ready("wait-lane")
        self.assertEqual([], self.named(self.fleet("sleep", "--status")[1]))

    def test_a_lane_that_runs_again_is_not_named(self):
        self.down()
        self.fleet("wake", FLEET_SLEEP_DIE_AFTER="lifted")
        self.ready("wait-lane")
        code, out = self.fleet("wake")
        self.assertEqual((0, []), (code, self.named(out)), out)


if __name__ == "__main__":
    unittest.main()
