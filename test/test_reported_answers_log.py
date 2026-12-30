"""An answer the human gave outside the DECIDE window (`desk.sh elsewhere`) has its own row in decisions-log.jsonl.

  1 Rows     each way to record one writes exactly one row (a call in the store, a call only on the desk), with where and
             how it was come by, also after a retry, a crash between the two writes, a later change and a reopen
  2 Readers  that row never counts as an answer the human typed. Every case starts from a fixture the reader accepts and
             changes only the row. The standing PR grant has the same test in test/test_pr_grant.py
Every test runs on the decisions fixture's temp FLEET_STATE with stub binaries. Made-up calls only.
Run: python3 -m unittest test/test_reported_answers_log.py
"""
import importlib.util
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


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_reported_answers", os.path.join(ROOT, "test", "test_decisions.py"))
import fleet_account_routing as routing  # noqa: E402
import fleet_decide_queue as queue  # noqa: E402
import fleet_decisions as decisions  # noqa: E402
import fleet_decisions_doctor as doctor  # noqa: E402
import fleet_inbox_sources as sources  # noqa: E402
import fleet_info_glance as glance  # noqa: E402
import fleet_pr_repos as pr_repos  # noqa: E402
import fleet_reground as reground  # noqa: E402
import fleet_ui as ui  # noqa: E402
import fleet_watch_repos as watch_repos  # noqa: E402

mesh, DESK = TD.mesh, TD.DESK
KIND = "answered-elsewhere"
SAID = "a: alone (said on a call)"


class Base(TD.Base):
    def elsewhere(self, cid="Q2", answer=SAID, *more, ok=True):
        p = self.sh([DESK, "elsewhere", cid, answer, *more])
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p

    def lines(self, cid="Q2"):
        return [r for r in self.log_lines() if r.get("id") == cid]

    def line(self, cid="Q2"):
        rows = self.lines(cid)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def upkeep(self):
        mesh.retry_pending_decision_deliveries()

    def item(self, cid="Q2"):
        return next(i for i in mesh.decision_desk_items() if i["id"] == cid)

    def edit_goal(self, fn):
        goal = self.goalfile()
        fn(goal["openCalls"] if "openCalls" in goal else goal["openForHuman"])
        with open(self.goal, "w") as f:
            json.dump(goal, f)

    def desk_only(self, cid="Q2"):
        """The call is on the desk with no store row, as on a box from before the one store."""
        path = os.path.join(self.state, "decisions.jsonl")
        keep = [r for r in self.rows().values() if r["id"] != cid]
        with open(path, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in keep))

    def answer(self, words="a: alone", cid="Q2"):
        self.run_ok([DESK, "answer", cid, words])

    def broken_log(self):
        """The log can be read but not written, as after a crash between the two writes. Returns the undo."""
        path = mesh.decisions_log_path()
        open(path, "a").close()
        os.chmod(path, 0o444)
        return lambda: os.chmod(path, 0o644)


