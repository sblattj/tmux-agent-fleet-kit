#!/usr/bin/env python3
"""GET /api/v1/calls and POST /api/v1/calls/<id>/answer on the fixture (docs/ui/lanes.md, api-calls-auth, refs #124).
Run: python3 -m unittest test.test_ui_calls -v"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

import fleet_ui_api  # noqa: E402
import fleet_ui_calls  # noqa: E402
import fleet_ui_input  # noqa: E402


class FakeInput(object):
    """Stands in for fleet_ui_input.type_input until api-input lands: records (lane, text, submit)."""

    def __init__(self):
        self.calls = []

    def __call__(self, ctx, name, text, submit):
        self.calls.append((name, text, submit))
        return 200, {"ok": True, "detail": "typed"}


class TestCalls(UiCase):
    def _files(self):
        out = {}
        for n in ("decisions.jsonl", "decisions-log.jsonl"):
            with open(os.path.join(self.state, n), "rb") as f:
                out[n] = f.read()
        return out

    def test_lists_open_calls_with_parsed_and_stored_options(self):
        code, body = fleet_ui_calls.calls(self.ctx())
        self.assertEqual(code, 200)
        self.assertEqual(body["decide"], "DECIDE")
        self.assertEqual([c["id"] for c in body["calls"]], ["Q901", "Q902"])
        q901, q902 = body["calls"]
        self.assertEqual(q901["num"], "901")
        self.assertEqual(q901["question"], "Ship the docs page now?")
        self.assertEqual([(o["letter"], o["text"], o["rec"]) for o in q901["options"]],
                         [("a", "yes, today", True), ("b", "wait for review", False)])
        self.assertEqual(q902["question"], "Which colour for the working dot?")
        self.assertEqual([(o["letter"], o["text"], o["rec"]) for o in q902["options"]],
                         [("a", "green", False), ("b", "mint", True), ("c", "blue", False)])

    def test_call_list_skips_invalid_utf8_store_line(self):
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, "rb") as stream:
            first, rest = stream.read().split(b"\n", 1)
        with open(path, "wb") as stream:
            stream.write(first + b'\n{"id":"Q900","question":"\xff"}\n' + rest)
        status, body, _ = fleet_ui_api.dispatch("GET", "/calls", {}, None, self.ctx())
        self.assertEqual(status, 200)
        self.assertEqual([card["id"] for card in body["calls"]], ["Q901", "Q902"])

    def test_matches_the_contract_example(self):
        status, body, etag = fleet_ui_api.dispatch("GET", "/calls", {}, None, self.ctx())
        self.assertEqual(status, 200)
        self.assertTrue(etag)
        assert_shape(self, body, example("calls"), NULLABLE["calls"])
        want = example("calls")
        body.pop("rev"), want.pop("rev")
        for c in body["calls"] + want["calls"]:  # #140: the age moves with the clock; its shape is checked above
            c.pop("ageText"), c.pop("stale")
        self.assertEqual(body, want)

    def test_decide_is_the_live_desk_not_the_parked_one(self):
        self.assertEqual(fleet_ui_calls.decide_desk(self.ctx()), "DECIDE")

    def test_answer_letter_types_num_and_letter_into_decide(self):
        fake = FakeInput()
        before = self._files()
        with mock.patch.object(fleet_ui_input, "type_input", fake):
            code, body = fleet_ui_calls.answer(self.ctx(), "Q901", "a", None)
        self.assertEqual((code, body["ok"], body["typed"]), (200, True, "901a"))
        self.assertEqual(fake.calls, [("DECIDE", "901a", True)])
        self.assertEqual(self._files(), before)

    def test_answer_text_types_id_and_text(self):
        fake = FakeInput()
        before = self._files()
        with mock.patch.object(fleet_ui_input, "type_input", fake):
            code, body = fleet_ui_calls.answer(self.ctx(), "Q901", None, "ship it after lunch")
        self.assertEqual((code, body["typed"]), (200, "Q901: ship it after lunch"))
        self.assertEqual(fake.calls, [("DECIDE", "Q901: ship it after lunch", True)])
        self.assertEqual(self._files(), before)

    def test_answer_passes_input_refusals_through(self):
        def busy(ctx, name, text, submit):
            raise fleet_ui_api.ApiError(409, "busy", "the box holds text")
        with mock.patch.object(fleet_ui_input, "type_input", busy):
            status, body, _ = fleet_ui_api.dispatch("POST", "/calls/Q902/answer", {}, {"letter": "b"}, self.ctx())
        self.assertEqual((status, body["error"]), (409, "busy"))

    def test_bad_letter_closed_id_and_empty_are_refused_without_typing(self):
        fake = FakeInput()
        before = self._files()
        with mock.patch.object(fleet_ui_input, "type_input", fake):
            for cid, b, want in (("Q901", {"letter": "c"}, (400, "bad_letter")),
                                 ("Q902", {"letter": "zz"}, (400, "bad_letter")),
                                 ("Q900", {"letter": "a"}, (404, "no_call")),
                                 ("Q999", {"letter": "a"}, (404, "no_call")),
                                 ("Q901", {}, (400, "empty"))):
                status, body, _ = fleet_ui_api.dispatch("POST", "/calls/%s/answer" % cid, {}, b, self.ctx())
                self.assertEqual((status, body["error"]), want, (cid, b))
        self.assertEqual(fake.calls, [])
        self.assertEqual(self._files(), before)

    def test_feature_is_listed(self):
        feats = fleet_ui_api.features()
        self.assertIn("calls", feats)
        self.assertIn("answer", feats)

    @unittest.skipIf("type_input" in getattr(fleet_ui_input, "STUBS", ()), "api-input has not landed type_input")
    def test_end_to_end_answer_through_the_stub_tmux(self):
        before = self._files()
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/calls/Q901/answer", {"letter": "a"})
            self.assertEqual(code, 200, body)
            self.assertEqual(body["typed"], "901a")
            code, body, _ = h.post("/api/v1/calls/Q902/answer", {"text": "mint, but darker"})
            self.assertEqual(code, 200, body)
            self.assertEqual(body["typed"], "Q902: mint, but darker")
        lines = self.panes()["%3"]["lines"]
        self.assertIn("> 901a", lines)
        self.assertIn("> Q902: mint, but darker", lines)
        self.assertEqual(self._files(), before)

    def test_hub_lists_legacy_and_malformed_ttls_with_other_cards(self):
        path = os.path.join(self.state, "decisions.jsonl")
        rows = [
            {"id": "Q903", "status": "open", "at": "2025-01-01T00:00:00Z",
             "from": "lane-a", "question": "Keep it for a year?", "ttl": "400d"},
            {"id": "Q904", "status": "open", "at": "2025-01-01T00:00:00Z",
             "from": "lane-b", "question": "Which icon fits?", "ttl": "soon"},
            {"id": "Q905", "status": "open", "at": "2025-01-01T00:00:00Z", "question": 1},
        ]
        with open(path, "a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/calls")
        self.assertEqual(code, 200, body)
        cards = {card["id"]: card for card in body["calls"]}
        self.assertEqual(set(cards), {"Q901", "Q902", "Q903", "Q904"})
        self.assertEqual(cards["Q903"]["ttl"], "366d")
        self.assertEqual(cards["Q903"]["dueAt"], "2026-01-02T00:00:00Z")
        self.assertEqual(cards["Q904"]["ttl"], "24h")
        self.assertIn("malformed stored TTL", cards["Q904"]["ageText"])

    def test_hub_serves_calls(self):
        with self.hub() as h:
            code, body, headers = h.get("/api/v1/calls")
            self.assertEqual(code, 200)
            self.assertEqual([c["id"] for c in body["calls"]], ["Q901", "Q902"])
            code, _, _ = h.get("/api/v1/calls", headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(code, 304)


if __name__ == "__main__":
    unittest.main()
