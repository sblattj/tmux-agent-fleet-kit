#!/usr/bin/env python3
"""A draft for a Teams channel says on its first card that it goes by copy, and send N is not offered (#1047).

A channel's thread id ends in @thread.tacv2; a chat's never does. A bare channel id doesn't say post or reply, so the card,
the list and status all say copy with the reason, and the channel is never read. Chats keep their send card.
A stub `whosaid` (the only one on PATH) reads any thread it is asked for, so nothing here passes just because a read
failed; no real Teams is read, staged or sent to.
usage: test_outbox_teams_channel.py [unittest args]
"""
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402

CHAT = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"
CHANNEL = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.tacv2"
WHERE = "Paper Kites / Build notes"

# usage: whosaid teams cache-status | teams live --chat ID ... | drafts list
STUB = r'''#!%s
import json, os, sys, time
a, fix = sys.argv[1:], os.environ["FIXTURE"]
with open(os.path.join(fix, "whosaid-calls"), "a") as f:
    f.write(json.dumps(a) + "\n")
if a[:2] == ["teams", "cache-status"]:
    print(json.dumps({"written_at": time.strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ", time.gmtime())}))
elif a[:2] == ["teams", "live"]:
    chat = a[a.index("--chat") + 1]
    if os.path.exists(os.path.join(fix, "no-messages")):
        print(json.dumps({"total": 0, "messages": []}))
        sys.exit(0)
    print(json.dumps({"total": 1, "messages": [{"message_id": "1", "epoch_ms": int(time.time() * 1000) - 9000000,
                                                "self": False, "author": "Bo Park", "text": "hi", "chat_id": chat}]}))
elif a[:2] == ["drafts", "list"]:
    print(open(os.path.join(fix, "list.json")).read())
elif a[:2] == ["drafts", "show"]:
    print(json.dumps(next(x for x in json.load(open(os.path.join(fix, "list.json"))) if x["id"] == a[2])))
elif a[:3] != ["drafts", "mark-sent", "--check"]:  # adapter.reconcile
    sys.exit(1)
''' % sys.executable


class ChannelBase(LivingBase):
    def setUp(self):
        super().setUp()
        folder = self.root / "stub"
        folder.mkdir()
        (folder / "whosaid").write_text(STUB)
        (folder / "whosaid").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (folder, self.env["PATH"])
        self.example()

    def example(self, enabled=True, **switches):
        """The shipped example config, with sending on."""
        cfg = json.loads((HERE.parent / "docs" / "outbox.example.json").read_text())
        cfg["send"]["enabled"] = enabled
        cfg["switches"].update({"teams": True}, **switches)
        cfg["copy"] = {"command": [sys.executable, str(self.root / "adapter.py"), "copy", "{body_file}"]}
        self.config.write_text(json.dumps(cfg))

    def reads(self):
        return [c for c in map(json.loads, self.lines("whosaid-calls")) if c[:2] == ["teams", "live"]]