class Rows(Base):
    def test_a_store_call_gets_one_row_that_says_where_and_how(self):
        self.elsewhere("Q2", SAID, "--where", "a call", "--given")
        row, stored = self.line(), self.rows()["Q2"]
        self.assertEqual(stored["status"], KIND)
        self.assertEqual({k: row.get(k) for k in ("id", "at", "asker", "verbatim", "kind", "by", "where", "how")},
                         {"id": "Q2", "at": stored["answeredAt"], "asker": "lane-a", "verbatim": SAID, "kind": KIND,
                          "by": KIND, "where": "a call", "how": "given"})
        self.assertTrue(row["reportedBy"])
        self.assertTrue(row["elsewhereId"])
        for key in ("action", "deliveryId", "derivedFrom", "amend"):
            self.assertNotIn(key, row)
        self.assertNotIn("pendingAnswerLog", stored)

    def test_the_row_keeps_the_shape_older_kits_refuse(self):
        # A box may read this log with an older kit, which knows only `by` and `kind`. Neither may name a sender.
        self.elsewhere("Q2", SAID)
        row = self.line()
        self.assertEqual((row["by"], row["kind"]), (KIND, KIND))
        self.assertNotIn(row["by"], (mesh.HUMAN, mesh.desk_name()))
        self.assertFalse(row.get("action"), "readers skip a row with an action, so an earlier answer would still count")

    def test_a_reporter_who_does_not_say_gets_unknown(self):
        self.elsewhere()
        row = self.line()
        self.assertEqual((row["where"], row["how"]), ("unknown", "unknown"))

    def test_an_answer_worked_out_from_an_earlier_one_names_that_call(self):
        self.run_ok([DESK, "take", "Q1"])
        self.answer("a", "Q1")
        self.elsewhere("Q2", "b, as in Q1", "--derived-from", "Q1")
        self.assertEqual((self.line()["how"], self.line()["derivedFrom"]), ("derived", "Q1"))

    def test_a_bad_option_closes_nothing(self):
        for more in (("--derived-from", "Q99"), ("--derived-from", "Q1"), ("--derived-from", "Q2"), ("--where", " "),
                     ("--given", "--derived-from", "Q1"), ("--typed",)):
            with self.subTest(more):
                self.elsewhere("Q2", SAID, *more, ok=False)
                self.assertEqual((self.rows()["Q2"]["status"], self.item()["status"], self.lines()), ("open", "open", []))

    def test_the_options_are_for_an_answer_given_elsewhere_only(self):
        p = self.sh([sys.executable, mesh.__file__, "decision", "mark", "Q2", "a", "answered", "--where", "a call"])
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.rows()["Q2"]["status"], "open")

    def test_a_retry_writes_no_second_row(self):
        self.elsewhere()
        self.elsewhere(ok=False)  # already closed
        self.upkeep()
        self.upkeep()
        self.line()

    def test_a_crash_after_the_store_write_leaves_the_row_to_upkeep(self):
        undo = self.broken_log()
        self.elsewhere()
        self.assertEqual(self.rows()["Q2"]["status"], KIND)
        undo()
        self.upkeep()
        self.upkeep()
        self.assertEqual(self.line()["verbatim"], SAID)
        self.assertNotIn("pendingAnswerLog", self.rows()["Q2"])

    def test_a_crash_after_the_log_write_does_not_repeat_the_row(self):
        with mock.patch.object(mesh, "_recover_answer_logs"):
            mesh.mark_decision("Q2", SAID, {"via": "desk"}, status=KIND)
        pending = self.rows()["Q2"]["pendingAnswerLog"]
        mesh.append_once(mesh.decisions_log_path(), pending[0], "elsewhereId")
        self.upkeep()
        self.line()
        self.assertNotIn("pendingAnswerLog", self.rows()["Q2"])

    def test_a_call_only_on_the_desk_gets_one_row(self):
        self.desk_only()
        self.elsewhere("Q2", SAID, "--where", "a call")
        self.assertEqual((self.item()["status"], self.item()["answer"]), (KIND, SAID))
        self.elsewhere("Q2", SAID)
        self.upkeep()
        row = self.line()
        self.assertEqual((row["asker"], row["verbatim"], row["where"], row["kind"]), ("lane-a", SAID, "a call", KIND))

    def test_a_desk_call_recovers_after_a_crash_and_a_changed_answer_gets_its_own_row(self):
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere()
        undo()
        self.upkeep()
        self.line()
        self.elsewhere("Q2", "b, on second thought")
        self.upkeep()
        self.assertEqual([r["verbatim"] for r in self.lines()], [SAID, "b, on second thought"])

    def test_a_desk_answer_after_a_crash_lands_after_the_reported_row(self):
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere()
        undo()
        self.edit_goal(lambda items: [i.update(status="open") for i in items if i["id"] == "Q2"])
        self.answer("b")
        self.upkeep()
        self.assertEqual([r.get("kind") == KIND for r in self.lines()], [True, False])

    def test_a_past_desk_item_is_never_filled_in(self):
        self.desk_only()
        self.edit_goal(lambda items: [i.update(status=KIND, answer=SAID, answeredAt="2026-01-01T00:00:00Z")
                                      for i in items if i["id"] == "Q2"])
        self.upkeep()
        self.assertEqual(self.lines(), [])

    def test_a_past_store_row_is_never_filled_in(self):
        mesh.update_decision("Q2", lambda r: r.update(status=KIND, answer=SAID, answeredAt="2026-01-01T00:00:00Z"))
        self.upkeep()
        self.assertEqual(self.lines(), [])

    def test_added_words_keep_the_mark(self):
        self.elsewhere("Q2", SAID, "--where", "a call", "--given")
        self.run_ok([DESK, "amend", "Q2", "and tag it"])
        first, added = self.lines()
        self.assertEqual((added["amend"], added["amended"], added["verbatim"]),
                         (True, "and tag it", SAID + " | amended: and tag it"))
        for row in (first, added):
            self.assertEqual((row["kind"], row["by"], row["where"], row["how"]), (KIND, KIND, "a call", "given"))
        self.assertFalse(mesh.answer_signed(added, self.rows()["Q2"]))

    def test_added_words_land_after_a_row_a_crash_held_back(self):
        undo = self.broken_log()
        self.elsewhere()
        undo()
        self.run_ok([DESK, "amend", "Q2", "and tag it"])
        self.upkeep()
        self.assertEqual([bool(r.get("amend")) for r in self.lines()], [False, True])

    def test_an_answer_taken_back_gets_its_own_row_even_when_the_first_was_held_back(self):
        undo = self.broken_log()
        self.elsewhere()
        undo()
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.upkeep()
        first, back = self.lines()
        self.assertNotIn("takenBack", first)
        self.assertEqual((back["takenBack"], back["verbatim"], back["takenBackAnswer"], back["kind"], back["by"]),
                         (True, "", SAID, KIND, KIND))
        self.assertNotIn("Q2", decisions.latest_log())
        self.assertNotIn("Q2", glance.answers())
        self.assertNotIn("Q2", reground.latest_log(reground.log_rows()[0]))

    def test_a_held_back_row_does_not_void_the_card_on_screen(self):
        self.elsewhere()
        mesh.update_decision("Q2", mesh.reopen_decision)
        row = self.rows()["Q2"]
        self.assertTrue(row["pendingAnswerLog"])
        shown = {"epoch": 1, "displayed": 1}
        before = mesh.decision_version(row), queue.receipt_for(["Q2"], {"Q2": row}, {}, shown)
        self.upkeep()
        row = self.rows()["Q2"]
        self.assertNotIn("pendingAnswerLog", row)
        self.assertEqual((mesh.decision_version(row), queue.receipt_for(["Q2"], {"Q2": row}, {}, shown)), before)

    def test_both_orders_after_a_reopen(self):
        self.answer("a")
        self.assertTrue(watch_repos._authentic(self.rows()["Q2"])[0], "control: a typed answer counts")
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.edit_goal(lambda items: [i.update(status="open") for i in items if i["id"] == "Q2"])
        self.elsewhere("Q2", "a")
        self.assertFalse(watch_repos._authentic(self.rows()["Q2"])[0])
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.edit_goal(lambda items: [i.update(status="open") for i in items if i["id"] == "Q2"])
        self.answer("a")
        self.assertTrue(watch_repos._authentic(self.rows()["Q2"])[0], "a new typed answer counts again")
        rows = self.lines()
        self.assertEqual([(r.get("kind") == KIND, bool(r.get("takenBack"))) for r in rows],
                         [(False, False), (True, False), (True, True), (False, False)])

    def test_the_doctor_says_when_it_closes_a_call_without_a_row(self):
        self.edit_goal(lambda items: [i.update(status=KIND, answer=SAID, answeredAt="2026-01-01T00:00:00Z")
                                      for i in items if i["id"] == "Q2"])
        said = [a for a in doctor.apply()[1] if "Q2" in a]
        self.assertEqual(len(said), 1, said)
        self.assertIn("closed", said[0])
        self.assertIn("no answers-log row", said[0])
        self.upkeep()
        self.assertEqual((self.rows()["Q2"]["status"], self.lines()), (KIND, []))

    def report_under_the_desk_id(self):
        """The desk has the call under another id, and the report is put in under that one."""
        self.edit_goal(lambda items: [i.update(id="Q900", short="mesh Q2 alone or bundle") for i in items if i["id"] == "Q2"])
        self.elsewhere("Q900")

    def rename_answered_call(self):
        """The call as an older doctor left it: the renamed desk copy joined to its row, and the call closed. It is
        built by hand, because today's doctor joins the two and leaves the call open."""
        self.report_under_the_desk_id()
        copy = self.item("Q900")
        doctor.apply()
        self.assertEqual(mesh.get_decision("Q2")["status"], "open")
        line = copy["elsewhereLine"]

        def closed(row):
            row.pop("sameCallIds", None)
            row.update(status=KIND, answer=copy["answer"], answeredAt=copy["answeredAt"], givenAt=copy["answeredAt"],
                       via="doctor", aliases=["Q900"], answerElsewhere=dict(
                           {k: line[k] for k in ("where", "how", "reportedBy")}, loggedAs="Q900"))

        mesh.update_decision("Q2", closed)
        joined = dict(copy, id="Q2", aliases=["Q900"], options=self.rows()["Q2"]["options"])
        self.edit_goal(lambda items: items.__setitem__(
            next(n for n, i in enumerate(items) if i["id"] == "Q2"), joined))

    def test_words_added_to_a_renamed_call_carry_only_the_row_fields(self):
        self.rename_answered_call()
        mesh.amend_decision("Q2", "and today")
        self.assertNotIn("loggedAs", json.dumps(self.log_lines()))
        self.assertEqual(self.line()["kind"], KIND)

    def test_the_doctor_rebuilds_a_lost_row_of_a_renamed_call(self):
        self.rename_answered_call()
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            kept = [ln for ln in f if ln.strip() and json.loads(ln)["id"] != "Q2"]
        with open(path, "w") as f:
            f.writelines(kept)
        doctor.apply()
        self.upkeep()
        self.assertEqual(mesh.get_decision("Q2")["aliases"], ["Q900"])
        self.assertEqual(len(self.lines("Q900") + self.lines("Q2")), 1)
        mesh.amend_decision("Q2", "and today")  # the rebuilt row is whole, so it can still be changed

    def test_an_answer_taken_back_after_the_doctor_renamed_the_call(self):
        self.rename_answered_call()
        self.edit_goal(lambda items: [i.update(status="open") for i in items if i["id"] == "Q2"])
        doctor.apply()
        self.assertEqual(mesh.get_decision("Q2")["status"], KIND)  # its report is logged, so the doctor leaves it
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.upkeep()
        self.assertEqual((mesh.get_decision("Q2")["status"], mesh.get_decision("Q2")["aliases"]), ("open", ["Q900"]))
        for latest in (decisions.latest_log(), glance.answers()):
            self.assertFalse({"Q2", "Q900"} & set(latest), latest)
        self.assertEqual([bool(r.get("takenBack")) for r in self.lines("Q900")], [False, True])

    def test_a_renamed_call_left_open_closes_on_the_same_report_under_the_id_it_has_now(self):
        self.report_under_the_desk_id()
        doctor.apply()
        self.assertEqual((mesh.get_decision("Q2")["status"], self.item("Q2")["status"]), ("open", "open"))
        self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]])
        self.elsewhere("Q2")
        self.upkeep()
        for run in range(3):  # as the report left it, then after each of two doctor runs
            if run:
                doctor.apply()
            self.assertEqual((mesh.get_decision("Q2")["status"], self.item("Q2")["status"]), (KIND, KIND))
            self.assertNotIn("Q2", [c["id"] for c in decisions.open_cards()[0]])

    def test_an_amended_answer_from_before_there_were_rows_is_taken_back(self):
        mesh.update_decision("Q2", lambda r: r.update(status=KIND, answer="a: alone", answeredAt=mesh.now()))
        mesh.amend_decision("Q2", "and today")
        self.assertEqual(self.line()["kind"], KIND)
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.upkeep()
        self.assertNotIn("Q2", decisions.latest_log())
        self.assertTrue(self.lines()[-1]["takenBack"])

    def test_a_saved_row_of_another_call_is_not_written(self):
        undo = self.broken_log()
        self.elsewhere()
        undo()
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        for row in rows:
            for line in row.get("pendingAnswerLog") or []:
                line["id"] = "Q1"
        with open(path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
        try:
            self.upkeep()
        except (OSError, ValueError):
            pass
        self.assertEqual(self.lines("Q1"), [])

    def test_a_made_up_kind_of_answer_is_refused_before_it_is_saved(self):
        with self.assertRaises(ValueError):
            decisions.pick("Q2", text="alone", kind="made-up")
        self.assertEqual(mesh.get_decision("Q2")["status"], "open")

    def test_the_doctor_carries_a_saved_row_over_once(self):
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere("Q2", SAID, "--where", "a call")
        undo()
        doctor.apply()
        self.upkeep()
        self.assertEqual(self.line()["where"], "a call")
        self.assertEqual(self.rows()["Q2"]["status"], KIND)

    def test_a_held_back_report_never_clears_damage_after_a_typed_answer(self):
        undo = self.broken_log()
        self.elsewhere("Q2", "a: alone")
        mesh.update_decision("Q2", mesh.reopen_decision)
        self.edit_goal(lambda items: next(i for i in items if i["id"] == "Q2").update(status="open", answer=None))
        self.answer("a: alone")
        undo()
        with open(mesh.decisions_log_path(), "a") as f:
            f.write('{"id": "Q2", "amend": true, "verbatim": "a: alone | amended: no\n')
        for run in range(3):
            with self.subTest(upkeeps=run), self.assertRaises(mesh.UnverifiedDecisionAnswer):
                mesh.effective_answer_row(mesh.get_decision("Q2"))
            self.upkeep()
        self.assertEqual([bool(r.get("takenBack")) for r in mesh.answer_log().rows], [False, True])

    def test_a_report_after_its_own_torn_line_is_still_read(self):
        with open(mesh.decisions_log_path(), "a") as f:
            f.write('{"id": "Q2", "verbatim": "a: al\n')
        self.elsewhere("Q2", "a: alone")
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision("Q2"))["answer"], "a: alone")
        self.assertEqual(decisions.latest_log()["Q2"]["kind"], KIND)

    def test_a_damaged_id_beside_the_answer_does_not_stop_a_reopen(self):
        for bad in (5, ["Q2"], {}, "Q1", None):
            with self.subTest(bad):
                row = {"id": "Q2", "from": "lane-a", "status": KIND, "answer": "a: alone", "answeredAt": mesh.now(),
                       "answerElsewhere": dict(mesh.elsewhere_facts(), loggedAs=bad)}
                mesh.reopen_decision(row)
                self.assertEqual([line["id"] for line in row["pendingAnswerLog"]], ["Q2"])
                self.assertTrue(mesh._valid_recovery(row))

    def test_a_saved_desk_row_of_another_call_is_not_written(self):
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere("Q2", "a: alone")
        undo()
        self.edit_goal(lambda items: next(i for i in items if i["id"] == "Q2")["elsewhereLine"].update(id="Q1"))
        self.upkeep()
        self.assertEqual(self.log_lines(), [])
        self.elsewhere("Q2", "b: another answer")
        self.upkeep()
        self.assertEqual(self.lines("Q1"), [])
        self.assertEqual(self.line()["verbatim"], "b: another answer")

    def test_a_report_never_lands_on_a_typed_answer_that_cannot_be_checked(self):
        self.answer("a: alone")
        def log():
            with open(mesh.decisions_log_path()) as f:
                return f.read()
        whole = log()
        with open(mesh.decisions_log_path(), "a") as f:
            f.write('{"id": "Q2", "amend": true, "verbatim": "a: alone | amended: no\n')
        torn = log()
        item = self.item()
        self.elsewhere("Q2", "b: bundle", ok=False)
        self.upkeep()
        self.assertEqual(log(), torn)
        self.assertEqual(self.item(), item)
        with open(mesh.decisions_log_path(), "w") as f:
            f.write(whole)
        row = mesh.effective_answer_row(mesh.get_decision("Q2"))
        self.assertEqual((row["status"], row["answer"]), ("answered", "a: alone"))

    def store_row_appears_midway(self, log=True, **fields):
        """The call gets a store row after its desk item is closed and before the line is in the log."""
        row = self.rows()["Q2"]
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere("Q2", "b: bundle")
        undo()
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write(json.dumps(dict(row, **fields)) + "\n")
        return log and self.sh([sys.executable, os.path.join(ROOT, "lib", "fleet_mesh.py"), "decision", "log-elsewhere", "Q2"])

    def test_an_open_store_row_that_appears_midway_does_not_lose_the_line(self):
        p = self.store_row_appears_midway()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        first = self.line()
        self.assertEqual(first["verbatim"], "b: bundle")
        self.elsewhere("Q2", "b: bundle")
        self.upkeep()
        self.assertEqual(self.line(), first)
        self.assertEqual(self.rows()["Q2"]["status"], KIND)
        self.assertEqual(self.rows()["Q2"]["answeredAt"], first["at"])

    def test_a_report_after_a_revise_gets_its_own_line(self):
        self.store_row_appears_midway()
        first = self.line()

        def revise(row):
            row.update(rev=2, revisions=[{"rev": 2, "at": "2099-01-01T00:00:00Z", "why": "new facts"}])
        mesh.update_decision("Q2", revise)
        self.elsewhere("Q2", "b: bundle")
        self.upkeep()
        self.assertEqual([line == first for line in self.lines()], [True, False])

    def test_a_report_still_waiting_is_logged_ahead_of_a_typed_answer(self):
        self.store_row_appears_midway(log=False)
        self.answer("a: alone")
        self.upkeep()
        self.assertEqual([(line["verbatim"], mesh.is_elsewhere(line)) for line in self.lines()],
                         [("b: bundle", True), ("a: alone", False)])
        row = mesh.effective_answer_row(mesh.get_decision("Q2"))
        self.assertEqual((row["status"], row["answer"]), ("answered", "a: alone"))

    def test_a_report_still_waiting_is_logged_ahead_of_another_report(self):
        self.store_row_appears_midway(log=False)
        self.elsewhere("Q2", "a: alone")
        self.upkeep()
        self.assertEqual([line["verbatim"] for line in self.lines()], ["b: bundle", "a: alone"])

    def test_an_answered_store_row_that_appears_midway_gets_no_report(self):
        p = self.store_row_appears_midway(status="answered", answer="a: alone")
        self.assertIn("already answered", p.stdout + p.stderr)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.lines(), [])

    def test_a_typed_desk_answer_does_not_write_a_saved_row_of_another_call(self):
        self.desk_only()
        undo = self.broken_log()
        self.elsewhere("Q2", "a: alone")
        undo()
        self.edit_goal(lambda items: next(i for i in items if i["id"] == "Q2").update(status="open", answer=None))
        self.edit_goal(lambda items: next(i for i in items if i["id"] == "Q2")["elsewhereLine"].update(id="Q1"))
        self.answer("a: alone")
        self.assertEqual(self.lines("Q1"), [])
        self.assertEqual(self.line()["verbatim"], "a: alone")

    def test_the_board_and_the_info_pane_mark_it(self):
        self.elsewhere("Q2", "a: alone", "--where", "a <call>")
        self.assertEqual([r["reported"] for r in ui.route_state()["log"]], ["a <call>"])
        self.assertIn("a: alone (answered elsewhere: a &lt;call&gt;)", ui.route_page("t"))
        self.assertEqual(glance.answers()["Q2"][1], "a: alone (answered elsewhere)")
        self.run_ok([DESK, "take", "Q1"])
        self.answer("a", "Q1")
        self.assertEqual([r["reported"] for r in ui.route_state()["log"] if r["id"] == "Q1"], [None])
        self.assertNotIn("elsewhere", glance.answers()["Q1"][1])

    def test_lists_show_it_as_answered_elsewhere(self):
        self.elsewhere("Q2", "a", "--where", "a call")
        row = next(r for r in decisions.called_list() if r["id"] == "Q2")
        self.assertEqual((row["badge"], row["kind"], row["retry"], row["where"]), ("elsewhere", KIND, False, "a call"))
        recent = next(r for r in decisions.recent() if r["id"] == "Q2")
        self.assertEqual((recent["pick"], recent["kind"]), ("a", KIND))
        self.assertTrue(any("answered elsewhere" in ln for ln in decisions.Tui(None).called_lines()))

    def test_it_is_never_offered_again_as_a_found_answer(self):
        self.elsewhere("Q2", "alone")
        mesh.call_tool("decision_open", {"from": "lane-c", "question": TD.Q2, "options": ["alone", "bundle"]})
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            json.dump({"refreshSources": [{"kind": "jsonl", "path": mesh.decisions_log_path(), "label": "log"}]}, f)
        self.assertNotIn("alone", json.dumps(decisions.refresh_all().get("found")))


