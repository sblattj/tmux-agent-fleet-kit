"""Issue #902: a lane that a message reopened can work for longer than the re-arm waits for an idle prompt (30 minutes).
The detached re-arm then gave up, ROUTE got `GOAL-REARM FAILED`, and nothing set the goal again. Now the message leaves
goal-wait/.<lane>.owed, and `fleet tick` (also the schedule's --hooks-only) starts the re-arm again once the lane is at
an empty prompt. These tests cover that path and everything that must end it: a park, a retire, a new goal, a new GOAL
WAIT, a typed /goal. Same fake tmux and Claude home as test_goal_rearm.py; lanes `lane` and `cx` live in its temp
state. Run: python3 -m unittest test/test_goal_rearm_owed.py
"""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_goal_rearm as tgr  # noqa: E402
import test_kiro_goal_paused_menu as tkm  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from test_mesh import mesh  # noqa: E402

FLEET = os.path.join(tgr.ROOT, "bin", "fleet")
TEXT = "❯ half a thought\n"


class OwedBase(tgr.RearmBase):
    alerts = tgr.ParkRace.alerts
    set_parked = tgr.ParkRace.set_parked
    park_signal = tgr.ParkRace.park_signal

    def setUp(self):
        super().setUp()
        self.roster["lane"]["mesh"] = True  # it has peer_inbox, so its read cursor says what it read
        self.save_roster()

    def save_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def typed_goals(self):
        return [c for c in tgr.keys(self.tmux) if c[-1].startswith("/goal")]

    def owed(self, name="lane"):
        return os.path.exists(os.path.join(self.state, "goal-wait", ".%s.owed" % name))

    def message(self, text="Q7: a", frm="DECIDE"):
        mesh.deliver(frm, "lane", text)

    def read_all(self):
        """The lane ran peer_inbox: every line so far is read."""
        with open(mesh._inbox_path("lane")) as f, open(mesh._cursor_path("lane"), "w") as g:
            g.write(str(len(f.readlines())))

    def wait_again(self, call):
        """The lane opens another call and goes to GOAL WAIT on it, a second later or more."""
        with open(self.goal) as f:
            d = json.load(f)
        d["openCalls"] = [{"id": call, "question": "and now?", "status": "open", "blocks": ["P2", "G1-land"]}]
        with open(self.goal, "w") as f:
            json.dump(d, f)
        old = mesh.read_goal_wait("lane")["at"]
        for _ in range(60):
            subprocess.run([tgr.GOAL, "wait", self.goal], env=dict(os.environ, FLEET_NAME="lane"), check=True,
                           stdout=subprocess.DEVNULL)
            if mesh.read_goal_wait("lane")["at"] != old:
                return
            time.sleep(0.05)
        self.fail("the new wait kept the old time")

    def busy_past_the_deadline(self):
        """A message reopens the waiting lane, which then works for longer than the re-arm waits."""
        marker = self.wait()
        self.goal_ended()
        self.session_status("busy")
        self.message()
        out = mesh.goal_rearm("lane")
        self.assertEqual(tgr.keys(self.tmux), [], "typed into a busy lane")
        return marker, out

    def tick(self, *args, **env):
        e = no_host_tick(dict(os.environ), self.tmp)
        e.update(FLEET_STATE=self.state, FLEET_CLAUDE_HOME=self.home, FLEET_GOAL_REARM_SPAWN="1", **env)
        p = subprocess.run([FLEET, "tick"] + list(args), env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=120)
        return p.stdout + p.stderr

    def until(self, cond, secs=30):
        end = time.time() + secs
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False


