"""The decisions desk reads what the page types: answers to calls, and, with typing switched on, the rest. The real fleet
command with scratch state (Base of test_decide_send.py). docs/ui/api-v1.md "Input", "Answers"."""
import json
import os
import re
import types
import unittest
from unittest import mock

import test.test_decide_send as base
import fleet_decide_queue as queue
import fleet_ui_calls
import fleet_ui_decide_typing as typing
import fleet_ui_words
from test.test_ui_words import NEVER, ODD, PLAIN


class FromPage(base.Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.config))
        env.start()  # lines() runs the kit's code in this process too
        self.addCleanup(env.stop)
        self.draft()
        self.number, self.version, _ = self.card()
        self.shown = (self.number, "d1", self.version)
        self.words = "send " + self.number

    def page(self, text="hello", left=False):
        mark = typing.record(str(self.state), "%3", "input", text, True)
        if left is not None:
            typing.done(str(self.state), mark, left)

    def later(self):
        """Every line of the record is older than one message takes to type."""
        path = self.state / typing.LOG
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        path.write_text("".join(json.dumps(dict(r, t=r["t"] - typing.TYPING) if "t" in r else r) + "\n" for r in rows))

    def test_the_desk_asks_again_after_text_left_by_the_page(self):
        self.page(left=True)
        self.page()  # a later whole message does not make up for it
        out = self.route(self.words, self.shown, rc=None)
        self.assertNotEqual(self.rc, 0)
        self.assertIn("ask", out)
        self.assertIn("terminal", out)
        self.assertEqual(self.approvals(), [])
        self.assertEqual(self.route(self.words, self.shown)["route"], "send")  # typed again: nothing from the page since
        self.page(left=None)  # the hub stopped half way
        self.page()  # and a whole message of another request does not make up for it
        for _ in range(2):  # it may still be typing, so one question is not enough yet
            self.assertIn("wait two minutes", self.route(self.words, self.shown, rc=None))
            self.assertNotEqual(self.rc, 0)
        self.later()
        self.assertNotIn("two minutes", self.route(self.words, self.shown, rc=None))
        self.assertNotEqual(self.rc, 0)
        self.assertEqual(self.route(self.words, self.shown)["route"], "send")  # control
        self.page(left=None)
        self.route("send %s send 99" % self.number, self.shown, rc=None)
        self.assertNotEqual(self.rc, 0)
        self.assertEqual(self.approvals(), [])

    def test_a_whole_message_from_the_page_costs_nothing(self):
        self.page()
        self.assertEqual(self.route(self.words, self.shown)["route"], "send")

    def test_a_record_that_cannot_be_read_counts_as_text_left(self):
        path = self.state / typing.LOG
        path.write_text('{"from": "pa\n')
        self.route(self.words, self.shown, rc=None)
        self.assertNotEqual(self.rc, 0)
        self.assertEqual(self.route(self.words, self.shown)["route"], "send")
        path.unlink()
        path.mkdir()
        for _ in range(2):
            self.assertIn(typing.LOG, self.route(self.words, self.shown, rc=None))
            self.assertNotEqual(self.rc, 0)

    def test_other_lines_are_read_as_before(self):
        self.page(left=True)
        self.assertEqual(self.route("hello there")["route"], "decision")

    def lines(self):
        """What the page would type for each text, or nothing when it refuses it."""
        import fleet_mesh
        row = {"id": "Q12", "status": "open", "question": "Which?", "options": ["a. one", "b. two"], "from": "x", "at": "2026-12-01T00:00:00Z"}
        ctx = types.SimpleNamespace(mesh=fleet_mesh, state=str(self.state))
        api = fleet_ui_calls._api()
        for letter, text in [("a", None), ("b", None)] + [(None, t) for t in PLAIN + NEVER + ODD]:
            for form in ([text] if letter else [text, "\n" + text, text + "\n", text.replace(" ", "\r\n"), text.replace(" ", "\u00a0")]):
                try:
                    yield form, fleet_ui_calls._typed(api, ctx, row, "Q12", letter, form, None)
                except api.ApiError:
                    yield form, None

    def test_every_answer_is_read_as_an_answer(self):
        typed = dict.fromkeys(line for _, line in self.lines() if line)
        self.assertGreater(len(typed), len(PLAIN))
        self.assertEqual([t for t, line in self.lines() if line and t and t.strip() in NEVER], [])
        for line in typed:
            self.assertIsNone(fleet_ui_words.why_not(line), ascii(line))
            self.assertIsNone(re.match(queue.SEND, line, re.I), ascii(line))
        for line in list(typed)[:2] + ["Q12: end 3 of the 4 trials", "Q12: send it to the other lane first", "Q12: only 2 of 3"]:
            self.assertIn(line, typed)
            out = self.route(line, self.shown, rc=None)
            self.assertNotIn('"send', str(out), line)
            self.approve(self.version, line, rc=1)
            self.desk("decide", "outbox", "approve", "--words", line, "--send-card", *self.shown, rc=1)
        self.assertEqual(self.approvals(), [])
        self.send(rc=1)
        self.assertEqual(self.sent(), [])
        self.type_send(self.number, self.version)  # control: the words themselves do
        self.assertEqual(len(self.approvals()), 1)


if __name__ == "__main__":
    unittest.main()
