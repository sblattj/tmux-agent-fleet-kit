"""Tests for issue #355: WATCH babysits the human's PRs in its own desk (prSweep.watchBabysits, default on); a lane
only for heavy work (a failing required check or a needs-work review on our own PR) and for PRs a worker lane already
holds; `fleet pr-loop babysit` and `fleet pr-loop migrate`. Every positive check has a control. Temp FLEET_STATE.
The flag-off path is test/test_pr_sweep.py and test/test_pr_sweep_ratelimit.py, which pin watchBabysits false.
Run: python3 test/test_watch_babysits.py
"""
import copy
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_pr_loop as T  # noqa: E402
import test_pr_sweep as S  # noqa: E402

P = T.P
import fleet_watch_contract as C  # noqa: E402
import fleet_night as N  # noqa: E402

KEY = "acme/widget#12"


def cheap_snap():
    return T.base_snap(myStamp=None)  # a review request with no stamp from us: waits on us, no code work


def heavy_snap():
    s = T.base_snap()
    s["pr"].update(author=T.ME, reviewers=["dev-example"], build="failing")
    return s


class BabysitCase(T.StateCase):
    def write(self, rel, obj, jsonl=False):
        p = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            if jsonl:
                f.write("".join(json.dumps(o) + "\n" for o in obj))
            else:
                json.dump(obj, f)
        return p

    def roster(self, **lanes):
        self.write("roster.json", {n: {"name": n, "cli": "claude", "role": "worker", "status": st}
                                   for n, st in lanes.items()})

    def decisions(self, **rows):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for i, st in rows.items():
                f.write(json.dumps({"id": i, "from": "WATCH", "question": "q", "status": st}) + "\n")

    def babysit(self, *snaps, role="watch"):
        p = self.write("sweep.jsonl", list(snaps), jsonl=True)
        return self.fleet("babysit", p, FLEET_ROLE=role), p

    def loop(self):
        return P.load_registry()["loops"].get(KEY)


