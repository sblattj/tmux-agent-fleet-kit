#!/usr/bin/env python3
"""GET /api/v1/auth on the fixture (docs/ui/lanes.md, api-calls-auth, refs #124).
Run: python3 -m unittest test.test_ui_authbanner -v"""
import datetime
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

import fleet_ui_api  # noqa: E402
import fleet_ui_authbanner  # noqa: E402

UTC = datetime.timezone.utc
SHOWN = datetime.datetime(2026, 11, 30, 19, 21, 30, tzinfo=UTC)  # the fixture's number-shown row for A7


def at(sec):
    return mock.patch.object(fleet_ui_authbanner, "_now", lambda: SHOWN + datetime.timedelta(seconds=sec))


class TestAuth(UiCase):
    def _log(self):
        return os.path.join(self.state, "auth", "auth-log.jsonl")

    def _append(self, row):
        with open(self._log(), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def test_banner_signin_and_open_asks_match_the_example(self):
        with at(10):
            status, body, etag = fleet_ui_api.dispatch("GET", "/auth", {}, None, self.ctx())
        self.assertEqual(status, 200)
        self.assertTrue(etag)
        assert_shape(self, body, example("auth"), NULLABLE["auth"])
        want = example("auth")
        body.pop("rev"), want.pop("rev")
        self.assertEqual(body, want)
        self.assertEqual(body["banner"]["match"], "54")

    def test_banner_clears_after_ended(self):
        self._append({"at": "2026-11-30T19:22:00Z", "by": "AUTH", "event": "ended", "id": "A7", "for": "demo-api",
                      "what": "gh device login", "result": "ok"})
        with at(40):
            _, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertIsNone(body["banner"])
        self.assertIsNone(body["signin"])

    def test_slot_broken_ends_the_sign_in_like_ended(self):
        self._append({"at": "2026-11-30T19:36:30Z", "by": "AUTH", "event": "slot-broken", "id": "A7"})
        with at(40):
            _, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertIsNone(body["banner"])
        self.assertIsNone(body["signin"])

    def test_slot_broken_for_another_id_keeps_the_sign_in(self):
        self._append({"at": "2026-11-30T19:36:30Z", "by": "AUTH", "event": "slot-broken", "id": "A6"})
        with at(40):
            _, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertEqual((body["banner"]["id"], body["signin"]["id"]), ("A7", "A7"))

    def test_ended_for_another_id_keeps_the_banner(self):
        self._append({"at": "2026-11-30T19:22:00Z", "by": "AUTH", "event": "ended", "id": "A6", "result": "ok"})
        with at(40):
            _, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertEqual(body["banner"]["id"], "A7")

    def test_banner_expires_after_banner_sec(self):
        with at(299):
            self.assertEqual(fleet_ui_authbanner.auth(self.ctx())[1]["banner"]["match"], "54")
        with at(301):
            _, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertIsNone(body["banner"])
        self.assertEqual(body["signin"]["id"], "A7")  # the sign-in is still in progress
        os.environ["FLEET_UI_BANNER_SEC"] = "30"
        with at(31):
            self.assertIsNone(fleet_ui_authbanner.auth(self.ctx())[1]["banner"])
        with at(29):
            self.assertEqual(fleet_ui_authbanner.auth(self.ctx())[1]["banner"]["id"], "A7")

    def test_open_asks_counts_requested_rows_not_yet_served(self):
        with at(0):
            self.assertEqual(fleet_ui_authbanner.auth(self.ctx())[1]["openAsks"], 1)
        self._append({"at": "2026-11-30T19:23:00Z", "by": "demo-docs", "event": "requested", "id": "A8",
                      "what": "npm token"})
        self._append({"at": "2026-11-30T19:23:05Z", "by": "ROUTE", "event": "requested", "id": "A9", "what": "x"})
        with at(0):
            self.assertEqual(fleet_ui_authbanner.auth(self.ctx())[1]["openAsks"], 3)
        self._append({"at": "2026-11-30T19:24:00Z", "by": "AUTH", "event": "resolved", "id": "A9"})
        with at(0):
            self.assertEqual(fleet_ui_authbanner.auth(self.ctx())[1]["openAsks"], 2)

    def test_no_log_is_all_empty(self):
        os.remove(self._log())
        code, body = fleet_ui_authbanner.auth(self.ctx())
        self.assertEqual((code, body["banner"], body["signin"], body["openAsks"]), (200, None, None, 0))

    def test_never_writes_the_auth_log(self):
        with open(self._log(), "rb") as f:
            before = f.read()
        with at(10):
            fleet_ui_authbanner.auth(self.ctx())
        with open(self._log(), "rb") as f:
            self.assertEqual(f.read(), before)

    def test_hub_serves_auth(self):
        self.env["FLEET_UI_BANNER_SEC"] = str(10 ** 9)  # the fixture's number is from the past
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/auth")
        self.assertEqual(code, 200)
        self.assertEqual(body["banner"]["match"], "54")
        self.assertIn("auth", fleet_ui_api.features())


if __name__ == "__main__":
    unittest.main()
