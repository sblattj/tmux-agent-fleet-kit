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

    def test_an_options_impact_is_passed_on(self):
        _, opts = fleet_ui_calls._options({"question": "Ship it?", "options": [
            {"letter": "a", "text": "yes", "rec": True, "impact": "The page  goes live."}, {"letter": "b", "text": "no"}]})
        self.assertEqual([o["impact"] for o in opts], ["The page goes live.", None])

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
            c["facts"].pop("alone"), c["facts"].pop("now")  # #1078: they turn on the age as well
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

    def _answer(self, cid, body):
        """(status, error code, what was typed) of one POST /calls/<cid>/answer."""
        fake = FakeInput()
        with mock.patch.object(fleet_ui_input, "type_input", fake):
            status, out, _ = fleet_ui_api.dispatch("POST", "/calls/%s/answer" % cid, {}, body, self.ctx())
        return status, out.get("error"), [c[1] for c in fake.calls]

    def _rewrite(self, cid, **change):
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(dict(r, **change) if r["id"] == cid else r) + "\n")

    def test_the_version_on_the_card_answers_and_a_stale_one_types_nothing(self):
        card = fleet_ui_calls.calls(self.ctx())[1]["calls"][0]
        seen = card["version"]
        self.assertEqual(self._answer("Q901", {"letter": "a", "version": seen}), (200, None, ["901a"]))
        twice = (409, "already_answered", [])  # one version of a call is typed once, whoever asks (#1078)
        self.assertEqual(self._answer("Q901", {"text": "later", "version": seen}), twice)
        self.assertEqual(self._answer("Q901", {"letter": "b"}), twice)
        self._rewrite("Q901", at="2026-11-30T20:00:00Z")
        stale = (409, "stale_version", [])
        self.assertEqual(self._answer("Q901", {"letter": "a", "version": seen}), stale)
        self.assertEqual(self._answer("Q901", {"text": "later", "version": seen}), stale)
        self.assertEqual(self._answer("Q901", {"letter": "a"}), (200, None, ["901a"]))  # an older client
        now = fleet_ui_calls.calls(self.ctx())[1]["calls"][0]["version"]
        self.assertNotEqual(now, seen)
        self._rewrite("Q901", status="answered", answer="a")
        self.assertEqual(self._answer("Q901", {"letter": "a", "version": now}), stale)
        self.assertEqual(self._answer("Q901", {"letter": "a"}), (404, "no_call", []))
        self.assertEqual(self._answer("Q999", {"letter": "a", "version": now}), (404, "no_call", []))

    def test_no_writer_gets_in_between_the_check_and_the_typing(self):
        import fcntl
        path = os.path.join(self.state, "decisions.jsonl")
        held = []

        def typing(ctx, name, text, submit):
            with open(path + ".lock", "a") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except OSError:
                    held.append(True)
            return 200, {"ok": True}
        seen = fleet_ui_calls.calls(self.ctx())[1]["calls"][0]["version"]
        with mock.patch.object(fleet_ui_input, "type_input", typing):
            fleet_ui_calls.answer(self.ctx(), "Q901", "a", None, seen)
            fleet_ui_calls.answer(self.ctx(), "Q902", "a", None)  # no version to check: still one at a time
        self.assertEqual(held, [True, True])
        typing(None, None, None, None)  # the control: nobody answers now, so the lock is free
        self.assertEqual(held[-1], False)

    def test_version_is_the_one_a_pick_checks(self):
        import fleet_decisions
        mine = {c["id"]: c["version"] for c in fleet_ui_calls.calls(self.ctx())[1]["calls"]}
        self.assertEqual(mine, {c["id"]: c["pickVersion"] for c in fleet_decisions.open_cards()[0]})

    def test_a_version_that_is_not_one_is_refused(self):
        for bad in ("", 3, True, ["x"]):
            self.assertEqual(self._answer("Q901", {"letter": "a", "version": bad}), (400, "bad_body", []), bad)

    def test_feature_is_listed(self):
        feats = fleet_ui_api.features()
        self.assertIn("calls", feats)
        self.assertIn("answer", feats)

    @unittest.skipIf("type_input" in getattr(fleet_ui_input, "STUBS", ()), "api-input has not landed type_input")
    def test_end_to_end_answer_through_the_stub_tmux(self):
        before = self._files()
        with self.hub() as h:
            _, listed, _ = h.get("/api/v1/calls")
            seen = {c["id"]: c["version"] for c in listed["calls"]}
            code, body, _ = h.post("/api/v1/calls/Q901/answer", {"letter": "a", "version": "0" * 32})
            self.assertEqual((code, body["error"]), (409, "stale_version"))
            self.assertNotIn("901a", "".join(self.panes()["%3"]["lines"]))
            code, body, _ = h.post("/api/v1/calls/Q901/answer", {"letter": "a", "version": seen["Q901"]})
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


