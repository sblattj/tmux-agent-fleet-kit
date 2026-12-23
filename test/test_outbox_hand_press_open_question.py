#!/usr/bin/env python3
"""A hand-posted message is recorded while a `sent N` question is open.

The human approves a draft (`send N`), OUTBOX presses Send by hand and reports it with `fleet outbox hand-sent`. The
human may have typed `sent N` meanwhile, so the kit's question is open. The report is recorded all the same and spends
the approval: sent when the post read back matches, else delivery-unclear. The question goes with it, so `not sent N`
can't bring the approval back. Every order here ends in the same check: nothing goes out through the kit, one press is
on record.

Also: the question says "you pasted and sent it" only after a copy of this text, it names the card's whole label (1b),
and so do the draft list and the two refusals that quote the question."""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_outbox_sent_needs_proof import SentNeedsProof  # noqa: E402

TEXT = "The report is done.\n"
PASTED = "you pasted and sent it yourself"
POSTED = "already posted, so do not send it again"


class Base(SentNeedsProof):
    def approved(self, mid="d1", text=TEXT):
        self.ready(mid, text, thread="19:%s@thread.v2" % mid)
        card = self.old_card = self.approve(mid)[0]
        return card.get("label") or str(card["number"])

    def press(self, mid="d1", readback=None, rc=0, **env):
        extra = []
        if readback is not None:
            path = self.root / "readback.txt"
            path.write_text(readback)
            extra = ["--readback-file", str(path)]
        return self.fleet("hand-sent", mid, *extra, desk="outbox", rc=rc, **env)

    def journal(self, mid="d1"):
        rows = map(json.loads, (self.odir / "approvals.jsonl").read_text().splitlines())
        return [r for r in rows if r["id"] == mid]

    def never_again(self, n, mid="d1"):
        """The old card approves nothing, OUTBOX's send sends nothing, and the press is on record exactly once (the
        journal only grows, so a later answer doesn't take it away)."""
        self.assertNotEqual(self.say("send %s" % n, (n, mid, self.old_card["version"]))[1], 0)
        self.fleet("approve", mid, "--version", self.old_card["version"], "--words", "send %s" % n, desk="decide",
                   rc=None)
        self.assertNotEqual(self.last_rc, 0)
        self.send(mid, rc=1)
        self.assertEqual(self.sent(), [])
        pressed = [r for r in self.journal(mid) if r["used"] and r.get("handSent") and not r.get("outcome")]
        self.assertEqual(len(pressed), 1)


