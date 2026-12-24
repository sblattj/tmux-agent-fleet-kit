#!/usr/bin/env python3
"""A live worker goal lane that works on an existing PR owns it (issue #817), through the real `fleet` command on
scratch state: ROUTE's `fleet pr-lanes dedicate KEY --lane NAME`, and the sweep's goal-file rule."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pr_lanes_box import AUTHORED, Box, ONE, ROOT, TWO, snapshot  # noqa: E402

LANE = "rework-one"
URL = "https://github.com/example/one/pull/1"


class LiveOwner(Box, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.shim = dict(PATH="%s:%s" % (ROOT / "lib" / "pr-shim", self.env["PATH"]))

    # ---- helpers
    def goal_lane(self, name=LANE, goal="Rework %s so it passes review" % ONE, status="live", role="worker", **extra):
        """A roster lane with its own goal file outside pr-loops/, as `fleet launch NAME goal` writes it."""
        path = self.root / ("%s.goal.json" % name)
        path.write_text(json.dumps(dict({"goal": goal, "phases": [{"id": "P1", "title": "work"}], "gates": {},
                                         "mustNot": [], "nextAction": "P1", "done": [], "openCalls": []}, **extra)))
        roster = self.get("roster.json")
        roster[name] = {"name": name, "cli": "codex", "role": role, "status": status, "session_id": "s-" + name,
                        "goalFile": str(path)}
        self.put("roster.json", roster)
        return path

    def name_lane(self, lane=LANE, key=ONE, env=None, rc=0):
        return self.lanes("dedicate", key, "--lane", lane, env=env or self.as_route(), rc=rc)

    def sweep(self, key=ONE, rc=0, **pr):
        self.put("sweep.json", [snapshot(key, build="failing", **pr)])
        return self.run_fleet("pr-loop", "sweep", self.state / "sweep.json", "--cli", "codex", "--dir", self.work,
                              env=self.as_route(), rc=rc).stdout

    def gh(self, *args, lane):
        e = dict(self.as_lane(lane), **self.shim)
        before = len(self.lines("gh-calls"))
        p = subprocess.run(["gh", *args], env=e, cwd=str(self.work), text=True, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=30)
        return p.returncode, len(self.lines("gh-calls")) - before

    def edit_ok(self, owner, loser):
        """The reported failure as acceptance: `gh pr edit` passes for the owner and is refused for the other lane."""
        args = ("pr", "edit", "1", "-R", "example/one", "--title", "x")
        self.assertEqual(self.gh(*args, lane=owner), (0, 1), "the owner may edit its PR")
        self.assertEqual(self.gh(*args, lane=loser), (3, 0), "the lane that lost it may not")

    def registered(self):
        p = self.state / "pr-loops.json"
        return ONE in (json.loads(p.read_text()).get("loops") or {}) if p.exists() else False

    # ---- fleet pr-lanes dedicate KEY --lane NAME
    def test_route_names_a_live_goal_lane_the_owner(self):
        self.on()
        self.start(ONE)
        self.start(TWO)
        goal = self.goal_lane()
        before = goal.read_bytes()
        out = self.name_lane().stdout
        self.assertIn("OK %s is with %s" % (ONE, LANE), out)
        self.assertEqual(self.check_one_owner(ONE, AUTHORED, LANE), LANE)
        self.assertEqual(self.owner(TWO), AUTHORED)
        self.assertNotIn("handoff", self.row())
        self.assertNotIn("goal", self.row(), "the row points at no loop goal")
        self.assertEqual(self.launched(), [AUTHORED], "no second lane starts")
        self.assertFalse((self.state / "pr-loops" / (LANE + ".goal.json")).exists(), "no loop goal is written")
        self.assertEqual(goal.read_bytes(), before, "the lane's own goal file is untouched")
        self.assertEqual(len(self.wakes(LANE)), 1, "the new owner hears once")
        self.assertIn("belongs to " + LANE, self.lanes("brief", ONE, lane=AUTHORED).stdout)
        self.assertNotIn(ONE, self.lanes("brief", lane=AUTHORED).stdout.split("belongs")[0])
        self.edit_ok(LANE, AUTHORED)
        # The next sweep leaves it with the lane: no launch, no wake.
        out = self.sweep()
        self.assertRegex(out, r"(?m)^OWNED %s lane=%s " % (ONE, LANE))
        self.assertEqual((self.owner(), self.launched(), len(self.wakes(LANE))), (LANE, [AUTHORED], 1))
        # The lane gives it back the normal way once it is done.
        self.lanes("return", ONE, lane=LANE)
        self.assertEqual(self.owner(), AUTHORED)
        self.assertEqual(goal.read_bytes(), before)

    def test_only_a_live_worker_lane_with_its_own_goal_can_be_named(self):
        self.on()
        self.start(ONE)
        self.goal_lane("parked-one", status="parked")
        self.goal_lane("desk-one", role="route")
        self.goal_lane("loop-one", prLoop={"key": TWO})
        self.goal_lane()
        reg = (self.state / "pr-loops.json").read_bytes()
        for lane, said in ((AUTHORED, "shared PR lane"), ("WATCH", "not a live worker lane"),
                           ("parked-one", "not a live worker lane"), ("desk-one", "not a live worker lane"),
                           ("nobody", "not on the roster"), ("loop-one", "pr-loop lane"), ("bad name!", "lane name")):
            with self.subTest(lane=lane):
                p = self.name_lane(lane, rc=1)
                self.assertIn(said, p.stderr)
                self.assertEqual((self.state / "pr-loops.json").read_bytes(), reg)
        p = self.name_lane(env=self.as_lane(AUTHORED), rc=1)  # a lane may not pick another lane
        self.assertIn("ROUTE", p.stderr)
        p = self.lanes("dedicate", ONE, env=self.as_route(), rc=1)  # neither --why nor --lane
        self.assertIn("--why", p.stderr)
        self.assertEqual((self.state / "pr-loops.json").read_bytes(), reg)
        self.assertEqual(self.launched(), [AUTHORED])

    def test_a_kill_before_every_step_leaves_one_owner_and_sync_finishes(self):
        self.on()
        self.start(ONE)
        self.goal_lane()
        files = {n: (self.state / n).read_text() for n in ("pr-loops.json", "roster.json")}
        died = 0
        for n in range(1, 80):
            for name, text in files.items():
                (self.state / name).write_text(text)
            for name in ("fake.log", "transport"):
                (self.state / name).unlink(missing_ok=True)
            for old in (self.state / "inbox").glob("*"):
                old.unlink()
            with self.subTest(step=n):
                if not self.kill_at(n, "dedicate", ONE, "--lane", LANE):
                    break
                died += 1
                self.check_one_owner(ONE, AUTHORED, LANE)
                self.lanes("sync", env=self.as_route())
                if self.owner() == AUTHORED:
                    self.assertNotIn("handoff", self.row())
                    self.name_lane()
                self.assertEqual(self.check_one_owner(ONE, AUTHORED, LANE), LANE)
                self.assertNotIn("handoff", self.row())
                self.assertEqual(self.launched(), [], "nothing is launched")
                self.assertEqual(len(self.wakes(LANE)), 1, "woken once")
        else:
            self.fail("the command never ran to its end")
        self.assertGreaterEqual(died, 3)

    # ---- a return lasts: nothing automatic takes the PR from the shared lane again
    def returned(self, **kw):
        """The reported case: a goal lane holds the PR, ROUTE hands it back, and the lane stays live and names it."""
        self.on()
        self.start(ONE)
        self.goal_lane(**kw)
        self.name_lane()
        self.lanes("return", ONE, env=self.as_route())
        self.assertEqual(self.owner(), AUTHORED)

    def stays(self, sweeps=3):
        for n in range(sweeps):
            with self.subTest(sweep=n):
                out = self.sweep()
                self.assertNotIn("OWNED", out)
                self.assertEqual(self.check_one_owner(ONE, AUTHORED, LANE), AUTHORED)
        self.assertEqual(len(self.wakes(LANE)), 1, "the goal lane is not woken again")

    def drop_lane(self, name=LANE):
        roster = self.get("roster.json")
        del roster[name]
        self.put("roster.json", roster)

    def test_a_returned_pr_stays_while_the_goal_lane_names_it(self):
        self.returned()
        self.stays()
        self.edit_ok(AUTHORED, LANE)

    def test_a_pr_the_goal_lane_gave_back_itself_stays(self):
        self.on()
        self.start(ONE)
        self.goal_lane()
        self.name_lane()
        self.lanes("return", ONE, lane=LANE)
        self.stays()

    def test_a_parked_and_reopened_goal_lane_does_not_take_it_back(self):
        self.returned()
        self.edit_lane(LANE, status="parked")
        self.sweep()
        self.edit_lane(LANE, status="live")
        self.stays()

    def test_route_dedicating_again_ends_the_return(self):
        self.returned()
        self.name_lane()
        self.assertEqual(self.owner(), LANE)
        self.assertNotIn("returned", self.row())
        self.assertRegex(self.sweep(), r"(?m)^OWNED %s lane=%s " % (ONE, LANE))

    def test_a_newly_failing_check_still_gets_its_own_lane(self):
        self.returned()
        self.sweep()  # the failing check is now on record
        self.lanes("dedicate", ONE, "--why", "a required check fails", lane=AUTHORED)
        own = self.owner()
        self.assertNotIn(own, (AUTHORED, LANE))
        self.assertIn(own, self.launched())
        out = self.sweep()  # the goal lane does not take it from the PR's own lane
        self.assertEqual(self.owner(), own, out)
        self.lanes("return", ONE, env=self.as_route())  # and a second return lasts too
        self.stays()

    def test_the_return_ends_when_the_lane_leaves_the_roster(self):
        self.returned()
        self.drop_lane()
        self.sweep()
        self.assertEqual(self.owner(), AUTHORED)
        self.goal_lane("rework-two")  # a new lane for it, after the returned one is gone
        self.assertRegex(self.sweep(), r"(?m)^OWNED %s lane=rework-two " % ONE)
        self.assertEqual(self.owner(), "rework-two")

    def test_another_lane_naming_it_later_does_not_take_a_returned_pr(self):
        self.returned()
        self.edit_lane(LANE, status="parked")
        self.goal_lane("rework-two")
        self.assertNotIn("OWNED", self.sweep())
        self.assertEqual(self.owner(), AUTHORED)

    def test_a_return_finished_by_sync_lasts(self):
        self.on()
        self.start(ONE)
        self.goal_lane()
        self.name_lane()
        files = {n: (self.state / n).read_text() for n in ("pr-loops.json", "roster.json")}
        finished = 0
        for n in range(1, 80):
            for name, text in files.items():
                (self.state / name).write_text(text)
            with self.subTest(step=n):
                if not self.kill_at(n, "return", ONE):
                    break
                self.lanes("sync", env=self.as_route())
                if self.owner() == AUTHORED:
                    finished += 1
                    self.assertNotIn("OWNED", self.sweep())
                    self.assertEqual(self.owner(), AUTHORED)
        else:
            self.fail("the command never ran to its end")
        self.assertGreaterEqual(finished, 1)

    def test_a_return_that_finishes_a_move_already_under_way_lasts(self):
        """A sweep's move to the shared lane stopped halfway, and ROUTE's `return` is what finishes it."""
        for step in ("begun", "moved"):
            with self.subTest(step=step):
                self.setUp()
                self.on()
                self.start(ONE)
                self.goal_lane()
                self.name_lane()
                self.edit_lane(LANE, status="parked")
                doc = self.get("pr-loops.json")
                row = doc["loops"][ONE]
                row["handoff"] = {"id": "prh-stuck", "from": LANE, "to": AUTHORED, "step": step,
                                  "at": "2026-01-01T00:00:00Z", "by": "operator", "why": "sweep", "tries": 0}
                if step == "moved":
                    row["lane"] = AUTHORED
                self.put("pr-loops.json", doc)
                self.lanes("return", ONE, env=self.as_route())
                self.assertNotIn("handoff", self.row())
                self.edit_lane(LANE, status="live")
                self.assertNotIn("OWNED", self.sweep())
                self.assertEqual(self.owner(), AUTHORED)

    def test_a_return_that_ended_stays_ended_when_the_name_is_used_again(self):
        self.returned()
        self.drop_lane()
        self.sweep()
        self.assertNotIn("returned", self.row())
        self.goal_lane()
        self.assertRegex(self.sweep(), r"(?m)^OWNED %s lane=%s " % (ONE, LANE))

    def test_sync_ends_the_return_of_a_pr_that_waits_on_nobody(self):
        """The sweep only asks about a PR that waits on us, so sync is what ends a quiet one's return."""
        self.returned()
        self.lanes("sync", env=self.as_route())
        self.assertIn("returned", self.row(), "the lane is still on the roster")
        self.drop_lane()
        self.lanes("sync", env=self.as_route())
        self.assertNotIn("returned", self.row())

    def test_off_ends_a_return(self):
        self.returned()
        doc = self.get("pr-loops.json")
        doc["loops"][ONE]["state"] = "done"
        self.put("pr-loops.json", doc)
        self.lanes("off", env=self.as_route())
        self.assertNotIn("returned", self.row())
        self.assertRegex(self.sweep(), r"(?m)^OWNED %s lane=%s " % (ONE, LANE))

    def test_status_says_a_return_is_in_force(self):
        self.returned()
        out = self.lanes("status", ONE, env=self.as_route()).stdout
        self.assertIn("returned to the shared lane", out)
        self.drop_lane()
        self.assertNotIn("returned", self.lanes("status", ONE, env=self.as_route()).stdout)

    # ---- the sweep's goal-file rule
    def test_a_lane_that_stops_before_the_flip_leaves_the_pr_where_it_was(self):
        self.on()
        self.start(ONE)
        self.goal_lane()
        for n in range(1, 10):  # die at each change in turn until the handoff is written and the flip is not
            self.assertTrue(self.kill_at(n, "dedicate", ONE, "--lane", LANE), "change %d" % n)
            if "handoff" in self.row():
                break
        self.assertEqual((self.row().get("handoff") or {}).get("step"), "begun")
        self.assertEqual(self.owner(), AUTHORED)
        self.edit_lane(LANE, status="parked")
        out = self.lanes("sync", env=self.as_route(), rc=None).stdout
        self.assertIn("REFUSED %s" % ONE, out)
        self.assertEqual(self.check_one_owner(ONE, AUTHORED, LANE), AUTHORED)
        self.assertNotIn("handoff", self.row())
        self.assertEqual(self.launched(), [AUTHORED])
        self.assertEqual(self.wakes(LANE), [])

    def test_the_sweep_takes_a_pr_from_a_lane_that_is_gone(self):
        self.on()
        self.start(ONE)
        roster = self.get("roster.json")
        del roster[AUTHORED]
        self.put("roster.json", roster)
        self.goal_lane()
        out = self.sweep()
        self.assertIn("OWNED %s lane=%s" % (ONE, LANE), out)
        self.assertNotIn("FAIL", out)
        self.assertEqual(self.owner(ONE), LANE)
        self.assertNotIn("handoff", self.row())

    def test_the_sweep_leaves_a_new_pr_to_the_goal_lane_that_names_it(self):
        self.on()
        self.goal_lane()
        out = self.sweep()
        self.assertRegex(out, r"(?m)^OWNED %s lane=%s as=author " % (ONE, LANE))
        self.assertEqual(self.launched(), [])
        self.assertFalse(self.registered(), "no row: the shared lane never gets it")
        # With no row the guard checks nobody (as for a PR the lane opened); the goal lane's edit passes.
        self.assertEqual(self.gh("pr", "edit", "1", "-R", "example/one", "--title", "x", lane=LANE), (0, 1))

    def test_the_sweep_moves_a_pr_from_the_shared_lane_to_the_goal_lane(self):
        """The reported case: the shared lane already holds it when the goal lane starts."""
        self.on()
        self.start(ONE)
        self.goal_lane(goal="Rework the draft PR", parent=URL)  # named by URL, in parent only
        out = self.sweep()
        self.assertRegex(out, r"(?m)^OWNED %s lane=%s " % (ONE, LANE))
        self.assertEqual(self.check_one_owner(ONE, AUTHORED, LANE), LANE)
        self.assertEqual(self.launched(), [AUTHORED])
        self.edit_ok(LANE, AUTHORED)
        out = self.sweep()  # again: nothing moves, nothing starts
        self.assertRegex(out, r"(?m)^OWNED %s lane=%s " % (ONE, LANE))
        self.assertEqual((self.owner(), self.launched(), len(self.wakes(LANE))), (LANE, [AUTHORED], 1))

    def test_a_parked_or_gone_goal_lane_hands_the_pr_back_without_a_reopen(self):
        for how in ("parked", "gone"):
            with self.subTest(how=how):
                self.setUp()
                self.on()
                self.start(ONE)
                self.goal_lane()
                self.name_lane()
                if how == "parked":
                    self.edit_lane(LANE, status="parked")
                else:
                    roster = self.get("roster.json")
                    del roster[LANE]
                    self.put("roster.json", roster)
                out = self.sweep()
                self.assertNotIn("OWNED", out)
                self.assertEqual(self.owner(), AUTHORED)
                self.assertNotIn("handoff", self.row())
                log = [json.loads(x)["args"] for x in self.lines("fake.log")]
                self.assertFalse([a for a in log if LANE in a], "the goal lane was not reopened: %s" % log)

    def test_controls_no_goal_owner(self):
        cases = {
            "bare number": dict(goal="Rework #1 in the one repo"),
            "other PR": dict(goal="Rework %s" % TWO),
            "loop goal": dict(prLoop={"key": ONE}),
            "parked": dict(status="parked"),
        }
        for label, kw in cases.items():
            with self.subTest(label):
                self.setUp()
                self.on()
                self.goal_lane(**kw)
                out = self.sweep()
                self.assertNotIn("OWNED", out)
                self.assertEqual(self.owner(), AUTHORED)
        with self.subTest("two lanes name it"):
            self.setUp()
            self.on()
            self.goal_lane()
            self.goal_lane("rework-two")
            self.assertNotIn("OWNED", self.sweep())
            self.assertEqual(self.owner(), AUTHORED)

    def test_off_the_sweep_still_leaves_the_pr_to_the_goal_lane(self):
        self.goal_lane()
        out = self.sweep()
        self.assertRegex(out, r"(?m)^OWNED %s lane=%s " % (ONE, LANE))
        self.assertEqual(self.launched(), [])
        self.assertFalse(self.registered())


if __name__ == "__main__":
    unittest.main()
