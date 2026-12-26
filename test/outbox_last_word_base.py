"""Shared by test_outbox_last_word.py and test_outbox_last_word_kept.py: play what the human types about a send.

Each order is played for a Teams draft and for a Messages draft, with stand-in senders and scratch state. b is another
draft with a's text for a's chat: it may only go out on a card that says a was called not sent.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_messages_send as messages  # noqa: E402

living = messages.living
TEXT = "The report is done.\n"
SAID = "If it did arrive, this sends the same text a second time."


class Teams(living.LivingBase):
    def setUp(self):
        super().setUp()
        living.FLEET = str(messages.KIT / "bin" / "fleet")
        self.site = {"PYTHONPATH": str(self.root / "site")}

    def make(self, mid, *extra, text=TEXT, other=False):
        self.add(mid, text, *extra, thread="t-2" if other else "t-1", chat="Sam" if other else "Pat")
        self.fleet("verify", mid)

    def where(self):
        return ["--app", "teams", "--chat", "Pat", "--thread", "t-1"]

    def press_unclear(self, mid):
        self.unclear(mid, text=TEXT)
        self.answer_with('{"sent":true,"mid":"second-mid"}')

    def next_press_unclear(self):
        self.answer_with("no idea", 3)

    def presses_seen(self):
        return len(self.sent())


class Messages(messages.Scratch):
    typed = living.LivingBase.typed

    def setUp(self):
        super().setUp()
        living.FLEET = str(messages.KIT / "bin" / "fleet")
        self.site = {}

    def make(self, mid, *extra, text=TEXT, other=False):
        self.ready(mid, text, messages.GROUP if other else messages.PERSON, "messages", *extra)

    def where(self):
        return ["--app", "messages", "--chat", "Pat", "--thread", messages.PERSON]

    def press_unclear(self, mid):
        self.mode(rows=0)
        self.make(mid)
        self.approve(mid)
        self.send(mid, rc=None)
        self.assertEqual(self.row(mid)["state"], "delivery-unclear")
        self.mode()

    def next_press_unclear(self):
        self.mode(rows=0)

    def presses_seen(self):
        return len(self.presses())


class Orders:
    """Mixed into a class per app."""

    def play(self, order, asked=True):
        """s and n: what the human types. t: a tick. c: a new card. r: a restart that lost the tick's own state."""
        self.press_unclear("a")
        if asked:
            self.tick()
        self.card("a")
        self.steps(order)

    def steps(self, order):
        for x in order:
            if x in "sn":
                self.typed(("sent " if x == "s" else "not sent ") + self.label)
            elif x == "t":
                self.tick()
            elif x == "c":
                self.card("a")
            elif x == "r":
                (self.odir / "living.json").unlink(missing_ok=True)

    def stays_not_sent(self):
        for _ in range(3):
            self.tick()
            row = self.row("a")
            self.assertEqual((row["state"], row.get("sentBy")), ("verified", None))

    def goes_out_only_with_the_sentence(self, mid, said=1):
        """mid's card says it, nothing left before the approval, and one fresh send N sends it: one stop, no loop."""
        before = self.presses_seen()
        card, _ = self.card(mid)
        self.assertEqual(card.count(SAID), said, card)
        self.send(mid, rc=None)
        self.assertEqual(self.presses_seen(), before)
        self.approve(mid)
        self.send(mid)
        self.assertEqual(self.presses_seen(), before + 1)
        self.assertEqual(self.row(mid)["state"], "sent")

    def held(self, mid="b"):
        """No card with a send for mid, whatever the reason, and nothing goes out."""
        before = self.presses_seen()
        self.fleet("preview", mid, desk="decide", rc=1)
        self.send(mid, rc=None)
        self.assertEqual(self.presses_seen(), before)

    def paste(self, mid="a"):
        self.make(mid)
        self.card(mid)
        self.fleet("copy", mid, desk="decide")
        self.typed("sent " + self.label, run_rc=3)
        self.typed("confirm sent " + self.label)

    def not_sent_unsaved(self):
        """He types not sent and holds.json can't be written."""
        path = [str(self.root / "site"), self.env.get("PYTHONPATH", "")]
        (self.root / "site").mkdir(exist_ok=True)
        (self.root / "site" / "sitecustomize.py").write_text(living.SITE)
        out = self.fleet("mark-unsent", "a", "--reason", "typed not sent", desk="decide", FULL="holds.json",
                         PYTHONPATH=os.pathsep.join(filter(None, path)))
        self.assertIn("text stays held", out)

    def fresh(self):
        self.tearDown()
        self.doCleanups()
        self.setUp()