class PressWhileAsked(Base):
    CASES = (("matches", TEXT, "sent"), ("differs", "Another text.", "delivery-unclear"),
             ("empty", "", "delivery-unclear"), ("missing", None, "delivery-unclear"))

    def test_the_press_is_recorded_and_not_sent_does_not_bring_the_approval_back(self):
        for name, readback, state in self.CASES:
            with self.subTest(name):
                mid = "q-" + name
                n = self.approved(mid)
                self.assertEqual(self.say("sent %s" % n)[1], 3)
                self.press(mid, readback)
                row = self.row(mid)
                self.assertEqual(row["state"], state)
                self.assertNotIn("sentAsk", row)
                self.never_again(n, mid)
                self.say("not sent %s" % n)
                self.assertEqual(self.row(mid)["state"], state)
                self.never_again(n, mid)

    def test_an_old_question_does_not_stop_the_report(self):
        n = self.approved()
        self.say("sent %s" % n)
        self.edit("d1", sentAsk=dict(self.row("d1")["sentAsk"], at="2026-12-01T00:00:00Z"))
        self.press(readback=TEXT)
        self.assertEqual(self.row("d1")["state"], "sent")
        self.never_again(n)

    def test_control_not_sent_first_then_the_report(self):
        for name, readback, state in self.CASES:
            with self.subTest(name):
                mid = "r-" + name
                n = self.approved(mid)
                self.assertEqual(self.say("sent %s" % n)[1], 3)
                self.assertEqual(self.say("not sent %s" % n)[1], 0)
                self.press(mid, readback)
                self.assertEqual(self.row(mid)["state"], state)
                self.never_again(n, mid)

    def test_the_unclear_card_then_answers_not_sent_with_a_new_card_only(self):
        n = self.approved()
        self.say("sent %s" % n)
        self.press()
        self.assertIn("delivery unclear", self.card("d1")[0])
        self.assertEqual(self.say("not sent %s" % n)[1], 0)
        self.assertEqual(self.row("d1")["state"], "verified")
        self.never_again(n)

    def test_the_same_report_twice_changes_nothing_and_says_so(self):
        for name, readback, state in self.CASES:
            with self.subTest(name):
                mid = "t-" + name
                n = self.approved(mid)
                self.say("sent %s" % n)
                self.press(mid, readback)
                before = self.ledger()
                out = self.press(mid, readback, rc=1)
                self.assertIn(POSTED, out)
                self.assertEqual(self.ledger(), before)
                self.never_again(n, mid)

    def test_sent_n_that_lands_after_the_report(self):
        # The queue read `sent N` as an approved card's just before the report was recorded; DECIDE runs it after.
        n = self.approved()
        version = self.old_card["version"]
        self.press()
        out = self.fleet("mark-sent", "d1", "--version", version, desk="decide", rc=3)
        self.assertNotIn(PASTED, out)
        self.assertNotIn("send %s sends it" % n, out)
        self.never_again(n)
        self.say("not sent %s" % n)
        self.never_again(n)
        # its unclear card is still the way to answer
        self.card("d1")
        self.assertEqual(self.say("not sent %s" % n)[1], 0)
        self.assertEqual(self.row("d1")["state"], "verified")
        self.never_again(n)

    def test_a_crash_in_the_report(self):
        site = dict(PYTHONPATH=str(self.root / "site"))
        for name, readback, state in self.CASES[:1] + self.CASES[-1:]:
            for when, after in (("before", "delivery-unclear"), ("after", state)):
                with self.subTest(name, when=when):
                    mid = "c-%s-%s" % (name, when)
                    n = self.approved(mid)
                    self.say("sent %s" % n)
                    self.press(mid, readback, rc=None, CRASH=when + ":ledger.json", **site)
                    self.assertNotEqual(self.last_rc, 0)
                    self.assertIn(POSTED, self.press(mid, readback, rc=1))
                    self.never_again(n, mid)
                    self.say("not sent %s" % n)
                    self.never_again(n, mid)
                    if after == "sent":
                        self.assertEqual(self.row(mid)["state"], "sent")
                        continue
                    # the human is not stuck: the unclear card takes the answer
                    self.assertIn("delivery unclear", self.card(mid)[0])
                    _, rc, out = self.say("not sent %s" % n)
                    self.assertEqual((rc, self.row(mid)["state"]), (0, "verified"), out)
                    self.never_again(n, mid)

    def test_a_press_nobody_reported_stops_at_the_chat_check(self):
        # OUTBOX died between the press and the report: the post is a new message in the chat, so its next send stops.
        self.approved()
        self.says("m-1", TEXT, own=True)
        self.send("d1", rc=None)
        self.assertEqual(self.sent(), [])


# whosaid drafts arrived: the open chat reaches back to the send and has no post with the text
ABSENT = ('import json, sys\nprint(json.dumps({"posts": [], "match": {"matched": [], "count": 0, "near": [], '
          '"unidentified": 0}, "exit": 1, "result": "not_found"}))\nsys.exit(1)\n')