class BusyPastTheDeadline(OwedBase):
    def check_tick(self, *args):
        marker, out = self.busy_past_the_deadline()
        self.session_status("idle")
        said = self.tick(*args)
        self.assertTrue(self.until(lambda: not os.path.exists(marker)),
                        "the goal was never re-armed after the lane went idle (%s)\n%s" % (out, said))
        self.assertEqual(len(self.typed_goals()), 1)
        self.assertEqual(self.alerts(), [], "a lane that only worked long is no failure")
        self.tick(*args)
        self.assertEqual(len(self.typed_goals()), 1, "a second tick typed again")
        self.assertFalse(self.owed())

    def test_the_schedules_tick_rearms_it_once_idle(self):
        self.check_tick("--hooks-only")

    def test_fleet_tick_rearms_it_once_idle(self):
        self.check_tick()

    def test_it_says_deferred_and_tells_route_nothing(self):
        marker, out = self.busy_past_the_deadline()
        self.assertTrue(out.startswith("deferred: still busy after 1s"), out)
        self.assertTrue(os.path.exists(marker) and self.owed())
        self.assertEqual(self.alerts(), [])

    def test_a_rearm_that_died_is_started_again(self):
        self.wait()
        self.goal_ended()
        self.message()  # SPAWN=0: the detached re-arm never ran
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")

    def test_a_readonly_tick_starts_nothing(self):
        self.busy_past_the_deadline()
        self.session_status("idle")
        for args in ([], ["--hooks-only"]):
            self.assertNotIn("REARM lane", self.tick(*args, FLEET_TICK_READONLY="1"))
        self.assertTrue(self.owed())
        self.assertEqual(tgr.keys(self.tmux), [])

    def test_a_lane_still_busy_or_with_text_in_the_box_is_left_alone(self):
        marker, _ = self.busy_past_the_deadline()
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.session_status("idle")
        with open(self.tmux + ".screen", "w") as f:
            f.write(TEXT)
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertTrue(mesh.goal_rearm("lane", owed=True).startswith("skipped: the input box holds text"))
        self.assertEqual(tgr.keys(self.tmux), [])
        self.assertTrue(os.path.exists(marker) and self.owed(), "it stays owed for when the box is empty")
        os.remove(self.tmux + ".screen")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)

    def test_a_lane_on_a_dialog_still_alerts_and_stays_owed(self):
        self.wait()
        self.goal_ended()
        self.session_status("waiting")
        self.message()
        self.assertEqual(mesh.goal_rearm("lane"), "failed: not idle before the deadline")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.session_status("idle")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)

    def test_a_failure_after_the_keys_went_is_never_retried(self):
        self.wait()
        self.goal_ended()
        self.message()
        open(self.tmux + ".noset", "w").close()
        out = mesh.goal_rearm("lane")
        self.assertTrue(out.startswith("failed"), out)
        self.assertFalse(self.owed())
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertEqual(len(self.alerts()), 1)

    def test_a_long_owed_one_is_a_warn_line(self):
        self.busy_past_the_deadline()
        self.assertEqual(mesh.rearm_tick_lines(time.time() + 7000), [])
        lines = mesh.rearm_tick_lines(time.time() + 7500)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("WARN goal re-arm of lane owed for 12"), lines)


