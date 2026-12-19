#!/usr/bin/env python3
"""Issue #975: parking a lane that a call authorized, with its goal not met, leaves DECIDE one passive line that says so
and why. Nothing for a lane that waits, is done, was retired, has no goal, or carries no call."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compact_loop_box import REREAD, Box, oc_session  # noqa: E402

WORD = "PARKED-UNMET"


class ParkUnmet(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.b = Box()
        cls.addClassCleanup(cls.b.close)

    def park(self, name, *args, **env):
        rc, out = self.b.run("park", name, "--no-compact", *args, **env)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.b.roster()[name]["status"], "parked")
        return [x for x in self.b.inbox("DECIDE", WORD) if name in x]

    def lane(self, name, **extra):
        extra.setdefault("decisionIds", ["Q12", "Q13"])
        return self.b.oc_lane(name, oc_session([]), **extra)

    def test_active_goal_is_told_to_decide_only(self):
        self.lane("p-active")
        got = self.park("p-active")
        self.assertEqual(len(got), 1)
        self.assertIn("Q12, Q13", got[0])
        self.assertIn("not met", got[0])
        self.assertIn("active", got[0])
        self.assertEqual(self.b.inbox("ROUTE", WORD), [])
        with open(os.path.join(self.b.state, "inbox", "DECIDE.jsonl")) as fh:
            row = [json.loads(x) for x in fh if "p-active" in x][0]
        self.assertTrue(row.get("quiet"), "a passive line carries quiet")
        rc, _ = self.b.run("park", "p-active", "--no-compact")
        self.assertEqual((rc, len([x for x in self.b.inbox("DECIDE", WORD) if "p-active" in x])), (0, 1))

    def test_stopped_goal_is_told(self):
        sid = self.lane("p-stopped")
        self.b.oc.goal(sid, stopped=True)
        got = self.park("p-stopped")
        self.assertEqual(len(got), 1)
        self.assertIn("stopped", got[0])

    def test_a_stalled_lane_says_why(self):
        self.b.oc_lane("p-stall", oc_session([REREAD] * 3), decisionIds=["Q12"])
        self.b.run("tick", "--hooks-only")
        got = self.park("p-stall")
        self.assertEqual(len(got), 1)
        self.assertIn("3 compactions", got[0])

    def test_no_line_without_a_call(self):
        self.lane("p-plain", decisionIds=[])
        self.assertEqual(self.park("p-plain"), [])

    def test_no_line_when_waiting(self):
        self.lane("p-wait")
        goal = os.path.join(self.b.root, "wait.goal.json")
        with open(goal, "w") as fh:
            fh.write("{}")
        os.makedirs(os.path.join(self.b.state, "goal-wait"), exist_ok=True)
        with open(os.path.join(self.b.state, "goal-wait", "p-wait.json"), "w") as fh:
            json.dump({"goal": goal, "goalMtime": os.path.getmtime(goal)}, fh)
        self.assertEqual(self.park("p-wait"), [])

    def test_no_line_when_done(self):
        sid = self.lane("p-done")
        path = os.path.join(self.b.oc.work, ".opencode", "goals", "state.json.sessions")
        for d in os.listdir(path):
            f = os.path.join(path, d, "state.json")
            with open(f) as fh:
                s = json.load(fh)
            if s["goals"] and s["goals"][0]["sessionID"] == sid:
                s["goals"][0]["terminalState"] = "completed"
                with open(f, "w") as fh:
                    json.dump(s, fh)
        self.assertEqual(self.park("p-done"), [])

    def test_no_line_when_retired(self):
        self.lane("p-retired", retiredAt="2026-12-01T00:00:00Z")
        self.assertEqual(self.park("p-retired"), [])

    def test_no_line_at_night_or_when_restore_reopens_it(self):
        self.lane("p-night")
        self.assertEqual(self.park("p-night", "--night"), [])
        self.lane("p-restore")
        self.assertEqual(self.park("p-restore", FLEET_PARK_REOPENS="1"), [])


if __name__ == "__main__":
    unittest.main()
