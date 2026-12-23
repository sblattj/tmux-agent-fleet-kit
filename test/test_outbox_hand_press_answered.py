#!/usr/bin/env python3
"""After `sent N`, the text it was about does not go out again (#1041).

A press reported late: the human approves a card, OUTBOX presses Send by hand, and the draft is edited before the report.
The hold then keeps the pressed text next to the edited one. When the draft says the pressed text again, `sent N` closes
the draft as sent. The whole draft has to be what was pressed: text, chat, files and mentions. The hold has to be named
by the approved card, and a read-back has to say the approved text. Anything else leaves the draft open.

A combined draft: once a joined draft was answered `sent N`, before or after the join, the combination is refused, also
after a rewrite. The refusal names the draft and says to add every text that hasn't gone out yet as its own draft."""
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_outbox_hand_press import TAB, TEXT, THREAD, Hand  # noqa: E402

FRESH = "A new report.\n"
OTHER = "Second report.\n"


class Answered(Hand):
    def change(self, text, mid="a", thread=THREAD):
        self.add(mid, text, thread=thread)
        self.fleet("verify", mid)

    def answer(self, n, words):
        """`sent N` may ask once more; the human confirms."""
        rc, out = self.say("%s %s" % (words, n))
        if rc == 3 and words == "sent":
            rc, out = self.say("confirm sent %s" % n)
        self.assertEqual(rc, 0, out)

    def takeover(self):
        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_outbox as ob; "
                        "ob.void_for_takeover('DECIDE')", str(HERE.parent / "lib")], env=self.env, check=True, timeout=60)

    def texts(self):
        return [x["text"].strip() for x in self.sent()]

    def refused(self, host="b"):
        """The way out is in the refusal, a rewritten text included."""
        for args, desk in ((("verify", host), None), (("preview", host), "decide")):
            out = self.fleet(*args, desk=desk, rc=1)
            self.assertIn("includes draft a, already sent", out)
            self.assertIn("drop the combination", out)
            self.assertIn("add every text that hasn't gone out yet as its own draft", out)
            self.assertIn("a rewritten text of a included", out)
        self.assertEqual(self.sent(), [])


