#!/usr/bin/env python3
"""Issue #949: three outbox friction fixes, each replayed from the case that cost the human extra lines.

1. A chat draft with a bare URL inside parentheses, `(https://...)`, pastes as a broken link (the closing paren joins the
   URL). `add` flags it with the markdown link form, and `verify` refuses it, so no card is shown for a text that would
   break. Markdown links, code spans and apps that aren't chats are left alone.
2. The newest message in a 1:1 was the human's own quote of the other person's ask, and it was read as the other
   person's. The card's chat line names who wrote the newest message and says plainly when it is the human; read-check
   says whether it is the human's or someone else's (never a name). No author name reaches the ledger, approvals or log.
3. OUTBOX pressed Send by hand for a card the human approved with `send N` and read the post back; the human still had
   to type `sent N` and `confirm sent N`. `hand-sent ID --readback-file F|-` records it sent (proof: readback) when the
   post read back says what the approved text says. A readback that differs or is empty keeps the delivery-unclear path
   (approval spent, never sent again). With no live `send N` it holds the text without recording a send."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

LINK_HINT = "[label](https://"


class LintBareUrlInParens(LivingBase):
    def test_a_bare_url_in_parentheses_is_flagged_and_verify_refuses_it(self):
        for app, mid, text in (("teams", "lint-1", "See the plan (https://example.test/plan) before noon.\n"),
                               ("teams", "lint-2", "The steps are written up (see https://example.test/steps).\n"),
                               ("messages", "lint-3", "Photos are up (www.example.test/album)\n")):
            with self.subTest(mid):
                out = self.add(mid, text, app=app, thread="t-" + mid)
                self.assertIn("WARN %s" % mid, out)
                self.assertIn("parentheses", out)
                self.assertIn(LINK_HINT, out)
                out = self.fleet("verify", mid, rc=1)
                self.assertIn("parentheses", out)
                self.assertNotEqual(self.row(mid)["state"], "verified")

    def test_markdown_links_code_and_other_apps_are_not_flagged(self):
        for app, mid, text in (("teams", "ok-1", "See [the plan](https://example.test/plan) before noon.\n"),
                               ("teams", "ok-2", "Run `curl (https://example.test/x)` to check.\n"),
                               ("teams", "ok-3", "Ship it (today) at https://example.test/go\n"),
                               ("teams", "ok-4", "Notes are in (see [the doc](https://example.test/doc)).\n"),
                               ("jira", "ok-5", "Plan is linked (https://example.test/plan).\n")):
            with self.subTest(mid):
                out = self.add(mid, text, app=app, thread="t-" + mid)
                self.assertNotIn("parentheses", out)
                self.fleet("verify", mid)
                self.assertEqual(self.row(mid)["state"], "verified")


class ReadLinesNameTheNewestAuthor(LivingBase):
    def card_text(self, mid):
        out, _ = self.card(mid)
        return out

    def test_the_card_names_the_author_of_the_newest_message(self):
        self.says("m-1", "can you send the table?", own=False, ago=120, author="Pat Example")
        self.ready("rl-1")
        out = self.card_text("rl-1")
        self.assertIn("by Pat Example", out)
        self.assertNotIn("by the human", out)

    def test_the_card_says_plainly_when_the_newest_message_is_the_humans_own(self):
        # the report's case: the newest line is the human quoting the other person's earlier ask
        self.says("m-1", "can you send the table?", own=False, ago=600, author="Pat Example")
        self.says("m-2", "> can you send the table?\nworking on it", own=True, ago=60, author="Sam Owner")
        self.ready("rl-2")
        out = self.card_text("rl-2")
        self.assertIn("by the human", out)
        self.assertNotIn("by Pat Example", out)

    def test_a_read_with_no_author_says_so(self):
        self.says("m-1", "ok", own=False, ago=60)
        self.ready("rl-3")
        out = self.card_text("rl-3")
        self.assertIn("by someone else (no name in the read)", out)

    def test_no_author_name_is_kept(self):
        self.says("m-1", "can you send the table?", own=False, ago=60, author="Pat Example")
        self.ready("rl-4")
        self.assertIn("by Pat Example", self.card_text("rl-4"))  # control: the read named the author
        self.fleet("cards", desk="decide")
        self.approve("rl-4")
        self.send("rl-4")
        files = [p for p in self.state.rglob("*") if p.is_file()]
        self.assertTrue(any(p.name == "ledger.json" for p in files))
        for path in files:
            self.assertNotIn(b"Pat Example", path.read_bytes(), str(path))

    def test_whosaids_unknown_author_is_no_name(self):
        self.says("m-1", "ok", own=False, ago=60, author="Unknown")
        self.ready("rl-5")
        self.assertIn("by someone else (no name in the read)", self.card_text("rl-5"))

    def test_read_check_says_whose_the_newest_message_is_without_a_name(self):
        self.says("m-1", "can you send the table?", own=False, ago=60, author="Pat Example")
        out = self.fleet("read-check", "--app", "teams", "--thread", "t-1")
        self.assertIn("by someone else", out)
        self.assertNotIn("Pat Example", out)
        self.says("m-2", "on it", own=True, ago=10, author="Sam Owner")
        out = self.fleet("read-check", "--app", "teams", "--thread", "t-1")
        self.assertIn("by the human", out)
        self.assertNotIn("Sam Owner", out)


class HandSentReadbackRecordsSent(LivingBase):
    TEXT = "The report is done, see [the sheet](https://example.test/sheet).\n"

    def hand_sent(self, mid, readback, rc=0):
        # fleet_as.py runs the command with stdin closed, so the readback goes in a file
        path = self.root / ("readback-%s.txt" % mid)
        path.write_text(readback)
        return self.fleet("hand-sent", mid, "--readback-file", str(path), desk="outbox", rc=rc)

    def test_a_matching_readback_records_the_hand_send_sent(self):
        self.ready("hs-1", self.TEXT)
        self.approve("hs-1")
        out = self.hand_sent("hs-1", "The report is done, see the sheet (https://example.test/sheet)")
        row = self.row("hs-1")
        self.assertEqual((row["state"], row.get("sentProof"), row.get("sentBy")), ("sent", "readback", "outbox"), out)
        self.assertEqual(self.sent(), [])  # the kit pressed nothing
        self.assertTrue(any("hs-1" in x and "sent" in x for x in self.inbox("DECIDE")), self.inbox("DECIDE"))
        self.assertNotIn("The report is done", (self.odir / "log.jsonl").read_text())
        self.hand_sent("hs-1", "The report is done, see the sheet (https://example.test/sheet)", rc=1)
        self.send("hs-1", rc=1)
        self.assertEqual(self.sent(), [])

    def test_a_readback_that_differs_or_is_empty_keeps_delivery_unclear(self):
        for mid, readback in (("hs-2", "The report is not done."), ("hs-3", "")):
            with self.subTest(mid):
                self.ready(mid, self.TEXT, thread="t-" + mid)
                self.approve(mid)
                out = self.hand_sent(mid, readback)
                row = self.row(mid)
                self.assertEqual(row["state"], "delivery-unclear", out)
                self.assertNotEqual(row.get("sentProof"), "readback")
                rows = [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]
                self.assertTrue([r for r in rows if r["id"] == mid][-1].get("used"))
                self.assertIn("read back", out)

    def test_a_message_id_names_the_post(self):
        self.ready("hs-5", self.TEXT, thread="t-hs-5")
        self.approve("hs-5")
        path = self.root / "readback-hs-5.txt"
        path.write_text("The report is done, see the sheet https://example.test/sheet")
        out = self.fleet("hand-sent", "hs-5", "--readback-file", str(path), "--message-id", "1765400000949",
                         desk="outbox")
        row = self.row("hs-5")
        self.assertEqual((row["state"], row.get("messageId")), ("sent", "1765400000949"), out)

    def test_a_mention_draft_matches_its_post_as_the_chat_shows_it(self):
        # the chat shows a mention as the name without the @, which is the same words
        self.add("hs-6", "@Alex Example can you check the release notes?\n", "--mention", "Alex Example",
                 thread="t-hs-6")
        self.fleet("verify", "hs-6")
        self.approve("hs-6")
        out = self.hand_sent("hs-6", "Alex Example can you check the release notes?")
        self.assertEqual(self.row("hs-6")["state"], "sent", out)

    def test_no_live_send_n_holds_the_text_even_with_a_matching_readback(self):
        self.ready("hs-4", self.TEXT)
        card = self.preview("hs-4")
        before = self.ledger()
        out = self.hand_sent("hs-4", "The report is done, see the sheet (https://example.test/sheet)", rc=1)
        self.assertNotIn("nothing was recorded", out)
        self.assertIn("it isn't recorded as sent", out)
        self.assertIn("its text is held", out)
        self.assertIn("sent %s or not sent %s in DECIDE" % (card["label"], card["label"]), out)
        hold, = json.loads((self.odir / "holds.json").read_text())
        self.assertEqual((hold["id"], hold["reason"], hold["sha"], hold["answer"]),
                         ("hs-4", "reported", before["hs-4"]["sha"], None))
        self.assertEqual((self.row("hs-4")["state"], self.sent()), ("verified", []))
        self.assertEqual(self.ledger(), before)


if __name__ == "__main__":
    unittest.main()
