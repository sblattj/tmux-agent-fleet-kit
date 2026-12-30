"""Four older faults in the code that keeps the human's calls (issue #1191).

  1 Empty     a report or an answer with no words never closes a call, from the desk, the CLI or the doctor
  2 TwoIds    the doctor repairs a call whose desk copy has a second id that the store row doesn't know
  3 OldId     an answer logged under the call's old id counts after the doctor renamed the call, and nothing else does:
              every refused case starts from the accepted one and changes one thing
  4 Damaged   one damaged saved answer never takes a list down, and is named in it
Every test runs on the decisions fixture's temp FLEET_STATE with stub binaries. Made-up calls only.
Run: python3 -m unittest test/test_calls_older_faults.py
"""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # these tests answer as the human or DECIDE, so no lane may be above them

import test_decisions as TD  # noqa: E402
import fleet_decisions as decisions  # noqa: E402
import fleet_calls_table as calls_table  # noqa: E402
import fleet_decisions_doctor as doctor  # noqa: E402
import fleet_ui_panels as panels  # noqa: E402
import fleet_watch_repos as watch_repos  # noqa: E402

mesh, DESK = TD.mesh, TD.DESK
SAID, AT = "a: alone", "2026-12-20T10:00:00Z"
OTHER = "Delete the old staging database now?"


class Base(TD.Base):
    def item(self, cid="Q2"):
        return next((i for i in mesh.decision_desk_items() if i["id"] == cid), None)

    def edit_desk(self, cid, drop=(), **fields):
        with open(self.goal) as f:
            goal = json.load(f)
        for item in goal.get("openCalls") or goal.get("openForHuman"):
            if item["id"] == cid:
                item.update(fields)
                for key in drop:
                    item.pop(key, None)
        with open(self.goal, "w") as f:
            json.dump(goal, f)

    def edit_row(self, cid, **fields):
        mesh.update_decision(cid, lambda row: row.update(fields))

    def desk_only(self, cid="Q2"):
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            keep = [line for line in f if json.loads(line)["id"] != cid]
        with open(path, "w") as f:
            f.writelines(keep)

    def log(self, *lines):
        with open(mesh.decisions_log_path(), "a") as f:
            f.write("".join(json.dumps(line) + "\n" for line in lines))

    def open_ids(self):
        return [card["id"] for card in decisions.open_cards()[0]]