class TestCallButtons(UiCase):
    """#985: what the CMD cards' Snooze, Refresh all, Retry and Notify need, and the older page's routes behind them."""

    def rows(self, name):
        with open(os.path.join(self.state, name), encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def append(self, name, row):
        with open(os.path.join(self.state, name), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def fail_the_relay(self):
        self.append("decisions-log.jsonl", {"id": "Q900", "at": "2026-11-30T18:21:00Z", "asker": "ROUTE",
                                            "verbatim": "900a", "relayedTo": ["ROUTE"],
                                            "delivery": {"ROUTE": "FAILED ROUTE: no pane"}})

    def test_snooze_takes_the_card_off_both_pages(self):
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            self.assertIn("snooze", body["calls"][0]["allow"])
            self.assertEqual(body["snoozed"], 0)
            code, res, _ = h.post("/decide/api/snooze", {"id": "Q901", "when": "1d"})
            self.assertEqual((code, res["ok"], res["id"]), (200, True, "Q901"), res)
            _, body, _ = h.get("/api/v1/calls")
            _, old, _ = h.get("/decide/api/state")
        self.assertEqual([c["id"] for c in body["calls"]], ["Q902"])
        self.assertEqual(body["snoozed"], 1)
        self.assertEqual([c["id"] for c in old["open"]], ["Q902"])
        self.assertEqual(old["snoozed"], body["snoozed"])
        self.assertEqual({r["id"]: r["status"] for r in self.rows("decisions.jsonl")}["Q901"], "tabled")

    def test_a_snooze_kept_by_the_older_page_hides_the_card_too(self):
        card = {"id": "Q901", "allow": ["pick", "snooze"], "snoozedUntil": "2099-01-01T00:00:00Z"}
        with mock.patch("fleet_decisions.open_cards", return_value=([card], 1)):
            _, body = fleet_ui_calls.calls(self.ctx())
        self.assertEqual(([c["id"] for c in body["calls"]], body["snoozed"]), (["Q902"], 1))

    def test_retry_lists_a_failed_relay_and_sends_it_again(self):
        self.fail_the_relay()
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            self.assertEqual(body["retries"], [{"id": "Q900", "question": "Old call", "verbatim": "900a",
                                                "relayedTo": ["ROUTE"], "badge": "failed"}])
            code, res, _ = h.post("/decide/api/retry", {"id": "Q900"})
            self.assertEqual((code, res["ok"]), (200, True), res)
            _, body, _ = h.get("/api/v1/calls")
        self.assertNotIn("failed", [r["badge"] for r in body["retries"]])
        self.assertTrue(self.rows("decisions-log.jsonl")[-1]["retry"])

    def test_refresh_all_asks_the_lanes_and_keeps_its_results(self):
        self.append("decisions-log.jsonl", {"id": "Q901", "at": "2026-11-30T19:20:00Z", "verbatim": "yes, today"})
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            self.assertTrue(body["notify"])  # the fields that show the row of buttons
            code, empty, _ = h.get("/decide/api/refresh")
            self.assertEqual((code, empty["rows"]), (200, []))
            code, res, _ = h.post("/decide/api/refresh", {})
            self.assertEqual(code, 200, res)
            row = res["rows"][0]
            self.assertEqual((row["id"], row["state"], row["choice"]), ("Q901", "pending", None))
            code, err, _ = h.post("/decide/api/refresh/confirm", {"id": "Q901"})
            self.assertEqual(code, 400, err)  # B is never used without choosing it first
            code, err, _ = h.post("/decide/api/refresh/choose", {"id": "Q901", "choice": "B"})
            self.assertEqual(code, 200, err)
            _, again, _ = h.get("/decide/api/refresh")
        self.assertEqual(again["rows"][0]["choice"], "B")
        with open(os.path.join(self.state, "inbox", "ROUTE.jsonl"), encoding="utf-8") as f:
            self.assertIn("refresh all", f.read())

    def test_notify_follows_the_fleets_setting(self):
        with open(os.path.join(self.state, "decisions-ui.json"), "w") as f:
            f.write('{"notify": false}')
        self.assertIs(fleet_ui_calls.calls(self.ctx())[1]["notify"], False)

    def test_allow_is_what_the_older_page_lets_the_human_do(self):
        every = ["pick", "edit", "own", "snooze", "refuse"]
        for card, want in (({"allow": every}, every), ({"allow": ["pick"]}, ["pick"]),
                           ({"allow": every, "factsChanged": ["head moved"]}, ["snooze", "refuse"]),
                           ({"allow": every, "factsChanged": ["head moved"], "conflict": True}, ["snooze"]), ({}, [])):
            self.assertEqual(fleet_ui_calls._allow(card), want, card)

    def test_every_call_has_the_shared_label_and_reading_counts_nothing(self):
        """Issue #1052. The label also stays when the buttons can't be read."""
        import fleet_call_labels
        shown = os.path.join(self.state, "decisions-shown.json")
        with open(shown, "w") as f:
            json.dump({"since": "2020-01-01T00:00:00Z", "calls": {"Q902": {"n": 2, "rev": 1, "at": "2026-11-30T19:20:00Z"}}}, f)
        with open(shown, "rb") as f:
            before = f.read()
        rows = self.ctx().mesh.decisions(path=os.path.join(self.state, "decisions.jsonl"))
        want = fleet_call_labels.labels([r for r in rows if r["status"] == "open"], rows)
        self.assertEqual([want[i]["kind"] for i in ("Q901", "Q902")], ["new", "seen"])
        read = lambda: {c["id"]: c["callLabel"] for c in fleet_ui_calls.calls(self.ctx())[1]["calls"]}
        self.assertEqual(read(), want)
        with mock.patch("fleet_decisions.called_list", side_effect=ValueError("bad row")):
            self.assertEqual(read(), want)
        with mock.patch("fleet_call_labels.labels", side_effect=RuntimeError("damaged")):
            self.assertEqual(read(), {"Q901": None, "Q902": None})
        with open(shown, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_the_version_on_a_card_is_the_one_a_showing_is_reported_with(self):
        import fleet_call_shown
        cards = fleet_ui_calls.calls(self.ctx())[1]["calls"]
        self.assertEqual(fleet_call_shown.count([{"id": c["id"], "version": c["version"]} for c in cards]), 2)

    def test_a_broken_store_costs_the_buttons_not_the_cards(self):
        with mock.patch("fleet_decisions.called_list", side_effect=ValueError("bad row")):
            status, body, _ = fleet_ui_api.dispatch("GET", "/calls", {}, None, self.ctx())
        self.assertEqual((status, [c["id"] for c in body["calls"]]), (200, ["Q901", "Q902"]))
        self.assertNotIn("notify", body)

    def test_the_older_routes_refuse_a_stranger(self):
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            self.assertIn("retries", body)
            for path in ("snooze", "unsnooze", "retry", "refresh", "refresh/choose", "refresh/confirm"):
                code, _, _ = h.post("/decide/api/" + path, {"id": "Q901"}, token=False)
                self.assertEqual(code, 403, path)
                code, _, _ = h.post("/decide/api/" + path, {"id": "Q901"}, headers={"Origin": "http://evil.example"})
                self.assertEqual(code, 403, path)


if __name__ == "__main__":
    unittest.main()