class NotOwedAnyMore(OwedBase):
    """The lane is idle with an empty prompt in each of these: only the record's own rules keep the keys away."""

    def setUp(self):
        super().setUp()
        self.marker, _ = self.busy_past_the_deadline()
        self.session_status("idle")

    def check_dropped(self, why):
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse(self.owed(), "the record outlived its wait")
        self.assertIn("no re-arm is owed any more: " + why, self.mesh_log())
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "skipped: nothing is owed")
        self.assertEqual(tgr.keys(self.tmux), [])
        self.assertEqual(self.alerts(), [])

    def test_parked_by_route_while_it_was_owed(self):
        with open(mesh.owed_path("lane")) as f:
            d = json.load(f)
        d["since"] -= 5
        with open(mesh.owed_path("lane"), "w") as f:
            json.dump(d, f)
        self.set_parked()
        self.check_dropped("the lane was parked")
        self.roster["lane"].update(status="live", parkedAt=None)  # a later reopen by hand
        self.save_roster()
        self.assertEqual(mesh.rearm_tick_lines(), [])

    def test_a_park_still_running_is_waited_out(self):
        self.park_signal()
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertTrue(self.owed())

    def test_a_message_to_a_parked_lane_is_owed_until_it_is_live(self):
        mesh.drop_owed("lane")
        self.set_parked()
        self.roster["lane"]["parkedAt"] = "2026-01-01T00:00:00Z"
        self.save_roster()
        mesh.maybe_rearm("DECIDE", "lane", "Q7: a", self.roster["lane"])  # deliver calls it before the reopen
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertTrue(self.owed(), "a park older than the message does not end it")
        self.roster["lane"].update(status="live", parkedAt=None)
        self.save_roster()
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)

    def test_retired(self):
        self.roster["lane"]["status"] = "done"
        self.save_roster()
        self.check_dropped("the lane is done")

    def test_a_new_goal(self):
        self.goal_ended()
        self.check_dropped("a new goal was set")

    def test_the_wait_is_gone(self):
        os.remove(self.marker)
        self.check_dropped("its wait is over")

    def test_goal_wait_again_on_purpose(self):
        self.read_all()  # it read the answer, then opened another call and waits on that
        self.wait_again("Q8")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_goal_wait_again_on_the_same_call(self):
        self.read_all()
        self.wait_again("Q7")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_the_go_it_never_read_carries_over_once(self):  # the review's case h: base re-armed it too
        self.wait_again("Q8")  # the DECIDE answer that opened the record is still unread
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.wait_again("Q9")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_lane_with_no_mesh_never_carries_the_first_over(self):  # it reads its inbox file by hand
        mesh.drop_owed("lane")
        self.roster["lane"]["mesh"] = False
        self.save_roster()
        self.message("Q7: b")
        self.wait_again("Q8")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_an_old_unread_line_from_before_the_record_does_not_carry_over(self):
        mesh.drop_owed("lane")  # the DECIDE answer stays unread; a later peer line names Q7 and opens the record
        self.message("more on Q7", frm="PEER")
        self.assertTrue(self.owed())
        self.wait_again("Q8")  # the peer line does not unblock Q8, and the DECIDE one came before the record
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_wait_whose_answer_was_already_there_stays_owed(self):
        self.message("Q8: b")
        self.wait_again("Q8")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)

    def test_a_go_that_came_before_the_new_wait_and_is_unread_stays_owed(self):
        self.message("go ahead, land it", frm="ROUTE")
        self.wait_again("Q8")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")
        self.assertEqual(len(self.typed_goals()), 1)

    def test_that_go_carries_over_once(self):
        self.read_all()
        self.message("go ahead, land it", frm="ROUTE")
        self.wait_again("Q8")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.wait_again("Q9")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_go_the_lane_has_read_does_not_carry_over(self):
        self.message("go ahead, land it", frm="ROUTE")
        self.read_all()
        self.wait_again("Q8")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_peer_naming_a_route_hold_does_not_carry_over(self):
        self.read_all()
        self.message("I also wait on R1", frm="PEER")
        self.wait_again("Q8")
        path = mesh.goal_wait_path("lane")
        with open(path) as f:
            d = json.load(f)
        d.update(calls=["R1"], holds={"R1": "ROUTE"})
        with open(path, "w") as f:
            json.dump(d, f)
        self.check_dropped("the lane went to GOAL WAIT again")

    def wait_for_resume(self):
        """The lane, still reading the pause, goes to GOAL WAIT for `fleet resume` again."""
        self.wait_again("R1")
        path = mesh.goal_wait_path("lane")
        with open(path) as f:
            d = json.load(f)
        d.update(holds={"R1": "ROUTE"}, resume=True)  # what fleet-goal writes for a hold that says "fleet resume"
        with open(path, "w") as f:
            json.dump(d, f)

    def test_a_wait_for_a_resume_that_already_came_stays_owed_though_read(self):  # issue #1075, seen live
        self.wait_for_resume()  # as it was live: it waits on the resume, whose line then opens the record
        mesh.drop_owed("lane")
        self.message(mesh.RESUMED + ": carry on where you stopped", frm="fleet")
        self.wait_for_resume()  # written before it read that line, which it then reads
        self.read_all()
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")
        self.assertEqual(len(self.typed_goals()), 1)

    def test_a_wait_for_a_resume_still_to_come_is_left_alone(self):  # the control: no resume has been sent
        self.read_all()
        self.wait_for_resume()
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_one_resume_line_carries_over_once(self):
        self.message(mesh.RESUMED + ": carry on where you stopped", frm="fleet")
        self.wait_for_resume()
        self.read_all()
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.wait_for_resume()
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_resume_line_from_before_the_record_does_not_count(self):
        mesh.drop_owed("lane")
        self.message(mesh.RESUMED + ": carry on where you stopped", frm="fleet")
        self.read_all()
        self.message("more on Q7", frm="PEER")  # that resume was dealt with; this line opens a new record
        self.assertTrue(self.owed())
        self.wait_for_resume()
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_read_resume_line_does_not_revive_another_wait(self):
        self.message(mesh.RESUMED + ": carry on where you stopped", frm="fleet")
        self.read_all()
        self.wait_again("Q8")
        self.check_dropped("the lane went to GOAL WAIT again")

    def test_a_record_that_cannot_be_read_is_said(self):
        open(mesh.owed_path("lane"), "w").close()
        lines = mesh.rearm_tick_lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("WARN goal re-arm of lane: its owed record can't be read"), lines)
        self.assertEqual(tgr.keys(self.tmux), [])

    def test_a_message_after_the_new_wait_owes_a_new_one(self):
        self.wait_again("Q8")
        self.message("Q8: b")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")

    def test_a_copied_session_keeps_it(self):
        sid = "99999999-2222-4333-8444-555555555555"
        with open(self.transcript) as f, open(self.transcript.replace(self.sid, sid), "w") as g:
            g.write(f.read())
        self.roster["lane"]["session_id"] = self.sid = sid
        self.save_roster()
        self.session_status("idle")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)

    def runner_sees_a_new_wait(self):
        self.session_status("busy")
        os.environ["FLEET_GOAL_REARM_WAIT"] = "60"
        real = mesh.claude_session_status
        done = []

        def status(sid):
            if not done:
                done.append(1)
                self.wait_again("Q8")
                self.session_status("idle")
            return real(sid)
        with mock.patch.object(mesh, "claude_session_status", status):
            return mesh.goal_rearm("lane")

    def test_a_waiting_rearm_with_an_unread_go_leaves_it_to_the_tick(self):
        self.assertEqual(self.runner_sees_a_new_wait(), "skipped: its wait changed")
        self.assertEqual(tgr.keys(self.tmux), [])
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")
        self.assertEqual(len(self.typed_goals()), 1)

    def test_a_waiting_rearm_stops_when_the_lane_waits_again(self):
        self.read_all()
        self.session_status("busy")
        os.environ["FLEET_GOAL_REARM_WAIT"] = "60"
        real = mesh.claude_session_status
        done = []

        def status(sid):
            if not done:
                done.append(1)
                self.wait_again("Q8")
                self.session_status("idle")
            return real(sid)
        with mock.patch.object(mesh, "claude_session_status", status):
            self.assertEqual(mesh.goal_rearm("lane"), "skipped: the lane went to GOAL WAIT again")
        self.assertEqual(tgr.keys(self.tmux), [])


