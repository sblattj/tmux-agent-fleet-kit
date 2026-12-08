#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: an update killed around a restart, run again or rolled back.

The scratch fleet is in migration_desks_base.py."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import RestartCase  # noqa: E402


class RestartKilled(RestartCase):
    def test_killed_in_a_plain_shell_and_run_again_in_route(self):
        before, panes = self.sessions(), self.panes_of()
        stop = """
at("desks restart AUTH", lambda: (__import__("subprocess").run([kit + "/bin/fleet", "stop", "AUTH"], check=True), die()))"""
        self.assertEqual(self.run_it(hook=stop)[0], 9)
        self.assertFalse(self.live("AUTH"))
        code, out = self.in_route()
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.back(before, panes)

    def test_killed_in_route_and_run_again_in_a_plain_shell(self):
        before, panes = self.sessions(), self.panes_of()
        self.assertEqual(self.in_route(hook='at("schedule start", die)')[0], 9)
        self.assertEqual(self.panes_of()["ROUTE"], panes["ROUTE"])
        self.ok()
        self.back(before, panes)

    def test_the_rollback_brings_back_a_kept_desk_that_is_down(self):
        before = self.sessions()
        stop = """
at("desks restart OUTBOX", lambda: (__import__("subprocess").run([kit + "/bin/fleet", "stop", "OUTBOX"], check=True), die()))"""
        self.assertEqual(self.run_it(hook=stop)[0], 9)  # OUTBOX stopped and not started again; AUTH and ROUTE not touched yet
        code, out = self.fleet("desks", "off", "DECIDE", "--yes", "--why", "mine", "--no-compact")
        self.assertEqual((code, self.live("OUTBOX")), (0, False), out)
        panes = self.panes_of()
        self.damaged_off_file_refuses("rollback")
        transcript = self.tmp / f"claude/projects/slug/{before['OUTBOX']}.jsonl"
        text = transcript.read_text()
        transcript.unlink()
        self.refused("OUTBOX is down and did not come back: .*fleet desks up --only OUTBOX", "rollback")
        self.assertEqual((self.phase(), self.live("OUTBOX")), ("rolling-back", False))
        transcript.write_text(text)
        self.assertEqual(self.run_it("rollback", hook='at("desks restart OUTBOX", die, after=True)')[0], 9)
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions()), ("rolled-back", before))
        self.assertEqual([self.live(d) for d in ("ROUTE", "DECIDE", "OUTBOX", "AUTH")], [True, False, True, True])
        self.assertEqual([self.panes_of()[d] for d in ("ROUTE", "AUTH")], [panes[d] for d in ("ROUTE", "AUTH")])
        starts = [ln.split()[0] for ln in (self.tmp / "starts").read_text().splitlines()]
        self.assertEqual(sorted(starts[4:]), ["DECIDE", "OUTBOX"])  # DECIDE by the update, OUTBOX once by the rollback

    def test_the_rollback_waits_for_a_restart_that_a_killed_update_left_running(self):
        before, panes = self.sessions(), self.panes_of()
        self.status("DECIDE", "busy")  # the restart waits, and so it outlives the update
        pid = self.state / "locks/desk-restart-DECIDE/pid"
        left = f"""
import threading, time
def stop():
    while not Path({str(pid)!r}).exists(): time.sleep(0.1)
    die()
at("desks restart DECIDE", lambda: threading.Thread(target=stop).start())"""
        self.assertEqual(self.run_it(hook=left)[0], 9)
        self.assertEqual((pid.exists(), self.panes_of()), (True, panes))
        self.refused("a restart of DECIDE is still running", "rollback", FLEET_MIGRATION_LANE_WAIT="2")
        self.status("DECIDE", "idle")
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("DECIDE"), pid.exists()), ("rolled-back", before, True, False))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])

    def test_the_rollback_brings_back_the_desk_that_restarts_last(self):
        before = self.sessions()
        self.ok()
        self.assertEqual(self.fleet("stop", "ROUTE")[0], 0)
        self.assertFalse(self.live("ROUTE"))
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("ROUTE")), ("rolled-back", before, True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
