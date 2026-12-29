#!/usr/bin/env python3
"""Issue #854: the decision ids that authorized a lane (lib/fleet_lane_decisions.py): parsing, sources, the roster
record, the Qn-to-lanes lookup, fleet ls tags and the backfill (dry run first, --apply writes). Own FLEET_STATE."""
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
import fleet_lane_decisions as ld  # noqa: E402

MOD = os.path.join(LIB, "fleet_lane_decisions.py")
GOALBIN = os.path.join(HERE, "..", "bin", "fleet-goal")


class Parse(unittest.TestCase):
    def test_qids_capital_q_only(self):
        self.assertEqual(ld.qids("per Q1191 and Q12, not q99 or kit-x-q1191 or FAQ3 or Q12x"), ["Q1191", "Q12"])

    def test_qids_normalize_leading_zero(self):
        self.assertEqual(ld.qids("Q007 Q7"), ["Q7"])

    def test_task_line(self):
        t = 'TASK e1 o/r#4 "fix it" https://x by human:Q42\nitems: 1\nTASK e2 - "x" - by human:Q43'
        self.assertEqual(ld.task_ids(t), ["Q42", "Q43"])

    def test_task_line_control_not_a_task(self):
        self.assertEqual(ld.task_ids("we said by human:Q42 earlier"), [])

    def test_flag(self):
        self.assertEqual(ld.parse_flag("Q1, 2 Q1"), ["Q1", "Q2"])
        with self.assertRaises(ValueError):
            ld.parse_flag("Q1,abc")
        with self.assertRaises(ValueError):
            ld.parse_flag(" , ")


