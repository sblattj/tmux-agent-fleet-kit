#!/usr/bin/env python3
"""The snoozed calls behind both decision pages (#1069): one list whose length is the count, bringing a call back, and a
snooze until a chosen time or for a topic, through the real hub on a scratch state.
Run: python3 -m unittest test.test_ui_snoozed_calls -v"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import ROOT, UiCase  # noqa: E402

import fleet_decisions  # noqa: E402
import fleet_table  # noqa: E402
import fleet_ui_calls  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
UTC = dt.timezone.utc
FAR = "2099-01-05T17:00:00+00:00"
DAY_WORDS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Case(UiCase):
    zone = "UTC"

    def setUp(self):
        UiCase.setUp(self)
        os.environ["TZ"] = self.env["TZ"] = self.zone
        time.tzset()
        self.addCleanup(time.tzset)  # after tearDown put the machine's own TZ back

    def store(self):
        return os.path.join(self.state, "decisions.jsonl")

    def raw(self):
        with open(self.store(), "rb") as f:
            return f.read()

    def rows(self):
        return {r["id"]: r for r in map(json.loads, self.raw().decode().splitlines())}

    def add(self, cid, **over):
        row = {"id": cid, "from": "demo-docs", "at": "2026-11-30T19:12:00Z", "status": "open",
               "question": "Made-up question %s?" % cid, "options": [{"letter": "a", "text": "yes", "rec": True},
                                                                     {"letter": "b", "text": "no"}]}
        row.update(over)
        with open(self.store(), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def tabled(self, cid, kind="time", ref=FAR, question=None):
        table = {"kind": "call", "owner": "DECIDE", "token": "tok-" + cid, "at": "2026-12-01T10:00:00+00:00",
                 "trigger": {"kind": kind, "ref": ref}, "reason": "Snoozed in DECIDE", "note": "", "next": "", "files": []}
        self.add(cid, status="tabled", table=table, **({"question": question} if question else {}))

    def legacy(self, cid, until="2099-01-06T17:00:00Z"):
        with open(os.path.join(self.state, "decisions-ui-state.json"), "w", encoding="utf-8") as f:
            json.dump({"snoozed": {cid: until}}, f)


class TestList(Case):
    def test_the_list_says_what_who_and_when(self):
        self.tabled("Q910", question="Move the demo to Friday?")
        self.tabled("Q911", "call-answered", "Q901")
        got = {r["id"]: r for r in fleet_decisions.snoozed_calls()}
        q = got["Q910"]
        self.assertEqual((q["question"], q["from"], q["kind"], q["until"], q["token"], q["canReturn"]),
                         ("Move the demo to Friday?", "demo-docs", "time", "2099-01-05T17:00:00Z", "tok-Q910", True))
        self.assertEqual(q["back"], "back Mon 2099-01-05 17:00 UTC")
        self.assertEqual((got["Q911"]["kind"], got["Q911"]["back"], got["Q911"]["until"]),
                         ("event", "back when Q901 is answered", None))

    def test_each_event_reads_as_words(self):
        for kind, ref, want in (("goal-done", "demo-api", "back when demo-api's goal is done"),
                                ("issue-closed", "acme/widget#12", "back when acme/widget#12 is closed"),
                                ("account-reset", "spare", "back when account spare resets"),
                                ("new-kind", "x", "back when new-kind x happens")):
            self.assertEqual(fleet_decisions.back_text({"kind": kind, "ref": ref}), want)

    def test_soonest_first_and_events_last(self):
        self.tabled("Q910", "goal-done", "demo-api")
        self.tabled("Q911", ref="2099-02-01T00:00:00+00:00")
        self.tabled("Q912", ref="2099-01-01T00:00:00+00:00")
        self.assertEqual([r["id"] for r in fleet_decisions.snoozed_calls()], ["Q912", "Q911", "Q910"])

    def test_a_time_that_has_passed_says_it_is_due(self):
        self.tabled("Q910", ref="2020-01-01T09:00:00+00:00")
        self.assertEqual(fleet_decisions.snoozed_calls()[0]["back"], "due back since Wed 2020-01-01 09:00 UTC")

    def test_a_damaged_row_is_listed_without_a_button(self):
        self.add("Q910", status="tabled")
        self.add("Q911", status="tabled", table={"trigger": "soon", "token": "t"})
        self.tabled("Q912", ref="someday")
        got = {r["id"]: (r["kind"], r["canReturn"], r["back"]) for r in fleet_decisions.snoozed_calls()}
        lost = "no return time is saved"
        self.assertEqual(got, {"Q910": ("unknown", False, lost), "Q911": ("unknown", False, lost),
                               "Q912": ("unknown", True, lost)})

    def test_what_was_written_while_it_waited_shows_in_the_list_and_on_the_call_once_back(self):
        note = {"at": "2026-12-01T12:00:00Z", "by": "DECIDE", "text": "The second option got cheaper"}
        table = {"kind": "call", "owner": "DECIDE", "token": "t", "trigger": {"kind": "time", "ref": FAR},
                 "reason": "Wait for the review", "note": "Ask twice", "next": "Read the numbers", "files": ["a.md"]}
        want = {"reason": "Wait for the review", "note": "Ask twice", "next": "Read the numbers", "files": ["a.md"]}
        self.add("Q910", status="tabled", table=table)
        self.add("Q911", status="tabled", table=dict(table, notes=[note, {"at": 3}, "x"]))
        self.add("Q912", status="tabled", table=dict(table, reason=7, note=None, next="", files="a", notes="x"))
        self.tabled("Q913")
        self.add("Q920", table=dict(table, state="returned", notes=[note]))
        self.add("Q921", table=dict(table, state="other"))
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
        got = {r["id"]: r["tabled"] for r in body["snoozedCalls"] + body["calls"]}
        self.assertEqual(got, {"Q910": dict(want, notes=[]), "Q911": dict(want, notes=[note]), "Q912": None, "Q913": None,
                               "Q920": dict(want, notes=[note]), "Q921": None, "Q901": None, "Q902": None})

    def test_count_and_list_agree_on_both_pages_with_every_kind_present(self):
        self.tabled("Q910")
        self.tabled("Q911", "goal-done", "demo-api")
        self.add("Q912", status="tabled")
        self.legacy("Q902")
        with self.hub() as h:
            _, new, _ = h.get("/api/v1/calls")
            _, old, _ = h.get("/decide/api/state")
        for body in (new, old):
            self.assertEqual(sorted(r["id"] for r in body["snoozedCalls"]), ["Q902", "Q910", "Q911", "Q912"])
            self.assertEqual(body["snoozed"], 4)
        self.assertEqual(new["snoozedCalls"], old["snoozedCalls"])
        self.assertEqual([c["id"] for c in new["calls"]], ["Q901"])
        self.assertEqual([c["id"] for c in old["open"]], ["Q901"])

    def test_dead_older_snoozes_are_not_listed(self):
        self.legacy("Q902", "2020-01-01T00:00:00Z")
        self.assertEqual(fleet_decisions.snoozed_calls(), [])
        self.legacy("Q900")  # answered since
        self.assertEqual(fleet_decisions.snoozed_calls(), [])

    def test_a_moved_time_reaches_a_client_that_asks_with_its_etag(self):
        self.tabled("Q910")
        with self.hub() as h:
            _, _, head = h.get("/api/v1/calls")
            code, _, _ = h.post("/decide/api/snooze", {"id": "Q910", "when": "2099-03-01T00:00:00Z"})
            self.assertEqual(code, 200)
            code, body, _ = h.get("/api/v1/calls", headers={"If-None-Match": head["ETag"]})
        self.assertEqual((code, body["snoozedCalls"][0]["until"]), (200, "2099-03-01T00:00:00Z"))


class TestRunsOut(Case):
    """Time alone changes these: no file is written when a snooze runs out, and the older page only hears pushes."""

    def test_the_hub_pushes_when_a_snooze_runs_out(self):
        soon = dt.datetime.now(UTC) + dt.timedelta(seconds=3)
        self.add("Q940")
        self.legacy("Q940", soon.strftime("%Y-%m-%dT%H:%M:%SZ"))
        hub = fleet_decisions.Hub({"notify": False}, str)
        hub.tick()
        first = json.loads(hub.payload)
        self.assertEqual([r["id"] for r in first["snoozedCalls"]], ["Q940"])
        hub.tick()
        self.assertEqual(hub.version, 1)  # nothing is due yet, so nothing is pushed
        end = time.time() + 15
        while time.time() < end and hub.version == 1:
            hub.tick()
            time.sleep(0.05)
        now = json.loads(hub.payload)
        self.assertEqual((hub.version, now["snoozed"]), (2, 0))
        self.assertIn("Q940", [c["id"] for c in now["open"]])
        hub.tick()
        self.assertEqual(hub.version, 2)


class TestBringBack(Case):
    def test_it_is_open_again_unanswered_and_the_desk_is_told(self):
        self.tabled("Q910")
        with self.hub() as h:
            code, res, _ = h.post("/decide/api/unsnooze", {"id": "Q910", "token": "tok-Q910"})
            self.assertEqual((code, res["ok"], res["id"], res["text"]), (200, True, "Q910", "Q910 is back in the open calls."), res)
            _, body, _ = h.get("/api/v1/calls")
        self.assertIn("Q910", [c["id"] for c in body["calls"]])
        self.assertEqual((body["snoozed"], body["snoozedCalls"]), (0, []))
        row = self.rows()["Q910"]
        self.assertEqual((row["status"], row.get("answer")), ("open", None))
        with open(os.path.join(self.state, "inbox", "DECIDE.jsonl"), encoding="utf-8") as f:
            self.assertIn("[table Q910 returned]", f.read())

    def test_an_older_ui_snooze_comes_back_too(self):
        self.legacy("Q902")
        before = self.raw()
        self.assertTrue(fleet_decisions.unsnooze("Q902")["ok"])
        self.assertEqual(fleet_decisions.snoozed_calls(), [])
        self.assertEqual(self.raw(), before)

    def test_what_happened_meanwhile_is_said_and_nothing_changes(self):
        self.tabled("Q910")
        self.add("Q913", status="answered", answer="a", answeredAt="2026-12-01T10:00:00Z")
        self.add("Q914", status="table-dropped", table={"token": "x"})
        before = self.raw()
        with self.hub() as h:
            for cid, token, code, words in (("Q910", "older", 409, "moved to another time"),
                                            ("Q901", "tok", 409, "already back"),
                                            ("Q913", "tok", 409, "already answered"),
                                            ("Q914", "tok", 409, "dropped from the table"),
                                            ("Q999", "tok", 404, "no such call"),
                                            (None, None, 404, "no such call")):
                got, res, _ = h.post("/decide/api/unsnooze", {"id": cid, "token": token})
                self.assertEqual(got, code, (cid, res))
                self.assertIn(words, res["error"])
        self.assertEqual(self.raw(), before)

    def test_a_damaged_row_is_refused_in_words(self):
        self.add("Q910", status="tabled")
        with self.assertRaisesRegex(ValueError, "Q910.*can't be brought back here"):
            fleet_decisions.unsnooze("Q910")

    def test_only_the_human_or_decide(self):
        self.tabled("Q910")
        self.legacy("Q902")
        before = self.raw()
        with mock.patch.dict(os.environ, {"FLEET_NAME": "demo-docs", "FLEET_ROLE": "worker"}):
            for cid in ("Q910", "Q902"):
                with self.assertRaises(PermissionError):
                    fleet_decisions.unsnooze(cid, "tok-Q910")
        self.assertEqual(self.raw(), before)
        self.assertEqual(len(fleet_decisions.snoozed_calls()), 2)

    def test_a_stranger_is_refused(self):
        self.tabled("Q910")
        before = self.raw()
        with self.hub() as h:
            code, _, _ = h.post("/decide/api/unsnooze", {"id": "Q910"}, token=False)
            self.assertEqual(code, 403)
            code, _, _ = h.post("/decide/api/unsnooze", {"id": "Q910"}, headers={"Origin": "http://evil.example"})
            self.assertEqual(code, 403)
        self.assertEqual(self.raw(), before)


class TestUntil(Case):
    zone = "America/New_York"  # not the zone of the store, so a mix-up shows

    def test_presets_and_typed_times_through_the_desks_parser(self):
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            presets = body["snoozePresets"]
            self.assertGreaterEqual(len(presets), 3)
            for n, when in enumerate(presets + ["17:30", "9am", "2d", "until 3h", "2099-01-05T17:00:00Z"]):
                cid = "Q%d" % (920 + n)
                self.add(cid)
                want = fleet_table.parse_when(when)
                code, res, _ = h.post("/decide/api/snooze", {"id": cid, "when": when})
                self.assertEqual(code, 200, (when, res))
                got = dt.datetime.fromisoformat(res["snoozedUntil"].replace("Z", "+00:00"))
                self.assertLess(abs(got - want), dt.timedelta(seconds=30), when)
                self.assertGreater(got, dt.datetime.now(UTC))
                local = got.astimezone().strftime("%a %Y-%m-%d %H:%M")
                self.assertRegex(res["text"], r"^%s snoozed until %s E[SD]T\.$" % (cid, local))
            _, old, _ = h.get("/decide/api/state")
        self.assertEqual(old["snoozePresets"], presets)

    def test_the_right_day(self):
        """Every start is a Monday 2099-01-05 in New York (UTC-5)."""
        for now, when, want in (("13:00", "17:30", "2099-01-05T22:30"), ("18:00", "17:30", "2099-01-06T22:30"),
                                ("17:30", "17:30", "2099-01-06T22:30"), ("08:00", "mon 9am", "2099-01-12T14:00"),
                                ("13:00", "mon 9am", "2099-01-12T14:00"), ("23:30", "tomorrow 9am", "2099-01-06T14:00"),
                                ("23:30", "3h", "2099-01-06T07:30")):
            at = dt.datetime.fromisoformat("2099-01-05T%s:00-05:00" % now).astimezone(UTC)
            self.assertEqual(fleet_table.parse_when(when, at).strftime("%Y-%m-%dT%H:%M"), want, (now, when))

    def test_the_clock_change_keeps_the_local_hour(self):
        """2027-03-14 02:00 the clocks go forward in New York."""
        at = dt.datetime(2027, 3, 14, 3, 0, tzinfo=UTC)  # 22:00 on the 13th there
        self.assertEqual(fleet_table.parse_when("tomorrow 9am", at).isoformat(), "2027-03-14T13:00:00+00:00")
        self.assertEqual(fleet_table.parse_when("3h", at).isoformat(), "2027-03-14T06:00:00+00:00")

    def test_the_hour_that_comes_twice(self):
        """2026-11-01 02:00 the clocks go back in New York: 01:30 comes twice, and the next one is meant."""
        for now, want in (("2026-11-01T05:10", "2026-11-01T05:30"), ("2026-11-01T06:10", "2026-11-01T06:30"),
                          ("2026-11-01T06:40", "2026-11-02T06:30")):
            at = dt.datetime.fromisoformat(now + ":00+00:00")
            self.assertEqual(fleet_table.parse_when("1:30", at).strftime("%Y-%m-%dT%H:%M"), want, now)

    def test_a_time_it_cannot_read_or_that_passed_snoozes_nothing(self):
        before = self.raw()
        with self.hub() as h:
            for when, words in (("someday", "Use a duration"), ("25:00", "Use a duration"), ("90", "Use a duration"),
                                ("mon lunch", "Use a time"), ("2020-01-01T09:00:00Z", "in the future"),
                                ("99999999d", "too far"), ("999999999999d", "Use a duration"),
                                ("9999-12-31T23:59:00-12:00", "too far"), (5, "must be text")):
                for body in ({"id": "Q901", "when": when}, {"topic": "demo-docs", "when": when}):
                    code, res, _ = h.post("/decide/api/snooze", body)
                    self.assertEqual(code, 400, (body, res))
                    self.assertIn(words, res["error"], body)
        self.assertEqual(self.raw(), before)

    def test_a_call_answered_meanwhile_is_not_snoozed(self):
        before = self.raw()
        with self.hub() as h:
            code, res, _ = h.post("/decide/api/snooze", {"id": "Q900", "when": "3h"})
        self.assertEqual(code, 409)
        self.assertIn("already answered", res["error"])
        self.assertEqual(self.raw(), before)


class TestTopic(Case):
    def setUp(self):
        Case.setUp(self)
        for cid in ("Q920", "Q921", "Q922"):
            self.add(cid, topic="billing")
        self.add("Q923", topic="billing", allow=["pick"])
        self.add("Q924", topic="docs")

    def test_cards_carry_their_topic(self):
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
        self.assertEqual({c["id"]: c["topic"] for c in body["calls"]}["Q920"], "billing")

    def test_only_the_calls_the_page_showed(self):
        """Q922 came in after the page was drawn: it was never seen, so it stays."""
        with self.hub() as h:
            code, res, _ = h.post("/decide/api/snooze", {"topic": "billing", "when": "3h", "ids": ["Q920", "Q921", "Q923", "Q900"]})
            self.assertEqual(code, 200, res)
            _, body, _ = h.get("/api/v1/calls")
        self.assertEqual(res["snoozed"], ["Q920", "Q921"])
        self.assertEqual({s["id"]: s["why"] for s in res["skipped"]},
                         {"Q923": "does not allow snooze", "Q900": "no longer an open call with this topic"})
        self.assertIn("topic billing: Q920 Q921 snoozed until ", res["text"])
        self.assertEqual(body["snoozed"], 2)
        self.assertLessEqual({"Q922", "Q923", "Q924"}, {c["id"] for c in body["calls"]})

    def test_without_ids_it_is_the_desks_topic_snooze(self):
        self.assertEqual(fleet_decisions.snooze_topic("billing", "3h")["snoozed"], ["Q920", "Q921", "Q922"])

    def test_a_topic_that_is_a_lane_of_another_fleet(self):
        """A call without a topic goes by its asker's name, which clean_topic would refuse to a human who types it."""
        self.add("Q930", **{"from": "demo-api@other"})
        self.add("Q931", **{"from": "demo-api@other"})
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/calls")
            topic = {c["id"]: c["topic"] for c in body["calls"]}["Q930"]
            self.assertIn("@", topic)
            code, res, _ = h.post("/decide/api/snooze", {"topic": topic, "when": "3h", "ids": ["Q930", "Q931"]})
        self.assertEqual((code, res.get("snoozed")), (200, ["Q930", "Q931"]), res)
        for bad in ("no such@topic", "   ", 5):
            with self.assertRaisesRegex(ValueError, "must be one word"):
                fleet_decisions.snooze_topic(bad, "3h")

    def test_a_topic_with_none_and_bad_ids(self):
        before = self.raw()
        with self.hub() as h:
            code, res, _ = h.post("/decide/api/snooze", {"topic": "nothing", "when": "3h"})
            self.assertEqual((code, "no open call has topic" in res["error"]), (400, True), res)
            code, res, _ = h.post("/decide/api/snooze", {"topic": "billing", "when": "3h", "ids": "Q920"})
            self.assertEqual(code, 400, res)
        self.assertEqual(self.raw(), before)


