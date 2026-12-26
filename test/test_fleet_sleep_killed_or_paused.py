#!/usr/bin/env python3
"""Issue #1077: fleet sleep and fleet wake killed after each step and run again (Rerun), and next to fleet pause and
fleet resume (Pause). Real panes on a private tmux server with stub CLIs, as in test_fleet_sleep.py."""
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fleet_sleep_base import FLEET, Sleep  # noqa: E402
from test_idle_compact import iso  # noqa: E402

import fleet_mesh as mesh  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_restart as fr  # noqa: E402
import fleet_sleep as fs  # noqa: E402
import fleet_wake_fails as fails  # noqa: E402


class Rerun(Sleep):
    """Killed after each step, and run again."""

    def test_sleep(self):
        for i, step in enumerate(("begin", "listed", "lane:", "asleep")):
            with self.subTest(step):
                n = "lane-%d" % i
                f, g = self.ready(n), self.ready(n + "-b", "codex")
                step += n if step.endswith(":") else ""
                self.assertEqual(9, self.fleet("sleep", "--wait", "30s", FLEET_SLEEP_DIE_AFTER=step)[0] % 256)
                self.assertIsNotNone(self.pause())
                self.assertIn("held", mesh.deliver("ROUTE", n, "while it is half asleep"))
                code, out = self.fleet("sleep", "--wait", "30s")
                self.assertEqual(0, code, out)
                self.assertEqual((["/compact"], ["/compact"]), (self.typed(f), self.typed(g)))
                self.assertIn("compacted %s:" % n, out)
                self.assertEqual(0, self.fleet("wake")[0])
                self.wait(lambda: len(self.typed(f)) == 2, "the pointer")
                self.assertEqual(["/compact"], self.typed(g))

    def test_a_wake_after_a_kill_at_each_step_of_the_sleep(self):
        for i, step in enumerate(("begin", "listed", "lane:", "asleep")):
            with self.subTest(step):
                n = "lane-%d" % i
                f, g = self.ready(n), self.ready(n + "-b", "codex")
                step += n if step.endswith(":") else ""
                self.assertEqual(9, self.fleet("sleep", "--wait", "30s", FLEET_SLEEP_DIE_AFTER=step)[0] % 256)
                mesh.deliver("ROUTE", n, "for the morning")
                code, out = self.fleet("wake")
                self.assertEqual(0, code, out)
                self.wait(lambda: any("[fleet]" in x for x in self.typed(f)), "the pointer")
                self.assertEqual(1, sum("[fleet]" in x for x in self.typed(f)), self.typed(f))
                self.assertLessEqual(self.typed(f).count("/compact"), 1)
                self.assertLessEqual(len(self.typed(g)), 1)
                self.assertEqual((None, None), (self.pause(), self.record()))

    def test_killed_in_the_middle_of_a_compact(self):
        f = self.ready("slow-lane", stub="never")
        p = subprocess.Popen([FLEET, "sleep", "--wait", "60s"], env=dict(os.environ), stdout=subprocess.DEVNULL, start_new_session=True)
        self.wait(lambda: self.typed(f) == ["/compact"], "the compact under way")
        os.killpg(p.pid, signal.SIGKILL)
        p.wait(20)
        self.assertEqual("sleeping", self.pause()["phase"])
        mesh.deliver("ROUTE", "slow-lane", "for the morning")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.wait(lambda: len(self.typed(f)) == 2, "the pointer")
        self.assertIn("[fleet]", self.typed(f)[1])
        self.assertEqual((None, None), (self.pause(), self.record()))

    def test_a_wake_ends_a_sleep_that_died(self):
        f = self.ready("ok-lane")
        self.fleet("sleep", FLEET_SLEEP_DIE_AFTER="begin")
        self.assertIn("Its run died", self.fleet("sleep", "--status")[1])
        self.assertEqual(0, self.fleet("wake")[0])
        self.assertEqual((None, None, []), (self.pause(), self.record(), self.typed(f)))

    def test_wake(self):
        for i, step in enumerate(("flipped", "claimed", "restore-record", "told", "lifted", "pointed")):
            with self.subTest(step):
                n = "lane-%d" % i
                f = self.ready(n)
                self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
                mesh.deliver("ROUTE", n, "for the morning")
                self.assertEqual(9, self.fleet("wake", FLEET_SLEEP_DIE_AFTER=step)[0] % 256)
                self.assertIsNotNone(self.record())
                code, out = self.fleet("wake")
                self.assertEqual(0, code, out)
                self.wait(lambda: len(self.typed(f)) >= 2, "the pointer")
                self.assertEqual(2, len(self.typed(f)), self.typed(f))
                self.assertEqual((None, None), (self.pause(), self.record()))

    def test_a_sleep_that_died_with_its_time_set_still_wakes(self):
        f = self.ready("ok-lane")
        for step in ("begin", "listed"):
            with self.subTest(step):
                self.assertEqual(9, self.fleet("sleep", "--until", iso(time.time() + 6), FLEET_SLEEP_DIE_AFTER=step)[0] % 256)
                sid = self.record()["id"]
                self.wait(lambda: (self.last() or {}).get("id") == sid and self.pause() is None, "the timed wake", 60)
                self.assertEqual(("the timer", []), (self.last()["wake"]["by"], self.typed(f)))

    def test_killed_right_after_the_pause_its_time_is_known_and_a_late_wake_is_said(self):
        self.ready("ok-lane")
        self.assertEqual(9, self.fleet("sleep", "--until", iso(time.time() + 2), FLEET_SLEEP_DIE_AFTER="paused")[0] % 256)
        self.assertEqual((fs.WHY, self.pause()["id"]), (self.pause()["reason"], (self.record() or {}).get("pauseId")))
        with mock.patch.object(fails, "LATE", 0):
            self.wait(lambda: "WAKE LATE, run: fleet wake" in (fp.wake_line() or ""), "the line that says it")
        self.assertEqual(0, self.fleet("wake")[0])
        self.assertEqual((None, None), (self.pause(), self.record()))

    def test_killed_right_before_the_pause_nothing_is_held_and_the_next_sleep_goes_on(self):
        self.ready("ok-lane")
        self.assertEqual(9, self.fleet("sleep", "--until", "8h", FLEET_SLEEP_DIE_AFTER="recorded")[0] % 256)
        self.assertEqual((None, None), (self.pause(), fs.asleep()))
        self.assertIsNone(fp.wake_line())
        code, out = self.fleet("sleep", "--wait", "30s")
        self.assertEqual((0, None), (code, self.record().get("until")), out)
        self.assertEqual(0, self.fleet("wake")[0])

    def test_a_sleep_after_a_wake_that_was_cut_short_changes_nothing(self):
        f = self.ready("ok-lane")
        for step in ("flipped", "claimed", "restore-record", "told", "lifted", "pointed"):
            with self.subTest(step):
                self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
                self.fleet("wake", FLEET_SLEEP_DIE_AFTER=step)
                was = (self.pause() or {}).get("id")
                code, out = self.fleet("sleep", "--wait", "30s")
                self.assertEqual((1, True), (code, "fleet wake finishes it first" in out), out)
                self.assertEqual(was, (self.pause() or {}).get("id"))
                code, out = self.fleet("wake")
                self.assertEqual((0, None, None), (code, self.pause(), self.record()), out)
        self.assertEqual(["/compact"], self.typed(f)[:1])

    def test_a_wake_lifts_a_later_sleeps_pause_and_is_no_ok_under_another(self):
        self.ready("ok-lane")
        for why, code_, held in ((fs.WHY, 0, False), ("a look at the disk", 1, True)):
            with self.subTest(why):
                self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
                self.fleet("wake", FLEET_SLEEP_DIE_AFTER="lifted")
                fp.begin(why)
                code, out = self.fleet("wake")
                self.assertEqual((code_, held), (code, self.pause() is not None), out)
                self.assertEqual(not held, "OK the fleet is awake" in out, out)
                self.assertIsNone(self.record())
                if held:
                    self.assertIn("still paused", out)
                    self.assertEqual(0, self.fleet("resume")[0])

    def test_a_wake_before_the_lanes_are_listed_ends_the_sleep(self):
        """The pause is there, and the record not yet; and the record is there, and its lanes not yet."""
        f = self.ready("ok-lane")
        for what in ("fs.read_record", "fr.snapshot"):
            with self.subTest(what):
                mod, name = what.split(".")
                p = self.driven("real, n = %s, []\n"
                                "def slow(*a):\n"
                                "    if fp.read() is not None and not n:\n"
                                "        n.append(1); print('HERE', flush=True); time.sleep(4)\n"
                                "    return real(*a)\n"
                                "%s = slow" % (what, what), "sleep", "--wait", "30s")
                while p.stdout.readline().strip() != "HERE":
                    self.assertIsNone(p.poll())
                code, out = self.fleet("wake")
                said = p.communicate(timeout=60)[0]
                self.assertEqual((0, None, None), (code, self.pause(), self.record()), out + said)
                self.assertEqual(1, p.returncode, said)
                self.assertEqual([], self.typed(f))

    def killed_before_enter(self):
        """A sleep that dies with its /compact in the box."""
        p = self.driven("real = ic.why_not_asleep\n"
                        "def look(*a, **k):\n"
                        "    if k.get('typed'):\n"
                        "        os._exit(9)\n"
                        "    return real(*a, **k)\n"
                        "ic.why_not_asleep = look", "sleep", "--wait", "30s")
        p.communicate(timeout=60)
        self.assertEqual(9, p.returncode)

    def test_a_wake_takes_the_unsent_compact_out_of_the_box_first(self):
        f = self.ready("box-lane", stub="edit")
        self.killed_before_enter()
        self.assertIn("/compact", self.screen("box-lane"))
        mesh.deliver("ROUTE", "box-lane", "for the morning")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.wait(lambda: self.typed(f), "the pointer")
        self.assertEqual((1, True), (len(self.typed(f)), "peer_inbox" in self.typed(f)[0]), self.typed(f))

    def test_a_wake_names_a_box_it_may_not_touch_yet(self):
        self.ready("box-lane", stub="edit")
        self.killed_before_enter()
        with mock.patch.object(mesh, "human_active", lambda *a, **k: True), mock.patch.dict(os.environ, FLEET_WAKE_TIDY="1"):
            self.assertEqual(["box-lane"], fs.clean(self.record()))
        self.assertIn("/compact", self.screen("box-lane"))
        self.assertEqual([], fs.clean(self.record()))
        self.assertNotIn("/compact", self.screen("box-lane"))
        self.fleet("wake")

    def test_a_wake_during_the_compacting_ends_it(self):
        self.ready("slow-lane", stub="never")
        os.environ["FLEET_IDLE_COMPACT_WAIT"] = "3"
        g = self.ready("later-lane", role="route")
        p = subprocess.Popen([FLEET, "sleep", "--wait", "60s"], env=dict(os.environ), stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.wait(lambda: self.typed(self.transcript("claude", self.sid("slow-lane"))) == ["/compact"], "the first compact")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        p.communicate(timeout=60)
        self.assertEqual(1, p.returncode)
        self.assertLessEqual(len(self.typed(g)), 1)
        self.assertEqual((None, None), (self.pause(), self.record()))

    def test_after_a_computer_restart_the_lanes_come_back_first(self):
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        self.box.tmux("kill-window", "-t", self.pane("ok-lane"))
        seen = []

        def back(*args, **kw):
            with open(fp.record_path()) as fh:
                seen.append((args, json.load(fh)))
            os.unlink(fp.record_path())
            fp.lift()
            return 0
        with mock.patch.object(fr, "fleet", back):
            self.assertEqual(0, fs.wake())
        self.assertEqual(1, len(seen))
        self.assertEqual(("restore",), seen[0][0])
        self.assertEqual([self.sid("ok-lane")], [x["session_id"] for x in seen[0][1]["lanes"]])
        self.assertEqual((rec["id"], "awake"), (self.last()["id"], self.last()["state"]))
        self.assertIsNone(self.pause())

    def restarted(self, *names):
        """The computer restarted: another boot id, and no pane left of these."""
        rec = self.record()
        fs.save(dict(rec, bootId="older"))
        self.box.tmux("new-window", "-d", "sleep 1000")
        for n in names:
            self.box.tmux("kill-window", "-t", self.pane(n))
        return rec

    def test_a_second_sleep_after_a_computer_restart_forgets_no_lane(self):
        self.ready("a-lane")
        self.ready("b-lane")
        for step in ({}, {"FLEET_SLEEP_DIE_AFTER": "listed"}):
            with self.subTest(step):
                self.fleet("sleep", "--wait", "30s", **step)
                self.restarted("a-lane", "b-lane")
                before = self.record()
                code, out = self.fleet("sleep", "--wait", "5s")
                self.assertEqual((1, True), (code, "fleet wake brings them back first" in out), out)
                self.assertEqual(before, self.record())
                calls = []

                def back(*args, **kw):
                    with open(fp.record_path()) as fh:
                        calls.append(sorted(x["name"] for x in json.load(fh)["lanes"]))
                    os.unlink(fp.record_path())
                    fp.lift()
                    return 0
                with mock.patch.object(fr, "fleet", back):
                    self.assertEqual(0, fs.wake())
                self.assertEqual([["a-lane", "b-lane"]], calls)
                for n in ("a-lane", "b-lane"):
                    self.ready(n)

    def test_a_second_sleep_still_knows_a_lane_that_was_lost(self):
        self.ready("a-lane")
        self.ready("lost-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        rec["lanes"]["lost-lane"]["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
        fs.save(rec)
        self.box.tmux("kill-window", "-t", self.pane("lost-lane"))
        for _ in range(2):
            code, out = self.fleet("sleep", "--wait", "5s")
            self.assertEqual(0, code, out)
            self.assertRegex(out, "skipped +lost-lane: does not run any more")
        out = self.fleet("wake")[1]
        self.assertIn("lost-lane does not run any more", out)
        self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox("lost-lane")))

    def test_a_restore_ends_the_sleep_and_tells_what_was_stopped(self):
        """The real fleet restore, with a record of a restart whose lanes run already."""
        self.ready("told-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        rec["lanes"]["told-lane"]["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
        fs.save(rec)
        fp._write_json(fp.record_path(), {"id": "r", "at": rec["at"], "by": "human", "cut": [], "bootId": rec["bootId"],
                                          "lanes": sorted(fr.snapshot().values(), key=lambda x: x["name"])})
        code, out = self.fleet("restore")
        self.assertEqual((0, None, None), (code, self.pause(), self.record()), out)
        self.assertEqual("stale", self.last()["state"])
        self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox("told-lane")))

    def test_a_restore_gives_one_pointer_and_none_to_a_lane_it_leaves_out(self):
        f = self.ready("told-lane")
        self.ready("out-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        for x in rec["lanes"].values():
            x["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
        fs.save(rec)
        mesh.deliver("ROUTE", "told-lane", "a message that waits")
        fp._write_json(fp.record_path(), {"id": "r", "at": rec["at"], "by": "human", "cut": [], "bootId": rec["bootId"],
                                          "lanes": sorted(fr.snapshot().values(), key=lambda x: x["name"])})
        self.box.tmux("kill-window", "-t", self.pane("out-lane"))
        code, out = self.fleet("restore", "--without", "out-lane")
        self.assertEqual((0, None), (code, self.record()), out)
        self.assertFalse(self.fact("out-lane")["paneAlive"], out)
        self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox("out-lane")))  # it reads that when it is back
        self.wait(lambda: len(self.typed(f)) > 1, "the pointer")
        self.assertEqual(1, sum("peer_inbox" in ln for ln in self.typed(f)), self.typed(f))

    def test_a_lane_that_is_down_is_not_started_to_hear_what_was_stopped(self):
        self.ready("ok-lane")
        self.ready("off-lane")
        self.ready("dead-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        for n in ("off-lane", "dead-lane"):
            rec["lanes"][n]["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
            self.box.tmux("kill-window", "-t", self.pane(n))
        fs.save(rec)
        self.box.patch("off-lane", status="parked")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.assertIn("dead-lane does not run any more", out)
        for n in ("off-lane", "dead-lane"):
            self.assertFalse(self.fact(n)["paneAlive"], out)
            self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox(n)))

    def test_a_lane_that_was_forgotten_does_not_hold_up_a_restart(self):
        self.ready("ok-lane")
        self.ready("gone-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        rec["bootId"] = "an earlier start"
        for n in ("ok-lane", "gone-lane"):
            self.box.tmux("kill-window", "-t", self.pane(n))
        r = self.box.roster()
        del r["gone-lane"]
        self.box.put_roster(r)
        self.assertEqual((["ok-lane"], True), fs.gone(rec))
        fs.save(rec)
        with mock.patch.object(fr, "boot_id", lambda: "a later start"):
            back = fs.restart_record(rec, ["ok-lane"])
            self.assertEqual(["ok-lane"], [x["name"] for x in fr.expected(back, ())])
            self.assertEqual(["ok-lane does not run"], fr.compare(back, fr.snapshot()))

    def test_what_changed_on_purpose_does_not_hold_up_a_restart(self):
        for n in ("ok-lane", "desk-lane", "off-lane"):
            self.ready(n)
        self.box.patch("desk-lane", needs="desktop")
        self.box.tmux("kill-window", "-t", self.pane("off-lane"))
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        self.restarted("ok-lane", "desk-lane")
        r = self.box.roster()
        del r["off-lane"]
        self.box.put_roster(r)
        seen = []

        def back(*args, **kw):  # what restore looks at once the lanes run again
            with open(fp.record_path()) as fh:
                rec = json.load(fh)
            snap = fr.snapshot()
            for x in fr.expected(rec, ()):
                seen.append(x["name"])
                snap[x["name"]].update(live=True, status="live")
            seen.append(fr.compare(rec, snap))
            os.unlink(fp.record_path())
            fp.lift()
            return 0
        out = io.StringIO()
        with mock.patch.object(fr, "fleet", back), contextlib.redirect_stdout(out):
            self.assertEqual(0, fs.wake())
        self.assertEqual(["ok-lane", []], seen)
        self.assertIn("not brought back: desk-lane is a desktop lane", out.getvalue())

    def test_a_lane_told_to_stop_that_is_down_is_not_started_to_hear_it_can_go_on(self):
        f = self.ready("told-lane")
        self.ready("off-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        fp.update(told=["off-lane", "told-lane"])
        self.box.tmux("kill-window", "-t", self.pane("off-lane"))
        self.box.patch("off-lane", status="parked")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.assertEqual([], [ln for ln in out.splitlines() if "off-lane" in ln])  # no pointer, and no try to start it
        self.assertIn("told-lane: ", out)
        self.wait(lambda: any("carry on" in x or "peer_inbox" in x for x in self.typed(f)), "the running one hears it")

    def test_a_lane_whose_goal_waits_for_the_resume_and_that_is_down_is_not_started(self):
        for n in ("told-lane", "off-lane", "mail-lane"):
            self.ready(n)
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        os.makedirs(os.path.join(fp.state_dir(), "goal-wait"), exist_ok=True)
        for n in ("told-lane", "off-lane", "mail-lane"):
            fp._write_json(os.path.join(fp.state_dir(), "goal-wait", n + ".json"),
                           {"name": n, "at": fp.stamp(), "resume": True, "goal": "/tmp/g.json", "condition": "/tmp/c.txt"})
            self.assertTrue((mesh.read_goal_wait(n) or {}).get("resume"))
        for n in ("off-lane", "mail-lane"):
            self.box.tmux("kill-window", "-t", self.pane(n))
            self.box.patch(n, status="parked")
        mesh.deliver("ROUTE", "mail-lane", "a message that waits")
        pointed, out = [], io.StringIO()
        with mock.patch.object(fp, "finish", lambda: pointed.extend(fp.held()) or []), contextlib.redirect_stdout(out):
            fs.wake()  # finish() wakes or starts each lane that is held
        self.assertEqual(["mail-lane", "told-lane"], pointed)
        named = [ln for ln in out.getvalue().splitlines() if "goal waits" in ln]
        self.assertEqual(1, len(named), out.getvalue())
        self.assertRegex(named[0], "not started: off-lane .*its goal waits for the resume.*a message from ROUTE starts it")

    def test_a_desk_turned_off_or_parked_during_the_sleep_does_not_hold_up_a_restart(self):
        for n in ("ok-lane", "OUTBOX", "AUTH", "night-lane"):
            self.ready(n)
        self.box.patch("OUTBOX", role="outbox")
        self.box.patch("AUTH", role="auth")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        self.restarted("ok-lane", "OUTBOX", "AUTH", "night-lane")
        self.box.patch("OUTBOX", status="parked", idleParked=False)
        self.box.patch("AUTH", status="parked", idleParked=True)
        self.box.patch("night-lane", status="parked", nightParked=True)
        fp._write_json(os.path.join(fp.state_dir(), "desks-off.json"), {"OUTBOX": {"since": fp.stamp(), "by": "human", "why": ""}})
        fp._write_json(os.path.join(fp.state_dir(), "night.json"), {"on": True})
        seen = []

        def back(*args, **kw):
            with open(fp.record_path()) as fh:
                rec = json.load(fh)
            snap = fr.snapshot()
            for x in fr.expected(rec, ()):
                seen.append(x["name"])
                snap[x["name"]].update(live=True, status="live")
            seen.append(fr.compare(rec, snap))
            os.unlink(fp.record_path())
            fp.lift()
            return 0
        out = io.StringIO()
        with mock.patch.object(fr, "fleet", back), contextlib.redirect_stdout(out):
            self.assertEqual(0, fs.wake(), out.getvalue())
        self.assertEqual(["ok-lane", []], seen)
        for want in ("not started: OUTBOX is off", "not started: AUTH is parked", "not started: night-lane is parked for night"):
            self.assertIn(want, out.getvalue())

    def test_a_run_killed_before_its_list_names_the_lanes_a_restart_took(self):
        self.ready("ok-lane")
        self.ready("lost-lane")
        self.assertNotEqual(0, self.fleet("sleep", "--wait", "30s", FLEET_SLEEP_DIE_AFTER="begin")[0])
        self.box.tmux("kill-window", "-t", self.pane("lost-lane"))
        code, out = self.fleet("wake")
        self.assertEqual((0, None), (code, self.pause()), out)
        self.assertRegex(out, "WARN lost-lane does not run any more")

    def test_a_lane_that_was_parked_during_the_sleep_stays_parked(self):
        self.ready("ok-lane")
        self.ready("off-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        self.box.tmux("kill-window", "-t", self.pane("off-lane"))
        self.assertEqual((["off-lane"], False), fs.gone(self.record()))
        self.box.patch("off-lane", status="parked")
        self.assertEqual(([], False), fs.gone(self.record()))
        self.assertEqual(0, self.fleet("sleep", "--wait", "5s")[0])
        rec = self.record()
        self.assertEqual((["ok-lane"], ["ok-lane"]), (fs.live(rec["snapshot"]), list(rec["lanes"])))
        self.assertNotIn("off-lane", self.fleet("wake")[1])

    def test_a_wake_does_not_wait_for_the_box_of_a_lane_that_is_gone(self):
        self.ready("ok-lane")
        self.ready("box-lane", stub="edit")
        self.killed_before_enter()
        self.box.tmux("kill-window", "-t", self.pane("box-lane"))
        with mock.patch.dict(os.environ, FLEET_WAKE_TIDY="30"):
            t = time.monotonic()
            self.assertEqual([], fs.clean(self.record()))
        self.assertLess(time.monotonic() - t, 15)
        self.fleet("wake")

    def test_a_wake_ends_a_sleep_that_took_over_a_pause_and_died_before_its_record(self):
        self.ready("ok-lane")
        fp.begin("a look at the disk")
        p = self.driven("fs.save = lambda rec: os._exit(9)", "sleep", "--wait", "5s")
        p.communicate(timeout=60)
        self.assertEqual((9, None, "sleeping"), (p.returncode, self.record(), self.pause()["phase"]))
        code, out = self.fleet("wake")
        self.assertEqual((0, None), (code, self.pause()), out)

    def test_a_wake_never_ends_a_later_sleep(self):
        """Between its two looks another wake ends the sleep, and a new one begins."""
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        first, real, new, n = self.record()["id"], fs.alone_at_last, [], [0]

        def lock():
            n[0] += 1
            if n[0] == 2:
                self.assertEqual(0, self.fleet("wake")[0])
                self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
                new.append(self.record()["id"])
            return real()
        with mock.patch.object(fs, "alone_at_last", lock):
            fs.wake()
        self.assertEqual((1, "asleep"), (len(new), (self.pause() or {}).get("phase")))
        self.assertEqual((new[0], first), (self.record()["id"], self.last()["id"]))

    def test_an_old_record_is_closed_only_while_no_other_run_is_at_work(self):
        old = {"id": "old", "at": fp.stamp(), "since": time.time(), "by": "x", "pauseId": "gone", "lanes": {}, "state": "asleep"}
        fs.save(old)
        with fr.only_one():
            t = threading.Thread(target=fs.tidy_stale)
            t.start()
            t.join(20)
            self.assertEqual("old", (self.record() or {}).get("id"))
        fs.tidy_stale()
        self.assertEqual((None, "old"), (self.record(), self.last()["id"]))

    def test_a_wake_says_which_pointers_did_not_go_out(self):
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        mesh.deliver("ROUTE", "ok-lane", "for the morning")
        said = []
        with mock.patch.object(fp, "finish", lambda *a, **k: []), mock.patch.object(fs, "say", said.append):
            self.assertEqual(0, fs.wake())
        self.assertRegex("\n".join(said), "WARN ok-lane: messages wait and no pointer went out yet")
        fp.finish()

    def test_a_restart_record_that_was_dropped_does_not_come_back(self):
        self.ready("gone-lane")
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        rec["bootId"] = "older"
        fs.save(rec)
        self.box.tmux("kill-window", "-t", self.pane("gone-lane"))
        with mock.patch.object(fr, "fleet", lambda *a, **k: 1):
            self.assertEqual((1, True), (fs.wake(), os.path.exists(fp.record_path())))
            self.assertEqual(0, self.fleet("restore", "--drop-record")[0])
            with mock.patch.object(fs, "say") as said:
                self.assertEqual(0, fs.wake())
        self.assertIn("gone-lane does not run any more", str(said.mock_calls))
        self.assertEqual((None, None, False), (self.pause(), self.record(), os.path.exists(fp.record_path())))


class Pause(Sleep):
    def test_pause_and_resume_on_a_sleeping_fleet(self):
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        code, out = self.fleet("pause", "--wait", "1s")
        self.assertIn("the fleet is asleep, which holds it already", out)
        self.assertEqual("asleep", self.pause()["phase"])
        code, out = self.fleet("resume")
        self.assertEqual(0, code, out)
        self.assertEqual((None, None), (self.pause(), self.record()))
        self.assertEqual("awake", self.last()["state"])

    def test_a_pause_that_still_waits_does_not_stop_a_sleep(self):
        f = self.ready("ok-lane")
        self.ready("busy-lane")
        self.status(self.sid("busy-lane"), "busy", 0)
        q = subprocess.Popen([FLEET, "pause", "--wait", "4s"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(q.stdout.close)
        self.wait(self.pause, "the pause")
        p = subprocess.Popen([FLEET, "sleep", "--wait", "15s"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.stdout.close)
        self.wait(lambda: (self.pause() or {}).get("phase") == "sleeping", "the sleep")
        q.communicate(timeout=60)
        self.assertIsNone(p.poll())
        self.assertEqual("sleeping", self.pause()["phase"])
        self.status(self.sid("busy-lane"), "idle", 3400)
        out = p.communicate(timeout=90)[0]
        self.assertEqual((0, "asleep"), (p.returncode, self.pause()["phase"]), out)
        self.assertEqual(["/compact"], self.typed(f))

    def test_resume_works_with_a_damaged_record(self):
        self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        self.put("sleep/record.json", "{")
        code, out = self.fleet("resume")
        self.assertEqual(0, code, out)
        self.assertIsNone(self.pause())

    def test_a_sleep_keeps_an_earlier_pause_and_says_so(self):
        self.ready("ok-lane")
        fp.begin("a look at the disk")
        code, out = self.fleet("sleep", "--wait", "30s")
        self.assertEqual(0, code, out)
        self.assertIn("the fleet was paused already", out)
        self.assertIn("fleet wake ends it", fp.line())
        self.assertEqual(0, self.fleet("wake")[0])
        self.assertIsNone(self.pause())

    def test_only_the_run_itself_may_type_a_compact(self):
        f = self.ready("ok-lane")
        fp.begin(fs.WHY)
        fp.update(phase="sleeping", runner={"pid": 1, "start": fp.start_of(1)})
        self.assertFalse(fp.may_compact())
        self.assertIn(fp.PAUSED, str(mesh.type_wake(self.pane("ok-lane"), "/compact")))
        self.assertEqual([], self.typed(f))
        fp.update(runner={"pid": os.getpid(), "start": fp.start_of(os.getpid())})
        self.assertTrue(fp.may_compact())
        self.assertIn(fp.PAUSED, str(mesh.type_wake(self.pane("ok-lane"), "hello")))
        self.assertEqual([], self.typed(f))
        fp.update(phase="waking")
        self.assertFalse(fp.may_compact())


if __name__ == "__main__":
    unittest.main()