class CardSaysCopy(ChannelBase):
    def assert_copy_card(self, card):
        self.assertRegex(card, r"^Draft 1: copy\n")
        self.assertIn("It isn't sent from here: it goes to a Teams channel, and the draft doesn't say whether it is "
                      "a new post or a reply.", card)
        self.assertIn("type sent 1", card)
        self.assertNotRegex(card, r"type send \d|can't be sent yet|show this card again|Chat (NOT )?read|Chat NOT READ")

    def test_control_a_chat_keeps_its_send_card(self):
        self.ready("d", thread=CHAT, chat="Bo Park")
        card, _ = self.card("d")
        self.assertRegex(card, r"^Draft 1: send\n")
        self.assertIn("To send exactly this, type send 1.", card)
        self.assertEqual(len(self.reads()), 1)
        self.assertIn("ready: the human's send 1", self.fleet("ll"))
        self.approve("d")

    def test_the_first_card_says_copy_and_why(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.assert_copy_card(self.card("d")[0])
        self.assertEqual(self.reads(), [])

    def test_the_id_in_a_reply_link_is_a_channel_too(self):
        self.ready("d", thread=CHANNEL + ";messageid=1700000000001", chat=WHERE)
        self.assert_copy_card(self.card("d")[0])
        self.assertEqual(self.reads(), [])

    def test_the_list_and_status_say_copy(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.card("d")
        listed = self.fleet("ll")
        self.assertIn("copy: the human pastes it, then sent 1", listed)
        self.assertNotIn("ready:", listed)
        self.assertEqual([d["state"] for d in json.loads(self.fleet("status", "--json"))["drafts"]], ["copy"])

    def test_send_n_is_refused_with_the_reason(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        version = self.preview("d")["version"]
        said = self.fleet("approve", "d", "--version", version, "--words", "send 1", desk="decide", rc=None)
        self.assertIn("this draft isn't sent from here (it goes to a Teams channel", said)
        self.assertFalse((self.odir / "approvals.jsonl").exists())

    def test_the_reason_is_the_channel_whatever_else_is_off(self):
        """Turning the switch on wouldn't help, so the card must not say to."""
        self.example(enabled=False, teams=False)
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.assert_copy_card(self.card("d")[0])

    def test_a_draft_kept_in_whosaid(self):
        (self.root / "list.json").write_text(json.dumps([
            {"id": "w", "state": "staged", "to": WHERE, "thread_id": CHANNEL, "text": "The build notes are up.",
             "content_hash": "ab" * 32, "pages": [], "mentions": []}]))
        self.fleet("sync")
        self.assert_copy_card(self.card("w")[0])
        self.assertEqual(self.reads(), [])

    def test_moving_a_draft_from_a_chat_to_a_channel(self):
        """An approval given for the chat never covers the channel."""
        self.ready("d", thread=CHAT, chat="Bo Park")
        self.approve("d")
        self.ready("d", thread=CHANNEL, chat=WHERE)
        said = self.send("d", rc=None)
        self.assertIn("FAIL", said)
        self.assertNotIn("stage-file", (self.root / "whosaid-calls").read_text())
        self.assertRegex(self.card("d")[0], r"^Draft 1b?: copy\n")

    def test_copy_then_sent_n_closes_it(self):
        self.ready("d", text="The build notes are up.\n", thread=CHANNEL, chat=WHERE)
        self.card("d")
        self.fleet("copy", "d", desk="decide")
        self.assertIn("The build notes are up.", "\n".join(self.lines("clipboard")))
        version = self.row("d")["sendPreview"]["version"]
        said = self.fleet("mark-sent", "d", "--version", version, desk="decide", rc=None)
        self.assertIn("ASK sent 1", said)
        self.fleet("mark-sent", "d", "--version", version, "--confirmed", desk="decide")
        self.assertEqual(self.row("d")["state"], "sent")

    def test_a_kind_the_sender_does_not_take(self):
        self.ready("d", thread="19:0a1b2c3d@thread.other", chat=WHERE)
        card = self.card("d")[0]
        self.assertRegex(card, r"^Draft 1: copy\n")
        self.assertIn("its thread isn't a Teams chat the fleet can send to", card)

    def test_every_chat_id_keeps_its_send_card(self):
        for n, thread in enumerate((CHAT, "19:a_b@unq.gbl.spaces", "48:notes", "19:0a1b@thread.skype", "t-1")):
            self.ready("d%d" % n, text="Note %d.\n" % n, thread=thread, chat="Bo Park")
            self.assertRegex(self.card("d%d" % n)[0], r"^Draft \d: send\n", thread)


class HandMadePost(ChannelBase):
    """The human posted it by hand: sent N, then confirm sent N, closes it, with or without fleet outbox copy."""

    def close(self):
        self.typed("sent 1", run_rc=3)
        self.assertNotEqual(self.row("d")["state"], "sent")
        self.typed("confirm sent 1")
        self.assertEqual(self.row("d")["state"], "sent")

    def test_without_a_copy_first(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.assertIn("If it is already posted, only type sent 1.", self.card("d")[0])
        self.close()

    def test_the_question_does_not_offer_send_n(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        version = self.preview("d")["version"]
        said = self.fleet("mark-sent", "d", "--version", version, desk="decide", rc=3)
        self.assertIn("ASK sent 1", said)
        self.assertNotIn("send 1 sends it", said)

    def test_hand_sent_names_the_way_that_works(self):
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.card("d")
        said = self.fleet("hand-sent", "d", desk="outbox", rc=None)
        self.assertIn("the human types sent 1, then confirm sent 1", said)
        self.assertNotIn("no live send N", said)
        self.assertNotIn("fleet outbox copy", said)
        self.close()

    def test_a_card_shown_before_the_kit_knew_channels(self):
        """Its card still says send, and the post is already up."""
        self.ready("d", thread=CHANNEL, chat=WHERE)
        self.card("d")
        path = self.odir / "ledger.json"
        ledger = json.loads(path.read_text())
        row = ledger["drafts"]["d"] if "drafts" in ledger else ledger["d"]
        row["sendPreview"].update(way="send", card="send")
        path.write_text(json.dumps(ledger))
        self.close()


class ListAgreesWithTheCard(ChannelBase):
    """A chat whose card says it can't be sent yet is never listed as ready for send N."""

    def test_a_chat_with_no_message_to_read(self):
        (self.root / "no-messages").touch()
        self.ready("d", thread=CHAT, chat="Bo Park")
        self.assertIn("It can't be sent yet", self.card("d")[0])
        listed = self.fleet("ll")
        self.assertIn("hold: chat not read; needs a new card", listed)
        self.assertNotIn("ready:", listed)
        status = self.fleet("status")
        self.assertIn("the chat couldn't be read for card 1", status)
        self.assertNotIn("human's send", status)
        told = self.fleet("tell", "d", desk="outbox", rc=None)
        self.assertIn("so it can't be sent yet", told)
        self.assertNotIn("types send 1", told)
        (self.root / "no-messages").unlink()
        self.approve("d")

    def test_the_counts_agree(self):
        sys.path.insert(0, str(HERE.parent / "lib"))
        import fleet_decide_send as desk
        self.assertEqual(desk.need({"state": "waiting", "number": 1}), "to send")
        self.assertEqual(desk.need({"state": "waiting", "number": 1, "unread": True}), "needs a card")


if __name__ == "__main__":
    unittest.main()
