"""`fleet-goal close` ends a finished goal with one command and one report (issue #395).

A finished lane had to do three things in the right order (one report, `fleet-goal check`, a gate line per gate), and the
/goal judge sent many back over the order. `close` checks the goal file, sends the final report once and prints one GOAL
CLOSED line. What is missing is named in NOT CLOSED lines, and then nothing is sent.

No tmux: bin/fleet-goal runs as a child with its own HOME, FLEET_STATE and config; the roster is empty, so a report ends
in the inbox and wakes nobody. Run: python3 -m unittest test/test_goal_close.py
"""
import base64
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
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # the lane was started with this goal
            json.dump({LANE: {"name": LANE, "cli": "claude", "role": "worker", "goalFile": self.goal}}, f)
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

    def test_another_goals_report_does_not_count(self):
        other = os.path.join(self.T, "other.goal.json")
        for what, text in (("its close", None), ("one by hand", self.FULL + " Goal file: other.goal.json")):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                self.age()
                with open(os.path.join(self.state, "roster.json"), "w") as f:
                    json.dump({}, f)  # a lane with no goalFile, like one with several pr-loops, may close both
                shutil.copy(self.goal, other)
                if text:
                    self.own_report(text)
                else:
                    self.closed(self.run_goal("close", other, "--report", "The other goal"))
                self.assertNotIn("already", self.closed(self.close()))
                self.assertIn(SAID, self.inbox()[-1]["text"])
                self.assertEqual(len(self.inbox()), 2)

    def test_a_report_that_names_no_goal_does_not_count_for_a_lane_with_several(self):
        for what, change in (("no goalFile", {}), ("a pr-loop", {"prLoop": {"key": "x"}})):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                self.save(self.complete(**change))
                self.age()
                self.own_report(self.FULL)
                if not change:
                    os.remove(os.path.join(self.state, "roster.json"))
                self.assertNotIn("already", self.closed(self.close()))
                self.assertEqual(len(self.inbox()), 2)

    def test_a_report_by_hand_counts_with_a_dropped_gate_or_by_path(self):
        d = self.complete(decisions=[{"id": "Q12", "decision": "skip the docs"}])
        d["done"][-1] = {"gate": "G2-docs", "dropped": "Q12"}
        for what, goal, text in (
                ("dropped", d, "Final. src/export.py. GATE G1-tests PASS, G2-docs dropped. openCalls: none"),
                ("named by path", self.complete(), self.FULL + " Goal file: " + self.goal)):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                self.save(goal)
                self.age()
                self.own_report(text)
                self.assertIn("already", self.closed(self.close()))
                self.assertEqual(len(self.inbox()), 1)

    def test_a_message_that_may_not_be_the_final_report_does_not_count(self):
        """A report that is sent again does no harm; one that is lost does."""
        for what, change, text, mine in (
                ("a status, on a goal with no gate", {"gates": {}},
                 "P2 done, closing next. openCalls: none. Goal file: " + self.goal, True),
                ("another goal's report that names this one", {},
                 self.FULL + " That was one.goal.json. Next I close " + self.goal, True),
                ("a file of the same name", {}, self.FULL + " Goal file: lane.goal.json", False)):
            with self.subTest(what):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                self.save(self.complete(**change))
                self.age()
                self.own_report(text)
                if not mine:
                    os.remove(os.path.join(self.state, "roster.json"))
                self.assertNotIn("already", self.closed(self.close()))
                self.assertIn(SAID, self.inbox()[-1]["text"])

    def test_a_report_to_another_fleet_is_found_by_its_id(self):
        """The outbox has only the fleet's name of that day, so a report sent there by hand is sent again."""
        pub = lambda c: base64.b64encode(c * 32).decode()
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump({"self": {"name": "home", "key_file": os.path.join(self.T, "none")},
                       "relay": {"kind": "file", "endpoint": os.path.join(self.T, "none")},
                       "renamed_peers": {"old-alpha": {"new": "alpha"}},
                       "peers": {"alpha": {"pub": pub(b"a")}, "beta": {"pub": pub(b"b")}}}, f)

        def sent():
            with open(os.path.join(self.state, "relay", "outbox.jsonl")) as f:
                return [(r["to_lane"], r["to"]) for r in map(json.loads, f)]
        self.save(self.complete(reportTo="ROUTE@alpha"))
        self.age()
        subprocess.run(["python3", os.path.join(ROOT, "lib", "fleet_mesh.py"), "send", LANE, "ROUTE@beta", self.FULL],
                       env=self.env, check=True, capture_output=True, timeout=60)
        self.assertEqual(sent(), [("ROUTE", "beta")])
        self.assertNotIn("already", self.closed(self.close()))
        self.assertIn("already", self.closed(self.close()))
        self.assertEqual(sent(), [("ROUTE", "beta"), ("ROUTE", "alpha")])
        self.refused(self.close("--report-to", "ROUTE@nofleet", "--report", SAID), "nofleet")
        self.assertEqual(len(sent()), 2)
        self.save(self.complete(reportTo="ROUTE@old-alpha", goal="Its fleet has a new name"))
        self.closed(self.close())
        self.assertIn("already", self.closed(self.close()))
        self.assertEqual(sent()[2:], [("ROUTE", "alpha")])
        # The fleet gets its new name after the close: the row still has the old one.
        relay = os.path.join(self.state, "relay.json")
        with open(relay) as f:
            cfg = json.load(f)
        cfg["renamed_peers"]["alpha"] = {"new": "gamma"}
        cfg["peers"]["gamma"] = cfg["peers"].pop("alpha")
        with open(relay, "w") as f:
            json.dump(cfg, f)
        self.assertIn("already", self.closed(self.close()))
        # Another fleet takes the name the row has.
        cfg["peers"]["alpha"] = cfg["peers"].pop("beta")
        del cfg["renamed_peers"]["alpha"]
        with open(relay, "w") as f:
            json.dump(cfg, f)
        self.assertIn("already", self.closed(self.close()))
        self.assertEqual(len(sent()), 3)

    def test_two_closes_at_once_send_one_report(self):
        ps = [subprocess.Popen([GOAL, "close", self.goal, "--report", "try %d" % i], env=self.env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(4)]
        for p in ps:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, out + err)
            self.assertIn("GOAL CLOSED: ", out)
        self.assertEqual(len(self.inbox()), 1)

    def test_closed_stdin(self):
        other = os.path.join(self.T, "other.txt")
        with open(other, "w") as f:
            f.write("not the report")
        # fd 3 may hold a file of the caller then, and Ubuntu 26.04's env hands a closed stdin on as /dev/null
        for fds in ("<&-", '<&- 3<"$OTHER"', "</dev/null"):
            with self.subTest(fds):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                run = lambda *a: subprocess.run(["sh", "-c", 'exec "$@" ' + fds, "sh", GOAL, "close", self.goal] + list(a),
                                                env=dict(self.env, OTHER=other), capture_output=True, text=True, timeout=60)
                self.refused(run("--report-file", "-"), "--report-file cannot be read")
                self.closed(run("--report", SAID))
                self.closed(run("--report-file", "-"))  # the report is there already
                self.assertEqual(len(self.inbox()), 1)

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
        for src in ("-", "/dev/stdin", "/dev/fd/0"):
            with self.subTest(src):
                shutil.rmtree(os.path.join(self.state, "inbox"))
                self.closed(self.close("--report-file", src, stdin="from stdin"))
                self.assertTrue(self.inbox()[0]["text"].startswith("from stdin\n"), self.inbox()[0]["text"])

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
        # a report that would go nowhere is not dropped in silence
        self.refused(self.close(), "--report-to", "leave out --report")

    def test_answered_calls_do_not_hold_it(self):
        self.save(self.complete(openCalls=[{"id": "Q1", "question": "which?", "status": "answered", "blocks": ["P2"]}]))
        self.closed(self.close())

    def test_a_list_of_gates_and_number_ids_work(self):
        self.save(self.complete(phases=[{"id": 1}], gates=[{"id": "G1"}],
                                done=[{"phase": 1, "evidence": "x"}, {"gate": "G1", "evidence": "y"}]))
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

    def test_a_call_with_an_empty_answer_drops_nothing(self):
        row = {"id": "Q12", "question": "drop P2?"}
        self.drop({"phase": "P2", "dropped": "Q12"})
        for status in ("answered", "answered-elsewhere"):
            for answer in ("", "  ", "\u200b", None):
                with self.subTest(status=status, answer=answer):
                    self.store(dict(row, status=status, answer=answer))
                    self.refused(self.close(), "phase P2", "Q12 has an empty answer")
        self.store(dict(row, status="answered-elsewhere", answer="leave it out"))
        self.closed(self.close())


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

    def test_an_entry_that_says_it_is_not_done_is_missing(self):
        for e in ({"status": "started, not finished"}, {"what": "wrote half of it"}, {"evidence": True},
                  {"evidence": "ran it", "pass": False}, {"evidence": "ran it", "result": "FAIL"},
                  {"evidence": "ran it", "status": "in progress"}, {"evidence": "ran it", "verdict": "not met"},
                  {"evidence": "TODO"}, {"evidence": "not run yet"}, {"evidence": "FAIL"}, {"evidence": "failed: 3 of 9 tests"},
                  {"evidence": "none"}, {"evidence": "n/a"}, {"evidence": "Started."}, {"evidence": "incomplete"},
                  {"evidence": "not passing"}, {"evidence": "blocked on Q5"}, {"evidence": ["TODO"]}, {"evidence": [""]},
                  {"evidence": {"pass": False}}, {"evidence": "ran it", "result": "2 failed, 7 passed"},
                  {"evidence": "ran it", "status": "skipped"}, {"evidence": "ran it", "status": "running"},
                  {"evidence": "ran it", "passed": 0}, {"evidence": "ran it", "outcome": "FAIL"},
                  {"evidence": "2 failed"}, {"evidence": "2 failed, 7 passed"}, {"evidence": "7 passed, 2 failed"},
                  {"evidence": "FAILED tests/test_x.py::test_a"}, {"evidence": "FAIL check_a: KeyError"},
                  {"evidence": "FAIL - 3 of 9"}, {"evidence": "ran it", "result": "FAIL check_a"},
                  {"evidence": "ran it", "status": "waiting"}, {"evidence": "ran it", "result": "1 failed in 0.52s"},
                  {"evidence": "ran it", "result": "8 passed, 2 failed in 3.1s"}, {"evidence": "1 failed in 0.52s"},
                  {"evidence": "ran it", "result": "2 failed tests"}, {"evidence": "ran it", "result": "3 errors found"},
                  {"evidence": "FAILED tests/test_x.py::test_a - KeyError\n1 failed, 8 passed in 2.10s"},
                  {"evidence": "FAILED 3 of 9, 6 passed"}):
            with self.subTest(e):
                d = self.complete()
                d["done"][2] = dict({"gate": "G1-tests"}, **e)
                self.save(d)
                self.refused(self.close(), "gate G1-tests")
        for e in ({"status": "done"}, {"result": "0 failed, 30 passed"}, {"evidence": "Failed 42 before, 0 after"},
                  {"evidence": ["log.txt"], "pass": True}, {"result": "no errors"}, {"result": "none failing"},
                  {"result": "red then green"}, {"result": "error-free"}, {"status": "no regressions"},
                  {"evidence": "PR 12", "state": "open"}, {"evidence": "TODO list cleared, 9 passed"},
                  {"evidence": "Not a bug: the option is off by default"}, {"evidence": "not needed: ROUTE said go"},
                  {"evidence": {"cmd": "pytest", "status": 0}}, {"status": 0}, {"result": "3 failures fixed, 30 passed"},
                  {"result": "fixed 2 failing tests, all 30 pass"}, {"result": "2 failed at base, 0 now"},
                  {"evidence": "failed (as expected) at base, passes now"}, {"result": "not a single failure"},
                  {"evidence": "FAIL before the fix, PASS after"}, {"evidence": "2 failed before, 0 after"},
                  {"evidence": "Waiting.tsx at 9eab79c6, pushed"},
                  {"evidence": {"log": "a.txt", "failed": 0}}, {"evidence": 30, "result": "10 failed before, 0 failed now"}):
            with self.subTest(e):
                d = self.complete()
                d["done"][2] = dict({"gate": "G1-tests", "evidence": "x"}, **e)
                self.save(d)
                self.closed(self.close())
                shutil.rmtree(os.path.join(self.state, "inbox"))

    def test_gates_it_cannot_read_are_named(self):
        for gates in (["G1-tests", "G2-docs"], [{"id": "G1-tests"}, {"title": "no id"}], "G1-tests"):
            with self.subTest(gates):
                self.save(self.complete(gates=gates))
                self.refused(self.close(), "gates")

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

    def test_many_gates_still_get_a_condition(self):
        """The text that names both endings is longer than the one before it: what no longer fits is the older ending."""
        for n in range(20, 60):
            self.save(self.complete(gates={"G%02d-%s" % (i, "x" * 20): "y" for i in range(n)}))
            p = self.run_goal("condition", self.goal)
            self.assertEqual(p.returncode, 0, "%d gates: %s" % (n, p.stdout + p.stderr))
            self.assertLessEqual(len(p.stdout.rstrip("\n")), 4000)
            self.assertIn("fleet-goal close", p.stdout)


if __name__ == "__main__":
    unittest.main()
