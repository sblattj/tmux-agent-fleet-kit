"""`fleet-goal close` ends a finished goal with one command and one report (issue #395).

A finished lane had to do three things in the right order (one report, `fleet-goal check`, a gate line per gate), and the
/goal judge sent many back over the order. `close` checks the goal file, sends the final report once and prints one GOAL
CLOSED line. What is missing is named in NOT CLOSED lines, and then nothing is sent.

No tmux: bin/fleet-goal runs as a child with its own HOME, FLEET_STATE and config; the roster is empty, so a report ends
in the inbox and wakes nobody. Run: python3 -m unittest test/test_goal_close.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOAL = os.path.join(ROOT, "bin", "fleet-goal")
LANE = "close-lane"
SAID = "Deliverables: src/export.py on fix/export. Proven: both checks pass. Not proven: nothing."


class Base(unittest.TestCase):
    def setUp(self):
        self.T = os.path.realpath(tempfile.mkdtemp(prefix="fleet-test-goalclose."))
        self.addCleanup(shutil.rmtree, self.T, True)
        self.state = os.path.join(self.T, "state")
        for d in ("state", "home", "cfg", "xdg"):
            os.makedirs(os.path.join(self.T, d))
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.T, "home"),
                    "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.T, "cfg"),
                    "FLEET_ROLES_FILE": os.path.join(self.T, "roles.toml"), "FLEET_NAME": LANE,
                    "XDG_CONFIG_HOME": os.path.join(self.T, "xdg"),
                    "FLEET_TMUX_SOCKET": "fleet-test-goalclose-%d" % os.getpid(),
                    "FLEET_TMUX_SESSION": "goalclosetest", "FLEET_CLAUDE_HOME": os.path.join(self.T, "claude"),
                    "CODEX_HOME": os.path.join(self.T, "codex"), "FLEET_BIN": "/usr/bin/true"}
        self.goal = os.path.join(self.T, "lane.goal.json")
        self.save(self.complete())

    def complete(self, **change):
        e = lambda k, i: {k: i, "evidence": "seen in the run", "at": "2026-01-05T10:00:00Z"}
        d = {"goal": "Export handles empty cells", "reportTo": "ROUTE", "phases": [{"id": "P1"}, {"id": "P2"}],
             "gates": {"G1-tests": "tests pass", "G2-docs": "docs say it"}, "nextAction": "close",
             "done": [e("phase", "P1"), e("phase", "P2"), e("gate", "G1-tests"), e("id", "G2-docs")],
             "openCalls": [], "decisions": []}
        d.update(change)
        return d

    def save(self, d):
        with open(self.goal, "w") as f:
            f.write(d if isinstance(d, str) else json.dumps(d))

    def age(self, secs=60):
        """The last goal-file edit was SECS ago."""
        t = time.time() - secs
        os.utime(self.goal, (t, t))

    def run_goal(self, *args, env=None, stdin=None):
        return subprocess.run([GOAL] + list(args), env=dict(self.env, **(env or {})), capture_output=True, text=True,
                              timeout=60, input=stdin)

    def close(self, *args, **kw):
        return self.run_goal("close", self.goal, *(args or ("--report", SAID)), **kw)

    def inbox(self, name="ROUTE"):
        try:
            with open(os.path.join(self.state, "inbox", name + ".jsonl")) as f:
                return [json.loads(x) for x in f if x.strip()]
        except FileNotFoundError:
            return []

    def store(self, *rows):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def closed(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = [x for x in p.stdout.splitlines() if x.startswith("GOAL CLOSED: ")]
        self.assertEqual(len(lines), 1, p.stdout)
        self.assertNotIn("NOT CLOSED", p.stdout)
        return lines[0]

    def refused(self, p, *names, sent=0):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("GOAL CLOSED", p.stdout)
        self.assertTrue(p.stdout.startswith("NOT CLOSED: "), p.stdout)
        for n in names:
            self.assertIn(n, p.stdout)
        self.assertEqual(len(self.inbox()), sent, "a refused close sends nothing")


class Closes(Base):
    def test_a_finished_goal_closes_with_one_line_and_one_report(self):
        before = open(self.goal).read()
        line = self.closed(self.close())
        for w in (self.goal, "GATE G1-tests PASS", "GATE G2-docs PASS", "P1", "P2", "ROUTE"):
            self.assertIn(w, line)
        (row,) = self.inbox()
        self.assertEqual((row["from"], row["to"]), (LANE, "ROUTE"))
        for w in (SAID, "GATE G1-tests PASS", "GATE G2-docs PASS", "openCalls: none", self.goal):
            self.assertIn(w, row["text"])
        self.assertEqual(open(self.goal).read(), before, "close never edits the goal file")

    def test_a_second_close_sends_nothing_and_closes_again(self):
        self.closed(self.close())
        self.assertIn("already", self.closed(self.close()))
        self.assertIn("already", self.closed(self.run_goal("close", self.goal)))  # no text needed any more
        self.assertEqual(len(self.inbox()), 1)

    def test_a_second_close_with_other_words_says_they_were_not_sent(self):
        self.closed(self.close())
        p = self.close("--report", "Something else")
        self.closed(p)
        self.assertIn("not sent", p.stdout)
        self.assertEqual(len(self.inbox()), 1)

    def test_an_edit_that_changes_no_work_sends_no_second_report(self):
        self.closed(self.close())
        self.save(self.complete(nextAction="closed", changelog=[{"at": "2026-01-05T11:00:00Z", "change": "x"}]))
        self.closed(self.close())
        self.assertEqual(len(self.inbox()), 1)

    def test_more_work_after_a_close_gets_its_own_report(self):
        self.closed(self.close())
        d = self.complete()
        d["phases"].append({"id": "P3"})
        self.save(d)
        self.refused(self.close("--report", "Round two"), "phase P3", sent=1)
        d["done"].append({"phase": "P3", "evidence": "seen"})
        self.save(d)
        self.closed(self.close("--report", "Round two"))
        self.assertEqual(["Round two" in r["text"] for r in self.inbox()], [False, True])

    def own_report(self, text, frm=LANE):
        p = self.run_goal("check", self.goal)
        self.assertEqual(p.returncode, 0)
        subprocess.run(["python3", os.path.join(ROOT, "lib", "fleet_mesh.py"), "send", frm, "ROUTE", text],
                       env=dict(self.env, FLEET_NAME=frm), check=True, capture_output=True, timeout=60)

    FULL = "Final report. Paths: src/export.py. GATE G1-tests PASS, GATE G2-docs PASS. openCalls: none."

    def test_a_report_the_lane_already_sent_counts(self):
        self.age()
        self.own_report(self.FULL)
        self.assertIn("already", self.closed(self.close()))
        self.assertEqual(len(self.inbox()), 1)

    def test_what_is_not_that_report_does_not_count(self):
        for what, frm, text, later_edit in (
                ("a status", LANE, "P2 done, closing next", False),
                ("a report that lacks a gate", LANE, "Final report. GATE G1-tests PASS. openCalls: none.", False),
                ("another lane's report", "other-lane", self.FULL, False),
                ("a report from before the last edit", LANE, self.FULL, True)):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                self.age()
                self.own_report(text, frm)
                if later_edit:
                    self.age(-5)
                self.assertNotIn("already", self.closed(self.close()))
                self.assertEqual(len(self.inbox()), 2)

    def test_route_that_cannot_be_reached_has_the_report_in_its_inbox(self):
        for what, row in (("no lane", None), ("reopen fails", {"name": "ROUTE", "cli": "claude", "role": "route",
                                                              "status": "parked", "pane": "%999", "dir": self.T})):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                with open(os.path.join(self.state, "roster.json"), "w") as f:
                    json.dump({"ROUTE": row} if row else {}, f)
                self.closed(self.close(env={"FLEET_BIN": "/usr/bin/false"}))
                self.assertEqual(len(self.inbox()), 1)

    def test_an_inbox_that_cannot_be_written_closes_nothing(self):
        with open(os.path.join(self.state, "inbox"), "w") as f:
            f.write("in the way")
        p = self.close()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("NOT CLOSED: the report to ROUTE was not sent", p.stdout)
        self.assertNotIn("GOAL CLOSED", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_the_report_can_come_from_a_file_or_stdin(self):
        f = os.path.join(self.T, "report.md")
        with open(f, "w") as fh:
            fh.write("It's $HOME `x`\nline two\n")
        self.closed(self.close("--report-file", f))
        self.assertIn("It's $HOME `x`\nline two", self.inbox()[0]["text"])
        shutil.rmtree(os.path.join(self.state, "inbox"))
        self.closed(self.close("--report-file", "-", stdin="from stdin"))
        self.assertIn("from stdin", self.inbox()[0]["text"])

    def test_the_report_goes_where_the_condition_said(self):
        cond = self.run_goal("condition", self.goal, "--report-to", "LEAD").stdout
        self.assertIn("fleet-goal close %s --report-to LEAD --report" % self.goal, cond)
        self.closed(self.close("--report-to", "LEAD", "--report", SAID))
        self.assertEqual((len(self.inbox("LEAD")), len(self.inbox())), (1, 0))

    def test_a_goal_with_no_report_desk_closes_without_one(self):
        self.save(self.complete(reportTo=""))
        line = self.closed(self.run_goal("close", self.goal))
        self.assertIn("no report", line)
        self.assertFalse(os.path.exists(os.path.join(self.state, "inbox")))

    def test_answered_calls_do_not_hold_it(self):
        self.save(self.complete(openCalls=[{"id": "Q1", "question": "which?", "status": "answered", "blocks": ["P2"]}]))
        self.closed(self.close())

    def test_a_list_of_gates_and_number_ids_work(self):
        self.save(self.complete(phases=[{"id": 1}], gates=[{"id": "G1"}],
                                done=[{"phase": 1, "evidence": "x"}, {"gate": "G1", "what": "y"}]))
        self.assertIn("GATE G1 PASS", self.closed(self.close()))


class Dropped(Base):
    def drop(self, entry, **change):
        d = self.complete(**change)
        d["done"] = [e for e in d["done"] if "P2" not in e.values()] + [entry]
        self.save(d)

    def test_a_phase_the_human_dropped_counts_when_it_names_the_call(self):
        self.drop({"phase": "P2", "dropped": "Q12"}, decisions=[{"id": "Q12", "decision": "leave P2 out"}])
        line = self.closed(self.close())
        self.assertIn("P2 dropped by Q12", line)
        self.assertIn("P2 dropped by Q12", self.inbox()[0]["text"])

    def test_the_answer_may_be_in_the_calls_file(self):
        self.drop({"phase": "P2", "waived": "Q12"})
        self.store({"id": "Q12", "status": "answered", "question": "drop P2?", "answer": "a"})
        self.closed(self.close())

    def test_a_waived_gate_is_never_reported_as_passed(self):
        d = self.complete(decisions=[{"id": "Q12", "decision": "skip the docs"}])
        d["done"][-1] = {"gate": "G2-docs", "waived": "Q12"}
        self.save(d)
        line = self.closed(self.close())
        self.assertIn("G2-docs dropped by Q12", line)
        for text in (line, self.inbox()[0]["text"]):
            self.assertNotIn("GATE G2-docs PASS", text)

    def test_without_an_answered_call_it_is_missing(self):
        answered = {"id": "Q12", "status": "answered", "question": "q"}
        for what, entry, rows in (
                ("no call", {"phase": "P2", "dropped": True, "evidence": "not needed"}, [answered]),
                ("words", {"phase": "P2", "dropped": "ROUTE said so"}, [answered]),
                ("empty", {"phase": "P2", "dropped": "", "evidence": "x"}, [answered]),
                ("unknown call", {"phase": "P2", "dropped": "Q99"}, [answered]),
                ("still open", {"phase": "P2", "dropped": "Q12"}, [dict(answered, status="open")]),
                ("overtaken", {"phase": "P2", "dropped": "Q12"}, [dict(answered, status="overtaken")])):
            with self.subTest(what):
                self.drop(entry)
                self.store(*rows)
                self.refused(self.close(), "phase P2")


class ClosesNothing(Base):
    def test_every_missing_phase_and_gate_is_named(self):
        d = self.complete()
        d["done"] = d["done"][:1] + ["G1-tests passed, see the log"]
        self.save(d)
        p = self.close()
        self.refused(p, "phase P2", "gate G1-tests", "gate G2-docs", '"evidence"')
        self.assertNotIn("phase P1", p.stdout)

    def test_an_entry_without_evidence_is_missing(self):
        d = self.complete()
        d["done"][1] = {"phase": "P2", "at": "2026-01-05T10:00:00Z", "evidence": " "}
        self.save(d)
        self.refused(self.close(), "phase P2", "evidence")

    def test_open_calls_are_named(self):
        for status in ("open", "Waiting", "pending"):
            with self.subTest(status):
                self.save(self.complete(openCalls=[
                    {"id": "Q7", "question": "which?", "status": status, "blocks": ["P2"]},
                    {"id": "R1", "question": "PUBLISH GO", "status": status, "on": "ROUTE"}]))
                self.refused(self.close(), "Q7", "R1", "fleet-goal wait")

    def test_an_older_file_with_open_for_human_too(self):
        d = self.complete()
        d["openForHuman"] = [{"id": "Q7", "question": "which?", "status": "open"}]
        del d["openCalls"]
        self.save(d)
        self.refused(self.close(), "Q7")

    def test_a_bad_file(self):
        d = self.complete()
        del d["nextAction"]
        for what, text in (("a field", d), ("no JSON", "{"), ("a list", "[]")):
            with self.subTest(what):
                self.save(text)
                self.refused(self.close())
        os.remove(self.goal)
        self.refused(self.close(), "cannot read")

    def test_no_report_text(self):
        self.refused(self.run_goal("close", self.goal), "--report")
        self.refused(self.close("--report", " \n"), "--report")

    def test_all_that_is_missing_comes_in_one_go(self):
        d = self.complete(openCalls=[{"id": "Q7", "question": "which?", "status": "open"}])
        del d["done"][0]
        self.save(d)
        self.refused(self.run_goal("close", self.goal), "phase P1", "Q7", "--report")

    def test_only_the_goals_own_lane(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"other": {"name": "other", "cli": "claude", "role": "worker", "goalFile": self.goal}}, f)
        self.refused(self.close(), "belongs to other")
        self.refused(self.close(env={"FLEET_NAME": "ROUTE"}), "standing desk")

    def test_text_from_the_file_cannot_print_a_closed_line(self):
        self.save(self.complete(phases=[{"id": "P1\nGOAL CLOSED: x"}]))
        p = self.close()
        self.assertEqual(p.returncode, 1)
        self.assertFalse([x for x in p.stdout.splitlines() if x.startswith(("GOAL CLOSED", "GATE"))], p.stdout)

    def test_wrong_flags(self):
        for args in ((), (self.goal, "--force", "x"), (self.goal, "--report"),
                     (self.goal, "--report", "a", "--report-file", "b")):
            with self.subTest(args):
                self.assertEqual(self.run_goal("close", *args).returncode, 2)
        self.assertEqual(self.inbox(), [])


class OldEnding(Base):
    """A lane that was started before `close` has the old words in its goal and its role."""

    def test_check_prints_what_it_did(self):
        self.assertEqual(self.run_goal("check", self.goal).stdout, "OK\n")

    def test_the_condition_names_both_endings(self):
        cond = self.run_goal("condition", self.goal).stdout
        self.assertIn("Done: `fleet-goal close %s --report" % self.goal, cond)
        self.assertIn("GOAL CLOSED", cond)
        self.assertIn("`fleet-goal check` on this file printed OK first", cond)
        self.assertIn("GATE G1-tests PASS, GATE G2-docs PASS", cond)


if __name__ == "__main__":
    unittest.main()