class WaitNotJudgedYet(OwedBase):
    """The wait was written and the message came inside one long turn, so the judge had not seen the wait yet."""

    def setUp(self):
        super().setUp()
        self.row(-60, {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Goal set: x"}})
        self.marker = self.wait()
        self.session_status("busy")
        self.message()
        self.assertTrue(mesh.goal_rearm("lane").endswith("wait is not judged yet; marker kept"))
        self.assertTrue(self.owed())

    def row(self, secs, r):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + secs))
        self.transcript_rows(dict(r, timestamp=at))

    def verdict(self, secs, met):
        self.row(secs, {"type": "attachment", "attachment": {"type": "goal_status", "met": met,
                                                             "condition": "/goal x Or stop after 7 turns."}})

    def test_a_refused_wait_whose_goal_is_met_later_is_not_brought_back(self):
        self.verdict(5, False)
        self.verdict(9, True)  # no tick looked in between
        self.session_status("idle")
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse(self.owed() or os.path.exists(self.marker))
        self.assertEqual(tgr.keys(self.tmux), [])

    def test_a_refused_wait_ends_it_while_the_goal_is_active(self):
        self.verdict(5, False)
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse(self.owed())

    def test_an_accepted_wait_is_rearmed(self):
        self.verdict(5, True)
        self.session_status("idle")
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")


