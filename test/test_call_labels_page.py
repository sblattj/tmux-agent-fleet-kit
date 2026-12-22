"""Issue #1052, the decisions page: every card starts with the shared label, and only a call the human had on screen
counts as shown. The server half runs here; the page's own rule for "on screen" runs in ui/src/calls/shown.test.tsx, and
the older page's in ui/src/calls/oldPage.test.ts. Run: python3 -m unittest test/test_call_labels_page.py
"""
import http.client
import importlib.util
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_label_page", os.path.join(ROOT, "test", "test_decisions.py"))
import fleet_call_labels as call_labels  # noqa: E402
import fleet_decisions  # noqa: E402

OLD = "2020-01-01T00:00:00Z"
NASTY = "<img src=x onerror=alert(1)>\x1b[31m red"


class Labels(TD.Base):
    def shown(self):
        try:
            with open(os.path.join(self.state, "decisions-shown.json"), encoding="utf-8") as f:
                return json.load(f)["calls"]
        except FileNotFoundError:
            return {}

    def write_shown(self, calls, since=OLD):
        with open(os.path.join(self.state, "decisions-shown.json"), "w", encoding="utf-8") as f:
            json.dump({"since": since, "calls": calls}, f)

    def cards(self):
        return {c["id"]: c for c in fleet_decisions.open_cards()[0]}


class TestCards(Labels):
    def test_every_label_is_the_shared_one(self):
        """Each kind on one card, equal to what the shared function gives for the stored rows."""
        self.write_shown({"Q2": {"n": 2, "rev": 1, "at": "2026-01-01T00:00:00Z"}})
        TD.mesh.update_decision("Q1", lambda row: row.update(
            earlierAnswers=[{"answer": "a: " + NASTY, "answeredAt": "2026-01-02T00:00:00Z", "status": "answered"}]))
        rows = TD.mesh.decisions()
        want = call_labels.labels([r for r in rows if r["status"] == "open"], rows)
        got = {cid: c.get("callLabel") for cid, c in self.cards().items()}
        self.assertEqual(got, want)
        self.assertEqual((got["Q1"]["label"], got["Q2"]["label"]), ("BACK", "SEEN BEFORE"))

    def test_a_label_never_moves_the_version_a_pick_checks(self):
        before = {cid: c["pickVersion"] for cid, c in self.cards().items()}
        self.write_shown({"Q2": {"n": 2, "rev": 1, "at": "2026-01-01T00:00:00Z"}})
        after = self.cards()
        self.assertEqual(after["Q2"]["callLabel"]["label"], "SEEN BEFORE")
        self.assertEqual({cid: c["pickVersion"] for cid, c in after.items()}, before)

    def test_a_label_that_fails_costs_the_label_only(self):
        with mock.patch.object(call_labels, "labels", side_effect=RuntimeError("damaged")):
            cards = self.cards()
        self.assertEqual(sorted(cards), ["Q1", "Q2"])
        self.assertEqual({c["callLabel"] for c in cards.values()}, {None})

    def test_drawing_cards_counts_nothing(self):
        fleet_decisions.snapshot()
        self.assertEqual(self.shown(), {})


class TestShownRoute(Labels):
    def setUp(self):
        super().setUp()
        self.s = TD.Server(self)

    def tearDown(self):  # before the state folder goes: the server may still write in it
        self.s.stop()
        super().tearDown()

    def state_cards(self):
        return {c["id"]: c for c in json.loads(self.s.req("GET", "/api/state")[1])["open"]}

    def post(self, *calls, **kw):
        status, body = self.s.req("POST", "/api/shown", {"calls": [{"id": i, "version": v} for i, v in calls]}, **kw)
        return status, json.loads(body)

    def test_polls_and_streams_count_nothing_and_a_report_counts_that_call(self):
        cards = self.state_cards()
        self.state_cards()
        self.assertEqual(self.shown(), {})
        self.assertEqual(self.post(("Q1", cards["Q1"]["pickVersion"])), (200, {"ok": True, "counted": 1}))
        self.assertEqual(sorted(self.shown()), ["Q1"])
        self.assertEqual(self.shown()["Q1"]["n"], 1)

    def test_an_older_version_a_closed_call_and_junk_are_not_counted(self):
        old = self.state_cards()
        TD.mesh.update_decision("Q1", lambda row: row.update(rev=2, question="Another question?"))
        TD.mesh.update_decision("Q2", lambda row: row.update(status="answered", answer="a: x"))
        for calls in ([("Q1", old["Q1"]["pickVersion"])], [("Q2", old["Q2"]["pickVersion"])], [("Q99", "x")],
                      [(None, None)], [(["Q1"], {"a": 1})]):
            self.assertEqual(self.post(*calls), (200, {"ok": True, "counted": 0}))
        self.assertEqual(self.s.req("POST", "/api/shown", {"calls": "Q1"})[0], 200)
        self.assertEqual(self.s.req("POST", "/api/shown", {"calls": ["Q1", 3, None]})[0], 200)
        self.assertEqual(self.shown(), {})

    def test_a_report_needs_the_token_and_this_origin(self):
        version = self.state_cards()["Q1"]["pickVersion"]
        self.assertEqual(self.post(("Q1", version), token=False)[0], 403)
        self.assertEqual(self.post(("Q1", version), headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.shown(), {})

    def test_a_record_that_cannot_be_written_is_said_and_the_page_still_draws(self):
        version = self.state_cards()["Q1"]["pickVersion"]
        shown = os.path.join(self.state, "decisions-shown.json")
        if os.path.exists(shown):
            os.remove(shown)
        os.mkdir(shown)
        self.assertEqual(self.post(("Q1", version)), (200, {"ok": True, "counted": 0}))
        self.assertEqual(sorted(self.state_cards()), ["Q1", "Q2"])

    def test_a_reopened_stream_starts_with_todays_label_not_the_one_last_pushed(self):
        """The hub pushes on a change to the store; a label also moves with time and showings."""
        self.write_shown({"Q2": {"n": 2, "rev": 1, "at": "2026-01-01T00:00:00Z"}})
        c = http.client.HTTPConnection("127.0.0.1", self.s.port, timeout=20)
        self.addCleanup(c.close)
        c.request("GET", "/events?t=%s" % self.s.token)
        response = c.getresponse()
        self.addCleanup(response.close)
        lines = response.fp
        self.assertEqual(lines.readline(), b"event: state\n")
        first = json.loads(lines.readline()[len(b"data: "):])
        self.assertEqual({x["id"]: x["callLabel"]["label"] for x in first["open"]}["Q2"], "SEEN BEFORE")


if __name__ == "__main__":
    unittest.main()
