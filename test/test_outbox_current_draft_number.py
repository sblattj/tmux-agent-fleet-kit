#!/usr/bin/env python3
"""A draft's number moves when its text changes: an old number never approves anything, every refusal names the current
number, and the kit builds OUTBOX's line to DECIDE, so it can't quote an old one (#891).

Everything runs through bin/fleet with scratch state and a fake chat adapter.
usage: test_outbox_current_draft_number.py [unittest args]
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from outbox_living_base import FLEET, HERE, LivingBase  # noqa: E402
from fleet_outbox_numbers import NAMED  # noqa: E402


class CurrentNumber(LivingBase):
    def moved(self):
        """Draft d, shown as number 1, then with a new text shown as the next number."""
        self.lane("DECIDE", role="decide")
        self.ready("d")
        first = self.preview("d")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        _, number = self.card("d")
        self.assertNotEqual(number, first["number"])
        return first, number

    def outbox_says(self, text, call="t_peer_send({'to': 'DECIDE', 'text': sys.argv[1]})", name="OUTBOX", role="outbox"):
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(m.%s)" % (str(HERE.parent / "lib"), call))
        p = subprocess.run(self.argv(desk="outbox")[:-2] + [sys.executable, "-c", code, text], timeout=60,
                           env=dict(self.env, FLEET_NAME=name, FLEET_ROLE=role), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8")
        return p.stdout

    # ---- guards: these already held on v1.0.32

    def test_an_old_number_approves_nothing(self):
        first, number = self.moved()
        out = self.fleet("approve", "d", "--version", first["version"], "--words", "send %d" % first["number"],
                         desk="decide", rc=4)
        self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"],
                   "--words", "send %d" % first["number"], desk="decide", rc=1)
        self.typed("send %d" % first["number"], rc=1)
        self.assertFalse((self.odir / "approvals.jsonl").exists(), out)
        self.assertEqual(self.sent(), [])

    # ---- red on v1.0.32

    def test_the_refusal_names_the_current_number(self):
        first, number = self.moved()
        out = self.fleet("approve", "d", "--version", first["version"], "--words", "send %d" % first["number"],
                         desk="decide", rc=4)
        self.assertIn("the current number is %d" % number, out)
        out = self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"],
                         "--words", "send %d" % first["number"], desk="decide", rc=1)
        self.assertIn("the current number is %d" % number, out)

    def test_outbox_cannot_tell_decide_an_old_number(self):
        first, number = self.moved()
        old = "Draft %d is verified; the human can type send %d." % (first["number"], first["number"])
        out = self.outbox_says(old)
        self.assertNotIn(old, "\n".join(self.inbox("DECIDE")), "DECIDE was told an old number")
        self.assertIn("the current number of d is %d" % number, out)

    def test_every_way_outbox_writes_to_decide_is_checked(self):
        first, number = self.moved()
        old = "The human can type send %d for d." % first["number"]
        out = self.outbox_says(old, "t_decision_open({'question': sys.argv[1], 'kind': 'decision'})")
        self.assertIn("the current number of d is %d" % number, out)
        p = subprocess.run([FLEET, "send", "DECIDE", old], env=dict(self.env, FLEET_NAME="OUTBOX", FLEET_ROLE="outbox"),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("the current number of d is %d" % number, p.stdout)
        self.assertNotIn(old, "\n".join(self.inbox("DECIDE")))

    def test_a_current_number_and_another_lane_pass(self):
        first, number = self.moved()
        good = "Draft d is ready: send %d." % number
        self.assertNotIn("not sent", self.outbox_says(good))
        old = "As a worker I mention draft %d." % first["number"]
        self.assertNotIn("not sent:", self.outbox_says(old, name="W-NUM", role="worker"))
        self.assertTrue(any(good in x for x in self.inbox("DECIDE")))
        self.assertTrue(any(old in x for x in self.inbox("DECIDE")))

    def test_a_number_of_another_draft_is_not_this_ones(self):
        first, number = self.moved()
        self.ready("e", thread="t-2")
        _, other = self.card("e")
        self.assertIn("the current number of d is %d" % number, self.outbox_says("d is ready: send %d" % other))

    def test_the_kit_writes_the_line_with_the_number_of_that_moment(self):
        self.moved()
        self.add("d", "The newest text.\n")
        self.fleet("verify", "d")
        out = self.fleet("tell", "d", desk="outbox")  # the text moved and no card shows it: no number to quote
        self.assertIn("It has no card yet", out)
        _, number = self.card("d")
        out = self.fleet("tell", "d", "--note", "It answers the question from Monday.", desk="outbox")
        line = "[outbox ready] d is verified. Its card is number %d: the human types send %d" % (number, number)
        self.assertIn(line, out)
        self.fleet("tell", "d", "--note", "It answers the question from Monday.", desk="outbox")  # the same line, once
        self.assertEqual(sum(line in x for x in self.inbox("DECIDE")), 1)
        out = self.fleet("tell", "d", "--note", "Was send %d." % (number - 1), desk="outbox", rc=1)
        self.assertIn("leave the number out", out)

    def test_what_counts_as_a_draft_number(self):
        for text, want in (("send 12", ["12"]), ("drafts 3, 4 and 5 wait", ["3", "4", "5"]), ("card number #7", ["7"]),
                           ("its number is 9", ["9"]), ("draft no. 8.", ["8"]),
                           ("sent 3 messages", []), ("sent 10:42", []), ("sent 2026-12-17", []), ("PR 7", []),
                           ("2 drafts wait", [])):
            with self.subTest(text):
                self.assertEqual([n for found in NAMED.findall(text) for n in re.findall("[0-9]+", found)], want)


if __name__ == "__main__":
    unittest.main()