class SendWaits(Base):
    """OUTBOX's send waits as soon as the human or OUTBOX says the message is out, also when nothing could be
    recorded."""

    def test_the_send_waits_while_sent_n_still_reads_the_chat(self):
        n = self.approved()
        self.with_posted()  # the chat read doesn't show the post yet
        look = subprocess.Popen(
            self.argv("mark-sent", "d1", "--version", self.old_card["version"], desk="decide"), text=True,
            env=dict(self.env, FLEET_OUTBOX_RELOOK="8"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: look.poll() is None and look.kill())
        due = time.monotonic() + 20
        while "sentAsk" not in self.row("d1") and look.poll() is None and time.monotonic() < due:
            time.sleep(.05)
        self.assertIsNone(look.poll(), "the look ended before the send ran")
        self.assertIn("(sent %s)" % n, self.send("d1", rc=1))
        self.assertEqual(self.sent(), [])
        self.assertIn("ASK sent %s" % n, look.communicate(timeout=60)[0])
        self.assertEqual(look.returncode, 3)
        self.assertEqual(self.sent(), [])

    def absent(self):
        """The tick's look, with a chat that doesn't have the approved text."""
        (self.root / "arrived.py").write_text(ABSENT)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["arrived"] = [sys.executable, str(self.root / "arrived.py"), "--thread", "{thread}",
                                     "--since", "{since}", "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))
        self.tick()

    def refused(self, mid, off, on):
        """A report refused for a passing reason, then the reason passes."""
        n = self.old_card.get("label") or str(self.old_card["number"])
        off()
        out = self.press(mid, TEXT, rc=1)
        self.assertIn(POSTED, out)
        self.assertIn("waits until the human types sent %s or not sent %s" % (n, n), out)
        on()
        self.assertIn("(sent %s)" % n, self.send(mid, rc=1))
        self.assertEqual(self.sent(), [])
        return n

    def switch(self, on):
        cfg = json.loads(self.config.read_text())
        cfg["switches"]["teams"] = on
        self.config.write_text(json.dumps(cfg))

    def test_a_refused_report_holds_the_send_and_a_second_report_is_recorded(self):
        good = self.config.read_text()
        cases = (("switch", lambda: self.switch(False), lambda: self.switch(True)),
                 ("config", lambda: self.config.write_text("{"), lambda: self.config.write_text(good)))
        for name, off, on in cases:
            with self.subTest(name):
                mid = "w-" + name
                self.approved(mid)
                n = self.refused(mid, off, on)
                self.press(mid, TEXT)
                self.assertEqual(self.row(mid)["state"], "sent")
                self.never_again(n, mid)

    def test_a_missing_attachment_holds_the_send_too(self):
        extra = self.root / "a.txt"
        extra.write_text("x")
        self.add("d1", TEXT, "--attachment", str(extra), thread="19:d1@thread.v2")
        self.fleet("verify", "d1")
        self.old_card = self.approve("d1")[0]
        n = self.refused("d1", extra.unlink, lambda: extra.write_text("x"))
        self.assertEqual(self.say("sent %s" % n)[1], 3)
        self.assertEqual(self.say("confirm sent %s" % n)[1], 0)
        self.assertEqual(self.row("d1")["state"], "sent")

    def test_a_post_with_other_words_is_never_called_not_sent_by_the_chat_look(self):
        # The look finds no post with the approved text. OUTBOX read one with other words back, so that proves nothing.
        for mid, readback, state in (("d-differs", "Another text.", "delivery-unclear"),
                                     ("d-missing", None, "verified")):
            with self.subTest(mid):
                self.approved(mid)
                self.press(mid, readback)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                self.absent()
                self.assertEqual(self.row(mid)["state"], state)
                self.send(mid, rc=1)
                self.assertEqual(self.sent(), [])


class RefusedReport(Base):
    def test_a_refusal_says_the_message_is_posted(self):
        def no_send_n(mid):
            self.preview(mid)

        def expired(mid):
            self.approve(mid)
            path = self.odir / "approvals.jsonl"
            rows = [dict(r, at="2026-12-01T00:00:00Z") for r in map(json.loads, path.read_text().splitlines())]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))

        # a text and a chat for each, since a refused report holds its text for its place
        for name, setup in (("no card", lambda mid: None), ("no send N", no_send_n), ("expired", expired)):
            with self.subTest(name):
                mid = "r-" + name.replace(" ", "-")
                text = "The %s report is done.\n" % name
                self.ready(mid, text, thread="19:%s@thread.v2" % mid)
                setup(mid)
                before = self.ledger()
                out = self.press(mid, text, rc=1)
                self.assertIn(POSTED, out)
                self.assertIn("it isn't recorded as sent", out)
                self.assertIn("its text is held", out)
                self.assertEqual(self.ledger(), before)
                card = self.preview(mid)
                out = self.fleet("approve", mid, "--version", card["version"], "--words", "send %s" % card["label"],
                                 desk="decide", rc=1)
                self.assertIn("this text is held for this place by draft %s %s" % (card["label"], mid), out)
                self.assertIn("type sent %s or not sent %s" % (card["label"], card["label"]), out)

    def test_another_role_gets_no_such_line(self):
        self.approved()
        self.assertNotIn(POSTED, self.fleet("hand-sent", "d1", desk="decide", rc=1))


