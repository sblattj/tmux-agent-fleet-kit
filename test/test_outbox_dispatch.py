#!/usr/bin/env python3
"""The dispatch and safety half of the draft auto-refresh (issue #557): when the refresh engine says a draft's cited ref
moved, the draft's owner lane gets a re-check message (OUTBOX when that lane is gone, never a new lane), an approved or
staged draft turns stale and can't be sent until a new approval, and the owner's answer updates it or asks DECIDE to drop it.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a stub for the fleet command the mesh runs to
reopen a parked lane. Each claim has a control that must differ. usage: test_outbox_dispatch.py [unittest args]
"""
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

MOVED = {"claim": "c1", "kind": "pr-head", "ref": "o/r#12", "was": "oldtip", "now": "newtip", "reason": "moved"}


class Dispatch(LivingBase):
    def setUp(self):
        super().setUp()
        # The mesh reopens a parked lane with `$FLEET_BIN reopen NAME --for-message`; this stub logs every argv.
        self.stub = self.root / "fleet-stub"
        self.stub.write_text("#!/bin/sh\necho \"$*\" >> \"$FIXTURE/fleet-argv\"\nexit \"$(cat \"$FIXTURE/stub-rc\" 2>/dev/null"
                             " || echo 0)\"\n")
        self.stub.chmod(0o755)

    def dispatch(self, *rows, rc=0):
        out = self.fleet("refresh-dispatch", "--rows-file", "-", "--json", text=json.dumps(list(rows)), rc=rc,
                         FLEET_BIN=str(self.stub))
        return {r["id"]: r for r in json.loads(out[out.index("{"):])["dispatched"]} if rc == 0 else out

    def row_for(self, mid, *moved):
        return {"id": mid, "owner": "ignored-by-dispatch", "state": "?", "moved": list(moved or [MOVED])}

    def argvs(self):
        return self.lines("fleet-argv")

    def body(self, mid):
        return (self.odir / "bodies" / (mid + ".md")).read_bytes()

    # ---- safety: approved or staged drafts turn stale and the send refuses

    def test_an_approved_draft_turns_stale_and_sends_only_after_a_new_approval(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        before, sha = self.body("d1"), self.row("d1")["sha"]
        got = self.dispatch(self.row_for("d1"))
        self.assertEqual((got["d1"]["stale"], self.row("d1")["state"]), (True, "stale"))
        self.assertEqual((self.body("d1"), self.row("d1")["sha"]), (before, sha), "the text is never touched")
        self.assertIn("stale", self.send("d1", rc=1))
        self.assertEqual(self.sent(), [])
        self.fleet("verify", "d1", rc=1)  # refused until the owner answered
        self.fleet("recheck", "d1", FLEET_NAME="lane-a")
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1), "the old approval stays void after the re-check")
        self.assertEqual(self.sent(), [])
        self.approve("d1")
        self.send("d1")
        self.assertEqual([x["text"] for x in self.sent()], ["The report is done."])

    def test_control_an_approved_draft_nobody_dispatched_sends(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.ready("d2", thread="t-2", chat="Sam", FLEET_NAME="lane-a")
        self.approve("d1")
        self.dispatch(self.row_for("d2"))
        self.assertEqual(self.row("d1")["state"], "verified")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_staged_draft_turns_stale_and_sync_does_not_bring_it_back(self):
        self.ready("d1")
        self.edit("d1", state="staged", stagedSha=self.row("d1")["sha"])
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "staged"}]))
        self.dispatch(self.row_for("d1"))
        self.assertEqual(self.row("d1")["state"], "stale")
        self.assertIn("held", self.fleet("sync"))
        self.assertEqual(self.row("d1")["state"], "stale")
        # Sent is what happened: it still goes through.
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "sent", "messageId": "m-1"}]))
        self.fleet("sync")
        self.assertEqual(self.row("d1")["state"], "sent")

    def test_sync_reports_nothing_for_a_refresh_stale_draft_the_adapter_also_calls_stale(self):
        self.ready("d1")
        self.edit("d1", state="staged", stagedSha=self.row("d1")["sha"])
        self.dispatch(self.row_for("d1"))
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "stale"}]))
        self.assertNotIn("held", self.fleet("sync"))
        self.assertEqual(self.row("d1")["state"], "stale")
        # Control: an adapter state that differs is still held, and said so.
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "staged"}]))
        self.assertIn("held", self.fleet("sync"))

    def test_control_sync_moves_a_stale_draft_without_a_refresh(self):
        self.ready("d1")
        self.edit("d1", state="stale")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "staged"}]))
        self.fleet("sync")
        self.assertEqual(self.row("d1")["state"], "staged")

    def test_whosaid_sync_keeps_a_refreshed_draft_stale(self):
        self.whosaid({"id": "w1"})
        self.assertEqual(self.row("w1")["state"], "staged")
        self.dispatch(self.row_for("w1"))
        self.assertEqual(self.row("w1")["state"], "stale")
        self.fleet("sync")
        self.assertEqual(self.row("w1")["state"], "stale")

    def test_an_unsourced_claim_that_ran_out_asks_but_keeps_the_approval(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        got = self.dispatch(self.row_for("d1", {"claim": "c2", "ref": None, "reason": "expired-no-source"}))
        self.assertEqual((got["d1"]["stale"], self.row("d1")["state"]), (False, "verified"))
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.assertIn("no source", self.inbox("lane-a", "refresh")[0])
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_drafted_draft_keeps_its_state_and_gets_the_message(self):
        self.lane("lane-a")
        self.add("d1", "x", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        self.assertEqual(self.row("d1")["state"], "drafted")
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.fleet("verify", "d1", rc=1)

    # ---- who re-checks it

    def test_the_owner_lane_gets_the_message_not_the_caller_named_owner(self):
        self.lane("lane-a")
        self.lane("ignored-by-dispatch")
        self.ready("d1", FLEET_NAME="lane-a")
        got = self.dispatch(self.row_for("d1"))
        self.assertEqual((got["d1"]["to"], got["d1"]["via"]), (["lane-a"], "owner"))
        [line] = self.inbox("lane-a", "refresh")
        for words in ("d1", "o/r#12 oldtip -> newtip", "fleet outbox recheck d1", "fleet outbox drop-ask d1", "stale"):
            self.assertIn(words, line)
        self.assertEqual(self.inbox("ignored-by-dispatch"), [])
        self.assertEqual((len(self.inbox("OUTBOX")), len(self.inbox("OUTBOX", "saved"))), (1, 1))  # only the add told it (#1104)
        self.assertFalse([x for x in self.argvs() if x.startswith("launch")])

    def test_a_parked_owner_is_reopened_and_no_lane_is_launched(self):
        self.lane("lane-a", status="parked")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        self.assertIn("reopen lane-a --for-message", self.argvs())
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.assertEqual((len(self.inbox("OUTBOX")), len(self.inbox("OUTBOX", "saved"))), (1, 1))  # only the add told it (#1104)
        self.assertFalse([x for x in self.argvs() if x.split()[:1] == ["launch"]])

    def test_a_gone_owner_hands_the_recheck_to_outbox(self):
        self.ready("d1", FLEET_NAME="lane-gone")
        got = self.dispatch(self.row_for("d1"))
        self.assertEqual((got["d1"]["to"], got["d1"]["via"]), (["OUTBOX"], "outbox"))
        [line] = self.inbox("OUTBOX", "refresh")
        self.assertIn("lane-gone is not a lane any more", line)
        self.assertFalse((self.state / "inbox" / "lane-gone.jsonl").exists())
        self.assertEqual(self.argvs(), [])

    def test_a_failed_reopen_also_tells_outbox(self):
        self.lane("lane-a", status="parked")
        self.ready("d1", FLEET_NAME="lane-a")
        (self.root / "stub-rc").write_text("1")
        got = self.dispatch(self.row_for("d1"))
        self.assertIn("reopen lane-a --for-message", self.argvs())
        self.assertEqual(len(self.inbox("OUTBOX", "refresh")), 1)
        self.assertIn("OUTBOX", got["d1"]["to"])

    def test_every_owner_of_a_merged_draft_is_asked(self):
        self.lane("lane-a")
        self.lane("lane-b")
        self.add("d1", "one\n", FLEET_NAME="lane-a")
        self.add("d2", "two\n", "--join", "d1", chat="Pat (work)", FLEET_NAME="lane-b")
        got = self.dispatch(self.row_for("d2"))  # a merged-away id follows the draft that holds its text
        self.assertEqual(sorted(got["d1"]["to"]), ["lane-a", "lane-b"])
        self.assertEqual((len(self.inbox("lane-a", "refresh")), len(self.inbox("lane-b", "refresh"))), (1, 1))

    # ---- one pending refresh per draft

    def test_the_same_refs_twice_send_one_line_and_new_refs_send_again(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        self.assertEqual(self.dispatch(self.row_for("d1"))["d1"]["skipped"], "already pending")
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.dispatch(self.row_for("d1", dict(MOVED, ref="o/r#13")))
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 2)
        self.assertEqual(self.row("d1")["refresh"]["round"], 2)
        self.fleet("recheck", "d1", FLEET_NAME="lane-a")
        self.fleet("verify", "d1")
        # Answered: the same move offered again changes nothing, so the new approval holds; a further move asks again.
        self.assertEqual(self.dispatch(self.row_for("d1"))["d1"]["skipped"], "already answered")
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.row("d1")["state"]), (2, "verified"))
        self.dispatch(self.row_for("d1", dict(MOVED, now="newertip")))
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.row("d1")["state"]), (3, "stale"))

    def test_a_line_that_never_arrived_goes_out_at_the_next_call_with_no_rows(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        ref = self.row("d1")["refresh"]
        self.edit("d1", refresh=dict(ref, delivered={"lane-a": None}))  # as if the run died before the delivery
        (self.state / "inbox" / "lane-a.jsonl").unlink()
        got = self.dispatch()
        self.assertTrue(got["d1"].get("retry"))
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.assertIsNotNone(self.row("d1")["refresh"]["delivered"]["lane-a"])
        self.dispatch()
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1, "a delivered line is not sent again")

    def test_a_new_event_on_an_unreadable_ref_asks_again_and_a_replay_of_it_does_not(self):
        # The engine owns the key (review PJ1): an event on a ref it can't read carries now="event <time marked>", so a
        # second event is news after the owner answered the first, and a replay of the same queued row is not.
        ev = {"claim": "t", "kind": "ticket", "ref": "ABC-1", "was": None, "reason": "event"}
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        self.dispatch(self.row_for("d1", dict(ev, now="event 2026-12-10T03:00:00Z")))
        self.assertEqual(self.row("d1")["state"], "stale")
        self.fleet("recheck", "d1", FLEET_NAME="lane-a")
        self.fleet("verify", "d1")
        self.approve("d1")
        self.assertEqual(self.dispatch(self.row_for("d1", dict(ev, now="event 2026-12-10T03:00:00Z")))["d1"]["skipped"],
                         "already answered")
        self.assertEqual(self.row("d1")["state"], "verified")
        self.dispatch(self.row_for("d1", dict(ev, now="event 2026-12-10T03:05:00Z")))
        self.assertEqual((self.row("d1")["state"], len(self.inbox("lane-a", "refresh"))), ("stale", 2))
        self.assertIn("stale", self.send("d1", rc=1))

    def test_settled_and_unknown_drafts_are_skipped(self):
        self.ready("d1")
        self.fleet("drop", "d1")
        got = self.dispatch(self.row_for("d1"), self.row_for("nope"), self.row_for("../bad"))
        self.assertEqual(got["d1"]["skipped"], "draft is dropped")
        self.assertEqual(got["nope"]["skipped"], "not in the outbox")
        self.assertEqual(got["../bad"]["skipped"], "bad id")
        self.assertNotIn("refresh", self.row("d1"))

    # ---- the owner's answer

    def test_new_text_from_the_owner_answers_the_refresh(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        self.dispatch(self.row_for("d1"))
        self.add("d1", "The report is done, and merged.\n", FLEET_NAME="lane-a")
        done = self.row("d1")["refresh"]["done"]
        self.assertEqual((done["by"], done["how"]), ("lane-a", "updated"))
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.approve("d1")
        self.send("d1")
        self.assertEqual([x["text"] for x in self.sent()], ["The report is done, and merged."])

    def test_drop_ask_opens_one_decide_call_that_is_not_a_send_and_drops_nothing(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        out = self.fleet("drop-ask", "d1", "--reason", "the PR was closed", FLEET_NAME="lane-a")
        self.assertIn("asked DECIDE", out)
        [q] = self.questions()
        self.assertIn("Drop OUTBOX draft d1", q["question"])
        self.assertIn("the PR was closed", q["question"])
        self.assertIs(q.get("sendApproval"), False)
        self.assertNotIn("outboxDraftId", q)
        self.assertEqual(q["from"], "lane-a")
        self.assertEqual(self.row("d1")["state"], "stale")
        self.assertEqual(self.row("d1")["refresh"]["done"]["how"], "drop-asked")
        self.assertIn("already has the drop call", self.fleet("drop-ask", "d1", "--reason", "again", FLEET_NAME="lane-a"))
        self.assertEqual(len(self.questions()), 1)

    def test_drop_ask_by_the_outbox_desk_needs_no_reground(self):
        # its recommended option is the kit's own, so the check on a desk's rec (issue #1195) must not stop it
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        out = self.fleet("drop-ask", "d1", "--reason", "the PR was closed", FLEET_NAME="OUTBOX", FLEET_ROLE="outbox")
        self.assertIn("asked DECIDE", out)
        [q] = self.questions()
        self.assertEqual((q["from"], q["options"][0]["rec"]), ("OUTBOX", True))

    def test_drop_ask_from_a_long_lane_name_the_launcher_takes_opens_the_call(self):
        # issue #737: the call's source was capped at 40 characters, so a lane the launcher accepts with a longer
        # name got a ValueError from drop-ask. Control: the 40-character name worked before and still does.
        for i, name in enumerate(("l" * 40, "kit-outbox-drop-ask-for-a-lane-with-a-long-name-x1", "a" * 120)):
            mid = "d%d" % (i + 1)
            self.lane(name)
            self.ready(mid, FLEET_NAME=name)
            self.dispatch(self.row_for(mid))
            out = self.fleet("drop-ask", mid, "--reason", "the PR was closed", FLEET_NAME=name)
            self.assertIn("asked DECIDE", out)
            [q] = [x for x in self.questions() if ("Drop OUTBOX draft %s (" % mid) in x["question"]]
            self.assertEqual((q["from"], q["source"]), (name, name))

    def test_a_drop_call_whose_id_was_not_kept_is_found_by_its_question_not_asked_twice(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        self.fleet("drop-ask", "d1", "--reason", "the PR was closed", FLEET_NAME="lane-a")
        [q] = self.questions()
        self.assertEqual(self.row("d1")["dropAsk"]["call"], q["id"])
        self.edit("d1", dropAsk=dict(self.row("d1")["dropAsk"], call=None))  # decision_open answered in other words
        self.assertIn("already has the drop call " + q["id"],
                      self.fleet("drop-ask", "d1", "--reason", "again", FLEET_NAME="lane-a"))
        self.assertEqual(len(self.questions()), 1)

    def test_a_drop_ask_that_cannot_read_decide_says_so_and_asks_nothing(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        self.fleet("drop-ask", "d1", "--reason", "the PR was closed", FLEET_NAME="lane-a")
        path = self.state / "decisions.jsonl"
        kept = path.read_bytes()
        path.unlink()
        path.mkdir()  # unreadable
        out = self.fleet("drop-ask", "d1", "--reason", "again", rc=1, FLEET_NAME="lane-a")
        self.assertIn("can't read DECIDE's calls", out)
        self.assertNotIn("already has the drop call", out)
        path.rmdir()
        path.write_bytes(kept)
        self.assertEqual(len(self.questions()), 1)

    def test_the_log_keeps_ids_and_hashes_only(self):
        self.lane("lane-a")
        self.ready("d1", FLEET_NAME="lane-a")
        self.dispatch(self.row_for("d1"))
        log = (self.odir / "log.jsonl").read_text()
        self.assertIn('"event": "refresh"', log)
        self.assertNotIn("o/r#12", log)
        # #849: the head values hold letters past f, so no random hex id in the log (refresh ids are uuid4 hex) can
        # contain them; "abc" matched one in about 1 run in 400
        self.assertNotIn("oldtip", log.replace(hashlib.sha256(self.body("d1")).hexdigest(), ""))
        self.assertNotIn("newtip", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