class OneGoalPerMessage(OwedBase):
    def test_a_slow_runner_does_not_type_after_the_ticks(self):
        self.wait()
        self.goal_ended()
        self.message()
        open(self.tmux + ".noset", "w").close()
        self.assertTrue(mesh.goal_rearm("lane", owed=True).startswith("failed"))
        self.assertEqual(mesh.goal_rearm("lane", recorded=True), "skipped: nothing is owed any more")
        self.assertEqual(len(self.typed_goals()), 1)
        self.assertEqual(len(self.alerts()), 1)

    def test_a_waiting_by_hand_rearm_stops_when_a_tick_ended_it(self):
        self.roster["lane"]["goalFile"] = self.goal
        self.save_roster()
        self.wait()
        self.goal_ended()
        self.session_status("busy")
        real, looks = mesh.claude_session_status, []

        def status(sid):
            looks.append(1)
            if len(looks) == 2:
                self.goal_ended()  # a new goal was set; a tick sees it before this re-arm looks again
                mesh.drop_owed("lane")
                self.session_status("idle")
            return real(sid)
        os.environ["FLEET_GOAL_REARM_NOW_WAIT"] = "20"
        self.addCleanup(os.environ.pop, "FLEET_GOAL_REARM_NOW_WAIT", None)
        with mock.patch.object(mesh, "claude_session_status", status):
            code, out = mesh.goal_rearm_now("lane")
        self.assertEqual((code, out), (1, "SKIP goal-rearm lane: skipped: nothing is owed any more"))
        self.assertEqual(tgr.keys(self.tmux), [])


class ParkAndRetireRemoveIt(OwedBase):
    def test_both_scripts_remove_the_record(self):
        with open(os.path.join(tgr.ROOT, "bin", "fleet-lifecycle")) as f:
            src = f.read()
        for fn, var in (("cmd_park", "name"), ("cmd_retire", "name"), ("cmd_cleanup", "n")):
            body = src.split("\n%s() {" % fn, 1)[1].split("\n}\n", 1)[0]
            self.assertIn('rm -f "${STATE:?}/goal-wait/.${%s:?}.owed"' % var, body, fn)


