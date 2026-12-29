#!/usr/bin/env python3
"""Issue #152: the work-item reference parser, the bundle check and the TASK item count (lib/fleet_items.py)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(HERE, "..", "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, LIB)
import fleet_items as fi  # noqa: E402

ITEMS = os.path.join(LIB, "fleet_items.py")


class Refs(unittest.TestCase):
    def test_bare_issue(self):
        self.assertEqual(fi.refs("fix #12 and #13"), ["#12", "#13"])

    def test_cross_repo_issue(self):
        self.assertEqual(fi.refs("fix sblattj/tafk#152 and Other/Repo.js#9"), ["sblattj/tafk#152", "other/repo.js#9"])

    def test_pr_and_issue_urls(self):
        self.assertEqual(fi.refs("https://github.com/o/r/pull/7 https://github.com/o/r/issues/8"), ["o/r#7", "o/r#8"])

    def test_gitlab_merge_request_url(self):
        self.assertEqual(fi.refs("https://gitlab.example.com/g/sub/p/-/merge_requests/4"), ["g/sub/p#4"])

    def test_url_and_ref_of_one_item_count_once(self):
        self.assertEqual(fi.refs("https://github.com/O/R/pull/7#issuecomment-99 is O/r#7, aka #7"), ["o/r#7"])

    def test_anchors_and_entities_are_not_refs(self):
        self.assertEqual(fi.refs("see #L10, #issuecomment-5, &#39;, x#5, color #fff"), [])

    def test_no_refs(self):
        self.assertEqual(fi.refs("tidy the README"), [])

    def test_control_two_distinct_numbers_stay_two(self):
        self.assertEqual(len(fi.refs("o/r#1 and #2")), 2)


class Check(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def goal(self, **kw):
        p = os.path.join(self.d, "g%d.json" % len(os.listdir(self.d)))
        with open(p, "w") as fh:
            json.dump(kw, fh)
        return p

    def run_check(self, *args):
        return subprocess.run([sys.executable, "-I", ITEMS, "check"] + list(args), capture_output=True, text=True)

    def test_refused_without_reason(self):
        r = self.run_check("--goal", self.goal(goal="fix o/r#1 and o/r#2"), "--name", "L1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL bundle: L1 names 2 items (o/r#1, o/r#2)", r.stderr)
        self.assertIn("--bundle-reason", r.stderr)

    def test_flag_reason_allows(self):
        r = self.run_check("--goal", self.goal(goal="fix #1 and #2"), "--bundle-reason", "same file")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["bundleReason"], "same file")

    def test_goal_reason_allows(self):
        r = self.run_check("--goal", self.goal(goal="fix #1 and #2", bundleReason="must land in order"))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_one_item_passes_and_reports_rating_and_parent(self):
        r = self.run_check("--goal", self.goal(goal={"title": "docs part of o/r#5"}, complexity=3, parent="o/r#5"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"items": ["o/r#5"], "bundleReason": None, "complexity": 3,
                                                "parent": "o/r#5"})

    def test_sub_lane_without_a_ref_in_its_statement_takes_its_parent(self):
        r = self.run_check("--goal", self.goal(goal="add the rotate CLI verb", parent="https://github.com/O/R/issues/50"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["items"], ["o/r#50"])

    def test_only_the_goal_statement_counts(self):
        r = self.run_check("--goal", self.goal(goal="fix #1", phases=[{"id": "P1", "title": "after #2 and #3"}]))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_condition_falls_back_to_its_goal_file_then_its_text(self):
        g = self.goal(goal="fix #1 and #2")
        c = os.path.join(self.d, "c.txt")
        with open(c, "w") as fh:
            fh.write("/goal hand-written: work %s until done\n" % g)
        self.assertEqual(self.run_check("--condition", c).returncode, 1, "names a goal file: its statement counts")
        with open(c, "w") as fh:
            fh.write("/goal fix #4 and #5, no goal file\n")
        self.assertEqual(self.run_check("--condition", c).returncode, 1, "no goal file: the text counts")


class Lanes(unittest.TestCase):
    def test_tick_and_ls_flag_only_reasonless_live_workers(self):
        d = tempfile.mkdtemp()
        g2 = os.path.join(d, "two.json")
        with open(g2, "w") as fh:
            json.dump({"goal": "fix #1 and #2"}, fh)
        roster = {
            "A": {"role": "worker", "goalFile": g2},
            "B": {"role": "worker", "goalFile": g2, "bundleReason": "same file"},
            "C": {"role": "worker", "items": ["#3"]},
            "D": {"role": "route", "goalFile": g2},
            "E": {"role": "worker", "goalFile": g2, "status": "parked"},
        }
        lines = fi.tick_lines(roster, live={"A", "B", "C", "D", "E"})
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("bundled: A goal names 2 items (#1, #2)"), lines)
        self.assertEqual(fi.tick_lines(roster, live=set()), [], "a dead pane is not flagged")
        tags = dict(fi.ls_tags(roster))
        self.assertEqual(tags["A"], "items=2 BUNDLED-NO-REASON")
        self.assertEqual(tags["B"], 'items=2 bundle="same file"')
        self.assertNotIn("C", tags)


class TaskLine(unittest.TestCase):
    def test_item_count_on_line_two(self):
        import fleet_decisions
        q = "fix today's issues: a/x#1 a/x#2 b/y#3 b/y#4 c/z#5 c/z#6"
        msg = fleet_decisions._task_text("Q1", {"eid": "e1", "ref": "a/x#1", "quote": q, "url": "-"}).split("\n")
        self.assertEqual(len(msg), 2)
        self.assertTrue(msg[0].startswith('TASK e1 a/x#1 "'), msg[0])
        self.assertTrue(msg[1].startswith("Items: 6 ("), msg[1])
        self.assertIn("expect 6 lanes or more", msg[1])
        self.assertIn("one lane per independent item", msg[1])


if __name__ == "__main__":
    unittest.main()
