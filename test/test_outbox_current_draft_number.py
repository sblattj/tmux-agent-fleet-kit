#!/usr/bin/env python3
"""A draft keeps its number when its text changes (#950), but the old card's version never approves the new text; a
number that names no current card approves nothing, every refusal names the current number, and the kit builds OUTBOX's
line to DECIDE, so it can't quote a wrong one (#891).

Everything runs through bin/fleet with scratch state and a fake chat adapter.
usage: test_outbox_current_draft_number.py [unittest args]
"""
import json
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from outbox_living_base import FLEET, HERE, HOUR, LivingBase  # noqa: E402
from fleet_outbox_numbers import find  # noqa: E402


class CurrentNumber(LivingBase):
    def moved(self):
        """Draft d, shown as a card, then with a new text shown as a new version under the same number (#950), so its
        label moved from 1 to 1b. Returns (the first card with its label as "number", the current label): the old
        label is what the refusals are about (Q1331)."""
        self.lane("DECIDE", role="decide")
        self.ready("d")
        first = self.preview("d")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        _, number = self.card("d")
        self.assertEqual(number, first["number"])
        self.assertNotEqual(self.row("d")["sendPreview"]["version"], first["version"])
        self.assertEqual((first["label"], self.label), (str(number), "%db" % number))
        return dict(first, number=first["label"]), self.label

    def outbox_says(self, text, call="t_peer_send({'to': 'DECIDE', 'text': sys.argv[1]})", name="OUTBOX", role="outbox"):
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(m.%s)" % (str(HERE.parent / "lib"), call))
        p = subprocess.run(self.argv(desk="outbox")[:-2] + [sys.executable, "-c", code, text], timeout=60,
                           env=dict(self.env, FLEET_NAME=name, FLEET_ROLE=role), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8")
        return p.stdout

    # ---- guards: these already held on v1.0.32

    def test_an_old_card_or_number_approves_nothing(self):
        first, number = self.moved()
        out = self.fleet("approve", "d", "--version", first["version"], "--words", "send %s" % number,
                         desk="decide", rc=4)
        self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"],
                   "--words", "send %s" % first["number"], desk="decide", rc=1)
        self.typed("send %s" % first["number"], rc=1)
        self.assertFalse((self.odir / "approvals.jsonl").exists(), out)
        self.assertEqual(self.sent(), [])

    # ---- red on v1.0.32

    def test_the_refusal_names_the_current_number(self):
        first, number = self.moved()
        out = self.fleet("approve", "d", "--version", first["version"], "--words", "send %s" % number,
                         desk="decide", rc=4)
        self.assertIn("the current number is %s" % number, out)
        out = self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"],
                         "--words", "send %s" % first["number"], desk="decide", rc=1)
        self.assertIn("the current number is %s" % number, out)

    def test_the_number_of_the_list_is_the_one_that_sends(self):
        """The app shows `number` of the list in front of a draft (#1005): letter included, it is what the human types."""
        def listed():
            p = subprocess.run([sys.executable, str(HERE / "fleet_as.py"), "human", "--", FLEET, "outbox", "ll", "--json"],
                               env=self.env, stdout=subprocess.PIPE, encoding="utf-8", timeout=60, check=True)
            return {d["id"]: d["number"] for d in json.loads(p.stdout)}
        self.moved()
        self.ready("no-card", thread="t-2", chat="Robin")
        numbers = listed()
        self.assertEqual(numbers, {"d": "1b", "no-card": None})
        card = [numbers["d"], "d", self.row("d")["sendPreview"]["version"]]

        def types(words, rc):  # DECIDE hands the card it shows along with what was typed
            argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--send-card", *card, "--", words]
            p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                               timeout=90)
            self.assertEqual(p.returncode, rc, p.stdout)
            return p.stdout
        types("send 1", 1)  # the number without its letter is an older card's
        go = json.loads(types("send %s" % numbers["d"], 0))
        self.assertEqual((go["id"], go["version"]), (card[1], card[2]))
        self.fleet("approve", go["id"], "--version", go["version"], "--words", "send %s" % numbers["d"], desk="decide")
        rows = [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]
        self.assertEqual([(r["id"], r["version"]) for r in rows], [(card[1], card[2])])

    def test_outbox_cannot_tell_decide_an_old_number(self):
        first, number = self.moved()
        old = "Draft %s is verified; the human can type send %s." % (first["number"], first["number"])
        out = self.outbox_says(old)
        self.assertNotIn(old, "\n".join(self.inbox("DECIDE")), "DECIDE was told an old number")
        self.assertIn("the current number of d is %s" % number, out)

    def test_every_way_outbox_writes_to_decide_is_checked(self):
        first, number = self.moved()
        old = "The human can type send %s for d." % first["number"]
        out = self.outbox_says(old, "t_decision_open({'question': sys.argv[1], 'kind': 'decision'})")
        self.assertIn("the current number of d is %s" % number, out)
        p = subprocess.run([FLEET, "send", "DECIDE", old], env=dict(self.env, FLEET_NAME="OUTBOX", FLEET_ROLE="outbox"),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("the current number of d is %s" % number, p.stdout)
        self.assertNotIn(old, "\n".join(self.inbox("DECIDE")))

    def test_a_current_number_and_another_lane_pass(self):
        first, number = self.moved()
        good = "Draft d is ready: send %s." % number
        self.assertNotIn("not sent", self.outbox_says(good))
        old = "As a worker I mention draft %s." % first["number"]
        self.assertNotIn("not sent:", self.outbox_says(old, name="W-NUM", role="worker"))
        self.assertTrue(any(good in x for x in self.inbox("DECIDE")))
        self.assertTrue(any(old in x for x in self.inbox("DECIDE")))

    def test_a_number_of_another_draft_is_not_this_ones(self):
        first, number = self.moved()
        self.ready("e", thread="t-2")
        self.card("e")
        other = self.label
        self.assertIn("the current number of d is %s" % number, self.outbox_says("d is ready: send %s" % other))

    def test_the_kit_writes_the_line_with_the_number_of_that_moment(self):
        self.moved()
        self.add("d", "The newest text.\n")
        self.fleet("verify", "d")
        out = self.fleet("tell", "d", desk="outbox")  # the text moved and no card shows it: no number to quote
        self.assertIn("It has no current card", out)
        self.card("d")
        number = self.label
        out = self.fleet("tell", "d", "--note", "It answers the question from Monday.", desk="outbox")
        line = "[outbox ready] d is verified. Its card is number %s: the human types send %s" % (number, number)
        self.assertIn(line, out)
        self.fleet("tell", "d", "--note", "It answers the question from Monday.", desk="outbox")  # the same line, once
        self.assertEqual(sum(line in x for x in self.inbox("DECIDE")), 1)
        out = self.fleet("tell", "d", "--note", "Was send %s." % (int(number.rstrip("bcdefghijklmnopqrstuvwxyz")) + 1), desk="outbox", rc=1)
        self.assertIn("leave the number out", out)

    def test_a_refresh_a_revision_and_a_claim_are_checked(self):
        first, number = self.moved()
        want = "the current number of d is %s" % number
        old = "The human can type send %s for d." % first["number"]
        self.outbox_says("Does d go out today?", "t_decision_open({'question': sys.argv[1], 'kind': 'decision'})")
        did = self.questions()[0]["id"]
        for call in ("t_decision_refresh({'id': '%s', 'note': sys.argv[1]})" % did,
                     "t_decision_revise({'id': '%s', 'question': 'Does d go?', 'why': sys.argv[1]})" % did,
                     "t_decision_revise({'id': '%s', 'question': sys.argv[1], 'why': 'newer'})" % did,
                     "t_decision_open({'question': 'Is d fine?', 'kind': 'decision', 'options': ["
                     "{'letter': 'a', 'text': 'x\\n' + sys.argv[1], 'rec': True}]})"):
            with self.subTest(call):
                self.assertIn(want, self.outbox_says(old, call))
        self.assertIn(want, self.fleet("drop-ask", "d", "--from", "OUTBOX", "--reason", old, desk="outbox", rc=None))
        self.assertNotIn(old, (self.state / "decisions.jsonl").read_text() + "\n".join(self.inbox("DECIDE")))

    def test_a_number_ends_when_its_card_does(self):
        """The same conditions as approve has: a card too old, copied since, or with another mention, attachment or a
        used approval takes no send N, so nothing may quote its number."""
        self.lane("DECIDE", role="decide")
        page = self.root / "page.txt"
        page.write_text("one")
        hours = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * HOUR))

        def old_card(mid):
            self.edit(mid, sendPreview=dict(self.row(mid)["sendPreview"], at=hours))

        def used(mid):  # a stop that crashed before the ledger was written
            path = self.odir / "approvals.jsonl"
            self.approve(mid)
            row = json.loads(path.read_text().splitlines()[-1])
            with path.open("a") as f:
                f.write(json.dumps(dict(row, used=True)) + "\n")

        for n, (name, act) in enumerate((
                ("too old", old_card), ("a mention", lambda mid: self.edit(mid, mentions=[{"name": "Pat", "id": "u-1"}])),
                ("an attachment", lambda mid: page.write_text("other bytes")),
                ("copied", lambda mid: self.fleet("copy", mid, desk="human")), ("used", used))):
            with self.subTest(name):
                mid = "n%d" % n
                self.ready(mid, thread=mid, chat=mid) if name != "an attachment" else (
                    self.add(mid, "See the page.\n", "--attach", str(page), thread=mid, chat=mid), self.fleet("verify", mid))
                self.card(mid)
                number = self.label
                text = "%s is ready: send %s" % (mid, number)
                self.assertNotIn("not sent:", self.outbox_says(text))  # control
                act(mid)
                self.assertIn("%s has no current number" % mid, self.outbox_says(text))

    def test_two_numbers_the_wrong_way_round(self):
        _, d = self.moved()
        self.ready("e", thread="t-2")
        self.card("e")
        e = self.label
        self.assertIn("is not current", self.outbox_says("d is send %s and e is send %s" % (e, d)))
        self.assertNotIn("not sent:", self.outbox_says("d is send %s and e is send %s" % (d, e)))
        self.assertNotIn("not sent:", self.outbox_says("drafts d and e wait: send %s and send %s" % (d, e)))

    def test_what_counts_as_a_draft_number(self):
        for text, want in (("send 12", ["12"]), ("drafts 3, 4 and 5 wait", ["3", "4", "5"]), ("card number #7", ["7"]),
                           ("its number is 9", ["9"]), ("draft no. 8.", ["8"]),
                           ("sent 3 messages", []), ("sent 10:42", []), ("sent 2026-12-17", []), ("PR 7", []),
                           ("2 drafts wait", []),
                           ("send `1`", ["1"]), ("send **1**", ["1"]), ("send: 1", ["1"]), ("type \"send 1\"", ["1"]),
                           ("type 1", ["1"]), ("approve 1", ["1"]), ("draft-1", ["1"]), ("#1 is ready", ["1"]),
                           ("send [1](x)", ["1"]), ("x\\nsend 1", ["1"]), ("drafts 3-5", ["3"]), ("send 1 unless", ["1"]),
                           ("I sent 3 replies to Pat", []), ("sent 20 emails today", []), ("number 1 priority", []),
                           ("PR #7 is ready", []), ("The drafts:\n1. d waits", []), ("draft-12 waits", [])):
            with self.subTest(text):
                self.assertEqual([str(n) for n in find(text, ["draft-12"])], want)


if __name__ == "__main__":
    unittest.main()
