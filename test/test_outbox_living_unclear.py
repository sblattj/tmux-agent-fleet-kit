#!/usr/bin/env python3
"""Unsent drafts (issue #492): reminders, unclear deliveries, app switches and the copy.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a fake copy command. Each claim has a control
that must differ. usage: test_outbox_living_unclear.py [unittest args]
"""
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HOUR, LivingBase  # noqa: E402


class Living(LivingBase):
    # ---- reminders

    def test_reminders_at_four_hours_then_daily(self):
        t = int(time.time())
        self.lane("lane-a")
        self.old("d1", t, FLEET_NAME="lane-a")
        self.tick(t + 3 * HOUR)
        self.assertEqual((self.inbox("lane-a"), self.inbox("DECIDE")), ([], []))
        self.tick(t + 4 * HOUR - 600)
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.inbox("DECIDE")), (1, []))
        self.tick(t + 4 * HOUR - 60)
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.inbox("DECIDE")), (1, []))
        self.fleet("recheck", "d1", FLEET_NAME="lane-a", FLEET_NOW=str(t + 4 * HOUR - 30))
        for _ in range(3):  # every tick is a new process
            self.tick(t + 4 * HOUR)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 1)
        self.assertIn("rechecked", line[0])
        self.assertNotIn("not rechecked", line[0])
        self.assertNotIn("waiting\n", line[0])
        self.tick(t + 27 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 28 * HOUR)            # the owner is asked, doesn't answer
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 28 * HOUR + 901)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 2)
        self.assertIn("not rechecked by lane-a", line[1])
        self.fleet("drop", "d1")
        self.tick(t + 90 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    def test_a_gone_or_parked_owner_is_not_reopened_and_drafts_share_a_line(self):
        t = int(time.time())
        self.lane("parked-lane", status="parked")
        self.old("d1", t, FLEET_NAME="parked-lane")
        self.old("d2", t, FLEET_NAME="gone-lane")
        self.old("young", t + 3 * HOUR)
        self.tick(t + 5 * HOUR)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 1)
        for want in ("2 unsent", "not rechecked by parked-lane", "not rechecked by gone-lane"):
            self.assertIn(want, line[0])
        self.assertNotIn("young", line[0])
        self.assertEqual(self.inbox("parked-lane"), [])

    def test_ticks_at_once_crashes_and_lost_state_never_double_a_line(self):
        t = int(time.time())
        self.old("d1", t)
        at = dict(self.env, FLEET_NOW=str(t + 5 * HOUR))
        procs = [subprocess.Popen(self.argv("tick"), env=at, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                 for _ in range(6)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 6, [p.stdout.read() for p in procs])
        for p in procs:
            p.stdout.close()
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        # killed after the delivery, before it was noted
        saved = json.loads((self.odir / "living.json").read_text())
        key = self.inbox("DECIDE", "reminder")[0].split("]")[0].split()[-1]
        rec = saved["drafts"]["d1"]
        saved["out"][key] = {"to": "DECIDE", "apply": {"remind": {"d1": dict(rec)}}}
        saved["drafts"]["d1"] = dict(rec, next=t + 4 * HOUR, count=0)
        (self.odir / "living.json").write_text(json.dumps(saved))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        # control: killed before the delivery, so the line is still owed
        saved["out"] = {"0000000000": saved["out"][key]}
        (self.odir / "living.json").write_text(json.dumps(saved))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)
        for damage in (lambda p: p.unlink(), lambda p: p.write_text("{torn")):
            damage(self.odir / "living.json")
            self.tick(t + 6 * HOUR)
            self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    def test_a_moved_clock_and_days_without_a_tick(self):
        t = int(time.time())
        self.old("d1", t)
        self.tick(t + 24 * HOUR * 9)                # nine days without a tick: one line, no catch-up
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 24 * HOUR * 9 + 60)
        self.tick(t + 5 * HOUR)                     # the clock moves back: no line now
        self.tick(t + 28 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 30 * HOUR)                    # and the next one is a day later, not in nine days
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    # ---- unclear deliveries

    def test_an_unclear_delivery_is_checked_and_asked_once_and_never_sent_again(self):
        self.ready("other", thread="t-9", chat="Sam")
        self.tick()
        self.assertEqual(self.lines("calls"), [])   # nothing due: no adapter call
        this = self.unclear("d1")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.lines("calls"), ["read", "read", "send", "list"])  # the card's read, the send's own (#890)
        asked = self.questions()
        self.assertEqual([q["status"] for q in asked], ["open"])
        self.assertIn("d1 " + this, asked[0]["question"])
        self.assertNotIn("The report is done", asked[0]["question"])
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        self.assertIn("spent", self.send("d1", rc=1))
        self.preview("d1", rc=1)
        self.fleet("copy", "d1", rc=1)
        self.assertEqual(len(self.sent()), 1)
        # control: the chat shows the other one, so nobody is asked about it
        self.approve("other")
        self.answer_with("no idea", 3)
        self.send("other")
        (self.root / "list.json").write_text(json.dumps([{"id": "other", "state": "sent", "messageId": "m-9"}]))
        self.tick()
        self.assertEqual((self.row("other")["state"], len(self.questions())), ("sent", 1))

    def test_the_answer_not_sent_needs_a_new_preview_and_send(self):
        this = self.unclear("d1")
        number = self.row("d1")["sendPreview"]["number"]
        self.tick()
        self.fleet("answer", "d1", "not-sent", "--attempt", this, rc=1)  # only DECIDE relays an answer
        self.decide(self.questions()[0]["id"], "b")
        self.tick()
        m = self.row("d1")
        self.assertEqual((m["state"], "sendPreview" in m), ("verified", False))
        self.assertEqual(len(self.sent()), 1)
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        self.send("d1", rc=1)
        card, _ = self.approve("d1")
        self.assertGreater(card["number"], number)
        self.send("d1")
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (2, "sent"))
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_a_changed_answer_does_nothing_and_is_asked_again_once(self):
        self.unclear("d1")
        self.tick()
        for n in (1, 2):  # each changed answer gives one new question
            cid = self.questions()[-1]["id"]
            self.decide(cid, "a")
            subprocess.run(self.argv(desk="decide")[:-2] + [
                sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m\n"
                "m.amend_decision(sys.argv[2], 'no, wait', caller='decide')", str(Path(__file__).resolve().parents[1] / "lib"), cid],
                check=True, timeout=60, env=dict(self.env, FLEET_NAME="DECIDE"))
            for _ in range(3):
                self.tick()
            self.assertEqual((self.row("d1")["state"], len(self.questions())), ("delivery-unclear", n + 1))
        self.decide(self.questions()[-1]["id"], "a")
        self.tick()
        self.tick()
        self.assertEqual((self.row("d1")["state"], len(self.questions())), ("sent", 3))

    def test_the_answer_sent_closes_it_and_other_words_change_nothing(self):
        for mid, words, state in (("d1", "a", "sent"), ("d2", "no idea, ask them", "delivery-unclear")):
            self.unclear(mid, thread=mid, chat=mid)
            self.tick()
            self.decide(self.questions()[-1]["id"], words)
            self.tick()
            self.tick()
            self.assertEqual(self.row(mid)["state"], state)
        self.assertEqual((len(self.sent()), len(self.questions())), (2, 2))
        this = self.row("d2")["approval"]
        self.assertIn("d2 is sent", self.fleet("answer", "d2", "sent", "--attempt", this, desk="decide"))

    def test_the_answer_typed_for_the_card_settles_the_draft_and_its_question(self):
        for mid, words, state in (("d1", "sent %d", "sent"), ("d2", "not sent %d", "verified")):
            with self.subTest(words):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.tick()
                asked = self.questions()[-1]
                self.assertEqual((asked["status"], asked["sendApproval"], "outboxDraftId" in asked), ("open", False, False))
                out, number = self.card(mid)
                self.assertIn("delivery unclear", out)
                self.assertEqual(self.typed(words % number)["run"][-1], this)
                self.assertEqual((self.row(mid)["state"], self.questions()[-1]["status"]), (state, "answered"))
                self.tick()
                self.assertEqual((self.row(mid)["state"], self.inbox("DECIDE", "settled")), (state, []))
        self.assertEqual((len(self.sent()), len(self.questions())), (2, 2))

    def test_the_answers_log_line_decides(self):
        """An answer waits for its line in the decisions log, and without one the draft stays unclear."""
        from answer_log_tools import relog, unlog
        for mid, late, state in (("d1", True, "sent"), ("d2", False, "delivery-unclear")):
            with self.subTest(late=late):
                self.unclear(mid, thread=mid, chat=mid)
                self.tick()
                cid = self.questions()[-1]["id"]
                self.decide(cid, "a")
                lines = unlog(self.state, cid, late=late)
                self.assertEqual("doesn't count" in self.tick(), not late)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                relog(self.state, lines)
                self.tick()
                self.assertEqual(self.row(mid)["state"], state)

    def test_an_answer_about_an_older_attempt_changes_nothing(self):
        first = self.unclear("d1")
        self.tick()
        out = self.fleet("answer", "d1", "not-sent", "--attempt", first, desk="decide")
        self.assertIn("new preview", out)
        self.assertEqual(self.questions()[0]["status"], "answered")
        for state in ("verified", "delivery-unclear"):
            for words in ("sent", "not-sent"):
                with self.subTest(state=state, words=words):
                    before = self.row("d1")
                    self.assertEqual(before["state"], state)
                    self.assertIn("older attempt", self.fleet("answer", "d1", words, "--attempt", first, desk="decide", rc=1))
                    self.assertEqual(self.row("d1"), before)
            if state == "verified":
                self.approve("d1")
                self.send("d1")
        self.tick()
        self.assertEqual([q["status"] for q in self.questions()], ["answered", "open"])
        second = self.row("d1")["approval"]
        self.assertNotEqual(first, second)
        self.fleet("answer", "d1", "sent", "--attempt", second, desk="decide")  # control
        self.assertEqual(self.row("d1")["state"], "sent")

    def test_a_late_message_id_closes_the_draft_before_the_new_send(self):
        this = self.unclear("d1")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide")
        self.approve("d1")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "sent", "messageId": "late"}]))
        self.fleet("sync")
        self.assertEqual((self.row("d1")["state"], self.row("d1")["messageId"]), ("sent", "late"))
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_late_message_id_while_the_new_send_runs(self):
        for mid, receipt, rc in (("ok", '{"sent":true,"mid":"second-mid"}', 0), ("unclear", "no idea", 3)):
            with self.subTest(mid):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.fleet("answer", mid, "not-sent", "--attempt", this, desk="decide")
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "sending").unlink()
                (self.root / "hold").touch()
                before = len(self.sent())
                p = self.start("send", mid, desk="outbox", signal="sending")
                (self.root / "list.json").write_text(json.dumps([{"id": mid, "state": "sent", "messageId": "late-" + mid}]))
                self.fleet("sync")
                self.assertEqual(self.row(mid)["state"], "sent")
                (self.root / "hold").unlink()
                out, _ = p.communicate(timeout=30)
                self.assertEqual(self.row(mid)["state"], "sent")
                double = "went out twice" if rc == 0 else "may have gone out twice"
                self.assertIn(double, out)
                self.assertIn(double + ": message late-" + mid, self.inbox("DECIDE", "result")[-1])
                self.assertIn("sent-twice", self.fleet("log"))
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before + 1)

    def test_a_late_message_id_after_the_text_changed_keeps_the_new_text(self):
        this = self.unclear("d1")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide")
        self.add("d1", "A different text.")
        self.fleet("verify", "d1")
        self.approve("d1")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "sent", "messageId": "late"}]))
        self.fleet("sync")
        self.assertEqual(self.row("d1")["state"], "stale")
        self.send("d1", rc=1)
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertEqual(self.preview("d1")["earlierTextSent"], ["d1"])
        self.assertEqual(len(self.sent()), 1)

    def test_a_late_id_of_a_different_text_while_the_new_send_runs(self):
        for mid, receipt, rc in (("ok", '{"sent":true,"mid":"second-mid"}', 0), ("unclear", "no idea", 3), ("failed", "no", 9)):
            with self.subTest(mid):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.fleet("answer", mid, "not-sent", "--attempt", this, desk="decide")
                self.add(mid, "A different text.", thread=mid, chat=mid)
                self.fleet("verify", mid)
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "sending").unlink()
                (self.root / "hold").touch()
                p = self.start("send", mid, desk="outbox", signal="sending")
                (self.root / "list.json").write_text(json.dumps([{"id": mid, "state": "sent", "messageId": "late-" + mid}]))
                self.assertIn("WARN", self.fleet("sync"))
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")  # this attempt isn't settled by the old id
                (self.root / "hold").unlink()
                out, _ = p.communicate(timeout=30)
                self.assertIn("went out twice" if rc == 0 else "may have gone out twice" if rc == 3 else
                              "It may have gone out twice", out)
                self.assertIn("late-" + mid, out)
                self.assertRegex(self.inbox("DECIDE", "result")[-1], "gone? out twice|went out twice")
                self.fleet("sync")  # the old row is still listed
                rows = [x for x in json.loads(self.fleet("log", "--json")) if x["id"] == mid]
                twice = [x["messageId"] for x in rows if x["event"] == ("sent-twice" if rc == 0 else "maybe-sent-twice")]
                self.assertEqual(twice, ["late-" + mid])
                self.assertEqual([x["event"] for x in rows].count("sent-earlier-text"), 1)
                m = self.row(mid)
                self.assertEqual((m["state"], m.get("messageId")),
                                 ("sent", "second-mid") if rc == 0 else ("delivery-unclear", None))

    def test_a_late_id_for_a_draft_that_was_merged_away(self):
        for state in ("sent", "dropped"):
            with self.subTest(state):
                host, gone = state, state + "-2"
                self.merged(host)
                self.send(host) if state == "sent" else self.fleet("drop", host)
                own = self.row(host).get("messageId")
                (self.root / "list.json").write_text(json.dumps([{"id": gone, "state": "sent", "messageId": "late-" + gone}]))
                out = self.fleet("sync")
                self.assertTrue("WARN" in out and "late-" + gone in out, out)
                self.assertNotIn("WARN", self.fleet("sync"))  # once
                rows = [x for x in json.loads(self.fleet("log", "--json")) if x["event"] == "sent-earlier-text"]
                self.assertEqual([x["messageId"] for x in rows if x["id"] == gone], ["late-" + gone])
                m = self.row(host)
                self.assertEqual((m["state"], m.get("messageId"), m["sentOutside"]), (state, own, {gone: "late-" + gone}))
        # the merged draft's own first text, found after the combined one was sent
        (self.root / "list.json").write_text(json.dumps([{"id": "sent", "state": "sent", "messageId": "late-own"}]))
        self.assertIn("late-own", self.fleet("sync"))
        self.assertEqual(self.row("sent")["messageId"], "first-mid")

    def test_two_crashes_in_a_row_leave_a_draft_that_can_go_on(self):
        self.ready("d1")
        self.approve("d1")
        crash = dict(PYTHONPATH=str(self.root / "site"), CRASH="before:ledger.json")
        self.send("d1", rc=None, **crash)
        self.tick(int(time.time()) + HOUR)
        this = re.match(r"\[outbox d1 (\S+)\]", self.questions()[0]["question"]).group(1)
        # the tick must not have repaired the ledger: this is the crash before any write
        self.edit("d1", state="verified")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide", rc=None, **crash)
        shown = [json.loads(self.fleet("show", "d1", "--json")) for _ in range(2)]
        self.assertEqual(shown[0], shown[1])
        self.assertEqual((shown[0]["state"], self.sent()), ("verified", []))
        self.assertIn("show the current preview", self.send("d1", rc=1))
        self.approve("d1")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_three_facts_make_a_confirmed_non_delivery(self):
        proof = '{"ok":false,"sent":false}'
        cases = (("all", "log line\n" + proof, 4, False, "verified"), ("code", proof, 5, False, "delivery-unclear"),
                 ("signal", proof, 4, True, "delivery-unclear"), ("no-json", "refused", 4, False, "delivery-unclear"),
                 ("half", '{"ok":false}', 4, False, "delivery-unclear"),
                 ("not-last", proof + "\ndone", 4, False, "delivery-unclear"),
                 ("truthy", '{"ok":0,"sent":false}', 4, False, "delivery-unclear"))
        self.configure(send={"not_delivered_exit": [4]})
        for mid, receipt, rc, signal, state in cases:
            with self.subTest(mid):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "signal").touch() if signal else None
                self.send(mid, rc=1)
                (self.root / "signal").unlink() if signal else None
                self.assertEqual(self.row(mid)["state"], state)
                self.assertIn("(%s): %s" % (mid, "not sent" if state == "verified" else "unclear"),
                              self.inbox("DECIDE", "result")[-1])
                # a proven non-delivery keeps the approval, so the retry runs (and is refused again); unclear doesn't
                before = len(self.sent())
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before + (state == "verified"))
        # control: without the setting the same proof stays unclear
        self.configure()
        self.ready("off", thread="off", chat="off")
        self.approve("off")
        self.answer_with(proof, 4)
        self.send("off", rc=1)
        self.assertEqual(self.row("off")["state"], "delivery-unclear")

    def test_a_check_that_fails_is_tried_again_before_anybody_is_asked(self):
        self.unclear("d1")
        t = int(time.time())
        (self.root / "list-fails").touch()
        self.tick(t)
        self.tick(t + 600)
        self.assertEqual(self.questions(), [])
        self.tick(t + 1801)
        self.assertEqual(len(self.questions()), 1)
        self.assertIn("couldn't be checked", self.questions()[0]["question"])
        # a tick killed after asking finds its question again
        state = json.loads((self.odir / "living.json").read_text())
        state["questions"] = {}
        (self.odir / "living.json").write_text(json.dumps(state))
        (self.root / "list-fails").unlink()
        self.tick(t + 1900)
        self.assertEqual(len(self.questions()), 1)

    def test_drafts_repaired_in_the_same_second_are_each_asked_about(self):
        for mid in ("d1", "d2", "pending"):
            self.ready(mid, thread=mid, chat=mid)
            self.approve(mid)
        self.add("more", "another text", "--join", "pending", thread="pending", chat="pending")
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write("garbage\n")
        self.fleet("repair-approvals")
        stamp = "2026-01-01T00:00:00Z"
        for mid in ("d1", "d2", "pending"):
            self.assertEqual(self.row(mid)["state"], "delivery-unclear")
            self.edit(mid, updatedAt=stamp)
        self.tick()
        self.tick()
        asked = {q["question"].split()[1]: q for q in self.questions()}
        self.assertEqual((sorted(asked), len(self.questions())), (["d1", "d2", "pending"], 3))
        for mid, words in (("d1", "a"), ("d2", "b"), ("pending", "a")):
            self.decide(asked[mid]["id"], words)
        self.tick()
        self.assertEqual([self.row(x)["state"] for x in ("d1", "d2", "pending")], ["sent", "verified", "drafted"])
        # what waited beside the text that went out is still there
        self.assertEqual([p["text"] for p in self.parts("pending")["parts"]], ["The report is done.", "another text"])
        self.assertIn("already went out", self.fleet("merge", "pending"))
        self.assertEqual(self.sent(), [])

    def test_odd_adapter_types_are_not_damage(self):
        (self.root / "list.json").write_text(json.dumps([
            {"id": 7, "chat": 42, "from": {"x": 1}, "state": "drafted"}, {"id": "ok", "chat": "Pat", "state": "drafted"}]))
        self.fleet("sync")
        t = int(time.time())
        self.tick(t + 5 * HOUR)
        self.assertEqual((sorted(self.ledger()), self.inbox("ROUTE")), (["7", "ok"], []))
        self.assertEqual(self.inbox("DECIDE", "reminder")[0].count("not rechecked, no owner"), 2)

    # ---- switches and the copy

    def test_switches_are_off_by_default_and_name_the_setting(self):
        cfg = json.loads(self.config.read_text())
        for value in (None, {}, {"teams": "true"}, {"teams": 1}, {"messages": True}):
            with self.subTest(value=value):
                if value is None:
                    cfg.pop("switches")
                else:
                    cfg["switches"] = value
                self.config.write_text(json.dumps(cfg))
                rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
                self.assertEqual((rows["teams"]["switch"], rows["teams"]["way"]), (False, "copy"))
                self.assertIn("switches.teams", rows["teams"]["reason"])
        self.assertIn("no send adapter for messages", rows["messages"]["reason"])  # on, but nothing can send it
        self.assertEqual((rows["messages"]["switch"], rows["messages"]["way"]), (True, "copy"))
        self.assertEqual([rows[x]["way"] for x in ("email", "slack")], ["copy", "copy"])
        self.ready("d1")
        self.assertEqual(self.preview("d1")["delivery"]["way"], "copy")
        self.assertIn("switches.teams", self.approve("d1", rc=1)[1])
        self.configure()
        self.assertEqual(json.loads(self.fleet("switches", "--json"))[0]["way"], "send")
        self.approve("d1")
        self.assertEqual(self.sent(), [])  # a switch sends nothing

    def test_a_send_command_without_the_snapshot_settings_means_copy(self):
        run = [sys.executable, str(self.root / "adapter.py"), "send", "{id}"]
        both, snapshot, file = ["send.snapshot", "{approval_file}"], ["send.snapshot"], ["{approval_file}"]
        self.ready("d1")
        for send, names in (({"snapshot": False, "command": run}, both), ({"snapshot": False}, snapshot),
                            ({"snapshot": "true"}, snapshot), ({"command": run}, file)):
            with self.subTest(send=send):
                self.configure(send=send)
                teams = json.loads(self.fleet("switches", "--json"))[0]
                self.assertEqual((teams["switch"], teams["way"], teams["adapter"]), (True, "copy", False))
                self.assertEqual([x for x in both if x in teams["reason"]], names)
                card = self.card("d1")[0]
                self.assertIn(teams["reason"], card)
                self.assertIn(teams["reason"], self.approve("d1", rc=1)[1])
                self.send("d1", rc=1)
        self.configure(adapter={"format": "whosaid"})
        teams = json.loads(self.fleet("switches", "--json"))[0]
        # The whosaid format reads drafts with `whosaid drafts show ID --json` when adapter.show is unset (#593).
        self.assertEqual((teams["way"], teams["adapter"], "adapter.show" in teams["reason"]), ("send", True, False))
        self.assertEqual(self.sent(), [])
        self.configure()  # control: the same draft with everything set
        self.assertIs(json.loads(self.fleet("switches", "--json"))[0]["adapter"], True)
        self.approve("d1")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_switch_turned_off_between_approval_and_send(self):
        self.ready("d1")
        self.approve("d1")
        self.configure(switches={"teams": False, "messages": True})
        self.assertIn("switches.teams", self.send("d1", rc=4))  # 4: the card showed another way
        self.assertEqual((self.sent(), self.row("d1")["state"]), ([], "verified"))
        self.configure()
        self.assertEqual(self.sent(), [])
        self.send("d1")  # control: on again, the approval was never spent
        self.assertEqual(len(self.sent()), 1)

    def test_a_switch_turned_off_after_send_has_started(self):
        site = dict(PYTHONPATH=str(self.root / "site"), PAUSE="send")
        for mid, off in (("off", True), ("control", False)):
            with self.subTest(mid):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                (self.root / "paused").unlink(missing_ok=True)
                (self.root / "pause").touch()
                p = self.start("send", mid, desk="outbox", signal="paused", **site)
                if off:
                    self.configure(switches={"teams": False, "messages": True})
                (self.root / "pause").unlink()
                out, _ = p.communicate(timeout=40)
                self.assertEqual(p.returncode, 4 if off else 0, out)
                self.assertEqual([x["id"] for x in self.sent()], [] if off else [mid])
                if off:
                    self.assertIn("switches.teams", out)
                    self.assertEqual(self.row(mid)["state"], "verified")
                    self.configure()

    def test_the_copy(self):
        extra = self.root / "plan.txt"
        extra.write_text("x")
        self.add("d1", "Hi **there**\n", "--attachment", str(extra))
        self.fleet("copy", "d1", rc=1)  # not verified
        self.fleet("verify", "d1")
        self.approve("d1")
        out = self.fleet("copy", "d1")
        self.assertEqual((self.root / "clipboard").read_text(), "Hi **there**")
        self.assertIn("attach by hand: plan.txt", out)
        self.assertIn("draft changed", self.send("d1", rc=1))  # the human may have pasted it already
        self.assertEqual(self.sent(), [])
        self.assertIn("copied", self.fleet("ll"))
        self.fleet("mark-sent", "d1", desk="human")
        self.fleet("copy", "d1", rc=1)
        for mid, app in (("mail", "email"), ("none", None)):
            self.ready(mid, "for " + mid, app=app, thread=None, chat=mid)
            self.fleet("copy", mid)
            self.assertEqual((self.root / "clipboard").read_text(), "for " + mid)

    def test_a_copied_draft_is_closed_with_the_number_of_its_card(self):
        for mid, on in (("off", False), ("on", True)):  # a draft the fleet could send may be pasted by hand too
            with self.subTest(mid):
                self.configure(switches={"teams": on})
                self.ready(mid, thread=mid, chat=mid)
                self.assertIn("type sent NUMBER in DECIDE", self.fleet("copy", mid))  # no card was shown yet
                self.card(mid)
                number = self.label
                self.assertIn("type sent %s in DECIDE" % number, self.fleet("copy", mid))
                if on:  # a card shown after the copy is a new version (2b, #950), and says what to type
                    out, _ = self.card(mid)
                    number = self.label
                    self.assertIn("If you already pasted and sent it, type sent %s instead" % number, out)
                hold, = [r for r in json.loads((self.odir / "holds.json").read_text()) if r["id"] == mid]
                answer = self.typed("not sent %s" % number)
                self.assertEqual((answer["label"], answer["run"]), (str(number), [
                    "fleet", "outbox", "hold-answer", mid, "not-sent", "--hold", hold["key"]]))
                self.assertEqual((self.sent(), self.row(mid).get("sentAt")), ([], None))
                self.assertEqual(self.row(mid)["state"], "verified")
                self.typed("sent %s" % number, run_rc=3)  # #619: the kit asks first, and records on the confirm
                self.assertEqual(self.row(mid)["state"], "verified")
                self.typed("confirm sent %s" % number)
                self.assertEqual((self.row(mid)["state"], self.row(mid)["sentBy"]), ("sent", "decide"))
        # controls, with the switch on: never copied, and copied before the text changed
        self.ready("d1")
        self.card("d1")
        self.typed("sent %s" % self.label, run_rc=3)  # #619: asks, records nothing
        self.assertEqual(self.row("d1")["state"], "verified")
        self.fleet("copy", "d1")
        self.add("d1", "Another text.")
        self.fleet("verify", "d1")
        out, _ = self.card("d1")
        number = self.label
        self.assertNotIn("already pasted", out)
        self.typed("sent %s" % number, run_rc=3)
        self.assertEqual((self.row("d1")["state"], self.sent()), ("verified", []))

    def test_a_bare_sent_needs_a_card_that_said_copied(self):
        self.ready("d1")
        out, _ = self.card("d1")
        number = self.label
        self.assertNotIn("already pasted", out)
        self.fleet("copy", "d1")
        for words in ("sent", "not sent"):
            self.assertIn("Type the number: %s %s (d1)" % (words, number), self.typed(words, rc=1))
        self.assertEqual(self.row("d1")["state"], "verified")
        self.assertEqual(self.typed("not sent %s" % number)["id"], "d1")  # control: the number still works
        out, _ = self.card("d1")
        number = self.label
        self.assertIn("already pasted", out)
        self.typed("sent", run_rc=3)
        self.assertEqual(self.row("d1")["state"], "verified")
        self.typed("confirm sent %s" % number)
        self.assertEqual((self.row("d1")["state"], self.row("d1")["sentBy"], self.sent()), ("sent", "decide", []))

    def test_a_bare_sent_with_a_damaged_card_number_closes_nothing(self):
        numbers = {}
        for mid in ("d1", "d2"):
            self.ready(mid, thread=mid, chat=mid)
            self.fleet("copy", mid)
            numbers[mid] = self.card(mid)[1]
        shown = self.row("d1")["sendPreview"]
        for bad in ("x", None, [1], True, float(numbers["d2"])):
            with self.subTest(bad=bad):
                self.edit("d1", sendPreview={**shown, "number": bad})
                for words in ("sent", "not sent"):
                    out = self.typed(words, rc=1)
                    self.assertIn("The card number of d1 is damaged, so nothing was recorded.", out)
                    self.assertIn("type the number: %s %d (d2)." % (words, numbers["d2"]), out)
                self.typed("sent %d" % numbers["d1"], rc=1)
                self.assertEqual(self.typed("not sent %d" % numbers["d2"])["id"], "d2")
        self.assertEqual([self.row(mid)["state"] for mid in numbers], ["verified", "verified"])
        self.typed("sent %d" % numbers["d2"], run_rc=3)
        self.typed("confirm sent %d" % numbers["d2"])
        self.assertIn("The card number of d1 is damaged", self.typed("sent", rc=1))  # also when it's the only one
        self.edit("d1", sendPreview=shown)  # control: the same draft with its number back
        self.typed("sent", run_rc=3)
        self.typed("confirm sent %d" % numbers["d1"])
        self.assertEqual([self.row(mid)["state"] for mid in numbers], ["sent", "sent"])

    def test_a_number_two_drafts_have_closes_neither(self):
        numbers = {}
        for mid in ("d1", "d2", "d3"):
            self.ready(mid, thread=mid, chat=mid)
            if mid != "d3":
                self.fleet("copy", mid)
            numbers[mid] = self.card(mid)[1]
        shown = self.row("d1")["sendPreview"]
        for other in ("d2", "d3"):  # d3 was shown but never copied
            with self.subTest(other=other):
                self.edit("d1", sendPreview={**shown, "number": numbers[other]})
                for words in ("sent", "not sent"):
                    out = self.typed("%s %d" % (words, numbers[other]), rc=1)
                    self.assertIn("d1 and %s have the same card number %d, so nothing was recorded."
                                  % (other, numbers[other]), out)
                self.assertEqual([self.row(mid)["state"] for mid in numbers], ["verified"] * 3)
        self.edit("d1", sendPreview=shown)  # control: each has its own number again
        self.typed("sent %d" % numbers["d2"], run_rc=3)
        self.typed("confirm sent %d" % numbers["d2"])
        self.assertEqual([self.row(mid)["state"] for mid in numbers], ["verified", "sent", "verified"])

    def test_a_damaged_card_number_is_refused_by_approve_and_left_out_by_copy(self):
        self.ready("d1")
        _, number = self.card("d1")
        shown = self.row("d1")["sendPreview"]
        approve = ("approve", "d1", "--version", shown["version"], "--words", "send %d" % number)
        for bad in ("x", None, [1], True, float(number)):
            with self.subTest(bad=bad):
                self.edit("d1", sendPreview={**shown, "number": bad})
                # Any other value than None makes the whole row damaged, which is said first.
                self.assertTrue(self.fleet(*approve, desk="decide", rc=1).startswith(
                    "FAIL approve: the card number of d1 is damaged, so nothing was approved" if bad is None
                    else "FAIL the ledger row of d1 is damaged"))
                self.send("d1", rc=1)
        self.assertEqual(self.sent(), [])
        self.edit("d1", sendPreview=shown)  # control: the same card with its number back
        self.fleet(*approve, desk="decide")
        self.send("d1")
        self.assertEqual([x["id"] for x in self.sent()], ["d1"])
        self.ready("d2", thread="t-2", chat="Sam")
        self.card("d2")
        self.edit("d2", sendPreview={**self.row("d2")["sendPreview"], "number": None})
        self.assertIn("type sent NUMBER in DECIDE", self.fleet("copy", "d2"))

    def test_the_built_in_copy_makes_rich_text(self):
        fake = self.root / "bin"
        fake.mkdir()
        (fake / "osascript").write_text('#!/bin/sh\ncat > "$FIXTURE/script"\ncat "$4" > "$FIXTURE/html"\ncat "$5" > "$FIXTURE/plain"\n')
        (fake / "osascript").chmod(0o755)
        self.configure(copy={})
        text = "See [#4](https://example.invalid/a?b=1&c=2) **now** `a<b`\n\n- one\n- two\n"
        self.ready("d1", text)
        path = str(fake) + os.pathsep + self.env["PATH"]
        if sys.platform != "darwin":
            self.assertIn("copy.command", self.fleet("copy", "d1", rc=1, PATH=path))
            return
        self.fleet("copy", "d1", PATH=path)
        page = (self.root / "html").read_text()
        for want in ('<a href="https://example.invalid/a?b=1&amp;c=2">#4</a>', "<b>now</b>", "<code>a&lt;b</code>",
                     "<ul><li>one</li><li>two</li></ul>"):
            self.assertIn(want, page)
        self.assertEqual((self.root / "plain").read_text(), text.rstrip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
