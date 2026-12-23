#!/usr/bin/env python3
"""A snoozed draft and the hold on a text that may be posted already (#1054). A snooze hides and delays its own draft. It
never ends, lifts or shortens a hold, and neither does the return."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402
from test_outbox_hand_press import TEXT, Ends, Hand  # noqa: E402

LIB = Path(__file__).resolve().parent.parent / "lib"
answer = Ends.answer


class Snoozed(Hand):
    answer = answer

    def human(self, *args, rc=0):
        return self.fleet(*args, desk="human", rc=rc)

    def holds(self):
        """What a hold is made of. asked, the note that its question was shown, may change."""
        path = self.odir / "holds.json"
        rows = json.loads(path.read_text()) if path.exists() else []
        rows = rows if isinstance(rows, list) else rows["holds"]
        return [{k: v for k, v in r.items() if k != "asked"} for r in rows]

    def through_a_snooze(self, mid, check):
        """check() before, while mid is snoozed, and after it is back; the holds are the same each time."""
        was = self.holds()
        self.assertTrue(was)
        check()
        for step in (("snooze", mid, "3h"), ("snooze", mid, "2d"), ("unsnooze", mid)):
            self.human(*step)
            check()
            self.assertEqual(self.holds(), was, step)

    def list_now(self):
        """(the lines of fleet outbox status, the Drafts line under the calls)"""
        line = subprocess.run([sys.executable, "-c", "import os, fleet_decide_send as s; "
                               "print(s.drafts_line(os.environ['FLEET_STATE']))"], capture_output=True, text=True,
                              env={**self.env, "PYTHONPATH": str(LIB)}, check=True).stdout.strip()
        return self.fleet("status", desk="decide").splitlines(), line

    def test_the_question_of_a_held_draft_stays_in_the_list(self):
        """Snoozed or back, its line says sent N or not sent N, and it counts once."""
        self.approved()
        self.expire("a")
        self.press("a", TEXT, rc=1)
        for step in (None, "snooze", "unsnooze"):
            with self.subTest(step or "before"):
                if step:
                    self.human(step, "a")
                lines, drafts = self.list_now()
                self.assertEqual(len(lines), 1, lines)
                self.assertRegex(lines[0], r"^ +1  a .*the human's sent 1 or not sent 1 in DECIDE: its text may already be posted$")
                self.assertEqual("snoozed until" in lines[0], step == "snooze")
                self.assertEqual(drafts, "Drafts: 1 unclear.")
        self.human("snooze", "a")
        self.answer("1", "not sent")
        lines, drafts = self.list_now()
        self.assertRegex(lines[0], r"^1 snoozed: a until ")
        self.assertEqual(drafts, "Drafts: 1 snoozed.")

    def test_a_snoozed_draft_with_no_hold_is_only_counted(self):
        self.draft("a")
        self.shown("a")
        self.human("snooze", "a")
        lines, drafts = self.list_now()
        self.assertRegex(lines[0], r"^1 snoozed: a until ")
        self.assertEqual((len(lines), drafts), (1, "Drafts: 1 snoozed."))

    def test_the_held_draft_is_snoozed(self):
        """It was copied, so it may have been pasted: another draft with its text stays held, for the same answer."""
        for words in ("sent", "not sent"):
            for when in ("snoozed", "back"):
                with self.subTest("%s, %s" % (words, when)):
                    self.tearDown(), self.doCleanups(), self.setUp()
                    self.draft("a")
                    n = self.shown("a")[0]
                    self.fleet("copy", "a", desk="decide")
                    self.draft("b")
                    self.through_a_snooze("a", lambda: self.is_held(n, "preview", "b"))
                    if when == "snoozed":
                        self.human("snooze", "a", "3h")
                    out = self.fleet("preview", "b", desk="decide", rc=1)
                    self.answer(out.split(" or not sent ")[0].split()[-1], words)
                    self.is_free("b")

    def test_the_waiting_draft_is_snoozed(self):
        self.draft("a")
        n = self.shown("a")[0]
        self.fleet("copy", "a", desk="decide")
        self.draft("b")
        was = self.holds()
        self.is_held(n, "preview", "b")
        self.human("snooze", "b", "3h")
        self.assertIn("snoozed until", self.fleet("preview", "b", desk="decide", rc=1))
        self.human("unsnooze", "b")
        self.is_held(n, "preview", "b")
        self.is_held(n, "copy", "b")
        self.assertEqual(self.holds(), was)

    def test_a_reported_press_still_holds_its_own_draft(self):
        """hand-sent came too late, so the draft is open again and its text is held: the return of a snooze gives no send."""
        n = self.approved()
        self.fleet("add", "a", "--chat", "Someone else", "--app", "teams", "--thread", "19:two@thread.v2", "--separate",
                   "--text-file", "-", text=TEXT)
        self.press("a", TEXT, rc=None)
        self.assertNotEqual(self.code, 0)
        self.draft("b")
        self.through_a_snooze("a", lambda: self.is_held(n, "preview", "b"))
        self.no_post("a")

    def test_an_open_press_is_never_snoozed(self):
        self.approved()
        self.box()
        self.begin()
        was, row = self.holds(), self.row("a")
        self.human("snooze", "a", rc=1)
        self.assertEqual((self.holds(), self.row("a")), (was, row))
        self.press("a", TEXT)
        self.assertEqual(self.state_of("a"), "sent")

    def test_after_not_sent_the_chat_is_still_read_once_more(self):
        self.setup_config(look=True)
        n = self.approved()
        self.box()
        self.begin()
        self.box("")
        self.cancel(rc=3)
        self.fleet("preview", "a", "--card", desk="decide")
        self.answer(n, "not sent")
        self.human("snooze", "a", "3h")
        self.human("unsnooze", "a")
        self.post("p-1")
        self.fleet("verify", "a", rc=None)
        out = self.fleet("preview", "a", "--card", desk="decide", rc=1)
        self.assertIn("p-1", out)
        self.assertEqual(self.state_of("a"), "delivery-unclear")

    def test_no_press_begins_on_a_snoozed_draft(self):
        self.approved()
        self.box()
        self.human("snooze", "a", "3h")
        was = self.row("a")
        self.assertIn("snoozed until", self.begin(rc=1))
        self.assertEqual((self.row("a"), self.used("a"), self.holds()), (was, [], []))
        self.human("unsnooze", "a")
        self.begin(rc=1)  # the approval from before the snooze is void
        self.assertEqual((self.used("a"), self.holds()), ([], []))


del Ends, Hand, LivingBase
if __name__ == "__main__":
    unittest.main()