class Empty(Base):
    def test_an_empty_report_or_answer_is_refused_and_the_call_stays_open(self):
        for only_desk in (False, True):
            if only_desk:
                self.desk_only()
            for verb in ("elsewhere", "answer"):
                for words in ("", "   ", "\t\n", "\u200b", "\u3164\ufe0f"):
                    with self.subTest(verb=verb, words=words, only_desk=only_desk):
                        p = self.sh([DESK, verb, "Q2", words])
                        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
                        self.assertIn("answer is empty", p.stderr)
                        self.assertEqual(self.item()["status"], "open")
                        self.assertIn("Q2", self.open_ids())
        self.assertFalse(os.path.exists(mesh.decisions_log_path()) and mesh.decision_log_rows())

    def test_a_refusal_never_takes_a_flag_for_its_reason(self):
        for args in (["--text"], ["--text", " "], ["--text", "no"]):
            with self.subTest(args):
                p = self.fleet("pick", "Q2", "--refuse", *args)
                self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("Q2", self.open_ids())
        p = self.fleet("pick", "Q2", "--refuse", "not now")
        self.assertEqual((p.returncode, self.rows()["Q2"]["answer"]), (0, "not now"), p.stderr)

    def test_mark_decision_refuses_a_missing_or_wrong_type_answer(self):
        for words in (None, 5, ["a"], ""):
            with self.subTest(words=words), self.assertRaises(ValueError):
                mesh.mark_decision("Q2", words, status=mesh.ELSEWHERE)
        self.assertEqual(self.rows()["Q2"]["status"], "open")

    def test_a_report_with_words_still_closes_the_call(self):
        self.run_ok([DESK, "elsewhere", "Q2", SAID])
        self.assertEqual(self.rows()["Q2"]["status"], mesh.ELSEWHERE)
        self.assertNotIn("Q2", self.open_ids())

    def test_the_doctor_opens_a_desk_copy_that_was_closed_with_no_answer(self):
        for status in ("answered", mesh.ELSEWHERE):
            for given in ({"answer": ""}, {"answer": "  "}, {"answer": None}, {}):
                with self.subTest(status=status, given=given):
                    self.edit_desk("Q2", drop=("answer",))
                    self.edit_desk("Q2", status=status, **given)
                    actions = doctor.apply()[1]
                    self.assertTrue(any("ghost Q2 open again on the desk" in a for a in actions), actions)
                    self.assertEqual((self.item()["status"], self.rows()["Q2"]["status"]), ("open", "open"))
                    self.assertIn("Q2", self.open_ids())

    def test_the_doctor_leaves_and_names_what_it_cannot_judge(self):
        self.edit_desk("Q2", status=mesh.ELSEWHERE, answer=5)
        self.assertTrue(any("ghost Q2 left for repair" in a for a in doctor.apply()[1]))
        self.assertEqual(self.rows()["Q2"]["status"], "open")
        self.desk_only()
        _, actions, find, _ = doctor.apply()
        self.assertTrue(any("unrowed Q2 left for repair" in a for a in actions), actions)
        self.assertNotIn("Q2", self.rows())
        self.assertEqual([u["id"] for u in find["unrowed"]], ["Q2"])

    def test_the_doctor_opens_what_an_empty_report_closed_before(self):
        for only_desk in (False, True):
            for answer in ("", None):
                with self.subTest(only_desk=only_desk, answer=answer):
                    self.tearDown()
                    self.setUp()
                    if only_desk:
                        self.desk_only()
                    else:
                        self.edit_row("Q2", status=mesh.ELSEWHERE, answer=answer, answeredAt=AT)
                        self.assertEqual([b["id"] for b in doctor.scan()["blank"]], ["Q2"])
                    self.edit_desk("Q2", status=mesh.ELSEWHERE, answer=answer, answeredAt=AT)
                    self.log({"id": "Q2", "at": AT, "asker": "lane-a", "verbatim": "", "kind": mesh.ELSEWHERE,
                              "by": mesh.ELSEWHERE})
                    _, actions, find, _ = doctor.apply()
                    self.assertTrue(any("Q2 open again" in a for a in actions), actions)
                    self.assertTrue(doctor.clean(find), find)
                    self.assertEqual((self.item()["status"], self.rows()["Q2"]["status"]), ("open", "open"))
                    self.assertIn("Q2", self.open_ids())

    def test_the_doctor_never_opens_a_blank_copy_whose_words_are_saved(self):
        self.edit_desk("Q2", status="answered", answeredAt=AT)
        self.log({"id": "Q2", "at": AT, "asker": "lane-a", "verbatim": SAID, "by": mesh.desk_name(), "caller": "decide"})
        self.assertTrue(any("ghost Q2 left for repair" in a for a in doctor.apply()[1]))
        self.assertEqual(self.item()["status"], "answered")
        self.edit_row("Q2", status="answered", answer="", answeredAt=AT)
        self.assertTrue(any("blank Q2 left for repair" in a for a in doctor.apply()[1]))
        self.assertEqual(self.rows()["Q2"]["status"], "answered")

    def blank_row(self, *lines, desk=None, **fields):
        self.tearDown()
        self.setUp()
        blank = {"status": mesh.ELSEWHERE, "answer": "", "answeredAt": AT}
        self.edit_row("Q2", **dict(blank, **fields))
        self.edit_desk("Q2", **(desk or blank))
        self.log(*lines)
        actions, find = doctor.apply()[1:3]
        return actions, doctor.clean(find), self.rows()["Q2"]["status"], self.item()["status"]

    def test_a_desk_copy_closed_with_no_words_never_hides_the_open_call(self):
        """Under another id. Under the same id the queue says to run the doctor, as before."""
        for blank in ({"answer": ""}, {"answer": None}, {}):
            with self.subTest(blank):
                self.edit_desk("Q2", drop=("answer",), id="Q900", aliases=["Q2"])
                self.edit_desk("Q900", status=mesh.ELSEWHERE, answeredAt=AT, **blank)
                self.assertEqual(calls_table.closed_on_desk(), [])
                self.assertIsNone(calls_table.desk_closed_reason("Q2", self.goal))
                self.assertIn("Q2", self.fleet("ll").stdout)
                self.assertIn("Q2", self.fleet("queue").stdout)
                self.edit_desk("Q900", id="Q2")
                self.assertEqual(calls_table.closed_on_desk(), ["Q2"])
                self.assertIn("Run fleet decisions doctor", self.fleet("queue").stdout)
        self.edit_desk("Q2", id="Q900", answer="")
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual((p.returncode, self.rows()["Q2"]["status"]), (0, "answered"), p.stderr)

    def test_what_the_doctor_does_with_a_blank_row(self):
        said = {"id": "Q2", "at": AT, "asker": "lane-a", "verbatim": SAID, "by": mesh.desk_name(), "caller": "decide"}
        blank = dict(said, verbatim="", kind=mesh.ELSEWHERE, by=mesh.ELSEWHERE)
        for name, lines, more, want in (
                ("an older line has words", [said, blank], {}, "left"),
                ("the words were taken back", [said, dict(blank, takenBack=True)], {}, "open"),
                ("the words are of an earlier answer", [said], {"earlierAnswers": [{"answer": SAID, "answeredAt": AT}]}, "open"),
                ("a newer line than the earlier answer has words", [said], {"earlierAnswers": [
                    {"answer": "b", "answeredAt": "2026-12-01T10:00:00Z", "reopenedAt": "2026-12-02T10:00:00Z"}]}, "left"),
                ("the words wait to be logged", [], {"pendingAnswerLog": [
                    dict(blank, verbatim=SAID, elsewhereId="e1")]}, "left"),
                ("the desk copy has the words", [], {"desk": {"status": "answered", "answer": SAID, "answeredAt": AT}}, "left")):
            with self.subTest(name):
                actions, _, row, _ = self.blank_row(*lines, **more)
                self.assertEqual(row, "open" if want == "open" else mesh.ELSEWHERE, actions)
                self.assertEqual(any("blank Q2 left for repair" in a for a in actions), want == "left", actions)
        with self.subTest("a torn line may have the words"):
            self.blank_row()
            self.edit_row("Q2", status=mesh.ELSEWHERE, answer="", answeredAt=AT, earlierAnswers=[])
            with open(mesh.decisions_log_path(), "a") as f:
                f.write('{"id": "Q2", "at": "%s", "verbatim": "a: al\n' % AT)
            self.assertTrue(any("blank Q2 left for repair" in a for a in doctor.apply()[1]))
        with self.subTest("the desk copy was overtaken"):
            self.assertEqual(self.blank_row(desk={"status": mesh.OVERTAKEN})[1:], (True, mesh.OVERTAKEN, mesh.OVERTAKEN))


