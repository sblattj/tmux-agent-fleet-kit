"""Replay shared calls and `send NUMBER` with lessons switched on, with the real fleet commands.

A quiz or a lesson must not answer, hide, count or send anything else. State is temporary and tmux, gh, the lanes and
the outbox adapter are stubs. Run: python3 -m unittest test/test_replay_lessons.py
"""
import datetime
import importlib.util
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("replay_sends", str(ROOT / "test" / "test_replay_sends.py"))
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)
C = S.C


def add_lesson(box):
    """One learning item, and lessons switched on."""
    (box.state / "learn").mkdir()
    (box.state / "learn" / "learn.json").write_text(json.dumps(
        {"cardLevel": "detail", "cardFormats": ["recall"], "scheduler": "fixed"}))
    box.fleet("learn", "add", "--kind", "decision", "--origin", "outside", "--source", "manual:example",
              "--topic", "Example topic", "--title", "Why use red?", "--quote", "Use red for the first batch.",
              "--teach", name="", role="")
    box.fleet("decisions", "lessons", "on")


class ReplayLessons(C.Box):
    """The same box with lessons on: a quiz or a lesson must not answer, hide or count a shared call wrongly."""

    def setUp(self):
        super().setUp()
        self.box.env.update(FLEET_LEARN_NOW="2030-01-01T12:00:00Z", TZ="UTC")
        add_lesson(self)

    def learn(self):
        return self.fleet("decisions", "queue", "input", "--", "learn")

    def quiz(self):
        self.type("ok lesson", self.learn())
        self.box.env["FLEET_LEARN_NOW"] = "2030-01-02T12:00:00Z"
        screen = self.learn()
        self.assertIn("Quiz: Why use red?", screen)
        return screen

    def practice(self):
        return json.loads(self.fleet("learn", "practice", "history", name="", role=""))["practice"]

    def shared(self, **extra):
        cid = self.ask("lane-a", **extra)
        self.assertEqual(self.ask("lane-b", **extra), cid)
        return cid

    def come_back(self, cid, minutes):
        """Let `minutes` pass for a deferred call, then run the watcher's own sweep once."""
        path = self.state / "decisions.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        row = next(r for r in rows if r["id"] == cid)
        self.assertEqual(row["status"], "tabled")
        at = datetime.datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ") - datetime.timedelta(minutes=minutes)
        row["at"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")
        row["table"]["trigger"]["ref"] = at.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.fleet("account-dialog", "run", "--once", name="", role="")
        self.assertEqual(self.row(cid)["status"], "open")

    def test_a_deferred_call_that_is_due_soon_replaces_the_quiz(self):
        cid = self.shared(ttl="40m")
        self.type("later %s 2h" % cid, self.draw())
        quiz = self.quiz()
        before = len(self.practice())
        self.come_back(cid, 25)
        screen = self.draw()
        self.assertNotIn("Quiz:", screen)
        self.assertEqual(re.findall(r"^Q\d+", screen, re.M), [cid])
        self.assertIn("no longer on screen", self.type("a", quiz, code=4))
        self.assertEqual((self.row(cid)["status"], len(self.practice())), ("open", before))
        self.answer("a", screen, cid)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [1, 1])
        self.assertIn("Quiz: Why use red?", self.draw())

    def test_a_deferred_call_with_time_left_waits_behind_the_quiz(self):
        cid = self.shared(ttl="20h")
        self.type("later %s 2h" % cid, self.draw())
        quiz = self.quiz()
        self.come_back(cid, 25)
        self.assertIn("Quiz: Why use red?", self.draw())
        self.type("skip", quiz)
        self.answer("a", self.draw(), cid)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [1, 1])

    def test_a_letter_typed_at_the_quiz_does_not_answer_the_shared_call(self):
        cid = self.shared()
        calls = self.draw()
        quiz = self.quiz()
        self.assertIn("without its card receipt", self.type("a", calls, code=4))
        check = self.type("a", quiz)
        self.assertIn("Were you right?", check)
        self.assertIn("Type right or wrong.", self.type("a", check, code=4))
        self.assertIn("no longer on screen", self.type("right", quiz, code=4))
        self.assertEqual((self.row(cid)["status"], self.answers("lane-a"), self.answers("lane-b")), ("open", [], []))
        self.box.cli("grant", C.PR, "--call", cid, error="no answered standing grant")
        self.type("wrong", self.draw())
        self.answer("a", self.draw(), cid)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [1, 1])
        self.box.cli("grant", C.PR, "--call", cid)

    def test_a_shared_call_counts_once_toward_the_next_lesson(self):
        for number in range(5):
            self.assertNotIn("Lesson:", self.draw())
            self.assertIn("Since the last one: %d." % number, self.fleet("decisions", "lessons", "status"))
            cid = self.shared(question="Use example name %d for the next batch?" % number)
            self.answer("a", self.draw(), cid)
        self.assertEqual([len(self.answers(n)) for n in ("lane-a", "lane-b")], [5, 5])
        self.assertIn("Lesson: Example topic", self.draw())


class ReplaySendsAtAQuiz(S.Sends):
    learn, quiz, practice = ReplayLessons.learn, ReplayLessons.quiz, ReplayLessons.practice

    def setUp(self):
        super().setUp()
        self.box.env.update(FLEET_LEARN_NOW="2030-01-01T12:00:00Z", TZ="UTC")
        add_lesson(self)

    def test_send_typed_at_a_quiz_sends_nothing_and_grades_nothing(self):
        cid = self.ask("lane-a")
        self.draft("First text.\n")
        card = self.preview()
        quiz = self.quiz()
        before = self.practice()
        for screen in (quiz, ""):
            with self.subTest(card=bool(screen)):
                out = self.typed(self.words(card), card, screen, code=None)
                self.assertNotIn('"route": "send"', out)
                self.assertEqual(self.practice(), before)
        self.desk("outbox", "send", "note", code=1)
        self.assertEqual((self.sent(), self.row(cid)["status"]), ([], "open"))
        self.type("skip", quiz)
        self.approve(self.typed(self.words(card), card))
        self.send_once()
        self.assertEqual(self.sent(), [["note", "First text.\n"]])


if __name__ == "__main__":
    unittest.main()
