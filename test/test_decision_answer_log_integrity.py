"""A damaged amendment must never make an earlier answer actionable."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from lane_env import run_as_person, without_note  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
sys.path.insert(0, str(ROOT / "lib"))
import fleet_decisions as desk  # noqa: E402
import fleet_decisions_doctor as doctor  # noqa: E402
import fleet_pr_grant as pr_grant  # noqa: E402
import fleet_learn as learn  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_watch_repos as watch_repos  # noqa: E402


OPENED = "2026-01-01T00:00:00Z"
ANSWERED = "2026-01-01T00:01:00Z"
AMENDED = "2026-01-01T00:02:00Z"
YES = "a: Yes"
NO = "b: No"
QUESTION = "Choose a widget color?"
WITHDRAW = "no, withdraw it"


def record(**fields):
    return json.dumps(fields).encode() + b"\n"


class AnswerLogIntegrity(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        env = patch.dict(os.environ, {
            "HOME": directory.name, "FLEET_STATE": directory.name,
            "FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide", "FLEET_DECIDE": "DECIDE",
            "FLEET_DESK_GOAL": str(self.state / "desk.goal.json"),
            "FLEET_TMUX_SOCKET": "decision-log-integrity-%d" % os.getpid(), "FLEET_SIDE": "",
            "FLEET_DECISION_EXTRA": "{}",
        })
        env.start()
        self.addCleanup(env.stop)
        roster = {lane: {"name": lane, "role": role, "status": "live", "pane": "", "cli": "claude"}
                  for lane, role in (("DECIDE", "decide"), ("ASK", "worker"), ("OTHER", "worker"))}
        (self.state / "roster.json").write_text(json.dumps(roster), encoding="utf-8")
        self.store = self.state / "decisions.jsonl"
        self.log = self.state / "decisions-log.jsonl"
        self.goal = self.state / "desk.goal.json"

    def seed(self, damaged=b"", *, logs=None, aliases=(), answer=YES, status="answered", receipt=True):
        call = {"id": "Q1", "from": "ASK", "status": status, "question": QUESTION,
                "options": ["Yes", "No"], "at": mesh.now(), "answer": answer, "answeredAt": ANSWERED,
                "laneCall": True, "aliases": list(aliases)}
        other = {"id": "Q10", "from": "OTHER", "status": "answered", "question": "Keep this one?",
                 "answer": "Use a bounded cache to keep builds repeatable", "at": OPENED, "answeredAt": ANSWERED, "laneCall": True}
        if receipt:
            for row in (call, other):
                mesh.queue_decision_delivery(row, "DECIDE")
        self.store.write_bytes(record(**call) + record(**other))
        self.goal.write_bytes(record(openCalls=[call]))
        self.log.write_bytes(logs if logs is not None else (
            record(id="Q1", verbatim=answer, at=ANSWERED) + damaged
            + record(id="Q10", verbatim=other["answer"], at=ANSWERED)))
        return call

    def desk_amend(self, words):
        return subprocess.run(
            [str(ROOT / "skills/running-the-decisions-desk/desk.sh"), "amend", "Q1", words],
            env={**os.environ, "FLEET_GOAL_BIN": str(ROOT / "bin/fleet-goal")}, check=True,
            capture_output=True, text=True, timeout=15,
        )

    def inbox(self, lane="ASK"):
        return [item["text"] for item in mesh._parse_lines(str(self.state / "inbox" / (lane + ".jsonl")))]

    def assert_held(self):
        self.assertNotIn("Q1", mesh.latest_decision_answers())
        self.assertIn("Q10", mesh.latest_decision_answers())
        with self.assertRaises(mesh.UnverifiedDecisionAnswer):
            mesh.effective_answer_row(mesh.get_decision("Q1"))
        with self.assertRaisesRegex(mesh.Refused, "damaged decisions log line"):
            desk.retry("Q1")
        with contextlib.redirect_stderr(io.StringIO()):
            desk.recover_answer_deliveries()
        mesh.retry_pending_decision_deliveries()
        self.assertEqual(self.inbox(), [])
        self.assertEqual(len(self.inbox("OTHER")), 1)
        self.assertNotIn("Q1", mesh.latest_decision_answers())

    def test_torn_log_holds_only_the_whole_named_id(self):
        self.seed(b'{"id":"Q1","amend":true,"verbatim":"no, with\n')
        self.assert_held()

    def test_invalid_utf8_withdrawal_holds_the_alias(self):
        self.seed(b'{"id":"Q11","amend":true,"verbatim":"\xff"}\n', aliases=["Q11"])
        self.assert_held()

    def test_wrong_type_id_holds_the_named_call(self):
        self.seed(record(id=["Q1"], amend=True, verbatim=WITHDRAW))
        self.assert_held()

    def test_wrong_type_amendment_fields_hold_the_named_call(self):
        for fields in ({"amend": 0, "verbatim": WITHDRAW}, {"amend": True, "verbatim": [WITHDRAW]}):
            with self.subTest(fields=fields):
                self.seed(record(id="Q1", **fields))
                with self.assertRaises(mesh.UnverifiedDecisionAnswer):
                    mesh.effective_answer_row(mesh.get_decision("Q1"))
                self.assertNotIn("Q1", mesh.latest_decision_answers())

    def test_grant_refuses_a_withdrawal_with_a_wrong_type_id(self):
        call = self.seed(record(id=["Q1"], amend=True, verbatim=WITHDRAW))
        with self.assertRaisesRegex(pr_grant.Refused, "may affect Q1"):
            pr_grant.latest_answer(call)

    def test_doctor_does_not_restore_a_held_answer_from_the_desk(self):
        self.seed(logs=record(id="Q1", verbatim=YES, at=ANSWERED) + b'{"id":"Q1","amend":true,',
                  status="open", answer=None, receipt=False)
        goal = json.loads(self.goal.read_text(encoding="utf-8"))
        goal["openCalls"][0].update(status="answered", answer=YES)
        self.goal.write_text(json.dumps(goal), encoding="utf-8")
        with patch.dict(os.environ, {"FLEET_GOAL_BIN": str(ROOT / "bin/fleet-goal")}):
            _, actions, _, _ = doctor.apply()
        self.assertTrue(any("ghost Q1 left for repair" in line for line in actions), actions)
        self.assertEqual(mesh.get_decision("Q1")["status"], "open")

    def test_unnamed_damage_holds_no_call(self):
        self.seed(b'{"amend":true,"verbatim":"no, with\n')
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"], YES)
        self.assertEqual(set(mesh.latest_decision_answers()), {"Q1", "Q10"})

    def test_forward_and_watch_do_not_act_on_held_pick(self):
        row = self.seed(logs=record(id="Q1", by="DECIDE", verbatim=YES, at=ANSWERED)
                        + b'{"id":"Q1","amend":true,\n')
        row.update(answerKind="pick", via="ui")
        self.store.write_bytes(record(**row))
        metadata = {"Q1": {"kind": next(iter(desk.TASK_KINDS))}}
        with patch.object(desk, "calls_meta", return_value=metadata), patch.object(desk, "_settle_task") as settle:
            self.assertFalse(desk.forward_answered()[0]["forwarded"])
            settle.assert_not_called()
        with patch.object(watch_repos, "_choice", return_value="accept"), patch.object(watch_repos, "change") as change:
            with self.assertRaises(mesh.UnverifiedDecisionAnswer):
                watch_repos.apply_answer(str(self.state), {"changes": [
                    {"account": "account", "add": ["example/widget"], "drop": []},
                ]}, row)
            change.assert_not_called()

    def test_retry_log_line_does_not_settle_earlier_damage(self):
        self.seed(logs=record(id="Q1", verbatim=YES, at=ANSWERED)
                  + b'{"id":"Q1","amend":true,\n'
                  + record(id="Q1", verbatim=YES, retry=True, at=AMENDED))
        with self.assertRaises(mesh.UnverifiedDecisionAnswer):
            mesh.effective_answer_row(mesh.get_decision("Q1"))

    def test_later_intact_answer_settles_earlier_damage(self):
        self.seed(logs=b'{"id":"Q1","amend":true,\n' + record(id="Q1", verbatim=YES, at=ANSWERED))
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"], YES)
        self.assertEqual(mesh.latest_decision_answers()["Q1"]["verbatim"], YES)

    def test_later_intact_amendment_settles_earlier_alias_damage(self):
        self.seed(logs=record(id="Q1", verbatim=YES, at=ANSWERED) + b'{"id":"Q11","amend":true,\n'
                  + record(id="Q1", verbatim=WITHDRAW, amend=True, at=AMENDED), aliases=["Q11"])
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"], WITHDRAW)
        self.assertEqual(mesh.latest_decision_answers()["Q1"]["verbatim"], WITHDRAW)

    def test_new_answer_to_a_held_call_is_delivered_once(self):
        self.seed(b'{"id":"Q1","amend":true,\n')
        self.goal.unlink()
        mesh.update_decision("Q1", mesh.reopen_decision)
        mesh.t_decision_answer({"id": "Q1", "answer": "b"})
        desk.retry("Q1")
        mesh.retry_pending_decision_deliveries()
        self.assertEqual([without_note(text) for text in self.inbox()], ["[answer Q1] " + NO])
        self.assertEqual(mesh.latest_decision_answers()["Q1"]["verbatim"], NO)
        # A brand-new tear after the replacement is a new hold, even with identical bytes.
        with self.log.open("ab") as stream:
            stream.write(b'{"id":"Q1","amend":true,\n')
        with self.assertRaises(mesh.UnverifiedDecisionAnswer):
            mesh.effective_answer_row(mesh.get_decision("Q1"))

    def test_manual_amend_can_settle_a_held_call(self):
        self.seed(logs=record(id="Q1", verbatim=YES, at=ANSWERED) + b'{"id":"Q1","amend":true,')
        self.goal.unlink()
        subprocess.run([str(ROOT / "bin/fleet-goal"), "new", str(self.goal), "--goal", "Run the decisions desk"],
                       check=True, capture_output=True, timeout=15)
        subprocess.run(
            [str(ROOT / "skills/running-the-decisions-desk/desk.sh"), "take", "Q1"],
            env={**os.environ, "FLEET_GOAL_BIN": str(ROOT / "bin/fleet-goal")}, check=True,
            capture_output=True, timeout=15,
        )
        goal = json.loads(self.goal.read_text(encoding="utf-8"))
        self.assertNotIn("answer", goal["openCalls"][0])
        self.desk_amend(WITHDRAW)
        # Run the desk's normal separate relay of the human's addendum.
        subprocess.run([str(ROOT / "bin/fleet"), "send", "ASK", "[answer Q1] amended: " + WITHDRAW],
                       check=True, capture_output=True, timeout=15)
        desk.retry("Q1")
        mesh.retry_pending_decision_deliveries()
        self.assertEqual(self.inbox(), ["[answer Q1] amended: " + WITHDRAW])
        self.assertEqual(mesh.latest_decision_answers()["Q1"]["verbatim"], YES + " | amended: " + WITHDRAW)

    def test_failed_store_write_on_answer_without_text(self):
        self.seed(logs=b"", answer=None, status="answered-elsewhere", receipt=False)
        self.assertIsNone(mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"])
        self.store.chmod(0o400)
        try:
            self.assertIn("only in the decisions log", self.desk_amend(WITHDRAW).stderr)
            self.assertIn(WITHDRAW, mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"] or "")
            self.assertIn("only in the decisions log", self.desk_amend("also stop the release").stderr)
        finally:
            self.store.chmod(0o600)
        self.assertEqual(desk.retry("Q1")["status"], "amended")
        self.assertIn(WITHDRAW, mesh.get_decision("Q1")["answer"])
        self.assertIn("also stop the release", mesh.get_decision("Q1")["answer"])
        self.goal.unlink()
        mesh.update_decision("Q1", mesh.reopen_decision)
        mesh.t_decision_answer({"id": "Q1", "answer": "a"})
        mesh.retry_pending_decision_deliveries()
        desk.retry("Q1")
        self.assertEqual([without_note(text) for text in self.inbox()], ["[answer Q1] " + YES])

    def test_cli_find_withholds_a_store_answer_instead_of_using_the_desk_copy(self):
        self.seed(logs=record(id="Q1", verbatim=YES, at=ANSWERED) +
                  record(id="Q1", amend=True, amendsIdentity={}, verbatim=WITHDRAW, at=AMENDED))
        goal = json.loads(self.goal.read_text(encoding="utf-8"))
        goal["openCalls"].append({"id": "Q2", "question": QUESTION, "status": "answered",
                                  "answer": "Keep the desk-only answer"})
        self.goal.write_text(json.dumps(goal), encoding="utf-8")
        output = subprocess.run([sys.executable, str(ROOT / "lib/fleet_decisions.py"), "find", QUESTION],
                                check=True, capture_output=True, text=True, timeout=15).stdout
        self.assertNotIn(YES, output)
        self.assertIn("Keep the desk-only answer", output)

    def test_space_only_timestamp_is_undated(self):
        self.seed(logs=record(id="Q1", amend=True, at=" \t ", verbatim=WITHDRAW))
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision("Q1"))["answer"], YES)

    def test_pick_reports_saved_but_not_delivered_if_held_after_store_commit(self):
        call = self.seed(logs=b"", status="open", answer=None, receipt=False)
        self.goal.unlink()
        mark = mesh.mark_decision
        def tear_after_mark(*args, **kwargs):
            committed = mark(*args, **kwargs)
            self.log.write_bytes(b'{"id":"Q1","amend":true,')
            return committed
        with patch.object(mesh, "mark_decision", side_effect=tear_after_mark):
            outcome = desk.pick(call["id"], option="a")
        self.assertEqual(outcome["status"], "saved, not delivered")
        self.assertIn("damaged decisions log line", outcome["notes"][0])
        self.assertEqual(mesh.get_decision("Q1")["answer"], YES)
        self.assertEqual(self.inbox(), [])

    def test_learn_sync_ignores_the_held_answer_but_keeps_its_neighbor(self):
        self.seed(b'{"id":"Q1","amend":true,"verbatim":"\xff"}\n')
        result = learn.sync()
        self.assertEqual(result["decisionsLog"]["skipped"], 2)
        refs = [item["source"]["ref"] for item in learn.items()]
        self.assertNotIn("Q1", refs)
        self.assertIn("Q10", refs)


if __name__ == "__main__":
    unittest.main()
