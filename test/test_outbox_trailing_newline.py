#!/usr/bin/env python3
"""A message sent through the outbox never ends in a blank line (issue #870).

- fleet outbox add (and merge) strip trailing whitespace and newlines from the text, inner newlines kept.
- The send card names trailing whitespace that a stored text still has (a draft stored before the fix).
- The Messages sender trims it before the press; the approved body and its hash stay as they were.

Everything runs through bin/fleet with scratch state, the fake adapter of outbox_living_base and, for Messages, the fake
osascript of test_messages_send. Nothing is ever sent for real. Names and numbers are made up.
usage: test_outbox_trailing_newline.py [unittest args]
"""
import hashlib
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402
import test_messages_send as ms  # noqa: E402

FILE_TEXT = "Lunch at one?\n\n  indented line two\n \t\n\n"  # what printf "%s\n" of a two-paragraph text with a stray tail writes
KEPT = "Lunch at one?\n\n  indented line two"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def plant(case, mid, body):
    """A draft stored before the fix: its body file still ends in whitespace, and the ledger hash matches that body."""
    path = case.odir / "bodies" / (mid + ".md")
    path.write_bytes(body.encode("utf-8"))
    d = case.ledger()
    d[mid]["sha"] = sha(body)
    (case.odir / "ledger.json").write_text(json.dumps(d))


class Add(LivingBase):
    def test_a_text_file_ending_in_a_newline_is_stored_and_sent_without_it(self):
        path = self.root / "draft.txt"
        path.write_bytes(FILE_TEXT.encode("utf-8"))
        self.fleet("add", "tn-1", "--chat", "Pat", "--app", "teams", "--thread", "t-1", "--text-file", str(path))
        self.assertEqual((self.odir / "bodies" / "tn-1.md").read_text(encoding="utf-8"), KEPT)
        self.assertEqual(self.row("tn-1")["sha"], sha(KEPT))
        self.fleet("verify", "tn-1")
        self.approve("tn-1")
        self.send("tn-1")
        self.assertEqual([x["text"] for x in self.sent()], [KEPT])

    def test_stdin_is_stripped_too_and_inner_newlines_stay(self):
        self.add("tn-2", "one\n\ntwo\r\n\r\n")
        self.assertEqual((self.odir / "bodies" / "tn-2.md").read_text(encoding="utf-8"), "one\n\ntwo")

    def test_a_sha_of_the_file_as_written_is_still_accepted(self):
        out = self.add("tn-3", FILE_TEXT, "--sha", sha(FILE_TEXT))
        self.assertEqual(self.row("tn-3")["sha"], sha(KEPT), out)
        self.add("tn-4", FILE_TEXT, "--sha", sha(KEPT))
        self.assertIn("--sha does not match", self.add("tn-5", FILE_TEXT, "--sha", sha("other"), rc=1))

    def test_a_text_of_only_whitespace_is_refused_and_nothing_is_stored(self):
        path = self.root / "blank.txt"
        for i, blank in enumerate([" \n\t\n\n", "\n", ""]):
            path.write_bytes(blank.encode("utf-8"))
            out = self.fleet("add", "tn-b%d" % i, "--chat", "Pat", "--app", "teams", "--thread", "t-1",
                             "--text-file", str(path), rc=1)
            self.assertIn("the text is empty", out, repr(blank))
            self.assertIn("the text is empty", self.add("tn-s%d" % i, blank, rc=1), repr(blank))
        ledger = self.odir / "ledger.json"
        self.assertEqual([k for k in (json.loads(ledger.read_text()) if ledger.exists() else {}) if k.startswith("tn-")], [])
        self.assertEqual(sorted(p.name for p in (self.odir / "bodies").glob("tn-*")) if (self.odir / "bodies").exists() else [], [])
        # control: one visible character is a message
        self.add("tn-ok", " x\n")
        self.assertEqual((self.odir / "bodies" / "tn-ok.md").read_text(encoding="utf-8"), " x")


class Card(LivingBase):
    def test_the_card_names_a_stored_trailing_newline(self):
        self.add("tn-old", "Lunch at one?")
        plant(self, "tn-old", "Lunch at one?\n\n")
        self.fleet("verify", "tn-old")
        out, _ = self.card("tn-old")
        self.assertIn("WARNING: the text ends in 2 whitespace characters (\\n\\n)", out)

    def test_a_clean_text_has_no_marker(self):
        self.ready("tn-new", "Lunch at one?\n")
        out, _ = self.card("tn-new")
        self.assertNotIn("whitespace character", out)


@unittest.skipUnless(sys.platform == "darwin", "the Messages sender only runs on a Mac")
class MessagesTrim(ms.Scratch):
    def test_a_stored_trailing_newline_is_not_pressed(self):
        self.fleet("add", "m1", "--chat", "Pat", "--app", "messages", "--thread", ms.PERSON, "--text-file", "-",
                   text="Lunch at one?")
        plant(self, "m1", "Lunch at one?\n")
        self.fleet("verify", "m1")
        self.approve("m1")
        out = self.send("m1")
        self.assertIn("OK sent m1", out)
        self.assertEqual(self.presses(), [["Lunch at one?", ms.PERSON]])
        self.assertEqual(self.state_of(), "sent")


if __name__ == "__main__":
    unittest.main()