class LateReport(Answered):
    def late(self):
        """Pressed with TEXT, edited to FRESH, then reported. The number to answer."""
        n = self.approved()
        self.change(FRESH)
        self.assertIn("held", self.press("a", rc=1))
        return n

    def closed(self):
        row = self.row("a")
        self.assertEqual((row["state"], row["sentBy"], row["sentProof"]), ("sent", "decide", "confirmed"))
        self.assertIn("a is sent", self.fleet("verify", "a", rc=1))
        self.assertIn("a is sent", self.fleet("preview", "a", desk="decide", rc=1))
        self.assertEqual(self.sent(), [])

    def goes_out(self, text):
        self.answer_with('{"sent":true,"mid":"m-1"}')
        self.approve_shown("a")
        self.send("a")
        self.assertEqual(self.texts(), [text.strip()])

    def test_text_back_then_sent(self):
        n = self.late()
        self.change(TEXT)
        self.answer(n, "sent")
        self.closed()

    def test_text_back_and_a_card_then_sent(self):
        n = self.late()
        self.change(TEXT)
        self.is_held(n, "preview", "a", "--card")
        self.answer(n, "sent")
        self.closed()

    def sent_while_edited(self):
        n = self.late()
        rc, out = self.say("sent %s" % n)  # that card is of the pressed text and the draft says something else
        self.assertNotEqual(rc, 0, out)
        self.assertIn("changed after it was shown", out)
        return n

    def test_sent_while_edited(self):
        n = self.sent_while_edited()
        self.assertIn("may already be posted", self.fleet("preview", "a", "--card", desk="decide"))
        self.assertNotEqual(self.say("send %s" % n)[0], 0)
        self.assertEqual(self.sent(), [])

    def test_sent_while_edited_then_text_back(self):
        n = self.sent_while_edited()
        self.change(TEXT)
        self.is_held(n, "preview", "a", "--card")

    def test_text_back_and_no_answer(self):
        n = self.late()
        self.change(TEXT)
        self.is_held(n, "preview", "a", "--card")

    # ---- controls: these drafts stay open

    def test_new_words_stay_open(self):
        n = self.late()
        words = TEXT.strip() + " And one more thing.\n"  # the whole pressed text is in it; that is not enough
        self.change(words)
        self.answer(n, "sent")
        self.goes_out(words)

    def test_not_sent_stays_open(self):
        n = self.late()
        self.change(TEXT)
        self.answer(n, "not sent")
        self.goes_out(TEXT)

    def moved(self, before):
        """The draft goes to another chat, before the report or between the report and the answer."""
        n = self.approved()
        two = "19:two@thread.v2"
        self.change(FRESH, thread=two if before else THREAD)
        self.press("a", rc=1)
        self.change(TEXT, thread=two)
        self.answer(n, "sent")
        self.goes_out(TEXT)

    def test_another_chat_stays_open(self):
        self.moved(False)

    def test_another_chat_before_the_report_stays_open(self):
        self.moved(True)

    def test_an_added_file_or_mention_stays_open(self):
        plan = self.root / "plan.txt"
        plan.write_text("one")
        for extra in (("--attachment", str(plan)), ("--mention", "Pat Doe")):
            with self.subTest(extra=extra[0]):
                n = self.late()
                self.add("a", TEXT, *extra, thread=THREAD)
                self.fleet("verify", "a")
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], "verified")
                self.assertIn("Send card", self.fleet("preview", "a", "--card", desk="decide"))
                self.fleet("drop", "a")
                self.again()
                plan = self.root / "plan.txt"

    def test_a_file_with_other_bytes_stays_open(self):
        for same in (True, False):
            with self.subTest(same=same):
                plan = self.root / "plan.txt"
                plan.write_text("one")
                self.add("a", TEXT, "--attachment", str(plan), thread=THREAD)
                self.fleet("verify", "a")
                n = self.approve_shown("a")
                self.add("a", FRESH, "--attachment", str(plan), thread=THREAD)
                self.fleet("verify", "a")
                self.press("a", rc=1)
                if not same:
                    plan.write_text("two")
                self.add("a", TEXT, "--attachment", str(plan), thread=THREAD)
                self.fleet("verify", "a")
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], "sent" if same else "verified")
                self.again()

    def test_a_second_report_keeps_the_first_press(self):
        """Third words were approved, not pressed; the hold is still named by the first card."""
        n = self.late()
        self.change("Third words.\n")
        self.approve_shown("a")
        self.change(FRESH)
        self.press("a", rc=1)
        self.change("Third words.\n")
        self.answer(n, "sent")
        self.goes_out("Third words.")

    def test_not_sent_after_the_close_looks_at_the_chat(self):
        self.setup_config(look=True)
        n = self.late()
        self.change(TEXT)
        self.answer(n, "sent")
        self.assertEqual(self.row("a")["state"], "sent")
        self.answer(n, "not sent")
        self.assertNotEqual(self.row("a")["state"], "sent")
        self.fleet("verify", "a")
        self.post("p1", TEXT)
        self.assertIn("the chat shows", self.fleet("preview", "a", "--card", desk="decide", rc=1))
        self.assertEqual(self.sent(), [])

    def again(self):
        self.tearDown()
        self.setUp()

    def test_the_hold_names_another_card(self):
        """The fresh text was shown as the next card and that one was pressed; the approved text never was."""
        for readback in (FRESH, None):
            with self.subTest(readback=readback):
                self.approved()
                self.change(FRESH)
                n = self.shown("a")[0]
                self.press("a", readback, rc=1)
                self.change(TEXT)
                self.answer(n, "sent")
                self.goes_out(TEXT)
                self.again()

    def test_a_card_after_not_sent(self):
        n = self.approved()
        self.answer_with("no idea", 3)
        self.send("a", rc=None)
        self.shown("a")
        self.answer(n, "not sent")
        self.change(FRESH)
        n = self.shown("a")[0]
        self.press("a", FRESH, rc=1)
        self.change(TEXT)
        self.answer(n, "sent")
        self.assertEqual(self.row("a")["state"], "verified")
        self.assertIn("Send card", self.fleet("preview", "a", "--card", desk="decide"))

    def test_the_read_back_says_what_was_pressed(self):
        for readback in (FRESH, "Quite other words.\n", TEXT):
            with self.subTest(readback=readback):
                n = self.approved()
                self.change(FRESH)
                self.press("a", readback, rc=1)
                self.change(TEXT)
                self.answer(n, "sent")
                self.closed() if readback == TEXT else self.goes_out(TEXT)
                self.again()

    def test_a_later_read_back_counts_too(self):
        n = self.late()
        self.press("a", FRESH, rc=1)
        self.change(TEXT)
        self.answer(n, "sent")
        self.goes_out(TEXT)

    def test_an_older_approved_text_was_pressed(self):
        self.approved()
        self.change("Third words.\n")
        n = self.approve_shown("a")
        self.change(FRESH)
        self.press("a", TEXT, rc=1)
        self.change("Third words.\n")
        self.answer(n, "sent")
        self.goes_out("Third words.")

    def test_a_file_that_is_gone_stays_open(self):
        plan = self.root / "plan.txt"
        plan.write_text("one")
        n = self.late()
        self.add("a", TEXT, "--attachment", str(plan), thread=THREAD)
        self.fleet("verify", "a")
        plan.unlink()
        self.answer(n, "sent")
        self.assertNotEqual(self.row("a")["state"], "sent")

    def test_an_outlook_subject(self):
        cfg = json.loads(self.config.read_text())
        cfg["switches"] = {"teams": True, "outlook": True}
        cfg["send"].update(builtin=["outlook"])
        cfg["outlook"] = {"host": "https://outlook.office.com"}
        for subject in ("One", "Two"):
            with self.subTest(subject=subject):
                self.config.write_text(json.dumps(cfg))

                def mail(text, topic):
                    self.fleet("add", "a", "--app", "outlook", "--chat", "pat@x.com", "--thread", "pat@x.com",
                               "--topic", topic, "--text-file", "-", text=text)
                    self.fleet("verify", "a")
                mail(TEXT, "One")
                n = self.approve_shown("a")
                mail(FRESH, "One")
                self.press("a", rc=1)
                mail(TEXT, subject)
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], "sent" if subject == "One" else "verified")
                self.again()

    def test_sent_after_a_takeover_leaves_the_edited_text(self):
        """A takeover drops the card. The number still names the approved text, not the edited one."""
        for readback in (None, TEXT):
            with self.subTest(readback=readback):
                n = self.approved()
                self.change(FRESH)
                self.takeover()
                self.press("a", readback, rc=1)
                rc, out = self.say("sent %s" % n)
                self.assertEqual(rc, 4, out)
                self.assertIn("show its current card", out)
                self.assertEqual(self.row("a")["state"], "verified")
                self.change(TEXT)  # control: the text the number names is closed
                self.answer(n, "sent")
                self.closed()
                self.again()

    def test_sent_after_the_edited_draft_is_dropped(self):
        """A dropped draft has no card to show, so `sent N` ends its hold and the text is free again."""
        for readback in (None, TEXT):
            with self.subTest(readback=readback):
                n = self.approved()
                self.change(FRESH)
                self.press("a", readback, rc=1)
                rc, out = self.say("sent %s" % n)
                self.assertEqual(rc, 4, out)  # control: still open, so its card comes first
                self.fleet("drop", "a")
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], "dropped")
                self.answer_with('{"sent":true,"mid":"m-1"}')
                self.approved("c", FRESH)
                self.send("c")
                self.assertEqual(self.texts(), [FRESH.strip()])
                self.again()

    def test_sent_after_the_edited_draft_joined_another(self):
        for readback in (None, TEXT):
            with self.subTest(readback=readback):
                self.draft("b", "Second report.\n")
                self.edit("b", createdAt="2025-01-01T00:00:00Z")
                n = self.approved()
                self.change(FRESH)
                self.press("a", readback, rc=1)
                self.add("a", FRESH, "--join", "b", thread=THREAD)
                self.assertEqual((self.row("a")["state"], self.row("b")["state"]), ("dropped", "drafted"))
                self.answer(n, "sent")
                self.assertEqual([x["answer"] for x in json.loads((self.odir / "holds.json").read_text())], ["sent"])
                self.assertEqual((self.row("b")["state"], self.sent()), ("drafted", []))
                self.again()

    def test_a_read_back_as_the_chat_shows_it(self):
        for text, shown, state in (("It's done.\n", "It\u2019s done.", "sent"), ("1. one\n2. two\n", "one\ntwo", "sent"),
                                   ("It's done.\n", "It\u2019s gone.", "verified")):
            with self.subTest(shown=shown):
                n = self.approved(text=text)
                self.change(FRESH)
                self.press("a", shown, rc=1)
                self.change(text)
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], state)
                self.again()

    def whosaid(self, text):
        """whosaid's own hash is not the hash of the text."""
        listed = self.root / "list.json"
        run = [sys.executable, "-c", "import json,sys; d=json.load(open(sys.argv[1])); print(json.dumps(d if not sys.argv[2:] "
               "else next(x for x in d if x['id'] == sys.argv[2])))", str(listed)]
        cfg = json.loads(self.config.read_text())
        cfg["adapter"] = {"format": "whosaid", "list": run, "show": run + ["{id}"]}
        self.config.write_text(json.dumps(cfg))
        listed.write_text(json.dumps([{"id": "a", "state": "staged", "to": "Pat Doe", "thread_id": THREAD, "text": text,
                                       "content_hash": hashlib.sha256(b"x" + text.encode()).hexdigest()[:16],
                                       "pages": [], "mentions": []}]))
        self.fleet("sync")

    def test_a_whosaid_draft(self):
        for back in (TEXT, "Third words.\n"):
            with self.subTest(back=back):
                self.whosaid(TEXT)
                n = self.approve_shown("a")
                self.whosaid(FRESH)
                self.press("a", rc=1)
                self.whosaid(back)
                self.answer(n, "sent")
                self.assertEqual(self.row("a")["state"], "sent" if back == TEXT else "staged")
                self.again()