class TwoIds(Base):
    def all_items(self):
        with open(self.goal) as f:
            goal = json.load(f)
        return goal.get("openCalls") or goal.get("openForHuman")

    def test_a_second_id_only_the_desk_knows_is_repaired(self):
        for desk, row in (("answered", "open"), ("open", "answered"), ("open", "open")):
            with self.subTest(desk=desk, row=row):
                self.tearDown()
                self.setUp()
                self.edit_row("Q2", at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
                self.edit_desk("Q2", id="Q900", aliases=["Q2"], status=desk, options=self.rows()["Q2"].get("options"),
                               **({"answer": SAID, "answeredAt": AT} if desk == "answered" else {}))
                if row == "answered":
                    self.edit_row("Q2", status=row, answer=SAID, answeredAt=AT)
                _, actions, find, _ = doctor.apply()
                self.assertTrue(any("twin Q900 -> Q2" in a for a in actions), actions)
                self.assertTrue(doctor.clean(find), find)
                self.assertIsNone(self.item("Q900"))
                self.assertIn("Q900", self.item()["aliases"])
                self.assertEqual(self.rows()["Q2"]["aliases"], ["Q900"])
                self.assertEqual(self.item()["status"], self.rows()["Q2"]["status"])

    def test_an_answer_under_the_id_only_the_desk_knew_counts_after_the_join(self):
        self.edit_row("Q2", at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
        self.edit_desk("Q2", id="Q900", aliases=["Q2"], status="answered", answer=SAID, answeredAt=AT,
                       options=self.rows()["Q2"].get("options"))
        self.log({"id": "Q900", "at": AT, "asker": "lane-a", "verbatim": SAID, "by": mesh.desk_name(), "caller": "decide"})
        doctor.apply()
        self.assertTrue(watch_repos._authentic(mesh.get_decision("Q2"))[0])

    def test_of_two_items_with_one_id_neither_is_joined(self):
        self.edit_row("Q2", at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
        self.edit_desk("Q2", id="Q900", aliases=["Q2"], status="answered", answer=SAID, answeredAt=AT,
                       options=self.rows()["Q2"]["options"])
        with open(self.goal) as f:
            goal = json.load(f)
        items = goal["openCalls" if "openCalls" in goal else "openForHuman"]
        items.append({"id": "Q900", "from": "lane-b", "status": "open", "question": OTHER})
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        doctor.apply()
        self.assertNotIn("Q900", self.rows()["Q2"].get("aliases") or [])
        self.assertEqual(self.rows()["Q2"]["status"], "open")
        self.assertEqual([i["question"] for i in self.all_items() if i["id"] == "Q900"][1], OTHER)

    def test_an_item_that_names_another_lanes_call_or_a_taken_one_is_only_reported(self):
        def claim(**fields):
            return lambda: self.edit_desk("Q2", id="Q900", aliases=["Q2"], **fields)

        cases = {"another asker": claim(**{"from": "lane-z"}), "a prefix of the asker": claim(**{"from": "lane"}),
                 "another question": claim(question=OTHER), "other options": claim(options=["x", "y"]),
                 "no options shown": claim(options=[]), "asked after the answer": self.asked_later(claim()),
                 "added by an older kit": self.added_by_an_older_kit(claim()),
                 "taken": self.add_second_item}
        for name, prepare in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.edit_row("Q2", at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
                self.edit_desk("Q2", options=self.rows()["Q2"].get("options"))
                prepare()
                self.edit_desk("Q900", status="answered", answer=SAID, answeredAt=AT)
                _, actions, find, _ = doctor.apply()
                self.assertEqual(find["dupid"], [{"id": "Q2", "desk": "Q900"}], actions)
                self.assertEqual(self.rows()["Q2"]["status"], "open")
                self.assertNotIn("aliases", self.rows()["Q2"])
                self.assertIn("Q2", self.open_ids())  # he still sees it, and the asker finds no answer
                self.assertNotIn(SAID, str(mesh.call_tool("decision_find", {"text": self.rows()["Q2"]["question"]})))

    def added_by_an_older_kit(self, then):
        def prepare():
            self.edit_row("Q2", appendedAt=None)
            then()
        return prepare

    def asked_later(self, claim):
        return lambda: (self.edit_row("Q2", at="2026-12-21T10:00:00Z"), claim())

    def add_second_item(self):
        with open(self.goal) as f:
            goal = json.load(f)
        items = goal.get("openCalls") or goal.get("openForHuman")
        items.append(dict(next(i for i in items if i["id"] == "Q2"), id="Q900", aliases=["Q2"]))
        with open(self.goal, "w") as f:
            json.dump(goal, f)


class OldId(Base):
    desk, row = {}, {}

    def line(self, **more):
        return dict({"id": "Q900", "at": AT, "asker": "lane-a", "verbatim": SAID, "relayedTo": [],
                     "by": mesh.desk_name(), "caller": "decide"}, **more)

    def renamed(self, *lines):
        """The desk recorded the answer under Q900, then the doctor joined it with the store's Q2."""
        self.edit_row("Q2", **dict({"at": "2026-12-19T10:00:00Z", "appendedAt": "2026-12-19T10:00:00Z"}, **self.row))
        self.edit_desk("Q2", **dict({"id": "Q900", "options": self.rows()["Q2"].get("options"), "short": "docs (mesh Q2)", "status": "answered", "answer": SAID,
                                     "answeredAt": AT}, **self.desk))
        self.log(*(lines or [self.line()]))
        same = doctor._same_choice(mesh.get_decision("Q2"), self.item("Q900"))
        self.assertTrue(any("twin Q900 -> Q2" in a for a in doctor.apply()[1]))
        row = self.rows()["Q2"]
        if row["status"] == "open":  # left open; close it as an older kit did, to keep testing the check
            self.assertFalse(self.yes())

            def close(target):
                mesh.set_decision_answer(target, SAID, {"via": "doctor", "givenAt": AT}, recorded=True, elsewhere=False)
                if same:
                    target["sameCallIds"] = ["Q900"]
            mesh.update_decision("Q2", close)
            row = self.rows()["Q2"]
        else:
            self.assertTrue(self.yes())  # the doctor closes a joined call only with an answer that counts
        self.assertEqual((row["status"], row["answer"]), ("answered", SAID))
        return row

    def yes(self):
        return watch_repos._authentic(mesh.get_decision("Q2"))[0]

    def fresh(self):
        self.tearDown()
        self.setUp()
        self.desk, self.row = {}, {}

    def test_the_answer_counts_under_the_new_id(self):
        row = self.renamed()
        self.assertEqual(watch_repos._authentic(row), (True, mesh.desk_name()))
        self.assertEqual(mesh.old_id_answer_line(row)["id"], "Q900")

    def test_an_answer_to_another_question_never_counts(self):
        """The doctor joins these on the label alone, as before; the answer isn't one to the question the call holds."""
        subject = {"ref": "o/r#12", "headSha": "def", "state": "open"}
        for name, desk, line, row in (("another question", {"question": "May I fix the typo, once mesh Q2 is settled?"}, {}, {}),
                                 ("other options", {"options": ["yes", "no"]}, {}, {}),
                                 ("no options shown", {"options": []}, {}, {}),
                                 ("asked after the answer", {}, {}, {"at": "2026-12-21T10:00:00Z"}),
                                 ("asked at an unknown time", {}, {}, {"at": None}),
                                 ("a subject the desk copy lacks", {}, {}, {"subject": subject}),
                                 ("a subject that moved", {"subject": dict(subject, headSha="abc")}, {},
                                  {"subject": subject}),
                                 ("no options on either side", {"options": []}, {}, {"options": []}),
                                 ("a detail the desk copy lacks", {}, {}, {"detail": "it deletes the old docs too"}),
                                 ("claims that changed", {"claims": ["safe"]}, {}, {"claims": ["not safe"]}),
                                 ("a desk copy of another revision", {"rev": 2}, {}, {}),
                                 ("facts refreshed", {}, {}, {"refreshedAt": "2026-12-19T11:00:00Z"}),
                                 ("an asker with a longer name", {"from": "lane-ab"}, {}, {}),
                                 ("a line of another asker", {}, {"asker": "lane-b"}, {}),
                                 ("a line with no asker", {}, {"asker": None}, {})):
            with self.subTest(name):
                self.fresh()
                self.desk, self.row = desk, row
                self.renamed(self.line(**line))
                self.assertFalse(self.yes())
                decisions.register_call("Q2", "task-candidate", task={"eid": "probe:p1", "ref": "o/r#1"})
                out = [r for r in decisions.forward_answered() if r["id"] == "Q2"]
                self.assertEqual([(r.get("unverified"), r["forwarded"]) for r in out], [(True, False)])

    def test_a_call_revised_or_reopened_after_the_answer_never_counts(self):
        mesh.call_tool("decision_revise", {"from": "lane-a", "id": "Q2", "why": "new facts", "options": [
            "alone, and drop the old docs (rec) (downside: gone)", "bundle (downside: later)"]})
        self.renamed()
        self.assertFalse(self.yes())
        self.fresh()
        self.renamed()
        self.assertTrue(self.yes())
        mesh.update_decision("Q2", lambda row: mesh.reopen_decision(row, why="taken back", by="x"))
        doctor.apply()
        self.assertFalse(self.yes())

    def test_an_answer_put_in_after_the_join_never_counts(self):
        """The join fills the desk's copy in from the call, which its lane may change while it is open. So only the run that
        joins the two can tell what the answer was to, and only when it closes the call with it."""
        for name, desk in (("open at the join", {"status": "open", "answer": None, "answeredAt": None}),
                           ("open, no options shown", {"status": "open", "answer": None, "answeredAt": None, "options": []}),
                           ("closed with its words missing", {"answer": ""})):
            with self.subTest(name):
                self.fresh()
                self.edit_row("Q2", at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
                self.edit_desk("Q2", **dict({"id": "Q900", "options": self.rows()["Q2"]["options"], "short": "(mesh Q2)",
                                             "status": "answered", "answer": SAID, "answeredAt": AT}, **desk))
                self.log(self.line())
                doctor.apply()
                self.assertEqual(self.rows()["Q2"]["status"], "open")
                self.edit_desk("Q2", status="answered", answer=SAID, answeredAt=AT)
                doctor.apply()
                self.assertEqual(self.rows()["Q2"]["status"], "open")
                self.assertFalse(self.yes())

    def append(self, **rec):
        path = os.path.join(self.state, "append.json")
        with open(path, "w") as f:
            json.dump(rec, f)
        p = self.sh(["/bin/sh", "-c", 'exec "$1" "$2" decision append < "$3"', "sh", sys.executable,
                     os.path.join(ROOT, "lib", "fleet_mesh.py"), path])
        return p

    def test_a_lane_cannot_backdate_a_call_to_before_an_old_answer(self):
        options = self.rows()["Q2"]["options"]
        self.edit_desk("Q2", id="Q900", question="May I tidy the branch? (mesh Q50)", options=options,
                       status="answered", answer=SAID, answeredAt=AT)
        self.log(self.line())
        call = {"id": "Q50", "question": "May I tidy the branch? (mesh Q50)", "options": options,
                "at": "2026-12-19T10:00:00Z", "from": "lane-a"}
        refused = self.append(**call, appendedAt="2026-12-19T10:00:00Z")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("appendedAt", refused.stderr)
        opened = self.append(**call)
        self.assertEqual(opened.returncode, 0, opened.stderr)
        doctor.apply()
        self.assertFalse(watch_repos._authentic(mesh.get_decision("Q50"))[0])

    def test_a_row_that_does_not_say_when_it_was_added_never_counts(self):
        """An older kit keeps only the time the caller gave."""
        row = self.renamed()
        self.assertTrue(self.yes())
        self.edit_row("Q2", appendedAt=None)
        self.assertEqual(self.rows()["Q2"]["sameCallIds"], row["sameCallIds"])
        self.assertFalse(self.yes())

    def test_a_symbol_this_python_does_not_know_is_an_answer(self):
        for words, blank in (("\uf8ff", False), ("\U0001fae8", False), ("\U0001fbff", False), ("\u2065", True),
                             ("\U000e0020", True), ("\u200b", True), ("\ud800", True)):
            with self.subTest(ascii(words)):
                self.assertEqual(mesh.blank_answer(words), blank)

    def test_a_call_asked_in_the_second_of_the_answer_never_counts(self):
        for at, want in ((AT, False), ("2026-12-20T09:59:59Z", True)):
            with self.subTest(at):
                self.fresh()
                self.row = {"at": at, "appendedAt": at}
                self.renamed()
                self.assertEqual(self.yes(), want)

    def test_a_call_opened_the_normal_way_counts_too(self):
        out = mesh.call_tool("decision_open", {"from": "lane-a", "question": "May I tidy the branch?", "options": [
            "yes (rec) (downside: none)", "no (downside: later)"]})
        cid, row = list(self.rows().items())[-1]
        self.assertIn(cid, str(out))
        later = "2099-01-01T10:00:00Z"
        self.edit_desk("Q2", id="Q900", short="(mesh %s)" % cid, question=row["question"], options=row["options"],
                       status="answered", answer="a: yes", answeredAt=later)
        self.log(self.line(verbatim="a: yes", at=later))
        doctor.apply()
        self.assertTrue(watch_repos._authentic(mesh.get_decision(cid))[0])

    def test_a_lane_cannot_take_an_old_answer_with_a_call_of_its_own(self):
        """The desk's old item shows no options; a lane then adds the call it names, with options of its own."""
        text = "May I tidy the branch? (mesh Q50)"
        self.edit_desk("Q2", id="Q900", question=text, options=[], status="answered", answer="a", answeredAt=AT)
        self.log(self.line(verbatim="a"))
        mesh.append_decision({"id": "Q50", "from": "lane-a", "question": text, "status": "open",
                              "options": ["yes, delete it all", "no"]})
        doctor.apply()
        self.assertEqual(self.rows()["Q50"]["status"], "open")
        self.assertFalse(watch_repos._authentic(mesh.get_decision("Q50"))[0])

    def test_a_lane_cannot_claim_an_old_id_for_its_own_call(self):
        self.log(self.line(id="Q800"))
        claim = {"from": "lane-a", "question": OTHER, "status": "answered", "answer": SAID, "at": "2026-12-19T10:00:00Z",
                 "answeredAt": AT, "aliases": ["Q800"], "sameCallIds": ["Q800"]}
        with self.assertRaises(mesh.Refused):
            mesh.append_decision(dict(claim))
        cid = mesh.append_decision({k: v for k, v in claim.items() if k not in ("answer", "answeredAt", "status")})["id"]
        self.edit_row(cid, status="answered", answer=SAID, answeredAt=AT)
        self.assertFalse(watch_repos._authentic(mesh.get_decision(cid))[0])
        self.assertIsNone(mesh.old_id_answer_line(mesh.get_decision(cid)))

    def test_a_task_call_answered_under_the_old_id_is_taken_as_the_desks(self):
        self.renamed()
        decisions.register_call("Q2", "task-candidate", task={"eid": "probe:p1", "ref": "o/r#1"})
        out = [r for r in decisions.forward_answered() if r["id"] == "Q2"]
        self.assertEqual(len(out), 1, out)
        self.assertFalse(out[0].get("unverified"), out)

    def test_one_changed_thing_in_the_line_refuses_it(self):
        for change in ({"by": "lane-a"}, {"by": mesh.HUMAN, "caller": "no-terminal"}, {"by": None}, {"kind": "guess"},
                       {"by": mesh.ELSEWHERE, "kind": mesh.ELSEWHERE}, {"elsewhereId": "e1"}, {"verbatim": "b: bundle"},
                       {"verbatim": None}, {"verbatim": [SAID]}, {"at": "2026-12-20T10:00:01Z"}, {"at": None},
                       {"id": "Q901"}, {"id": None}, {"action": "note"}, {"retry": True}):
            with self.subTest(change):
                self.fresh()
                self.renamed(self.line(**change))
                self.assertFalse(self.yes())

    def test_a_newer_line_under_either_id_refuses_it(self):
        for newer in (self.line(at="2026-12-21T10:00:00Z", verbatim="b: bundle"), self.line(id="Q2", by="lane-a"),
                      self.line(id="Q2", verbatim="", kind=mesh.ELSEWHERE, by=mesh.ELSEWHERE, takenBack=True)):
            with self.subTest(newer):
                self.fresh()
                self.renamed(self.line(), newer)
                self.assertFalse(self.yes())

    def test_a_line_that_changes_the_answer_later_refuses_it(self):
        row = self.renamed()
        self.assertTrue(mesh.old_id_answer_line(row))
        self.log(self.line(amend=True))
        self.assertIsNone(mesh.old_id_answer_line(row))

    def test_a_torn_later_line_under_either_id_refuses_it(self):
        for cid in ("Q900", "Q2"):
            with self.subTest(cid):
                self.fresh()
                row = self.renamed()
                self.assertTrue(mesh.old_id_answer_line(row))
                with open(mesh.decisions_log_path(), "a") as f:
                    f.write('{"id": "%s", "amend": true, "verb\n' % cid)
                self.assertIsNone(mesh.old_id_answer_line(row))
                self.assertFalse(watch_repos._authentic(row)[0])

    def test_an_id_that_belongs_to_another_call_never_counts(self):
        def other_row(**fields):
            row = dict({"id": "Q900", "at": AT, "from": "lane-b", "status": "open", "question": "Another call?"}, **fields)
            with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
                f.write(json.dumps(row) + "\n")

        def damaged_row():
            with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
                f.write('{"id": "Q900", "status": "ans\n')

        def other_item(**fields):
            with open(self.goal) as f:
                goal = json.load(f)
            key = "openCalls" if "openCalls" in goal else "openForHuman"
            goal[key].append(dict({"id": "Q900", "from": "lane-b", "status": "open", "question": "Another call?"}, **fields))
            with open(self.goal, "w") as f:
                json.dump(goal, f)

        cases = {"its row": other_row, "a row's old id": lambda: other_row(id="Q7", aliases=["Q900"]),
                 "a damaged row": damaged_row, "a desk item": other_item,
                 "a desk item's old id": lambda: other_item(id="Q7", aliases=["Q900"])}
        for name, add in cases.items():
            with self.subTest(name):
                self.fresh()
                self.renamed()
                self.assertTrue(self.yes(), "the control must count before the other call exists")
                add()
                self.assertFalse(self.yes())

    def test_an_id_that_was_never_this_calls_never_counts(self):
        self.edit_row("Q2", status="answered", answer=SAID, answeredAt=AT, via="desk")
        self.log(self.line())
        self.assertFalse(self.yes())
        self.edit_row("Q2", aliases="Q900")
        self.assertFalse(watch_repos._authentic(dict(self.rows().get("Q2") or {}, id="Q2", status="answered", answer=SAID,
                                                     answeredAt=AT, via="desk", aliases="Q900"))[0])

    def test_a_reported_or_changed_answer_never_counts(self):
        row = self.renamed()
        for change in ({"status": mesh.ELSEWHERE}, {"status": "open"}, {"answer": ""}, {"answer": "b: bundle"},
                       {"answerAmendment": {"id": "Q2"}}, {"givenAt": None}, {"rev": 2}, {"revisions": [{"rev": 1}]},
                       {"earlierAnswers": [{"answer": "b"}]}, {"from": None}, {"from": "lane-b"}, {"sameCallIds": []},
                       {"sameCallIds": None}, {"refreshedAt": AT}, {"at": None}, {"appendedAt": "2026-12-21T10:00:00Z"},
                       {"appendedAt": None}):
            with self.subTest(change):
                self.assertFalse(watch_repos._authentic(dict(row, **change))[0])


class Damaged(Base):
    def answer_both(self):
        for cid, pick in (("Q1", "b"), ("Q2", "a")):
            p = self.fleet("pick", cid, pick)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(mesh.decisions_log_path()) as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_a_damaged_saved_answer_is_named_and_the_rest_still_listed(self):
        lines = self.answer_both()
        for key in ("at", "verbatim", "kind"):
            for value in (5, True, ["x"], {"a": 1}):
                with self.subTest(key=key, value=value):
                    with open(mesh.decisions_log_path(), "w") as f:
                        f.write("".join(json.dumps(dict(r, **{key: value}) if r["id"] == "Q2" else r) + "\n" for r in lines))
                    rows = {r["id"]: r for r in decisions.recent()}
                    self.assertEqual((rows["Q2"]["pick"], rows["Q2"]["answer"]), ("damaged", ""))
                    self.assertIn(key, rows["Q2"]["damaged"])
                    self.assertEqual(rows["Q1"]["pick"], "b")
                    p = self.fleet("recent")
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertRegex(p.stdout, r"Q2 .*damaged .*%s" % key)
                    called = {r["id"]: r for r in decisions.called_list()}
                    self.assertIn(key, called["Q2"]["verbatim"])
                    self.assertNotIn("damaged", called["Q1"]["verbatim"])

    def test_damaged_delivery_does_not_take_the_page_down(self):
        lines = self.answer_both()
        for key, value in (("delivery", 5), ("delivery", ["x"]), ("delivery", {"lane-a": 1}), ("relayedTo", 5),
                           ("relayedTo", [5]), ("copiedTo", "lane-a")):
            with self.subTest(key=key, value=value):
                with open(mesh.decisions_log_path(), "w") as f:
                    f.write("".join(json.dumps(dict(r, **{key: value}) if r["id"] == "Q2" else r) + "\n" for r in lines))
                words = {r["id"]: r for r in decisions.called_list()}["Q2"]["verbatim"]
                self.assertIn("damaged: " + key, words)
                self.assertTrue(words.startswith(lines[-1]["verbatim"]), words)
                self.assertEqual({r["id"]: r["pick"] for r in decisions.recent()}, {"Q1": "b", "Q2": "a"})

    def test_a_damaged_call_row_is_still_named(self):
        self.answer_both()
        self.edit_goal_items(lambda items: [i for i in items if i["id"] != "Q2"])
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            rows = [json.loads(line) for line in f]
        with open(path, "w") as f:
            f.write("".join(json.dumps(dict(r, answer=5) if r["id"] == "Q2" else r) + "\n" for r in rows))
        rows = {r["id"]: r for r in decisions.recent()}
        self.assertEqual((rows["Q2"]["pick"], rows["Q1"]["pick"]), ("damaged", "b"))
        os.remove(mesh.decisions_log_path())  # its own line says it was answered; the open call it mentions is fine
        with open(path) as f:
            rows = [json.loads(line) for line in f]
        with open(path, "w") as f:
            for r in rows:
                r = dict(r, followUpTo="Q1") if r["id"] == "Q2" else dict(
                    {k: v for k, v in r.items() if k not in ("answer", "answeredAt")}, status="open")
                f.write(json.dumps(r) + "\n")
        self.edit_goal_items(lambda items: [])
        self.assertEqual([(r["id"], r["pick"]) for r in decisions.recent()], [("Q2", "damaged")])

    def test_damaged_desk_items_and_reports_do_not_take_the_page_down(self):
        self.answer_both()
        with open(mesh.reports_path(), "w") as f:
            f.write('{"id": ["Q2"], "ok": true}\n')
        for bad in ({"id": ["Q3"]}, {"id": {"a": 1}, "status": "open"}, {"id": "Q3", "question": 5}, {"id": "Q3", "relayTo": 5}):
            with self.subTest(bad):
                self.edit_goal_items(lambda items: [i for i in items if i["id"] in ("Q1", "Q2")]
                                     + [dict({"status": "answered", "answer": "a"}, **bad)])
                self.assertEqual({r["id"] for r in decisions.called_list()}, {"Q1", "Q2"})
                self.assertLessEqual({"Q1", "Q2"}, {r["id"] for r in decisions.recent()})
                json.dumps(decisions.snapshot())
                decisions.find(OTHER)

    def edit_goal_items(self, change):
        with open(self.goal) as f:
            goal = json.load(f)
        key = "openCalls" if "openCalls" in goal else "openForHuman"
        goal[key] = change(goal[key])
        with open(self.goal, "w") as f:
            json.dump(goal, f)

    def test_a_torn_line_is_named_even_past_the_limit(self):
        self.answer_both()
        with open(mesh.decisions_log_path(), "a") as f:
            f.write('{"id": "Q2", "amend": true, "verb\n')
        self.assertIn("damaged decisions log line", {r["id"]: r for r in decisions.recent()}["Q2"]["damaged"])
        with open(mesh.decisions_log_path()) as f:
            keep = [line for line in f if '"Q2"' not in line or '"verb\n' in line]
        with open(mesh.decisions_log_path(), "w") as f:
            f.writelines(keep)
        called = {r["id"]: r["verbatim"] for r in decisions.called_list()}
        self.assertIn("damaged", called["Q2"])
        self.assertNotIn("damaged", called["Q1"])
        with open(self.goal) as f:
            goal = json.load(f)
        goal["openCalls" if "openCalls" in goal else "openForHuman"].append({"id": ["Q3"], "status": "answered", "answer": "a"})
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        self.assertIn("wrong type: id", [r.get("damaged") for r in decisions.recent(limit=1)])
        rows = [{"id": "Q1", "at": AT}, {"id": "Q2", "at": AT}, {"id": "Q3", "at": "", "damaged": "wrong type: id"}]
        with mock.patch.object(panels, "_get", return_value=(rows, {"ageSec": 0, "stale": False})):
            self.assertEqual([r["id"] for r in panels.decisions_recent(None, limit=1)[1]["decisions"]], ["Q1", "Q3"])


if __name__ == "__main__":
    unittest.main()