class TestBabysitVerb(BabysitCase):
    def test_cheap_pr_is_work_and_claimed_by_watch(self):
        r, _ = self.babysit(cheap_snap())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"(?m)^WORK acme/widget#12 as=reviewer next=")
        self.assertEqual(self.loop()["lane"], "WATCH")
        self.assertEqual(self.loop()["state"], "waiting-on-us")

    def test_control_quiet_pr_is_not_claimed(self):
        r, _ = self.babysit(T.base_snap())
        self.assertRegex(r.stdout, r"(?m)^QUIET acme/widget#12 as=reviewer state=waiting-on-them")
        self.assertIsNone(self.loop())

    def test_heavy_pr_is_left_for_a_lane(self):
        r, _ = self.babysit(heavy_snap())
        self.assertRegex(r.stdout, r"(?m)^HEAVY acme/widget#12 as=author ")
        self.assertIsNone(self.loop())

    def test_pr_a_worker_lane_holds_stays_with_it(self):
        P.put_loop({"key": KEY, "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us"})
        self.roster(**{"prl-widget-12": "parked"})
        r, _ = self.babysit(cheap_snap())
        self.assertRegex(r.stdout, r"(?m)^LANE acme/widget#12 lane=prl-widget-12 ")
        self.assertEqual(self.loop()["lane"], "prl-widget-12")

    def test_control_gone_lane_does_not_hold_it(self):
        P.put_loop({"key": KEY, "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us"})
        r, _ = self.babysit(cheap_snap())  # no roster row: the lane is gone
        self.assertRegex(r.stdout, r"(?m)^WORK acme/widget#12 ")
        self.assertEqual((self.loop()["lane"], self.loop()["prevLane"]), ("WATCH", "prl-widget-12"))

    def test_unchanged_with_open_call_is_skip_and_answer_or_change_is_work(self):
        r, p = self.babysit(cheap_snap())
        self.assertRegex(r.stdout, r"(?m)^WORK ")
        u = self.fleet("update", KEY, p, "--call", "Q7", FLEET_ROLE="watch")
        self.assertEqual(u.returncode, 0, u.stderr)
        self.assertEqual(self.loop()["calls"], ["Q7"])
        self.decisions(Q7="open")
        r, _ = self.babysit(cheap_snap())
        self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#12 idle as=reviewer waiting=Q7 ")
        moved = cheap_snap()
        moved["pr"]["headSha"] = T.OLD
        r, _ = self.babysit(moved)
        self.assertRegex(r.stdout, r"(?m)^WORK acme/widget#12 ")
        # back to the seen snapshot, but the call is answered: work again, and the answered call is dropped
        self.fleet("update", KEY, p, FLEET_ROLE="watch")
        self.decisions(Q7="answered")
        r, _ = self.babysit(cheap_snap())
        self.assertRegex(r.stdout, r"(?m)^WORK acme/widget#12 ")
        self.assertEqual(self.loop()["calls"], [])

    def test_a_call_recorded_after_the_store_was_read_is_kept(self):
        _, p = self.babysit(cheap_snap())
        self.fleet("update", KEY, p, "--call", "Q7", FLEET_ROLE="watch")
        self.decisions(Q7="answered")
        real = P.call_rows

        def read_then_update():
            rows = real()
            self.assertEqual(self.fleet("update", KEY, p, "--call", "Q9", FLEET_ROLE="watch").returncode, 0)
            return rows
        with mock.patch.object(P, "call_rows", read_then_update):
            P.babysit([cheap_snap()])
        self.assertEqual(self.loop()["calls"], ["Q9"])  # Q7 was listed before the read and is answered

    def test_an_open_call_with_a_field_of_the_wrong_type_still_counts(self):
        _, p = self.babysit(cheap_snap())
        self.fleet("update", KEY, p, "--call", "Q7", FLEET_ROLE="watch")
        for field in ("answer", "aliases"):
            self.write("decisions.jsonl", [{"id": "Q7", "from": "WATCH", "question": "q", "status": "open", field: 7}],
                       jsonl=True)
            r, _ = self.babysit(cheap_snap())
            self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#12 idle as=reviewer waiting=Q7 ", r.stderr)

    def test_only_watch_or_the_human_runs_it(self):
        r, _ = self.babysit(cheap_snap(), role="route")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("can't pr-loop babysit", r.stderr)
        self.assertIsNone(self.loop())
        r, _ = self.babysit(cheap_snap(), role="")
        self.assertEqual(r.returncode, 0, r.stderr)


class TestHandOffAndGuards(BabysitCase):
    def test_start_gives_a_watch_held_loop_a_new_lane(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "WATCH", "state": "waiting-on-us"})
        self.roster(WATCH="live")
        out = []
        self.assertEqual(P.start(KEY, "author", "claude", dry_run=True, out=out.append), ("DRY", "prl-widget-12"))

    def test_control_start_keeps_a_live_worker_lane(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "prl-widget-12", "state": "waiting-on-us"})
        self.roster(**{"prl-widget-12": "live"})
        self.assertEqual(P.start(KEY, "author", "claude", dry_run=True, out=lambda *_: None),
                         ("LIVE", "prl-widget-12"))

    def test_watch_holding_loops_never_guards_a_park(self):
        P.put_loop({"key": KEY, "as": "reviewer", "lane": "WATCH", "state": "waiting-on-us"})
        self.assertIsNone(P.lane_waiting("WATCH"))
        P.put_loop({"key": "acme/widget#13", "as": "reviewer", "lane": "prl-widget-13", "state": "waiting-on-us"})
        self.assertEqual(P.lane_waiting("prl-widget-13"), "acme/widget#13")  # control

    def test_night_mode_never_counts_watch_as_a_loop_lane(self):
        P.put_loop({"key": KEY, "as": "reviewer", "lane": "WATCH", "state": "waiting-on-us"})
        P.put_loop({"key": "acme/widget#13", "as": "reviewer", "lane": "prl-widget-13", "state": "waiting-on-us"})
        self.assertEqual(N._loop_lanes(), {"prl-widget-13": ["acme/widget#13"]})

    def test_split_pending(self):
        cheap = P.evaluate(cheap_snap())
        heavy = P.evaluate(heavy_snap())
        nw = T.base_snap()
        nw["pr"].update(author=T.ME, reviewers=["dev-example"], reviewState="changes-requested", key="acme/widget#14")
        needs = P.evaluate(nw)
        self.assertEqual(P.split_pending([cheap, heavy, needs], loops={}), ([cheap], [heavy, needs]))