class Joined(Answered):
    def join(self, text, reverse=True):
        """a, now with this text, in one draft with OTHER. Reverse: a joins b; else b joins a. The combination's id."""
        host = "b" if reverse else "a"
        if reverse:
            self.draft("b", OTHER)
            self.edit("b", createdAt="2025-01-01T00:00:00Z")
            self.add("a", text, "--join", "b", thread=THREAD)
        else:
            self.add("b", OTHER, "--join", "a", thread=THREAD)
        self.combine(host, OTHER + text)
        return host

    def reported(self):
        n = self.approved()
        self.expire("a")
        self.press("a", TEXT, rc=1)
        return n

    def answered_first(self, text, reverse=True, sha=True):
        n = self.reported()
        self.change(FRESH)
        self.fleet("preview", "a", desk="decide")
        self.answer(n, "sent")
        self.assertNotEqual(self.row("a")["state"], "sent")
        if text != FRESH:
            self.change(text)
        if not sha:
            path = self.odir / "holds.json"
            rows = json.loads(path.read_text())
            for row in rows:
                row.pop("sha", None)
            path.write_text(json.dumps(rows))
        self.refused(self.join(text, reverse))

    def test_rewritten_then_joined(self):
        self.answered_first(FRESH)
        self.fleet("drop", "b", "--with-merged")  # the way out: the rewritten text goes on its own
        self.answer_with('{"sent":true,"mid":"m-1"}')
        self.approved("c", FRESH)
        self.send("c")
        self.assertEqual(self.texts(), [FRESH.strip()])

    def test_rewritten_then_joined_by_another(self):
        self.answered_first(FRESH, reverse=False)

    def test_back_at_the_sent_text_then_joined(self):
        self.answered_first(TEXT)

    def test_back_at_the_sent_text_then_joined_by_another(self):
        self.answered_first(TEXT, reverse=False)

    def test_a_hold_without_a_version(self):
        self.answered_first(FRESH, sha=False)

    def after_the_join(self, reverse):
        n = self.reported()
        self.change(FRESH)
        host = self.join(FRESH, reverse)
        self.fleet("verify", host)
        self.is_held(n, "preview", host)
        self.answer(n, "sent")
        self.refused(host)

    def test_answered_after_the_join(self):
        self.after_the_join(True)

    def test_answered_after_another_joined(self):
        self.after_the_join(False)

    def test_late_report_answered_before_the_text_is_back(self):
        """The hold keeps the edited version's hash; the joined part has the pressed text."""
        n = self.approved()
        self.change(FRESH)
        self.press("a", rc=1)
        self.change("Third words.\n")
        self.answer(n, "sent")
        self.change(TEXT)
        self.refused(self.join(TEXT))

    def test_the_hold_knows_no_thread(self):
        self.add("a", TEXT, "--separate", thread=None)
        self.fleet("verify", "a")
        n = self.shown("a")[0]
        self.fleet("copy", "a", desk="decide")
        text = TEXT + FRESH
        self.change(text)
        host = self.join(text)
        self.fleet("verify", host)
        self.is_held(n, "preview", host)
        self.answer(n, "sent")
        self.refused(host)

    def test_answered_while_the_combination_is_pressed(self):
        n = self.reported()
        self.change(FRESH)
        self.fleet("preview", "a", "--card", desk="decide")
        self.answer(n, "not sent")
        text = TEXT + FRESH
        self.join(text)
        self.fleet("verify", "b")
        self.approve_shown("b")
        self.box(OTHER + text)
        self.fleet("hand-begin", "b", "--tab", TAB, desk="outbox")
        self.setup_config(look=True)
        self.post("p1", TEXT)
        self.draft("c", TEXT)
        self.is_held(n, "preview", "c", "--card")
        self.answer(n, "sent")
        self.setup_config()
        self.fleet("hand-cancel", "b", desk="outbox")
        self.refused("b")


del Hand, Answered

if __name__ == "__main__":
    unittest.main()