class ByHand(OwedBase):
    def verb(self):
        e = dict(os.environ, FLEET_GOAL_REARM_NOW_WAIT="1")
        e.pop("FLEET_ROLE", None)
        return subprocess.run([FLEET, "goal-rearm", "lane"], env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=60)

    def setUp(self):
        super().setUp()
        self.roster["lane"]["goalFile"] = self.goal
        self.save_roster()
        self.wait()

    def test_on_a_busy_lane_it_fails_but_stays_owed(self):
        self.goal_ended()
        self.session_status("busy")
        p = self.verb()
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("still owed", p.stdout.strip().splitlines()[-2])
        self.assertEqual(p.stdout.strip().splitlines()[-1], "FAIL goal-rearm lane: failed: not idle before the deadline")
        self.session_status("idle")
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Goal set in lane")

    def test_a_goal_that_was_active_then_and_is_met_now_is_not_brought_back(self):
        cond = "/goal x Or stop after 7 turns."
        self.transcript_rows(
            {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Goal set: x"}})
        self.session_status("busy")
        self.verb()
        self.assertTrue(self.owed())
        self.transcript_rows({"type": "attachment", "attachment": {"type": "goal_status", "met": True,
                                                                   "condition": cond}})
        self.session_status("idle")
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse(self.owed())


class Codex(OwedBase):
    """The Codex path types through fleet_codex_goal.set_goal, stubbed here; its before_typing hook ends the record."""

    def setUp(self):
        super().setUp()
        import fleet_codex_goal
        self.cg = fleet_codex_goal
        # its own Codex home: with the machine's, `fleet-goal wait` finds no goal of "thr-1" there and notes it as cleared
        home = mock.patch.dict(os.environ, {"CODEX_HOME": os.path.join(self.tmp, "codex")})
        home.start()
        self.addCleanup(home.stop)
        self.wait("cx")
        self.running = ["› ", "  Working (esc to interrupt)"]
        self.patch(self.cg, "goal_row", lambda *a: ("complete", "x", "g1"))
        self.patch(mesh, "not_own_pane", lambda *a: None)
        self.patch(mesh, "human_active", lambda *a: False)
        self.patch(self.cg, "_screen", lambda pane: ("other", self.running, 2, 0))
        mesh.maybe_rearm("DECIDE", "cx", "Q7: a", self.roster["cx"])

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def never_empty(self, *a, **k):
        raise RuntimeError("Codex did not show an empty input box")

    def test_a_long_turn_is_deferred_then_typed_once(self):
        self.patch(self.cg, "set_goal", self.never_empty)
        self.assertTrue(mesh.goal_rearm("cx").startswith("deferred: still busy"))
        self.assertEqual(self.alerts(), [])
        self.assertEqual(mesh.rearm_tick_lines(), [], "the turn still runs")
        self.patch(self.cg, "_screen", lambda pane: ("empty", ["› "], 2, 0))
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        typed = []

        def set_goal(*a, **k):
            k["before_typing"]()
            typed.append(a[2])
        self.patch(self.cg, "set_goal", set_goal)
        out = mesh.goal_rearm("cx", owed=True)
        self.assertTrue(out.startswith("re-armed"), out)
        self.assertEqual(len(typed), 1)
        self.assertFalse(self.owed("cx"))

    def test_another_screen_still_alerts(self):
        self.patch(self.cg, "_screen", lambda pane: ("other", ["some text"], 2, 0))
        self.patch(self.cg, "set_goal", self.never_empty)
        self.assertTrue(mesh.goal_rearm("cx").startswith("failed: Codex did not show"))
        self.assertEqual(len(self.alerts()), 1)
        self.assertTrue(self.owed("cx"))

    def test_a_new_goal_ends_it(self):
        self.patch(self.cg, "goal_row", lambda *a: ("active", "y", "g2"))
        self.patch(self.cg, "_screen", lambda pane: ("empty", ["› "], 2, 0))
        self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse(self.owed("cx"))

    def test_a_blocked_goal_that_was_resumed_ends_it(self):
        for state in ("active", "complete"):
            with self.subTest(state):
                mesh.drop_owed("cx")
                self.wait("cx")
                self.patch(self.cg, "goal_row", lambda *a: ("blocked", "x", "g1"))
                mesh.maybe_rearm("DECIDE", "cx", "Q7: a", self.roster["cx"])
                self.patch(self.cg, "_screen", lambda pane: ("empty", ["› "], 2, 0))
                self.assertEqual(len(mesh.rearm_tick_lines()), 1, "control: blocked is still owed")
                self.patch(self.cg, "goal_row", lambda *a, _s=state: (_s, "x", "g1"))
                self.assertEqual(mesh.rearm_tick_lines(), [])
                self.assertFalse(self.owed("cx"))

    def test_submit_types_nothing_when_the_last_look_says_no(self):
        sent = []

        def no():
            raise RuntimeError("the lane was parked")
        self.patch(self.cg, "_screen", lambda pane: ("empty", ["› "], 2, 0))
        self.patch(mesh, "_run", lambda argv: sent.append(argv) or (True, ""))
        self.patch(mesh, "_deliver_text", lambda *a, **k: sent.append(a) or (True, ""))
        with self.assertRaisesRegex(RuntimeError, "the lane was parked"):
            self.cg._submit("%4", "/goal x", 1, lambda: True, before_typing=no)
        self.assertEqual(sent, [])


class Kiro(tkm.KiroRearm):
    owed = OwedBase.owed

    def test_a_long_turn_is_deferred_then_typed_once(self):
        marker = self.wait()
        mesh.maybe_rearm("DECIDE", "lane", "Q7: a", self.roster["lane"])
        with mock.patch.object(mesh, "kiro_turn_running", return_value=True), \
                mock.patch.object(mesh, "pane_busy", return_value=(True, "a turn runs")):
            self.assertTrue(mesh.goal_rearm("lane").startswith("deferred: still busy"))
            self.assertEqual(mesh.rearm_tick_lines(), [])
        self.assertFalse([m for m in self.inbox("ROUTE") if "GOAL-REARM" in m["text"]])
        self.assertTrue(os.path.exists(marker) and self.owed())
        self.assertEqual(len(mesh.rearm_tick_lines()), 1)
        self.assertEqual(mesh.goal_rearm("lane", owed=True), "re-armed: Kiro goal run started in lane")
        self.assertFalse(self.owed())
        self.assertEqual(mesh.rearm_tick_lines(), [])


for _n in dir(tkm.KiroRearm):  # only the fixture is wanted here: its own file runs its tests
    if _n.startswith("test_"):
        setattr(Kiro, _n, None)


if __name__ == "__main__":
    unittest.main()