class TestBabysitAllowlist(BabysitCase):
    """#354 holds for WATCH's own pass too: a PR off prSweep.repos is never claimed."""

    def test_off_list_pr_is_skipped_and_not_claimed(self):
        snap = cheap_snap()
        snap["pr"]["key"] = "acme/elsewhere#12"
        res = P.babysit([snap])
        self.assertEqual([(v, k) for v, k, _, _ in res], [("SKIP", "acme/elsewhere#12")])
        self.assertIn("off-list", res[0][2])
        self.assertNotIn("acme/elsewhere#12", P.load_registry()["loops"])

    def test_empty_list_skips_everything(self):
        res = P.babysit([cheap_snap()], cfg={"hosts": [{"kind": "github"}], "repos": []})
        self.assertEqual(res[0][0], "SKIP")
        self.assertNotIn(KEY, P.load_registry()["loops"])

    def test_control_listed_pr_is_worked(self):
        self.assertEqual(P.babysit([cheap_snap()])[0][0], "WORK")

    def test_watch_check_warns_on_a_missing_list(self):
        self.write("watch.json", {"prSweep": {"hosts": [{"kind": "github"}]}})
        env = dict(os.environ, FLEET_STATE=self.state)
        r = subprocess.run([os.path.join(T.ROOT, "bin", "fleet"), "watch", "check"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertRegex(r.stdout, r"(?m)^WARN prSweep\.repos is missing or empty")


class TestSweepHandsHeavyToALane(BabysitCase):
    """ROUTE's real path: `fleet pr-loop sweep <-lanes file>` on a PR WATCH holds that turned heavy starts a lane."""
    FAKE = os.path.join(T.ROOT, "test", "fixtures", "pr-loop", "fakefleet")

    def sweep(self, snap):
        p = self.write("lanes.jsonl", [snap], jsonl=True)
        return self.fleet("sweep", p, FLEET_BIN=self.FAKE)

    def test_watch_held_heavy_pr_gets_a_new_lane(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "WATCH", "state": "waiting-on-us", "calls": ["Q7"]})
        self.roster(WATCH="live")
        r = self.sweep(heavy_snap())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^START acme/widget#12 lane=prl-widget-12 ")
        self.assertNotRegex(r.stdout, r"(?m)^(WAKE|LIVE) ")
        self.assertEqual(self.loop()["lane"], "prl-widget-12")

    def test_control_worker_held_pr_is_woken_not_restarted(self):
        P.put_loop({"key": KEY, "as": "author", "lane": "prl-widget-12", "state": "waiting-on-us"})
        self.roster(**{"prl-widget-12": "parked"})
        r = self.sweep(heavy_snap())
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertNotRegex(r.stdout, r"(?m)^START ")


class TestMigrate(BabysitCase):
    def setUp(self):
        super().setUp()
        goal = self.write("pr-loops/prl-widget-13.goal.json", {"openCalls": [{"id": "Q13", "status": "open"}]})
        P.put_loop({"key": KEY, "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "seenFingerprint": "abc"})
        P.put_loop({"key": "acme/widget#13", "as": "reviewer", "lane": "prl-widget-13", "state": "waiting-on-us",
                    "goal": goal})
        P.put_loop({"key": "acme/widget#14", "as": "author", "lane": "prl-widget-14", "state": "waiting-on-us"})
        P.put_loop({"key": "acme/widget#15", "as": "author", "lane": "prl-widget-15", "state": "done"})
        self.roster(**{"prl-widget-12": "parked", "prl-widget-13": "parked", "prl-widget-14": "live",
                       "prl-widget-15": "parked"})
        self.decisions(Q13="open")

    def test_dry_run_plans_and_changes_nothing(self):
        before = P.load_registry()
        r = self.fleet("migrate", FLEET_ROLE="watch")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"(?m)^MOVE acme/widget#12 lane=prl-widget-12 \(parked\) -> WATCH$")
        self.assertRegex(r.stdout, r"(?m)^KEEP acme/widget#13 lane=prl-widget-13 open-calls=Q13$")
        self.assertRegex(r.stdout, r"(?m)^KEEP acme/widget#14 lane=prl-widget-14 live ")
        self.assertRegex(r.stdout, r"(?m)^RETIRE prl-widget-12 ")
        self.assertNotIn("widget#15", r.stdout)  # a done loop is left alone
        self.assertNotIn("RETIRE prl-widget-13", r.stdout)
        self.assertIn("dry run", r.stdout)
        self.assertEqual(P.load_registry(), before)

    def test_apply_moves_only_the_free_loops(self):
        r = self.fleet("migrate", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        loops = P.load_registry()["loops"]
        self.assertEqual((loops[KEY]["lane"], loops[KEY]["prevLane"]), ("WATCH", "prl-widget-12"))
        self.assertNotIn("seenFingerprint", loops[KEY])
        self.assertEqual(loops["acme/widget#13"]["lane"], "prl-widget-13")
        self.assertEqual(loops["acme/widget#14"]["lane"], "prl-widget-14")
        # once the open call is answered it moves on the next run
        self.decisions(Q13="answered")
        self.fleet("migrate", "--apply")
        self.assertEqual(P.load_registry()["loops"]["acme/widget#13"]["lane"], "WATCH")

    def test_apply_forgets_the_moved_prs_in_the_sweep_state(self):
        """A moved PR that never changes again is still handed to WATCH: --apply drops it from the sweep's sent map."""
        sweep = self.write("watch/pr-sweep.json", {"sent": {KEY: "fp12", "acme/widget#13": "fp13"}, "file": "x"})
        self.fleet("migrate", "--apply")
        with open(sweep) as f:
            self.assertEqual(json.load(f)["sent"], {"acme/widget#13": "fp13"})

    def test_control_dry_run_keeps_the_sweep_state(self):
        sweep = self.write("watch/pr-sweep.json", {"sent": {KEY: "fp12"}})
        self.fleet("migrate")
        with open(sweep) as f:
            self.assertEqual(json.load(f)["sent"], {KEY: "fp12"})

    def test_apply_is_route_or_the_human_only(self):
        r = self.fleet("migrate", "--apply", FLEET_ROLE="watch")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(P.load_registry()["loops"][KEY]["lane"], "prl-widget-12")


class TestConfigFlag(unittest.TestCase):
    def test_watch_babysits_must_be_a_bool(self):
        ok = {"hosts": [{"kind": "github"}]}
        self.assertEqual(C.pr_sweep_errors(dict(ok, watchBabysits=True)), [])
        self.assertEqual(C.pr_sweep_errors(dict(ok, watchBabysits=False)), [])
        self.assertIn("prSweep.watchBabysits must be true or false", C.pr_sweep_errors(dict(ok, watchBabysits="yes")))

    def test_review_drafts_must_be_a_bool(self):  # issue #786
        ok = {"hosts": [{"kind": "github"}]}
        self.assertEqual(C.pr_sweep_errors(dict(ok, reviewDrafts=True)), [])
        self.assertEqual(C.pr_sweep_errors(dict(ok, reviewDrafts=False)), [])
        self.assertIn("prSweep.reviewDrafts must be true or false", C.pr_sweep_errors(dict(ok, reviewDrafts="no")))


class TestWatchRunFlagOn(S.SweepCase):
    """`fleet watch run` with the flag on (the default: no key) and the same two pending PRs test_pr_sweep sees."""

    def write_on(self, **kw):
        ps = self.sweep_cfg(**kw)
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "prSweep": ps}, f)

    def watch_row(self, **rows):
        """A roster with WATCH in it: the desk still works, also on a 1.x kit."""
        rows["WATCH"] = {"name": "WATCH", "cli": "claude", "role": "watch", "status": "parked"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(rows, f)

    def test_empty_repo_list_babysits_nothing(self):
        """#354 with the flag on: no listed repo, so no PR-BABYSIT and no PR-SWEEP."""
        self.write_on(repos=[])
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["pending"], sweep.get("babysit", 0)), (0, 0), sweep)
        self.assertNotIn("PR-BABYSIT", self.texts("WATCH"))
        self.assertNotIn("PR-SWEEP", self.texts("DECIDE"))

    def test_cheap_prs_go_to_watch_not_decide(self):
        self.watch_row()
        self.write_on()
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["pending"], sweep["sent"], sweep["babysit"]), (2, 0, 2), sweep)
        watch = [ln for ln in self.texts("WATCH").splitlines() if ln.startswith("PR-BABYSIT ")]
        self.assertEqual(len(watch), 1, self.texts("WATCH"))
        self.assertIn("acme/widget#12(as=reviewer,host=github)", watch[0])
        self.assertIn("ws/app#7(as=author,host=bitbucket)", watch[0])
        self.assertIn("fleet pr-loop babysit %s" % sweep["file"], watch[0])
        self.assertNotIn("PR-SWEEP", self.texts("DECIDE"))
        self.assertIn("TASK-CANDIDATE", self.texts("DECIDE"))  # tickets still go to DECIDE
        self.assertEqual(self.inbox("ROUTE"), [])

    def test_control_flag_off_sends_every_pr_to_decide(self):
        self.write_on(watchBabysits=False)
        self.run_watch()
        self.assertEqual(self.texts("WATCH"), "")
        self.assertRegex(self.texts("DECIDE"), r"(?m)^PR-SWEEP 2 pending: ")

    def test_retired_watch_gets_no_babysit_line_and_decide_gets_every_pr(self):
        """Part of #505: ROUTE gets the messages of a retired WATCH but may not run `pr-loop babysit`."""
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({"WATCH": {"since": 1, "by": "update", "retired": True, "prior": None}}, f)
        self.write_on()
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["pending"], sweep["sent"], sweep.get("babysit", 0)), (2, 2, 0), sweep)
        line = [ln for ln in self.texts("DECIDE").splitlines() if ln.startswith("PR-SWEEP ")]
        self.assertEqual(len(line), 1, self.texts("DECIDE"))
        self.assertIn("acme/widget#12(as=reviewer,host=github)", line[0])
        self.assertIn("ws/app#7(as=author,host=bitbucket)", line[0])
        self.assertTrue(line[0].endswith("file=%s" % sweep["file"]), line[0])
        self.assertEqual((self.inbox("ROUTE"), self.texts("WATCH")), ([], ""))

    def retire_watch(self):
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({"WATCH": {"since": 1, "by": "update", "retired": True, "prior": None}}, f)

    def sweep_lines(self):
        return [ln for ln in self.texts("DECIDE").splitlines() if ln.startswith("PR-SWEEP ")]

    def test_prs_watch_had_are_news_once_when_it_retires(self):
        """Part of #505: the sent map kept the PRs WATCH babysat as handled; once WATCH is retired DECIDE gets them,
        one time, except a PR a worker lane holds."""
        self.watch_row(**{"prl-widget-12": {"name": "prl-widget-12", "cli": "claude", "role": "worker",
                                            "status": "parked"}})
        self.write_on()
        r = self.run_watch()
        self.assertEqual(json.loads(r.stdout)["prSweep"]["babysit"], 2, r.stdout)
        self.assertEqual(self.sweep_lines(), [])
        r = self.run_watch("--force")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.sweep_lines(), [], "control: with WATCH at work nothing is news again")
        with open(os.path.join(self.state, "pr-loops.json"), "w") as f:  # a worker lane took one of them meanwhile
            json.dump({"version": 1, "loops": {KEY: {"key": KEY, "as": "reviewer", "lane": "prl-widget-12",
                                                     "state": "waiting-on-us"}}}, f)
        self.retire_watch()
        for _ in range(3):
            r = self.run_watch("--force")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        lines = self.sweep_lines()
        self.assertEqual(len(lines), 1, self.texts("DECIDE"))
        self.assertIn("PR-SWEEP 1 pending: ws/app#7(as=author,host=bitbucket)", lines[0])
        self.assertEqual(len([ln for ln in self.texts("WATCH").splitlines() if ln.startswith("PR-BABYSIT ")]), 1)

    def test_a_sweep_with_a_desks_off_json_nested_too_deep_babysits_nothing(self):
        """Part of #505: whether WATCH is gone can't be told, so news goes to DECIDE and the pass never fails."""
        self.watch_row()
        self.write_on()
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            f.write("[" * 100000 + "]" * 100000)
        for force in ((), ("--force",)):
            r = self.run_watch(*force)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(len(self.sweep_lines()), 1, self.texts("DECIDE"))
        self.assertNotIn("PR-BABYSIT", self.texts("WATCH"))

    def test_an_idle_sweep_goes_on_with_a_roster_that_cannot_be_read(self):
        """Part of #505: with no news the pass looks up WATCH only for what it sent before, and a roster at mode 000
        doesn't fail it."""
        self.watch_row()
        self.write_on()
        self.assertEqual(self.run_watch().returncode, 0)
        roster = os.path.join(self.state, "roster.json")
        os.chmod(roster, 0)
        try:
            r = self.run_watch("--force")
        finally:
            os.chmod(roster, 0o644)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.sweep_lines(), [])

    def test_a_lane_held_pr_goes_to_decide_with_only_its_snapshot(self):
        self.watch_row(**{"prl-widget-12": {"name": "prl-widget-12", "cli": "claude", "role": "worker",
                                            "status": "parked"}})
        with open(os.path.join(self.state, "pr-loops.json"), "w") as f:
            json.dump({"version": 1, "loops": {KEY: {"key": KEY, "as": "reviewer", "lane": "prl-widget-12",
                                                     "state": "waiting-on-us"}}}, f)
        self.write_on()
        r = self.run_watch()
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["sent"], sweep["babysit"]), (1, 1), sweep)
        line = [ln for ln in self.texts("DECIDE").splitlines() if ln.startswith("PR-SWEEP ")]
        self.assertEqual(len(line), 1, self.texts("DECIDE"))
        self.assertIn("PR-SWEEP 1 pending: acme/widget#12(as=reviewer,host=github) file=", line[0])
        lanes_file = line[0].split("file=")[1].strip()
        self.assertTrue(lanes_file.endswith("-lanes.jsonl"), lanes_file)
        self.assertEqual([s["pr"]["key"] for s in S.jsonl(lanes_file)], [KEY])
        self.assertIn("PR-BABYSIT 1 pending: ws/app#7(as=author,host=bitbucket)", self.texts("WATCH"))

    def test_run_line_counts_babysat_prs(self):
        self.watch_row()
        self.write_on()
        out = plain_run(self)
        self.assertRegex(out, r"pr-sweep .* pending=2 sent=0 babysit=2 tickets=")

    def test_control_run_line_flag_off_has_no_babysit_count(self):
        self.write_on(watchBabysits=False)
        out = plain_run(self)
        self.assertRegex(out, r"pr-sweep .* pending=2 sent=2 tickets=")
        self.assertNotIn("babysit=", out)


def plain_run(case):
    """The plain run line of one pass (no --json): the babysit count is on it."""
    import subprocess
    r = subprocess.run([S.FLEET, "watch", "run", "--once"], env=case.env(), capture_output=True,
                       text=True, timeout=60)
    return r.stdout + r.stderr


if __name__ == "__main__":
    unittest.main()
