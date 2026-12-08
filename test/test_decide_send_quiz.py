"""A quiz is up and the human types `send NUMBER` or `sent NUMBER` (issues #502 and #503). Same harness as test_decide_send.py."""
import json
import re
import unittest

import test.test_decide_send as desk


class SendDuringQuiz(desk.Base):
    def setUp(self):
        super().setUp()
        self.day = 1
        (self.state / "learn").mkdir()
        (self.state / "learn/learn.json").write_text(json.dumps(
            {"cardLevel": "detail", "cardFormats": ["recall"], "scheduler": "fixed"}))
        self.run_("human", "learn", "add", "--kind", "decision", "--origin", "outside", "--source", "manual:Alpha",
                  "--topic", "Alpha topic", "--title", "Why use Alpha?", "--quote", "Use Alpha for the red batch.", "--teach")
        self.desk("decide", "decisions", "lessons", "on")
        self.draft()
        self.number, self.version, _ = self.card()
        self.shown = (self.number, "d1", self.version)
        self.typed("ok lesson", self.typed("learn"))
        self.day = 2
        self.screen = self.typed("learn")
        self.assertIn("Quiz: Why use Alpha?", self.screen)

    def raw(self, who, argv, rc=0, **env):
        return super().raw(who, argv, rc, **{"FLEET_LEARN_NOW": "2026-01-0%dT12:00:00Z" % self.day, "TZ": "UTC", **env})

    def typed(self, words, screen="", shown=None, rc=0):
        args = ["decisions", "queue", "input"]
        for flag, label in (("--shown", "View"), ("--card", "Card")):
            found = re.findall(r"^%s receipt: (\S+)$" % label, screen, re.M)
            args += [flag, found[-1]] if found else []
        if shown:
            args += ["--send-card"] + [str(part) for part in shown]
        return self.desk("decide", *args, "--", words, rc=rc)

    def practice(self):
        return json.loads(self.run_("human", "learn", "practice", "history"))["practice"]

    def test_send_number_approves_nothing_until_the_quiz_is_gone(self):
        before = self.practice()
        words = "send %d" % self.number
        for screen in (self.screen, ""):
            for shown in (self.shown, None):
                with self.subTest(receipt=bool(screen), send_card=bool(shown)):
                    out = self.typed(words, screen, shown, rc=4)
                    self.assertNotIn('"route"', out)
                    self.assertIn("then " + words if screen else "Nothing was recorded.", out)
                    self.assertEqual((self.approvals(), self.sent(), self.practice()), ([], [], before))
        self.typed("skip", self.typed("learn"))
        route = json.loads(self.typed(words, shown=self.shown))  # the control
        self.assertEqual((route["route"], route["words"], route["id"]), ("send", words, "d1"))
        self.approve(route["version"], route["words"])
        self.assertEqual(len(self.approvals()), 1)

    def test_sent_number_is_neither_a_quiz_answer_nor_a_record(self):
        before = self.practice()
        self.sending(False)  # now the draft is one to copy, so sent NUMBER has a route
        number = self.card()[0]
        for words in ("sent %d" % number, "not sent %d" % number, "sent", "Not sent"):
            with self.subTest(words=words):
                self.assertIn("then " + words, self.typed(words, self.screen, rc=4))
                self.assertNotIn("You said:", self.typed("", rc=None))  # the quiz still waits for its answer
                self.assertEqual((self.practice(), self.state_of()), (before, "copy"))
        self.assertIn("You said: sent it", self.typed("sent it", self.screen))  # other text is still an answer
        self.desk("decide", "decisions", "lessons", "pause")
        route = json.loads(self.typed("sent %d" % number))  # the control
        self.assertEqual((route["route"], route["id"]), ("sent", "d1"))


if __name__ == "__main__":
    unittest.main()
