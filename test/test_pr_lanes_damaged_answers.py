#!/usr/bin/env python3
"""PR lanes can read other calls when amendment metadata is damaged."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import fleet_decisions_doctor as doctor  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_pr_lanes as pr_lanes  # noqa: E402


class DamagedAnswers(unittest.TestCase):
    def pending(self, fields, amendment_fields):
        answered_at = "2026-01-01T00:01:00Z"
        call = {"id": "Q1", "from": "lane-a", "status": "answered", "answer": "a: Yes",
                "answeredAt": answered_at, **fields}
        other = {"id": "Q2", "from": "lane-a", "status": "answered", "answer": "b: Wait"}
        amendment = {"id": "Q1", "at": "2026-01-01T00:02:00Z", "amend": True,
                     "verbatim": "No, withdraw it", **amendment_fields}
        registry_row = {"lane": "lane-a", "calls": ["Q1", "Q2"]}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"FLEET_STATE": directory}):
            state = Path(directory)
            (state / "decisions.jsonl").write_text(
                "\n".join(map(json.dumps, (call, other))) + "\n", encoding="utf-8")
            (state / "decisions-log.jsonl").write_text(json.dumps(amendment) + "\n", encoding="utf-8")
            results = pr_lanes.pending_calls("example/widget#1", registry_row, pr_lanes.decision_rows())
        for call in results:  # neither has a log line of its own, so a shown answer comes with a doubt
            doubt = call.pop("doubt", "")
            self.assertEqual("not on record" in doubt, call["status"] != "answer unavailable", call)
        self.assertEqual(results[1:], [{"id": "Q2", "status": "answered", "answer": "b: Wait"}])
        return results[0]

    def test_damaged_delivery_can_still_match_generation(self):
        self.assertEqual(self.pending({"answerDelivery": ["invalid"]}, {
            "amendmentId": "amend-1",
            "amendsIdentity": ["Q1", 1, "a: Yes", "2026-01-01T00:01:00Z", 0],
        }), {"id": "Q1", "status": "amended", "answer": "No, withdraw it"})

    def test_damaged_delivery_cannot_match_receipt_only_amendment(self):
        self.assertEqual(self.pending({"answerDelivery": ["invalid"]}, {
            "amendmentId": "amend-1", "amendsDeliveryId": "receipt-1",
        }), {"id": "Q1", "status": "answer unavailable", "answer": None})

    def test_damaged_history_cannot_match_generation(self):
        self.assertEqual(self.pending({"earlierAnswers": 3}, {
            "amendmentId": "amend-1",
            "amendsIdentity": ["Q1", 1, "a: Yes", "2026-01-01T00:01:00Z", 0],
        }), {"id": "Q1", "status": "answer unavailable", "answer": None})

    def test_legacy_amendment_only_needs_the_timestamp(self):
        self.assertEqual(self.pending({"earlierAnswers": 3}, {}),
                         {"id": "Q1", "status": "amended", "answer": "No, withdraw it"})

    def test_nontext_answer_is_withheld_by_the_pr_reader(self):
        self.assertEqual(self.pending({"answer": 5}, {}),
                         {"id": "Q1", "status": "answered", "answer": None})

    def test_malformed_proof_cannot_make_an_answer_current(self):
        identity = ["Q1", 1, "a: Yes", "2026-01-01T00:01:00Z", 0]
        cases = [
            ("stored amendment", {"answerAmendment": {"verbatim": 5}}, {}),
            ("answer timestamp", {"answeredAt": 5}, {}),
            ("revision", {"rev": True}, {"amendsIdentity": identity}),
            ("history entry", {"earlierAnswers": [False]}, {"amendsIdentity": identity[:-1] + [1]}),
            ("identity revision", {}, {"amendsIdentity": ["Q1", True, *identity[2:]]}),
            ("identity shape", {}, {"amendsIdentity": {"id": "Q1"}}),
            ("receipt key", {"answerDelivery": {"key": 7}}, {"amendmentId": "a", "amendsDeliveryId": 7}),
            ("receipt reference", {"answerDelivery": {"key": "receipt"}}, {"amendmentId": "a", "amendsDeliveryId": []}),
            ("amendment ID", {}, {"amendmentId": []}),
            ("amendment flag", {}, {"amend": "true"}),
            ("amendment time", {}, {"at": 5}),
            ("amendment text", {}, {"verbatim": False}),
        ]
        for field, row_fields, amendment_fields in cases:
            with self.subTest(field=field):
                self.assertEqual(self.pending(row_fields, amendment_fields),
                                 {"id": "Q1", "status": "answer unavailable", "answer": None})


class AnswerHistory(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        env = patch.dict(os.environ, {"FLEET_STATE": directory.name})
        env.start()
        self.addCleanup(env.stop)

    def seed(self, row, logs=()):
        other = {"id": "Q2", "status": "answered", "answer": "b: Wait", "question": "Continue?"}
        (self.state / "decisions.jsonl").write_text(
            "\n".join(map(json.dumps, (row, other))) + "\n", encoding="utf-8")
        normal_log = {"id": "Q2", "at": "2026-01-01T00:02:00Z", "verbatim": other["answer"]}
        (self.state / "decisions-log.jsonl").write_text(
            "\n".join(map(json.dumps, (*logs, normal_log))) + "\n", encoding="utf-8")

    def test_closed_call_without_answer_text_still_lists_other_answers(self):
        for status in ("answered", "answered-elsewhere"):
            for fields in ({}, {"answer": None}):
                with self.subTest(status=status, fields=fields):
                    self.seed({"id": "Q1", "status": status, **fields})
                    rows = mesh.decisions()
                    self.assertEqual([row["id"] for row in rows], ["Q1", "Q2"])
                    self.assertIsNone(mesh.effective_answer_row(rows[0]).get("answer"))
                    self.assertEqual(mesh.latest_decision_answers()["Q2"]["verbatim"], "b: Wait")

    def test_undated_legacy_amendment_stays_in_history_without_replacing_answer(self):
        row = {"id": "Q1", "status": "answered", "answer": "a: Yes",
               "answeredAt": "2026-01-01T00:01:00Z"}
        for timestamp in ({}, {"at": None}, {"at": ""}):
            with self.subTest(timestamp=timestamp):
                amendment = {"id": "Q1", "amend": True, "verbatim": "No, withdraw it", **timestamp}
                self.seed(row, [amendment])
                self.assertEqual(mesh.latest_decision_answers()["Q1"], amendment)
                self.assertEqual(mesh.latest_decision_answers()["Q2"]["verbatim"], "b: Wait")
                self.assertEqual(mesh.effective_answer_row(mesh.decisions()[0]), row)

    def test_unverifiable_amendment_does_not_hide_good_answer_or_show_old_one(self):
        row = {"id": "Q1", "aliases": ["Q3"], "status": "answered", "answer": "a: Yes",
               "answeredAt": "2026-01-01T00:01:00Z", "question": "Continue?"}
        self.seed(row, [
            {"id": "Q1", "verbatim": "a: Yes"},
            {"id": "Q3", "at": 5, "amend": True, "verbatim": "No, withdraw it"},
        ])
        rows = mesh.decisions()
        self.assertEqual([r["id"] for r in rows], ["Q1", "Q2"])
        with self.assertRaises(OSError):
            mesh.effective_answer_row(rows[0])
        self.assertEqual(list(mesh.latest_decision_answers()), ["Q2"])
        self.assertEqual([r["id"] for r in mesh.decision_answer_history()], ["Q2"])
        listing = mesh.t_decision_list({})
        self.assertIn("Q1", listing)
        self.assertNotIn("a: Yes", listing)
        self.assertIn("b: Wait", listing)
        self.assertEqual([r["id"] for r in mesh.find_decisions("Continue")], ["Q2"])

    def test_batch_log_recovery_leaves_unverified_answer_unlogged(self):
        self.seed({"id": "Q1", "status": "answered", "answer": "a: Yes"},
                  [{"id": "Q1", "at": 5, "amend": True, "verbatim": "No, withdraw it"}])

        def owed(row):
            row.update(answeredAt="2026-01-01T00:03:00Z", answerCaller="decide")
            mesh.queue_decision_delivery(row, "DECIDE")

        for cid in ("Q1", "Q2"):
            mesh.update_decision(cid, owed)
        mesh._recover_answer_logs(mesh.decisions())
        self.assertFalse(mesh.get_decision("Q1")["answerDelivery"].get("logged"))
        self.assertTrue(mesh.get_decision("Q2")["answerDelivery"]["logged"])
        self.assertEqual([r["verbatim"] for r in mesh.decision_log_rows()],
                         ["No, withdraw it", "b: Wait", "b: Wait"])

    def test_doctor_leaves_only_the_unverifiable_call_for_repair(self):
        self.seed({"id": "Q1", "status": "answered", "answer": "a: Yes"},
                  [{"id": "Q1", "at": 5, "amend": True, "verbatim": "No, withdraw it"}])
        goal = self.state / "desk.goal.json"
        goal.write_text(json.dumps({"openCalls": [{"id": cid, "status": "open"}
                                                for cid in ("Q1", "Q2")]}), encoding="utf-8")
        executable = Path(__file__).resolve().parents[1] / "bin" / "fleet-goal"
        with patch.dict(os.environ, {"FLEET_DESK_GOAL": str(goal), "FLEET_GOAL_BIN": str(executable)}):
            _, actions, _, _ = doctor.apply()
        self.assertTrue(any("Q1 left for repair" in message for message in actions))
        self.assertEqual(mesh.get_decision("Q1")["status"], "answered")
        self.assertEqual(mesh.get_decision("Q2")["status"], "open")


if __name__ == "__main__":
    unittest.main()
