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


if __name__ == "__main__":
    unittest.main()