class Assess(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def goal(self, **kw):
        p = os.path.join(self.d, "g%d.json" % len(os.listdir(self.d)))
        with open(p, "w") as fh:
            json.dump(kw, fh)
        return p

    def test_goal_text_and_parent(self):
        g = self.goal(goal="link part of Q1191", parent="info pane (Q1190)", decisions=[{"id": "Q5", "decision": "a"}])
        self.assertEqual(ld.assess(goal=g), {"decisionIds": ["Q1191", "Q1190"], "decisionSource": "goal-text"})

    def test_goal_decisions_list_is_not_an_authorizer(self):
        g = self.goal(goal="tidy", decisions=[{"id": "Q5", "decision": "a"}])
        self.assertEqual(ld.assess(goal=g)["decisionIds"], [])

    def test_goal_field_beats_text(self):
        g = self.goal(goal="Q1 work", authorizedBy=["Q9"])
        self.assertEqual(ld.assess(goal=g), {"decisionIds": ["Q9"], "decisionSource": "goal-field"})

    def test_task_line_beats_goal_text(self):
        g = self.goal(goal="Q1 work")
        r = ld.assess(goal=g, text="TASK e - \"q\" - by human:Q8")
        self.assertEqual(r, {"decisionIds": ["Q8"], "decisionSource": "task-line"})

    def test_flag_beats_all(self):
        g = self.goal(goal="Q1 work", authorizedBy=["Q9"])
        self.assertEqual(ld.assess(goal=g, flag="3")["decisionIds"], ["Q3"])

    def test_prompt_mentions_do_not_count(self):
        self.assertEqual(ld.assess(text="as Q55 said, tidy")["decisionIds"], [])

    def test_cli_assess_condition_finds_goal_file(self):
        g = self.goal(goal="part of Q77")
        c = os.path.join(self.d, "cond.txt")
        with open(c, "w") as fh:
            fh.write("/goal Work the living goal file %s. Read it before every action\n" % g)
        r = subprocess.run([sys.executable, "-I", MOD, "assess", "--condition", c], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"decisionIds": ["Q77"], "decisionSource": "goal-text"})

    def test_cli_assess_bad_flag_fails(self):
        r = subprocess.run([sys.executable, "-I", MOD, "assess", "--decision", "nope"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("FAIL --decision takes call ids like Q123", r.stderr)


class RosterSide(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.state = os.path.join(self.d, "state")
        os.makedirs(self.state)
        self.env = dict(os.environ, FLEET_STATE=self.state)
        for k in [k for k in self.env if k.startswith("FLEET_") and k != "FLEET_STATE"]:
            del self.env[k]

    def run_mod(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-I", MOD] + list(args), capture_output=True, text=True,
                              env=self.env, input=stdin)

    def roster(self):
        with open(os.path.join(self.state, "roster.json")) as fh:
            return json.load(fh)

    def write_roster(self, r):
        with open(os.path.join(self.state, "roster.json"), "w") as fh:
            json.dump(r, fh)

    def goal(self, name, **kw):
        p = os.path.join(self.d, name + ".goal.json")
        with open(p, "w") as fh:
            json.dump(kw, fh)
        return p

    def test_record_lookup_map_ls(self):
        self.write_roster({"A": {"status": "live", "role": "worker", "cli": "claude"},
                           "B": {"status": "parked", "role": "worker"}, "C": {"status": "live"}})
        r = self.run_mod("record", "A", "-", stdin=json.dumps({"decisionIds": ["Q5"], "decisionSource": "flag"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run_mod("record", "B", json.dumps({"decisionIds": ["Q5", "Q6"], "decisionSource": "goal-text"}))
        self.run_mod("record", "C", json.dumps({"decisionIds": [], "decisionSource": None}))
        ro = self.roster()
        self.assertEqual(ro["A"]["decisionIds"], ["Q5"])
        self.assertEqual(ro["A"]["cli"], "claude")  # a merge, never a replace
        self.assertNotIn("decisionIds", ro["C"])  # no ids: the row is left as it was
        with open(os.path.join(self.state, "routing-log.jsonl")) as fh:
            rows = [json.loads(x) for x in fh]
        self.assertEqual([(x["name"], x["kind"], x["decisionIds"]) for x in rows],
                         [("A", "decisions", ["Q5"]), ("B", "decisions", ["Q5", "Q6"])])
        self.assertEqual([x["name"] for x in ld.lanes_for("Q5", self.roster())], ["A", "B"])
        self.assertEqual(ld.lanes_for("5", self.roster())[1], {"name": "B", "status": "parked", "role": "worker",
                                                               "decisionSource": "goal-text"})
        self.assertEqual(ld.lanes_for("Q4", self.roster()), [])
        self.assertEqual(ld.index(self.roster()), {"Q5": ["A", "B"], "Q6": ["B"]})
        self.assertEqual(ld.lanes_by_decision(self.roster()), {"Q5": ["A", "B"], "Q6": ["B"]})  # parked B too
        self.assertEqual(ld.decisions_of("B", self.roster()), ["Q5", "Q6"])
        self.assertEqual(ld.decisions_of("C", self.roster()), [])
        self.assertEqual(ld.decisions_of("nobody", self.roster()), [])
        out = self.run_mod("lanes", "Q6", "--json")
        self.assertEqual([x["name"] for x in json.loads(out.stdout)], ["B"])
        self.assertEqual(self.run_mod("lanes", "Q5").stdout, "A\tlive\tworker\nB\tparked\tworker\n")
        self.assertEqual(json.loads(self.run_mod("map", "--json").stdout), {"Q5": ["A", "B"], "Q6": ["B"]})
        self.assertEqual(self.run_mod("ls").stdout, "A\tdecisions=Q5\nB\tdecisions=Q5,Q6\n")
        self.assertEqual(self.run_mod("lanes", "zz").returncode, 2)

    def test_backfill_dry_run_then_apply(self):
        self.write_roster({
            "OLD": {"status": "parked", "goalFile": self.goal("OLD", goal="info pane part (Q1191)")},
            "FIELD": {"status": "live", "goalFile": self.goal("FIELD", goal="x Q1", authorizedBy=["Q2"])},
            "HAS": {"status": "live", "decisionIds": ["Q3"], "goalFile": self.goal("HAS", goal="Q4")},
            "NONE": {"status": "live", "goalFile": self.goal("NONE", goal="tidy the README")},
            "GONE": {"status": "parked", "goalFile": os.path.join(self.d, "missing.json")},
        })
        before = self.roster()
        dry = self.run_mod("backfill")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(dry.stdout, "would set FIELD Q2 (goal-field)\nwould set OLD Q1191 (goal-text)\n"
                                     "2 row(s) to set; rerun with --apply to write\n")
        self.assertEqual(self.roster(), before)  # a dry run writes nothing
        self.assertFalse(os.path.exists(os.path.join(self.state, "routing-log.jsonl")))
        app = self.run_mod("backfill", "--apply", "--json")
        self.assertEqual(app.returncode, 0, app.stderr)
        self.assertEqual(json.loads(app.stdout)["applied"], True)
        ro = self.roster()
        self.assertEqual((ro["OLD"]["decisionIds"], ro["OLD"]["decisionSource"]), (["Q1191"], "backfill"))
        self.assertEqual(ro["FIELD"]["decisionIds"], ["Q2"])
        self.assertEqual(ro["HAS"]["decisionIds"], ["Q3"])  # an existing record is never overwritten
        self.assertNotIn("decisionIds", ro["NONE"])
        self.assertEqual(self.run_mod("backfill").stdout, "0 row(s) to set; rerun with --apply to write\n")


class GoalNew(unittest.TestCase):
    def test_fleet_goal_new_decision_flag_and_check(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "g.json")
        r = subprocess.run([GOALBIN, "new", p, "--goal", "x", "--decision", "Q5,7", "--decision", "5"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(p) as fh:
            g = json.load(fh)
        self.assertEqual(g["authorizedBy"], ["Q5", "Q7"])
        self.assertEqual(g["decisions"], [])  # the lane's own answers stay separate
        self.assertEqual(ld.assess(goal=p)["decisionSource"], "goal-field")
        bad = subprocess.run([GOALBIN, "new", os.path.join(d, "b.json"), "--goal", "x", "--decision", "zz"],
                             capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        g["authorizedBy"] = ["q5"]
        with open(p, "w") as fh:
            json.dump(g, fh)
        chk = subprocess.run([GOALBIN, "check", p], capture_output=True, text=True)
        self.assertNotEqual(chk.returncode, 0)
        self.assertIn("authorizedBy", chk.stdout + chk.stderr)


if __name__ == "__main__":
    unittest.main()
