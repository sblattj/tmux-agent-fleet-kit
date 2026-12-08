#!/usr/bin/env python3
"""A PR grant across a handoff between PR lanes (issue #496), with the real commands and a stand-in for GitHub."""
from contextlib import closing, contextmanager
from pathlib import Path
import fcntl
import sqlite3
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pr_grant as grants  # noqa: E402
from pr_lanes_box import AUTHORED, Box, ROOT  # noqa: E402

PR, HEAD = grants.PR, grants.HEAD
COMMENTS = "%s/issues/12/comments" % grants.REPO


class GrantAcrossLanes(Box, unittest.TestCase):
    set_pr = grants.GrantCLI.set_pr
    bound_pick = grants.GrantCLI.bound_pick
    answer = grants.GrantCLI.answer
    configure = grants.GrantCLI.configure
    cli = grants.GrantCLI.cli
    grant = grants.GrantCLI.grant
    mutations = grants.GrantCLI.mutations

    def setUp(self):
        grants.GrantCLI.setUp(self)
        fake = self.env
        Box.setUp(self)
        self.assertEqual(grants.FAKE.count("monotonic() + 4"), 1)
        (self.bin / "gh").write_text(grants.FAKE.replace("monotonic() + 4", "monotonic() + 15"))  # a handoff fits in the hold
        self.env.update({k: fake[k] for k in ("GH_HOST", "FIXTURE", "REQUESTS", "READY", "RELEASE")})
        self.put("watch.json", {"prSweep": {"repos": ["example-lab/fixture"]}})
        self.responses["POST " + COMMENTS] = {"id": 41}
        self.responses["GET %s?per_page=100" % COMMENTS] = [[]]
        self.on()
        self.start(PR)
        self.failing(PR)

    def post(self, lane, request="r1", **kw):
        return self.cli("run", PR, "comment", "--body-file", str(self.body), "--request-id", request,
                        env=dict(FLEET_NAME=lane, FLEET_ROLE="worker"), **kw)

    @contextmanager
    def holding(self, endpoint, lane, request="r1"):
        """The lane's post, stopped at one GitHub request."""
        self.configure(hold=endpoint)
        p = self.spawn("pr-grant", "run", PR, "comment", "--body-file", self.body, "--request-id", request,
                       env=self.as_lane(lane))
        try:
            self.wait_for(self.ready, 5)
            yield p
        finally:
            self.release.touch()

    def test_a_handoff_keeps_the_grant_and_moves_the_right_to_use_it(self):
        self.grant()
        self.post(AUTHORED, "r1")
        before = self.cli("status", PR)
        self.dedicate(PR)
        own = self.owner(PR)
        self.assertEqual(self.cli("status", PR), before)
        self.post(AUTHORED, "r2", error="belongs to " + own)
        self.assertEqual(len(self.mutations()), 1)
        self.post(own, "r3")
        self.assertEqual([(r["call"], r["outcome"]) for r in self.cli("log", PR)], [("Q1", "succeeded")] * 2)
        self.assertIn(HEAD, self.lanes("brief", lane=own).stdout)

    def test_a_handoff_creates_no_grant(self):
        self.dedicate(PR)
        self.post(self.owner(PR), error="no active")
        self.assertEqual(self.mutations(), [])

    def test_off_every_lane_may_use_the_grant_as_before(self):
        cfg = self.get("watch.json")
        del cfg["prSweep"]["lanes"]
        self.put("watch.json", cfg)
        self.grant()
        self.post("some-lane")
        self.assertEqual(len(self.mutations()), 1)

    def test_a_watch_json_that_cannot_be_parsed(self):
        self.grant()
        (self.state / "watch.json").write_text("{ not json")
        self.post("some-lane", "r1", error="belongs to " + AUTHORED)  # the registry shows the feature was used
        self.assertEqual(self.mutations(), [])
        doc = self.get("pr-loops.json")
        del doc["lanesUsed"]
        self.put("pr-loops.json", doc)
        self.post("some-lane", "r2")  # a box that never used it posts as before
        self.assertEqual(len(self.mutations()), 1)

    def test_a_box_without_watch_json_or_registry_posts_as_before(self):
        self.grant()
        (self.state / "watch.json").unlink()
        (self.state / "pr-loops.json").unlink()
        self.post("some-lane")
        self.assertEqual(len(self.mutations()), 1)
        self.assertFalse((self.state / "pr-loops.json").exists())

    def test_a_malformed_setting_keeps_the_owner_check(self):
        self.grant()
        self.put("watch.json", {"prSweep": {"repos": ["example-lab/fixture"], "lanes": {"state": "maybe"}}})
        self.post("some-lane", "r1", error="belongs to " + AUTHORED)
        self.assertEqual(self.mutations(), [])
        self.post(AUTHORED, "r2")
        self.assertEqual(len(self.mutations()), 1)

    def test_an_unreadable_registry_stops_a_lane_before_it_posts(self):
        self.grant()
        (self.state / "pr-loops.json").write_text("{ broken")
        self.post(AUTHORED, error="can't be read")
        self.assertEqual(self.mutations(), [])

    def test_a_flip_after_the_old_owners_checks_stops_its_write(self):
        self.grant()
        with self.holding(self.events_path, AUTHORED) as p:
            self.dedicate(PR)
            own = self.owner(PR)
            self.assertNotEqual(own, AUTHORED)
        _out, err = p.communicate(timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("belongs to " + own, err)
        self.assertEqual(self.mutations(), [])
        self.post(own)
        self.assertEqual(len(self.mutations()), 1)

    def test_no_flip_while_a_write_is_being_sent(self):
        self.grant()
        with self.holding(COMMENTS, AUTHORED) as p:
            self.assertIn("is being sent", self.dedicate(PR, rc=75).stderr)
            self.assertEqual(self.owner(PR), AUTHORED)
        _out, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.dedicate(PR)
        self.assertNotEqual(self.owner(PR), AUTHORED)
        self.assertEqual(len(self.mutations()), 1)

    def test_a_write_killed_before_its_result_is_settled_by_the_new_owner_and_not_sent_twice(self):
        self.grant()
        with self.holding(COMMENTS, AUTHORED) as p:
            p.kill()  # bin/fleet execs the grant, so this is the grant itself
            p.wait(timeout=5)
        posted, = [r[2]["body"] for r in self.mutations()]
        self.dedicate(PR, rc=75)  # it may still be on its way
        with closing(sqlite3.connect(str(self.state / "pr-grants.sqlite3"))) as db, db:
            db.execute("UPDATE actions SET at = '2026-01-01T00:00:00+00:00' WHERE outcome = 'started'")
        self.lanes("sync", env=self.as_route())
        own = self.owner(PR)
        self.assertNotEqual(own, AUTHORED)
        self.assertIn("r1", self.lanes("brief", lane=own).stdout)
        self.post(own, error="no matching GitHub confirmation")  # control: GitHub does not show it yet
        self.responses["GET %s?per_page=100" % COMMENTS] = [[{"id": 41, "user": grants.POSTER, "body": posted}]]
        self.assertEqual(self.post(own)["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)

    def test_stop_during_a_handoff_ends_the_grant_for_both_lanes(self):
        self.grant()
        (self.state / "launch-wait").touch()
        p = self.spawn("pr-lanes", "dedicate", PR, "--why", "fix", env=self.as_lane(AUTHORED))
        self.wait_for(self.state / "launch-ready")
        self.assertEqual(self.cli("stop", PR)["state"], "stopped")
        self.post(AUTHORED, error="no active PR grant")
        (self.state / "launch-wait").unlink()
        p.communicate(timeout=30)
        own = self.owner(PR)
        self.assertNotEqual(own, AUTHORED)
        self.post(own, error="no active PR grant")
        self.assertEqual(self.cli("status", PR)["state"], "stopped")
        self.assertEqual(self.mutations(), [])

    def test_stop_is_not_held_up_by_a_post_that_waits_for_the_registry(self):
        self.grant()
        with open(self.state / "pr-loops.json.lock", "a+") as lock, self.holding(self.events_path, AUTHORED) as p:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.release.touch()
            path, end = self.state / "pr-grant-authority.sqlite3", time.monotonic() + 10
            while True:  # until the post holds the authority and waits for the registry
                with closing(sqlite3.connect(str(path), timeout=0, isolation_level=None)) as db:
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        break
                self.assertLess(time.monotonic(), end, "the post never took the authority")
                time.sleep(0.01)
            self.assertEqual(self.cli("stop", PR)["state"], "stopped")
            _out, err = p.communicate(timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("registry is busy", err)
        self.post(AUTHORED, "r2", error="no active PR grant")
        self.assertEqual(self.mutations(), [])

    def test_a_grant_call_open_across_the_handoff_still_imports(self):
        question = "Authorize standing PR actions for %s until stopped or closed?" % PR
        self.decision("Q1", AUTHORED, PR, question=question, options=[{"letter": "a", "text": grants.YES}])
        self.dedicate(PR)
        own = self.owner(PR)
        self.assertIn("call Q1 open", self.lanes("brief", lane=own).stdout)
        self.post(own, error="no active")
        (self.state / "decisions.jsonl").unlink()
        self.answer(**{"from": AUTHORED})
        self.assertEqual(self.cli("grant", PR, "--call", "Q1", env=dict(FLEET_NAME=own, FLEET_ROLE="worker"))["state"],
                         "active")
        self.post(own)
        self.assertEqual(len(self.mutations()), 1)

    def test_the_grants_own_gh_calls_pass_the_shim_for_the_owner(self):
        self.grant()
        self.env["PATH"] = "%s:%s" % (ROOT / "lib" / "pr-shim", self.env["PATH"])
        self.post(AUTHORED)
        self.assertEqual(len(self.mutations()), 1)

    def test_a_lane_that_lost_another_pr_in_the_repo_can_still_use_its_grant(self):
        self.grant()
        other = PR.replace("#12", "#13")
        self.start(other)
        self.failing(other)
        self.dedicate(other)
        self.assertEqual((self.owner(PR), self.owner(other) != AUTHORED), (AUTHORED, True))
        self.env["PATH"] = "%s:%s" % (ROOT / "lib" / "pr-shim", self.env["PATH"])
        ref, merge = "%s/git/refs/heads/%s" % (grants.REPO, grants.BASE), self.pr_path + "/merge"
        self.responses["GET " + self.rules_path] = [[]]
        self.responses["GET " + grants.REPO] = {"fork": False}
        self.responses["GET " + self.branch_path]["protected"] = False
        self.responses["PATCH " + ref] = {"ref": "refs/heads/" + grants.BASE, "object": {"sha": HEAD}}
        self.responses["PUT " + merge] = {"merged": True, "sha": grants.NEXT}
        lane = dict(FLEET_NAME=AUTHORED, FLEET_ROLE="worker")
        self.configure()
        p = subprocess.run(["gh", "api", "-X", "PATCH", ref, "-f", "sha=" + HEAD], env=self.as_lane(AUTHORED),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, self.mutations()), (3, []), "control: the same write without the grant")
        self.post(AUTHORED)
        self.cli("run", PR, "push-base", env=lane)
        self.cli("run", PR, "merge", "--method", "squash", env=lane)
        self.assertEqual([m[:2] for m in self.mutations()], [["POST", COMMENTS], ["PATCH", ref], ["PUT", merge]])


if __name__ == "__main__":
    unittest.main()