class Words(Base):
    def second_card(self, mid="d1"):
        """A card whose label has a letter."""
        self.approved(mid)
        self.add(mid, "The report is done now.\n", thread="19:%s@thread.v2" % mid)
        self.fleet("verify", mid)
        self.card(mid)
        self.assertRegex(self.label, r"^[0-9]+b$")
        return self.label

    def test_the_question_claims_a_paste_only_after_a_copy_of_this_text(self):
        n = self.approved()
        _, rc, out = self.say("sent %s" % n)
        self.assertEqual(rc, 3)
        self.assertNotIn(PASTED, out)
        self.assertIn("ASK sent %s: is this message in the chat now?" % n, out)
        self.assertIn("confirm sent %s" % n, out)
        self.say("not sent %s" % n)
        self.fleet("copy", "d1")
        self.card("d1")
        self.assertIn(PASTED, self.say("sent %s" % self.label)[2])
        # the copy was of an older text
        self.add("d1", "The report is done now.\n", thread="19:d1@thread.v2")
        self.fleet("verify", "d1")
        self.card("d1")
        self.assertNotIn(PASTED, self.say("sent %s" % self.label)[2])

    def test_the_question_and_its_holds_name_the_whole_label(self):
        n = self.second_card()
        _, rc, out = self.say("sent %s" % n)
        self.assertEqual(rc, 3)
        for words in ("ASK sent %s:", "confirm sent %s if", "not sent %s if", "(send %s sends it)"):
            self.assertIn(words % n, out)
        self.assertIn("(sent %s)" % n, self.send("d1", rc=1))
        self.assertEqual(self.say("confirm sent %s" % n)[1], 0)
        self.assertEqual(self.row("d1")["state"], "sent")

    def rec(self, mid="d1"):
        return next(m["rec"] for m in json.loads(self.fleet("ll", "--json", desk="human")) if m["id"] == mid)

    def test_the_draft_list_names_the_whole_label(self):
        n = self.second_card()
        self.assertEqual(self.rec(), "ready: the human's send %s in DECIDE" % n)
        self.approve("d1")
        path = self.odir / "approvals.jsonl"
        path.write_text("".join(json.dumps(dict(r, at="2026-12-01T00:00:00Z")) + "\n"
                                for r in map(json.loads, path.read_text().splitlines())))
        self.assertEqual(self.rec(), "ready: approval expired; the human's send %s in DECIDE again" % n)

    def test_the_draft_list_names_the_whole_label_of_a_copy_card(self):
        self.copy_only()
        self.ready("d1", TEXT)
        self.card("d1")
        self.add("d1", "The report is done now.\n")
        self.fleet("verify", "d1")
        self.card("d1")
        self.assertRegex(self.label, r"^[0-9]+b$")
        self.assertEqual(self.rec(), "copy: the human pastes it, then sent %s in DECIDE" % self.label)


# only their helpers are wanted here, not the tests they carry
for _name in [x for x in dir(SentNeedsProof) if x.startswith("test_")]:
    setattr(Base, _name, None)
del SentNeedsProof, Base

if __name__ == "__main__":
    unittest.main()
