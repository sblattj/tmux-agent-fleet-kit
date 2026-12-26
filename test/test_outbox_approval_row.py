#!/usr/bin/env python3
"""The sender gets the approval row's own fields, so right before the press the row must still match the fingerprint that
the human approved: a row changed after `send N`, one test per field, sends nothing and is void.
usage: test_outbox_approval_row.py [unittest args]
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_messages_send as messages  # noqa: E402
from outbox_last_word_base import Messages, Teams  # noqa: E402
from test_outbox_hand_press import Hand  # noqa: E402

CHANNEL = {"teamId": "team-2", "channelId": "19:other@thread.tacv2", "post": "new"}
GONE = object()
# field: what the row says instead. The first ones are in every row, the others only in some.
FIELDS = {"revision": "0" * 32, "hash": "0" * 64, "bodyHash": "0" * 64, "app": "messages", "destination": "Sam",
          "threadId": "t-2", "attachments": [{"name": "other.pdf", "hash": "0" * 64}],
          "mentions": ["Sam"], "members": ["Sam"], "channelTarget": CHANNEL, "subject": "Another subject",
          "chatId": "another-chat", "tab": "0" * 32, "via": "another-gateway", "adapterHash": "0" * 64,
          "fingerprint": "0" * 64, "version": "0" * 32, "number": 99, "words": "send 99", "unknownField": "x"}
IN_EVERY_ROW = ("revision", "hash", "bodyHash", "app", "destination", "threadId", "attachments", "number", "words",
                "fingerprint", "version")


class Rows:
    """Mixed into a class per app."""

    def change(self, field, value):
        path = self.odir / "approvals.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        if value is GONE:
            del rows[-1][field]
        else:
            self.assertNotEqual(rows[-1].get(field), value)
            rows[-1][field] = value
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def refused(self, field, value, void=True):
        self.make("a")
        self.approve("a")
        good = (self.odir / "approvals.jsonl").read_bytes()
        self.change(field, value)
        self.send("a", rc=None)
        self.assertEqual((self.presses_seen(), self.row("a")["state"]), (0, "verified"))
        (self.odir / "approvals.jsonl").write_bytes(good)
        if void:
            out = self.send("a", rc=None)  # the row put right again doesn't bring the approval back
            self.assertEqual(self.presses_seen(), 0, out)
        self.approve("a")  # a new card and a new send N go out
        self.send("a")
        self.assertEqual((self.presses_seen(), self.row("a")["state"]), (1, "sent"))

    def test_an_unchanged_row_goes_out(self):
        self.make("a")
        self.approve("a")
        self.send("a")
        self.assertEqual((self.presses_seen(), self.row("a")["state"]), (1, "sent"))

    def test_a_card_from_the_version_before_goes_out(self):
        self.make("a")
        self.approve("a")
        shown = self.row("a")["sendPreview"]
        self.edit("a", sendPreview={k: v for k, v in shown.items() if k not in ("about", "saidNotSent")})
        self.send("a")
        self.assertEqual((self.presses_seen(), self.row("a")["state"]), (1, "sent"))


class TeamsRows(Rows, Teams):
    def test_the_refusal_says_why(self):
        self.make("a")
        self.approve("a")
        self.change("threadId", "t-2")
        self.assertIn("doesn't match what the human approved", self.send("a", rc=4))


@unittest.skipUnless(sys.platform == "darwin", "the Messages sender only runs on a Mac")
class MessagesRows(Rows, Messages):
    edit = messages.living.LivingBase.edit

    def test_another_chat(self):
        self.refused("chatId", messages.GROUP)

    def test_another_thread(self):
        self.refused("threadId", messages.GROUP)

    def test_no_chat(self):
        self.refused("chatId", GONE)


class HandPress(Hand):
    """OUTBOX presses Send itself: hand-begin makes the same check before it says to press."""

    def test_a_changed_row_begins_no_press(self):
        self.approved("a")
        self.box()
        path = self.odir / "approvals.jsonl"
        good = path.read_bytes()
        rows = self.journal("a")
        path.write_text(json.dumps({**rows[-1], "destination": "Sam"}) + "\n")
        self.assertIn("doesn't match what the human approved", self.begin(rc=4))
        self.assertEqual(self.used("a"), [])
        path.write_bytes(good)
        self.begin(rc=1)
        self.approve_shown("a")
        self.begin()
        self.assertEqual(len(self.used("a")), 1)


def case(field, value):
    # without its own version or fingerprint a row is no approval of the card shown: there is nothing to void
    return lambda self: self.refused(field, value, void=field not in ("version", "fingerprint"))


for name, other in FIELDS.items():
    setattr(TeamsRows, "test_changed_" + name, case(name, other))
for name in IN_EVERY_ROW:
    if name not in ("number",):  # a numbered row without its number is a damaged journal: refused before this check
        setattr(TeamsRows, "test_missing_" + name, case(name, GONE))


if __name__ == "__main__":
    unittest.main()
