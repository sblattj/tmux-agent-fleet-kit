#!/usr/bin/env python3
"""The human's last word about a send counts: `not sent N` typed after `sent N` stays.

Each order is played for a Teams draft and for a Messages draft, with stand-in senders and scratch state. b is another
draft with a's text for a's chat: it may only go out on a card that says a was called not sent.
usage: test_outbox_last_word.py [unittest args]
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outbox_last_word_base as base  # noqa: E402

living = base.living
SAID = base.SAID


class Orders:
    """Mixed into a class per app."""

    def check(self, order, asked=True):
        self.play(order, asked)
        self.stays_not_sent()
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")

    def test_sent_then_not_sent(self):
        self.check("sn")

    def test_sent_tick_not_sent(self):
        self.check("stn")

    def test_sent_not_sent_tick(self):
        self.check("snt")

    def test_sent_not_sent_new_card(self):
        self.check("snc")

    def test_restart_between_the_words(self):
        self.check("srn")

    def test_restart_after_the_words(self):
        self.check("snr")

    def test_before_the_tick_asked(self):
        self.check("sn", asked=False)

    def test_one_not_sent_is_enough_without_a_tick(self):
        self.play("sn")
        self.assertEqual(self.row("a")["state"], "verified")
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")

    def test_plain_not_sent(self):
        self.check("n")

    def test_not_sent_then_sent(self):
        self.play("ns")
        for _ in range(3):
            self.tick()
            self.assertEqual(self.row("a")["state"], "sent")
        self.steps("n")
        self.stays_not_sent()

    def test_pasted_by_hand(self):
        self.make("a")
        self.card("a")
        self.fleet("copy", "a", desk="decide")
        self.typed("sent " + self.label, run_rc=3)
        self.typed("confirm sent " + self.label)
        self.assertEqual(self.row("a")["state"], "sent")
        self.typed("not sent " + self.label)
        self.stays_not_sent()
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")

    def test_the_draft_itself_can_go_again(self):
        self.play("sn")
        self.stays_not_sent()
        self.goes_out_only_with_the_sentence("a")

    # ---- cards from before his word: one stop each, then the new card counts

    def older_card(self, approved):
        self.play("s")
        self.make("b", "--separate")
        label = self.label
        if approved:
            card, _ = self.approve("b")
        else:
            card = self.preview("b")
        self.label = label
        self.steps("n")
        return card

    def test_an_approval_from_before_not_sent_stops_once(self):
        self.older_card(True)
        before = self.presses_seen()
        self.assertIn("Show a new card", self.send("b", rc=None))
        self.assertEqual(self.presses_seen(), before)
        self.goes_out_only_with_the_sentence("b")

    def test_a_card_from_before_not_sent_takes_no_send(self):
        card = self.older_card(False)
        out = self.fleet("approve", "b", "--version", card["version"], "--words",
                         "send %s" % (card.get("label") or card["number"]), desk="decide", rc=4)
        self.assertIn("Show a new card", out)
        self.goes_out_only_with_the_sentence("b")

    def test_a_card_that_says_it_is_never_stopped_again(self):
        self.play("sn")
        self.make("b", "--separate")
        first, second = self.preview("b"), self.preview("b")
        self.assertEqual(first["version"], second["version"])
        self.approve("b")
        for _ in range(3):
            self.tick()
        self.send("b")
        self.assertEqual(self.row("b")["state"], "sent")

    # ---- controls: other text or another place is no matter of a's

    def test_the_same_text_to_someone_else_goes_out(self):
        self.play("s")
        self.make("b", "--separate", other=True)
        label = self.label
        self.approve("b")
        self.label = label
        self.steps("n")
        self.send("b")
        self.assertEqual(self.row("b")["state"], "sent")
        self.make("c", "--separate", other=True, text="Another text for you.\n")
        self.goes_out_only_with_the_sentence("c", said=0)

    def test_another_text_to_the_same_chat_goes_out(self):
        self.play("sn")
        self.make("b", "--separate", text="Something else altogether.\n")
        self.goes_out_only_with_the_sentence("b", said=0)

    # ---- the record

    def test_an_answer_that_cannot_be_written_says_so_and_holds(self):
        for start in ("pressed", "pasted"):
            with self.subTest(start):
                self.fresh()
                self.play("s") if start == "pressed" else self.paste()
                self.make("b", "--separate")
                self.not_sent_unsaved()
                self.held()
                self.tick()
                self.held()
                self.card("a") if start == "pressed" else None
                self.typed("not sent " + self.label)  # once it can be written, his word ends the hold
                self.stays_not_sent()
                self.goes_out_only_with_the_sentence("b")

    def test_an_unreadable_record_holds(self):
        self.play("s")
        self.make("b", "--separate")
        holds = self.odir / "holds.json"
        good = holds.read_bytes()
        holds.write_text("{ torn")
        self.assertIn("text stays held", self.fleet("mark-unsent", "a", "--reason", "x", desk="decide"))
        self.held()
        holds.write_bytes(good)
        self.held()
        for _ in range(3):  # the older `sent` is not put back; he is asked once
            self.tick()
            self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.assertEqual(len([q for q in self.questions() if q["status"] == "open"]), 1)
        self.held()

    def test_a_crash_before_the_ledger_keeps_his_word(self):
        self.play("s")
        before = (self.odir / "ledger.json").read_bytes()
        self.steps("n")
        (self.odir / "ledger.json").write_bytes(before)
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")


class TeamsOrders(Orders, base.Orders, base.Teams):
    pass


@unittest.skipUnless(sys.platform == "darwin", "the Messages sender only runs on a Mac")
class MessagesOrders(Orders, base.Orders, base.Messages):
    pass


if __name__ == "__main__":
    unittest.main()
