#!/usr/bin/env python3
"""Part of #505: an update that runs in ROUTE's pane queues ROUTE's restart. When that restart is killed or fails, DECIDE
hears of it and the next update does it again.

The scratch fleet is in migration_desks_base.py."""
from pathlib import Path
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import RestartCase  # noqa: E402


class Queued(RestartCase):
    desks = "route,decide"
    PID = "Path(os.environ['FLEET_STATE'], 'locks/desk-restart-ROUTE/pid')"

    def pending(self):
        return "migration" in self.ok("check")

    def again(self, before):
        """The next update brings ROUTE back, and the one after it has nothing to do."""
        self.assertTrue(self.pending())
        self.ok("dry_run")
        self.ok()
        panes = self.panes_of()
        self.assertEqual((self.live("ROUTE"), self.sessions(), self.pending(), self.phase()), (True, before, False, "complete"))
        self.ok()
        self.assertEqual(self.panes_of(), panes)

    def test_the_queued_restart_is_killed(self):
        before, panes = self.sessions(), self.panes_of()
        code, out = self.in_route(hook=f"""
import signal, time
def kill():
    while not {self.PID}.exists(): time.sleep(0.1)
    os.kill(int({self.PID}.read_text()), signal.SIGKILL)
at("desks restart ROUTE", kill, after=True)""")
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.assertEqual(self.panes_of()["ROUTE"], panes["ROUTE"])
        self.again(before)
        self.assertNotEqual(self.panes_of()["ROUTE"], panes["ROUTE"])

    def test_route_does_not_start_again(self):
        before, panes = self.sessions(), self.panes_of()
        busy = self.tmp / "claude/sessions/ROUTE.json"
        code, out = self.in_route(hook=f"""
at("desks restart ROUTE", lambda: Path({str(busy)!r}).write_text(Path({str(busy)!r}).read_text().replace("shell", "busy")), after=True)""")
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.assertFalse(self.pending())  # it waits for ROUTE to go idle, as it should
        stub = self.tmp / "bin/claude"
        stub.rename(self.tmp / "bin/away")
        self.status("ROUTE", "idle")
        told = self.state / "inbox/DECIDE.jsonl"
        self.until(lambda: told.exists() and "desk restart of ROUTE FAILED" in told.read_text(), 90)
        self.assertFalse(self.live("ROUTE"))
        (self.tmp / "bin/away").rename(stub)
        self.until(lambda: not (self.state / "locks/desk-restart-ROUTE").exists(), 20)
        self.again(before)

    def test_a_restart_by_hand_that_still_waits(self):
        before, panes = self.sessions(), self.panes_of()
        self.status("DECIDE", "busy")
        code, out = self.fleet("desks", "restart", "DECIDE")
        self.assertEqual(code, 0, out)
        self.refused("a restart of DECIDE is still running", FLEET_MIGRATION_LANE_WAIT="2")
        self.assertEqual(self.panes_of()["DECIDE"], panes["DECIDE"])
        # DECIDE stays busy until this update waits for the pending restart (a marker from wait_restart), then goes idle
        waits, seen = self.tmp / "waits-for-DECIDE", []

        def idle_once_it_waits():
            end = time.time() + 60
            while not waits.exists() and time.time() < end:
                time.sleep(0.1)
            seen.append(waits.exists())
            self.status("DECIDE", "idle")
        timer = threading.Thread(target=idle_once_it_waits)
        timer.start()
        self.addCleanup(timer.join)
        self.ok(hook=f"""
import fleet_migration_desks as desks
real_wait = desks.wait_restart
def wait_restart(ctx, desk, pending=False):
    if desk == "DECIDE": Path({str(waits)!r}).touch()
    return real_wait(ctx, desk, pending)
desks.wait_restart = wait_restart""")
        self.assertEqual(seen, [True])  # it waited for the restart while DECIDE was still busy
        self.assertEqual((self.sessions(), self.live("DECIDE"), self.phase()), (before, True, "complete"))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