class Readers(Base):
    AT = "2026-12-20T10:00:05Z"

    def shapes(self, words):
        """name -> (the log row, the reader may act on it)"""
        signed = {"id": "Q7", "at": self.AT, "asker": "WATCH", "verbatim": words, "by": "DECISIONS", "caller": "decide",
                  "kind": "pick"}
        given = dict(signed, by=KIND, kind=KIND, where="unknown", how="given", reportedBy="DECISIONS", elsewhereId="e1")
        out = {"typed": (signed, True), "typed, no kind (older kit)": ({k: v for k, v in signed.items() if k != "kind"}, True),
               "given": (given, False), "derived": (dict(given, how="derived", derivedFrom="Q3"), False),
               "unknown": (dict(given, how="unknown"), False),
               "added words": (dict(given, amend=True, amended="x", amendmentId="m1"), False),
               "taken back": (dict(given, takenBack=True), False),
               "elsewhere kind on a signed row": (dict(signed, kind=KIND), False),
               "elsewhere key on a signed row": (dict(signed, elsewhereId="e1"), False)}
        for kind in (None, "", 7, ["pick"], "Pick", "answered-elsewher"):
            out["damaged kind %r" % (kind,)] = (dict(signed, kind=kind), False)
        return out

    def check(self, name, reader, options, words, accepted, statuses=(KIND,)):
        call = {"id": "Q7", "at": self.AT, "from": "WATCH", "question": "Take sample/one?", "options": options, "rev": 1,
                "status": "answered", "answer": words, "answeredAt": self.AT, "via": "desk", "answeredRev": 1,
                "answerCaller": "decide"}
        for shape, (line, counts) in self.shapes(words).items():
            for status in ("answered",) + statuses:
                with self.subTest(reader=name, shape=shape, status=status):
                    row = dict(call, status=status)
                    with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
                        f.write(json.dumps(row) + "\n")
                    with open(mesh.decisions_log_path(), "w") as f:
                        f.write(json.dumps(line) + "\n")
                    self.assertEqual(accepted(reader(row)), counts and status == "answered")

    def test_the_signature_check(self):
        for shape, (line, counts) in self.shapes("a").items():
            for row in (None, {"answerCaller": "decide"}):
                with self.subTest(shape):
                    self.assertEqual(mesh.answer_signed(line, row), counts)
        human = {"id": "Q7", "verbatim": "a", "by": mesh.HUMAN, "caller": "fleet-pane", "kind": "own"}
        self.assertTrue(mesh.answer_signed(human, {"answerCaller": "fleet-pane"}), "control")
        self.assertFalse(mesh.answer_signed(dict(human, kind=KIND), {"answerCaller": "fleet-pane"}))

    def test_an_answer_from_the_page_needs_a_known_kind_and_status_too(self):
        row = {"id": "Q7", "via": "ui", "answerKind": "pick", "status": "answered", "answer": "a", "answeredAt": self.AT,
               "answerCaller": "decide"}
        self.assertFalse(watch_repos._authentic(row)[0], "no line in the decisions log")
        with open(mesh.decisions_log_path(), "w") as f:
            f.write(json.dumps({"id": "Q7", "at": self.AT, "verbatim": "a", "by": "DECISIONS", "caller": "decide",
                                "kind": "pick", "via": "ui"}) + "\n")
        self.assertTrue(watch_repos._authentic(row)[0], "control")
        for change in ({"status": KIND}, {"answerKind": KIND}, {"answerKind": "Pick"}, {"status": "open"}):
            with self.subTest(change):
                self.assertFalse(watch_repos._authentic(dict(row, **change))[0])

    def test_watched_repos(self):
        count = iter(range(1000))

        def read(row):
            pending = {"changes": [{"account": "github:sample%d" % next(count), "add": ["sample/one"], "drop": []}]}
            return watch_repos.apply_answer(self.state, pending, row)[0]
        opts = watch_repos.OPTIONS
        self.check("watched repos", read, opts, "a: " + opts[0], lambda by: by is not None)

    def test_pr_repos(self):
        def read(row):
            with open(os.path.join(self.state, "watch.json"), "w") as f:
                json.dump({"prSweep": {"repos": []}}, f)
            pr_repos.apply_answer(self.state, {"offered": ["sample/one"]}, row)
            with open(os.path.join(self.state, "watch.json")) as f:
                return json.load(f)["prSweep"]["repos"]
        opts = pr_repos.OPTIONS
        self.check("PR repos", read, opts, "a: " + opts[0], bool)

    def test_inbox_sources(self):
        changed = []

        def read(row):
            path = sources.paths()["ask"]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"pending": {"callId": "Q7", "rows": [
                    {"op": "+", "kind": "mail", "ref": "x", "id": "x", "name": "x"}]}}, f)
            changed.clear()
            with mock.patch.object(sources, "_change", lambda *a, **k: changed.append(a)), \
                    mock.patch.object(sources, "_key", lambda r: "k"):
                sources._settle({})
            return list(changed)
        self.check("inbox sources", read, ["accept all: x", "keep as is"], "a: accept all: x", bool)

    def test_account_routing(self):
        def read(row):
            ask = {"call": "Q7", "state": "open"}
            routing._read_answer(ask)
            return ask.get("choice")
        first = routing.OPTIONS[0]
        self.check("account routing", read, routing.OPTIONS,
                   "a: " + (first if isinstance(first, str) else first["text"]), bool)

    def test_task_calls(self):
        def read(row):
            with mock.patch.object(decisions, "calls_meta", lambda: {"Q7": {"kind": "task-candidate"}}), \
                    mock.patch.object(decisions, "_settle_task", lambda *a: ("SENT", [])), \
                    mock.patch.object(decisions.mesh, "answer_rule_since", lambda: "2026-01-01T00:00:00Z"), \
                    mock.patch.object(decisions, "_follow_amendments", lambda: []):
                return any(r["forwarded"] for r in decisions.forward_answered())
        self.check("task calls", read, ["yes", "no"], "a: yes", bool)

    def test_a_task_call_with_only_a_reported_line_stays_to_be_read(self):
        def read(row):
            meta = {"Q7": {"kind": "task-candidate"}}
            with mock.patch.object(decisions, "calls_meta", lambda: meta), \
                    mock.patch.object(decisions, "_mark_settled", lambda *a: self.fail("settled")), \
                    mock.patch.object(decisions, "_follow_amendments", lambda: []):
                return decisions.forward_answered()
        call = {"id": "Q7", "at": self.AT, "from": "WATCH", "question": "Take it?", "options": ["yes", "no"], "rev": 1,
                "status": "answered", "answer": "a: yes", "answeredAt": self.AT, "answerCaller": "decide"}
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps(call) + "\n")
        with open(mesh.decisions_log_path(), "w") as f:
            f.write(json.dumps(self.shapes("a: yes")["given"][0]) + "\n")
        got = read(call)
        self.assertEqual([(e["forwarded"], e.get("unverified")) for e in got], [(False, True)], got)

    def test_a_new_answer_needs_a_line_of_its_own(self):
        caller = mesh.DECIDE_CALLERS[0]
        row = {"id": "Q7", "from": "lane-a", "status": "answered", "answer": "b: no", "answeredAt": self.AT,
               "answerCaller": caller, "options": ["yes", "no"], "answerKind": "pick"}
        typed = {"id": "Q7", "at": self.AT, "asker": "lane-a", "verbatim": "b: no", "kind": "pick",
                 "by": mesh.desk_name(), "caller": caller}
        facts = mesh.elsewhere_facts(given=True, caller=caller)
        reported = mesh.elsewhere_line("Q7", "lane-a", "b: no", self.AT, facts)
        back = mesh.elsewhere_line("Q7", "lane-a", "", self.AT, dict(facts, takenBack=True))
        for name, lines, verdict in (("typed", [typed], "route"), ("reported", [reported], "desk"),
                                     ("taken back", [back], "desk"), ("typed, then a late line", [typed, back], "route")):
            with self.subTest(name):
                with open(mesh.decisions_log_path(), "w") as f:
                    f.writelines(json.dumps(line) + "\n" for line in lines)
                got = decisions._new_answer("Q7", decisions._answer_key("Q7", row), row, [row], [])
                self.assertEqual((got[0], got[2]), (verdict, "b: no"))

    def test_ask_exits_one(self):
        self.assertEqual(decisions.answer_code("a", "pick", ["yes", "no"]), 0, "control")
        self.assertEqual(decisions.answer_code("a", KIND, ["yes", "no"]), 1)
        self.elsewhere("Q2", "alone")
        out = mock.Mock()
        self.assertEqual(decisions.ask(TD.Q2, ["alone", "bundle"], None, False, 1, False, out=out), 1)


if __name__ == "__main__":
    unittest.main()