class TestDrafts(Case):
    def test_a_snoozed_draft_is_counted_by_the_drafts_panel_only(self):
        self.tabled("Q910")
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write("made-up draft text\n")
        self.env["FLEET_CONFIG_DIR"] = os.path.join(self.tmp, "config")
        for mid in ("d1", "d2"):
            subprocess.run([FLEET, "outbox", "add", mid, "--app", "teams", "--thread", "t-" + mid, "--chat", "c-" + mid, "--topic",
                            "shed", "--text-file", body, "--from", "demo-api"], env=self.env, check=True, stdout=subprocess.DEVNULL, timeout=120)
        with self.hub() as h:
            code, done, _ = h.post("/api/v1/outbox/d1/snooze", {"when": "3h"})
            self.assertEqual((code, done["ok"]), (200, True))
            end = time.time() + 60
            while True:
                _, drafts, _ = h.get("/api/v1/outbox")
                if not drafts["loading"] or time.time() > end:
                    break
                time.sleep(0.05)
            _, new, _ = h.get("/api/v1/calls")
            _, old, _ = h.get("/decide/api/state")
        self.assertEqual(([d["id"] for d in drafts["drafts"]], drafts["snoozed"]), (["d2"], 1))
        for calls in (new, old):
            self.assertEqual((calls["snoozed"], [r["id"] for r in calls["snoozedCalls"]]), (1, ["Q910"]))


if __name__ == "__main__":
    unittest.main()
