"""One typed line of only `send N send M` in DECIDE (#896): one approval per named and shown draft, all or nothing.

Through the real fleet command with a fake adapter and scratch state (Base of test_decide_send.py)."""
import json
import os
import shlex
import shutil
import stat
import time
import unittest
from unittest import mock

import test.test_decide_send as base


class Several(base.Base):
    def setUp(self):
        super().setUp()
        for mid in ("d1", "d2", "d3"):
            self.draft(mid, text="Text of %s\n" % mid)
        self.cards = {mid: self.card(mid)[:2] for mid in ("d1", "d2", "d3")}
        self.n1, self.n2, self.n3 = (self.cards[mid][0] for mid in ("d1", "d2", "d3"))
        self.line = "send %s send %s" % (self.n1, self.n2)

    def shown(self, *mids):
        return [(self.cards[mid][0], mid, self.cards[mid][1]) for mid in mids]

    def flags(self, cards):
        return [str(part) for card in cards for part in ("--send-card",) + tuple(card)]

    def type_line(self, words, cards, rc=0):
        out = self.desk("decide", "decisions", "queue", "input", *self.flags(cards), "--", words, rc=rc)
        return json.loads(out) if rc == 0 and out.startswith("{") else out

    def approve_line(self, words, cards, rc=0, who="decide", **env):
        run = self.desk if who == "decide" else self.run_
        return run(who, "outbox", "approve", "--words", words, *self.flags(cards), rc=rc, **env)

    def approve_two(self, rc=0, **env):
        return self.approve_line(self.line, self.shown("d1", "d2"), rc, **env)

    def assert_nothing(self, about=None):
        self.assertEqual((self.approvals(), self.inbox("OUTBOX"), self.sent()), ([], [], []), about)

    # ---- the line is taken
    def test_one_send_is_routed_as_before(self):
        words = "send %s" % self.n1
        want = {"route": "send", "text": words, "words": words, "number": int(self.n1), "label": self.n1, "id": "d1", "version": self.cards["d1"][1]}
        self.assertEqual(self.type_line(words, self.shown("d1")), want)
        self.assertEqual(self.type_line(words, self.shown("d1", "d2")), want)  # its own card, not the last one given

    def test_two_sends_for_two_shown_cards_record_two_approvals(self):
        route = self.type_line(self.line, self.shown("d1", "d2", "d3"))
        self.assertEqual((route["route"], route["text"], route["words"]), ("sends", self.line, self.line))
        self.assertEqual([(s["label"], s["id"], s["version"]) for s in route["sends"]], self.shown("d1", "d2"))
        self.assert_nothing()  # routing records nothing
        self.assertEqual(route["run"][0], "fleet")
        allowed = base.rule_files("decide", shlex.join(route["run"]))
        self.assertTrue(all(allowed.values()), allowed)  # DECIDE's own rules let it run this
        out = self.desk("decide", *route["run"][1:])
        self.assertEqual(out.count("OK approval"), 2)
        self.assertNotIn("NOTE", out)
        rows = self.approvals()
        self.assertEqual([(r["id"], r["version"], r["label"], r["words"], r["typedLine"], r["by"], r["used"]) for r in rows],
                         [(mid, v, n, "send %s" % n, self.line, "human", False) for n, mid, v in self.shown("d1", "d2")])
        self.assertEqual(len({r["approval"] for r in rows}), 2)
        shown = self.ledger()
        self.assertEqual([r["replies"] for r in rows], [shown[r["id"]]["sendPreview"]["replies"] for r in rows])
        self.assertEqual(len(self.inbox("OUTBOX")), 2)
        self.assertEqual([self.state_of(m) for m in ("d1", "d2", "d3")], ["approved", "approved", "waiting"])
        self.send("d3", rc=1)  # the draft nobody named, though its card was on screen
        self.send("d1")
        self.send("d2")
        self.assertEqual([(s["id"], s["version"], s["body"]) for s in self.sent()],
                         [(m, self.cards[m][1], "Text of " + m) for m in ("d1", "d2")])
        self.approve_two(rc=1)  # used up: the same line sends nothing twice
        self.assertEqual(len([r for r in self.approvals() if not r["used"]]), 2)

    def test_case_spacing_order_and_a_repeated_number(self):
        for words in ("SEND %s  Send\t%s" % (self.n2, self.n1), "  send %s send %s send %s " % (self.n2, self.n1, self.n2)):
            route = self.type_line(words, self.shown("d1", "d2"))
            self.assertEqual((route["text"], route["words"]), (words, "send %s send %s" % (self.n2, self.n1)))
        self.desk("decide", *route["run"][1:])
        self.assertEqual([r["id"] for r in self.approvals()], ["d2", "d1"])
        again = self.type_line("send %s send %s" % (self.n3, self.n3), self.shown("d3"))
        self.assertEqual((again["route"], again["words"], again["id"]), ("send", "send %s" % self.n3, "d3"))

    def test_an_earlier_approval_is_kept_and_not_doubled(self):
        self.type_send(self.n1, self.cards["d1"][1], "d1")
        first = self.approvals()
        out = self.approve_two()
        self.assertEqual((out.count("OK already approved"), out.count("OK approval")), (1, 1))
        self.assertEqual((self.approvals()[:1], [r["id"] for r in self.approvals()]), (first, ["d1", "d2"]))
        self.approve_two()
        self.assertEqual(len(self.approvals()), 2)

    # ---- and what is refused whole
    def test_every_other_line_records_nothing(self):
        a, b = self.n1, self.n2
        for words in ("send %s %s" % (a, b), "send all", "send", "send send", "send %s send" % a, "send send %s" % a,
                      "send %s, send %s" % (a, b), "send %s and send %s" % (a, b), "send %s send %s please" % (a, b),
                      "send %s send %s." % (a, b), "send %s send all" % a, "send %s send 0" % a, "send %s send 0%s" % (a, b),
                      "send %ssend %s" % (a, b), "send %s sent %s" % (a, b),
                      "send %s a" % a, "send %s yes" % a, "send %s\nsend %s" % (a, b), "send %s\u2028send %s" % (a, b),
                      "send %s-%s" % (a, b), "send #%s send #%s" % (a, b)):
            with self.subTest(words):
                self.assertIn("Nothing was approved", self.type_line(words, self.shown("d1", "d2"), rc=1))
                self.approve_line(words, self.shown("d1", "d2"), rc=1)
        for words in ("a", "yes", "send%s send%s" % (a, b), "%s %s" % (a, b), "a a", "ok", "please send %s send %s" % (a, b),
                      "he said send %s send %s" % (a, b), "don't send %s send %s" % (a, b)):
            with self.subTest(words):
                self.assertNotRegex(str(self.type_line(words, self.shown("d1", "d2"), rc=None)), r'"route": "sends?"')
                self.approve_line(words, self.shown("d1", "d2"), rc=1)
        self.assert_nothing()

    def test_a_number_without_its_own_card_is_named(self):
        (n1, _, v1), (n2, _, v2) = self.shown("d1", "d2")
        for cards, said in (
                (self.shown("d1"), "Send %s needs its displayed draft preview" % n2),
                (self.shown("d2"), "Send %s needs its displayed draft preview" % n1),
                ([], "Send %s needs its displayed draft preview" % n1),
                (self.shown("d1", "d3"), "Send %s needs" % n2),
                (self.shown("d1", "d2") + [(n2, "d3", v2)], "Send %s was given with two different cards" % n2),
                ([(n1, "d1", v1), (n2, "d1", v2)], "Send %s and send %s name the same draft d1" % (n1, n2)),
                ([(n1, "d1", v1), (n2, "d2", "")], "Send %s: the displayed draft preview needs" % n2)):
            with self.subTest(said):
                out = self.type_line(self.line, cards, rc=1)
                self.assertIn(said, out)
                self.assertIn("Nothing on the line was approved", out)
        self.assert_nothing()

    def test_one_stale_card_refuses_the_line_and_is_named(self):
        self.draft("d2", text="Another text\n")  # the human saw the old one
        out = self.approve_two(rc=4)
        self.assertIn("send %s (d2): " % self.n2, out)
        self.assertIn("Nothing on the line was approved", out)
        self.assert_nothing("edited")
        new, old = self.card("d2")[:2], self.cards["d2"]
        self.assertIn("send %s (d2): " % old[0], self.approve_two(rc=4))  # the old version
        self.cards["d2"] = new
        self.assert_nothing("old card")
        mixed = [self.shown("d1")[0], (old[0], "d2", self.cards["d2"][1])]
        self.assertIn("send %s (d2): " % old[0], self.approve_line(self.line, mixed, rc=1))  # an old number, a current version
        self.assert_nothing("old number")
        self.edit_ledger(lambda rows: rows["d1"]["sendPreview"].update(at="2026-01-01T00:00:00Z"))
        line = "send %s send %s" % (self.cards["d2"][0], self.n1)
        self.assertIn("send %s (d1): " % self.n1, self.approve_line(line, self.shown("d2", "d1"), rc=4))
        self.assert_nothing("expired card")
        self.cards["d1"] = self.card("d1")[:2]  # control: both cards are current
        self.approve_line("send %s send %s" % (self.cards["d1"][0], self.cards["d2"][0]), self.shown("d1", "d2"))
        self.assertEqual(len(self.approvals()), 2)

    def test_a_file_edited_after_the_card_refuses_the_line(self):
        (self.state / "outbox/bodies/d2.md").write_text("Slipped in\n")
        self.assertIn("send %s (d2): " % self.n2, self.approve_two(rc=None))
        self.assertNotEqual(self.rc, 0)
        self.assert_nothing()

    def test_the_words_and_the_cards_must_be_the_same_drafts(self):
        two = self.shown("d1", "d2")
        for words, cards in ((self.line, self.shown("d1", "d2", "d3")),  # a third draft behind the human's line
                             (self.line, self.shown("d1", "d3")), (self.line, self.shown("d1")), (self.line, self.shown("d2", "d1")),
                             ("send %s" % self.n1, two), (self.line + " send %s" % self.n3, two), (self.line, two + two[:1]),
                             (self.line, [two[0], (self.n2, "d3", self.cards["d3"][1])]),  # another draft under that number
                             (self.line, [two[0], (self.n2, "d3", two[1][2])]), (self.line, [two[0], (self.n2, "d1", two[0][2])]),
                             (self.line, [two[0], (self.n2, "d9", two[1][2])]), (self.line, [(two[0]), ("0%s" % self.n2,) + two[1][1:]])):
            with self.subTest(words=words, cards=cards):
                self.approve_line(words, cards, rc=None)
                self.assertNotEqual(self.rc, 0)
                self.assert_nothing()
        for extra in (["d1"], ["--version", two[0][2]], ["--from-info-pane"], ["--from-info-pane", "--turn", "t1"]):
            with self.subTest(extra):
                self.assertIn("leave out ID", self.run_(
                    "decide", "outbox", "approve", "--words", self.line, *self.flags(two), *extra, rc=1))
        self.assertIn("name the draft", self.run_("decide", "outbox", "approve", "--words", self.line, rc=1))
        self.assert_nothing()

    def test_only_decide_passes_it_on(self):
        for who in ("worker", "route", "watch", "outbox"):
            with self.subTest(who):
                self.approve_line(self.line, self.shown("d1", "d2"), rc=1, who=who)
                self.run_(who, "decisions", "queue", "input", *self.flags(self.shown("d1", "d2")), "--", self.line, rc=4)
                self.assertFalse(all(base.rule_files(base.WHO[who][1], "fleet outbox approve --words '%s'" % self.line).values()))
        self.run_("worker", "send", "DECIDE", self.line, rc=None)  # a lane's message is text in an inbox
        self.assert_nothing()

    def test_a_recorded_typed_turn_still_counts_for_one_send(self):
        path = self.state / "outbox/decide-turns.jsonl"
        path.write_text(json.dumps({"id": "t1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "text": self.line,
                                    "human": True}) + "\n")
        said = "counts for one send"
        self.assertIn(said, self.run_("decide", "outbox", "approve", "--words", self.line,
                                      *self.flags(self.shown("d1", "d2")), "--turn", "t1", rc=1))
        self.sending(True, require_typed_turn=True)
        self.assertIn(said, self.approve_two(rc=1))
        self.assert_nothing()

    def test_one_card_needs_the_same_typed_turn_as_without_the_flag(self):
        self.sending(True, require_typed_turn=True)
        self.cards["d1"] = self.card("d1")[:2]  # another config, another card
        path, words, one = self.state / "outbox/decide-turns.jsonl", "send %s" % self.cards["d1"][0], self.shown("d1")
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        path.write_text("".join(json.dumps({"id": i, "at": at, "text": t, "human": True}) + "\n"
                                for i, t in (("t1", self.line), ("t2", words))))
        self.approve_line(words, one, rc=1)
        args = ["decide", "outbox", "approve", "--words", words, *self.flags(one), "--turn"]
        self.run_(*args, "t1", rc=1)  # the turn said more than this one send
        self.assert_nothing()
        self.run_(*args, "t2")
        self.assertEqual([(r["id"], r["turn"]) for r in self.approvals()], [("d1", "t2")])
        self.assertNotIn("typedLine", self.approvals()[0])

    def test_a_card_shown_again_after_the_line_was_routed_refuses_it(self):
        route = self.type_line(self.line, self.shown("d1", "d2"))
        self.draft("d2", text="Newer text\n")
        self.card("d2")
        self.assertIn("send %s (d2): " % self.n2, self.desk("decide", *route["run"][1:], rc=4))
        self.assert_nothing()

    def test_a_shared_decision_id_still_spends_each_approval_alone(self):
        self.run_("decide", "outbox", "approve", "--words", self.line, *self.flags(self.shown("d1", "d2")), "--decision", "Q7")
        self.assertEqual([r["decision_id"] for r in self.approvals()], ["Q7", "Q7"])
        self.send("d1")
        self.assertEqual((self.state_of("d1"), self.state_of("d2"), len(self.sent())), ("sent", "approved", 1))
        self.send("d2")
        self.assertEqual([s["id"] for s in self.sent()], ["d1", "d2"])

    def test_sent_twice_on_one_line_is_still_no_record(self):
        before = self.ledger()
        for words in ("sent %s sent %s", "confirm sent %s confirm sent %s", "not sent %s not sent %s"):
            route = self.type_line(words % (self.n1, self.n2), self.shown("d1", "d2"))
            self.assertEqual(route["route"], "decision")
        self.assertEqual(self.ledger(), before)
        self.assert_nothing()

    # ---- each send on its own
    def test_a_stopped_send_leaves_the_other_alone(self):
        self.approve_two()
        chat = self.tmp / "chat.json"
        chat.write_text(json.dumps([{"id": "m1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "own": False,
                                     "text": "wait"}]))
        self.assertIn("1 new message", self.send("d1", rc=1, OUTBOX_CHAT=str(chat)))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.state_of("d2"), "approved")
        self.send("d2")
        self.send("d2", rc=1)
        self.send("d1", rc=1)
        self.assertEqual([s["id"] for s in self.sent()], ["d2"])
        self.approve_two(rc=None)  # the old line can't bring the stopped one back
        self.assertNotEqual(self.rc, 0)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_two_drafts_for_one_chat_are_told(self):
        body = self.tmp / "body.txt"
        body.write_text("Second message\n")
        self.run_("worker", "outbox", "add", "d4", "--app", "teams", "--chat", "chat-d1", "--thread", "t-d1", "--text-file", str(body))
        self.desk("outbox", "outbox", "verify", "d4")
        self.cards["d4"] = self.card("d4")[:2]
        n4 = self.cards["d4"][0]
        out = self.approve_line("send %s send %s" % (self.n1, n4), self.shown("d1", "d4"))
        self.assertIn("NOTE send %s goes to the same chat as send %s" % (n4, self.n1), out)
        self.send("d1")
        chat = self.tmp / "chat.json"  # what landed is a new message in that chat
        chat.write_text(json.dumps([{"id": "m1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "own": True,
                                     "text": "Text of d1"}]))
        self.send("d4", rc=1, OUTBOX_CHAT=str(chat))
        self.assertEqual([s["id"] for s in self.sent()], ["d1"])

    def test_the_sender_is_not_told_the_rest_of_the_line(self):
        self.program("fake-send", base.ADAPTER.replace('with (root / "sent.log")', '(root / "receipt").write_text(json.dumps(receipt))\nwith (root / "sent.log")'))
        self.approve_two()
        self.send("d1")
        receipt = json.loads((self.bin / "receipt").read_text())
        self.assertEqual(receipt["words"], "send %s" % self.n1)
        self.assertNotIn("typedLine", receipt)

    # ---- the journal
    def test_a_crash_records_the_whole_line_or_nothing(self):
        self.type_send(self.n3, self.cards["d3"][1], "d3")  # a row that has to survive
        kept = self.tmp / "kept"
        shutil.copytree(self.state, kept)
        seen = set()
        for at in range(1, 60):
            shutil.rmtree(self.state)
            shutil.copytree(kept, self.state)
            self.approve_two(rc=None, KILL_AT=str(at))
            finished = self.rc == 0
            ids = [r["id"] for r in self.approvals()]
            self.assertIn(ids, (["d3"], ["d3", "d1", "d2"]), at)
            seen.add(len(ids))
            self.approve_two()  # the same line again finishes it
            self.assertEqual([r["id"] for r in self.approvals()], ["d3", "d1", "d2"], at)
            self.assertEqual(len(set(self.inbox("OUTBOX"))), 3, at)
            if finished:
                break
        else:
            self.fail("never finished")
        self.assertGreater(at, 4)  # the hook did kill
        self.assertEqual(seen, {1, 3})  # before the write and after it

    def test_a_torn_row_of_another_draft_stays_as_it_is(self):
        path = self.state / "outbox/approvals.jsonl"
        torn = b'{"id": "other", "approval": "ap-x", "us'
        path.write_bytes(torn)
        self.approve_two()
        self.assertTrue(path.read_bytes().startswith(torn + b"!\n"))
        self.assertEqual(path.read_bytes().count(b"\n"), 3)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.send("d1")
        path.write_bytes(b'{"broken')  # whose row it is can't be told: nothing is approved
        self.approve_line("send %s send %s" % (self.n2, self.n3), self.shown("d2", "d3"), rc=1)
        self.assertEqual(path.read_bytes(), b'{"broken')

    def test_a_linked_approvals_file_stays_linked(self):
        path, real = self.state / "outbox/approvals.jsonl", self.tmp / "real.jsonl"
        path.symlink_to(real)
        self.type_send(self.n3, self.cards["d3"][1], "d3")
        self.approve_two()
        self.assertTrue(path.is_symlink())
        self.assertEqual(len(real.read_text().splitlines()), 3)

    @unittest.skipIf(os.geteuid() == 0, "root writes a read-only file")
    def test_a_read_only_approvals_file_is_not_replaced(self):
        path = self.state / "outbox/approvals.jsonl"
        self.type_send(self.n3, self.cards["d3"][1], "d3")
        path.chmod(0o400)
        before = path.read_bytes()
        self.assertIn("could not durably write", self.approve_two(rc=1))
        self.assertEqual((path.read_bytes(), path.stat().st_mode & 0o777), (before, 0o400))

    def test_the_replaced_file_is_synced_with_its_directory(self):
        """Else a power loss could bring back the old file, and with it an approval that was used since."""
        path, steps = self.tmp / "approvals.jsonl", []
        sync, replace = os.fsync, os.replace
        with mock.patch.object(base.outbox, "APPROVALS", str(path)), \
                mock.patch.object(os, "fsync", lambda fd: (steps.append(
                    "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"), sync(fd))[1]), \
                mock.patch.object(os, "replace", lambda *a: (steps.append("replace"), replace(*a))[1]):
            base.outbox.record_approvals([{"id": "d1"}, {"id": "d2"}])
        self.assertEqual(steps, ["file", "replace", "directory"])
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_a_log_that_cannot_be_written_is_no_refusal(self):
        log = self.state / "outbox/log.jsonl"
        log.unlink()
        log.mkdir()
        out = self.approve_two()
        self.assertIn("d1 was approved, but", out)
        self.assertEqual([r["id"] for r in self.approvals()], ["d1", "d2"])
        self.assertEqual(len(self.inbox("OUTBOX")), 2)


class AtAQuiz(unittest.TestCase):
    def test_a_line_of_sends_is_no_quiz_answer(self):
        import fleet_decide_lessons as lessons
        with mock.patch("fleet_mesh.decisions", return_value=[]):
            for words, plain in (("send 2 send 3", "send 2 send 3"), ("Send 2  send #3.", "Send 2 send 3"),
                                 ("send 2, send 3", "send 2 send 3"), ("send 2 and send 03 send 4", "send 2 send 3 send 4"),
                                 ("sent 2 not sent 3", "sent 2 not sent 3")):
                self.assertEqual(lessons.call_words(words), plain)
            for words in ("send 2 boxes send 3 bags", "sent 2 of 3", "they send 2 send 3"):
                self.assertFalse(lessons.call_words(words), words)


if __name__ == "__main__":
    unittest.main()
