"""Tests for issue #350: an author pr-loop counts only REQUIRED red checks as build-failing, and `fleet pr-loop
check-ack` records a red check the human chose to leave red. Every positive check has a control that must differ.
Run: python3 -m unittest test.test_pr_loop_checks
"""
import copy
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fleet_pr_hosts as H  # noqa: E402
import fleet_pr_loop as P  # noqa: E402
from test_pr_loop import HEAD, ME, OLD, StateCase, base_snap, codes  # noqa: E402

KEY = "acme/widget#12"


def author_snap(checks=None, build="failing"):
    """The origin case: our PR, blocked only on review (pending), every thread's last word ours, no open task."""
    s = base_snap()
    s["pr"].update(author=ME, reviewers=["dev-example"], build=build, reviewState="pending")
    if checks is not None:
        s["pr"]["checks"] = checks
    return s


def chk(name, state, required):
    return {"name": name, "state": state, "required": required}


ORIGIN = [chk("audit", "failing", False), chk("test", "passing", True), chk("lint", "passing", True)]


class TestRequiredChecks(unittest.TestCase):
    def test_origin_case_optional_red_is_a_note_and_waits_on_them(self):
        ev = P.evaluate(author_snap(ORIGIN))
        self.assertEqual(ev["as"], "author")
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("check-optional", codes(ev))
        self.assertNotIn("build-failing", codes(ev))

    def test_control_required_red_still_fails_the_build(self):
        ev = P.evaluate(author_snap([chk("audit", "failing", False), chk("test", "failing", True)]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("build-failing", codes(ev))
        self.assertIn("test (required)", ev["reasons"][codes(ev).index("build-failing")]["text"])
        self.assertTrue(ev["next"].startswith("fix the failing build"), ev["next"])

    def test_no_required_check_at_all_keeps_every_red_failing(self):
        # a repo with no branch protection: GitHub says isRequired false everywhere; red CI still fails the build
        ev = P.evaluate(author_snap([chk("audit", "failing", False), chk("test", "passing", False)]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("no check is required", ev["reasons"][codes(ev).index("build-failing")]["text"])

    def test_unknown_required_fails_closed(self):
        ev = P.evaluate(author_snap([chk("audit", "failing", None), chk("test", "passing", True)]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        ev = P.evaluate(author_snap([{"name": "audit", "state": "failing"}, chk("test", "passing", True)]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)

    def test_failing_rollup_with_no_red_listed_check_fails_closed(self):
        ev = P.evaluate(author_snap([chk("test", "passing", True)], build="failing"))
        self.assertIn("build-failing", codes(ev))
        ev = P.evaluate(author_snap([chk("test", "passing", True)], build="passing"))  # control
        self.assertEqual(ev["state"], "waiting-on-them", ev)

    def test_a_green_aggregate_is_never_made_red_by_the_list(self):
        ev = P.evaluate(author_snap([chk("validate", "failing", True)], build="passing"))
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertNotIn("build-failing", codes(ev))
        ev = P.evaluate(author_snap([chk("validate", "failing", True)], build="failing"))  # control
        self.assertIn("build-failing", codes(ev))

    def test_no_checks_list_is_the_old_aggregate(self):
        self.assertIn("build-failing", codes(P.evaluate(author_snap(None, build="failing"))))
        self.assertEqual(P.evaluate(author_snap(None, build="passing"))["state"], "waiting-on-them")

    def test_pending_required_check_is_not_failing(self):
        ev = P.evaluate(author_snap([chk("test", "pending", True)], build="unknown"))
        self.assertEqual(ev["state"], "waiting-on-them", ev)

    def test_reviewer_ignores_checks(self):
        s = base_snap()
        s["pr"]["checks"] = [chk("test", "failing", True)]
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-them")


class TestCheckAcks(unittest.TestCase):
    def test_acked_required_red_at_head_is_a_note(self):
        s = author_snap([chk("test", "failing", True)])
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-us")  # control
        s["ackedChecks"] = {"test": {"sha": HEAD, "call": "Q9"}}
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("check-acked", codes(ev))
        self.assertIn("waived by human (Q9)", ev["reasons"][codes(ev).index("check-acked")]["text"])

    def test_ack_at_an_old_head_raises_it_again(self):
        s = author_snap([chk("test", "failing", True)])
        s["ackedChecks"] = {"test": OLD}
        self.assertIn("build-failing", codes(P.evaluate(s)))

    def test_ack_of_one_check_leaves_another_red_required_failing(self):
        s = author_snap([chk("test", "failing", True), chk("e2e", "failing", True)])
        s["ackedChecks"] = {"test": HEAD}
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("e2e (required)", ev["reasons"][codes(ev).index("build-failing")]["text"])

    def test_aggregate_build_can_be_acked_with_no_checks_list(self):
        s = author_snap(None, build="failing")
        s["ackedChecks"] = {"build": HEAD}
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-them")

    def test_with_acks_merges_check_acks_even_when_the_snapshot_carries_thread_acks(self):
        loops = {KEY: {"acked": {"T9": "c1"}, "ackedChecks": {"test": HEAD}}}
        s = author_snap([chk("test", "failing", True)])
        s["acked"] = {}
        out = P.with_acks(s, loops)
        self.assertEqual(out["acked"], {})  # the snapshot's own wins
        self.assertEqual(out["ackedChecks"], {"test": HEAD})


class TestGithubChecks(unittest.TestCase):
    def roll(self, nodes, total=None):
        return {"state": "FAILURE", "contexts": {"totalCount": len(nodes) if total is None else total, "nodes": nodes}}

    def test_maps_runs_and_statuses(self):
        out = P.github_checks(self.roll([
            {"__typename": "CheckRun", "name": "audit", "status": "COMPLETED", "conclusion": "FAILURE",
             "isRequired": False},
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS",
             "isRequired": True},
            {"__typename": "CheckRun", "name": "e2e", "status": "IN_PROGRESS", "conclusion": None, "isRequired": True},
            {"__typename": "StatusContext", "context": "ci/legacy", "state": "ERROR", "isRequired": True},
            {"__typename": "CheckRun", "name": "skip", "status": "COMPLETED", "conclusion": "SKIPPED",
             "isRequired": False}]))
        self.assertEqual(out, [chk("audit", "failing", False), chk("ci/legacy", "failing", True),
                               chk("e2e", "pending", True), chk("skip", "passing", False),
                               chk("test", "passing", True)])

    def test_same_name_twice_with_no_times_keeps_the_worst_and_any_required(self):
        out = P.github_checks(self.roll([
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS",
             "isRequired": False},
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE",
             "isRequired": True}]))
        self.assertEqual(out, [chk("test", "failing", True)])

    def test_a_cancelled_run_superseded_by_a_passing_one_is_passing(self):
        # seen live: a re-run's cancelled first run stays in the contexts next to the run that passed
        cancelled = {"__typename": "CheckRun", "name": "validate", "status": "COMPLETED", "conclusion": "CANCELLED",
                     "startedAt": "2026-11-22T18:36:44Z", "completedAt": "2026-11-22T18:36:45Z", "isRequired": False}
        passed = {"__typename": "CheckRun", "name": "validate", "status": "COMPLETED", "conclusion": "SUCCESS",
                  "startedAt": "2026-11-22T18:36:48Z", "completedAt": "2026-11-22T18:37:13Z", "isRequired": False}
        self.assertEqual(P.github_checks(self.roll([cancelled, passed])), [chk("validate", "passing", False)])
        self.assertEqual(P.github_checks(self.roll([passed, cancelled])), [chk("validate", "passing", False)])
        # control: the latest run red stays red
        self.assertEqual(P.github_checks(self.roll([dict(passed, completedAt="2026-11-22T18:30:00Z"), cancelled])),
                         [chk("validate", "failing", False)])

    def test_truncated_or_null_required_is_unknown(self):
        node = {"__typename": "CheckRun", "name": "audit", "status": "COMPLETED", "conclusion": "FAILURE",
                "isRequired": False}
        self.assertEqual(P.github_checks(self.roll([node], total=150))[0]["required"], None)
        self.assertEqual(P.github_checks(self.roll([dict(node, isRequired=None)]))[0]["required"], None)
        self.assertEqual(P.github_checks(self.roll([node]))[0]["required"], False)  # control

    def test_no_contexts_is_empty(self):
        self.assertEqual(P.github_checks({"state": "SUCCESS"}), [])
        self.assertEqual(P.github_checks(None), [])

    def test_query_asks_for_required_per_pr(self):
        self.assertIn("isRequired(pullRequestNumber:$n)", P.GQL)

    def test_queries_keep_the_plain_rollup_state_apart_from_contexts(self):
        # GitHub answers statusCheckRollup.state FAILURE for a cancelled-then-passed check when the same selection
        # asks for contexts, SUCCESS otherwise: the aggregate must come from a selection without them
        for q in (P.GQL, H._PR_NODE):
            self.assertIn("statusCheckRollup{state}", q)
            self.assertIn("checks:statusCheckRollup{contexts", q)


class TestFingerprints(unittest.TestCase):
    def test_loop_fingerprint_tracks_which_check_is_red(self):
        a = author_snap(ORIGIN)
        b = copy.deepcopy(a)
        b["pr"]["checks"][1]["state"] = "failing"  # a required check goes red; build already failing
        self.assertNotEqual(P.fingerprint(a), P.fingerprint(b))
        self.assertEqual(P.fingerprint(a), P.fingerprint(copy.deepcopy(a)))

    def test_sweep_fingerprint_tracks_which_check_is_red(self):
        def node(test_conclusion):
            return {"updatedAt": "t", "headRefOid": HEAD, "reviewThreads": {"nodes": []}, "commits": {"nodes": [
                {"commit": {"statusCheckRollup": {"state": "FAILURE"}, "checks": {"contexts": {"nodes": [
                    {"name": "audit", "status": "COMPLETED", "conclusion": "FAILURE"},
                    {"name": "test", "status": "COMPLETED", "conclusion": test_conclusion}]}}}}]}}
        self.assertNotEqual(H._pr_fingerprint(node("SUCCESS"), [ME]), H._pr_fingerprint(node("FAILURE"), [ME]))
        self.assertEqual(H._pr_fingerprint(node("SUCCESS"), [ME]), H._pr_fingerprint(node("SUCCESS"), [ME]))

    def test_sweep_fingerprint_without_contexts_is_unchanged(self):
        n = {"updatedAt": "t", "headRefOid": HEAD, "reviewThreads": {"nodes": []},
             "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
        import hashlib
        raw = "|".join(["t", HEAD, "SUCCESS", "", ME])
        self.assertEqual(H._pr_fingerprint(n, [ME]), hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16])


class TestCheckAckCli(StateCase):
    def write(self, snap):
        path = os.path.join(self.state, "SNAP.json")
        with open(path, "w") as f:
            json.dump(snap, f)
        return path

    def test_check_ack_records_and_updates_the_registry(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "prl-widget-12", "state": "waiting-on-us", "next": "x"})
        path = self.write(author_snap([chk("test", "failing", True)]))
        r = self.fleet("update", KEY, path, FLEET_ROLE="worker")
        self.assertIn("state=waiting-on-us", r.stdout, r.stderr)  # control
        r = self.fleet("check-ack", KEY, path, "test", "--call", "Q9", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK acked %s check test (failing) at %s, waived by human (Q9)" % (KEY, HEAD[:12]), r.stdout)
        self.assertIn("state=waiting-on-them", r.stdout)
        e = P.load_registry()["loops"][KEY]
        self.assertEqual(e["ackedChecks"], {"test": {"sha": HEAD, "call": "Q9"}})
        self.assertEqual(e["state"], "waiting-on-them")
        r = self.fleet("eval", path)
        self.assertIn("check-acked", r.stdout)
        # a new head: the ack no longer holds
        s = author_snap([chk("test", "failing", True)])
        s["pr"]["headSha"] = OLD
        r = self.fleet("update", KEY, self.write(s), FLEET_ROLE="worker")
        self.assertIn("state=waiting-on-us", r.stdout, r.stderr)

    def test_check_ack_of_an_unknown_check_fails(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "prl-widget-12", "state": "waiting-on-us", "next": "x"})
        r = self.fleet("check-ack", KEY, self.write(author_snap(ORIGIN)), "nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no check 'nope'", r.stderr)
        self.assertIn("audit", r.stderr)

    def test_check_ack_without_a_loop_fails(self):
        r = self.fleet("check-ack", KEY, self.write(author_snap(ORIGIN)), "audit")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no pr-loop", r.stderr)

    def test_author_lane_goal_names_check_ack(self):
        self.assertIn("fleet pr-loop check-ack", json.dumps(P.goal_doc(KEY, "author", "prl-widget-12")))
        self.assertNotIn("check-ack", json.dumps(P.goal_doc(KEY, "reviewer", "prl-widget-12")))


if __name__ == "__main__":
    unittest.main()
