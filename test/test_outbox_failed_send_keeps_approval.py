#!/usr/bin/env python3
"""A send the adapter proves didn't go out keeps its approval: the retry needs no new card.

Only the proven case keeps it. A failure, a timeout or an unconfirmed exit stays unclear with the approval spent, because
spending before the adapter runs is what keeps a message from going out twice. Everything runs through bin/fleet with
scratch state and a fake chat adapter. usage: test_outbox_failed_send_keeps_approval.py [unittest args]
"""
import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HOUR, LivingBase  # noqa: E402

# what whosaid v1.60.1+ prints, with exit 1, when it refuses before pressing Send (the @mention case among them)
PROOF = json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
                    "error": "the compose box is not the staged draft"})
SENT = '{"sent":true,"mid":"m-1"}'
# Kill the send at its second ledger write: after the not-sent journal rows, before the ledger says so.
CRASH_SECOND_LEDGER = '''
import os, signal, sys
real = os.replace
def replace(src, dst, *a, **k):
    if "ledger.json" in str(dst) and sys.argv[1:2] == ["send"]:
        path = os.environ["COUNT"]
        n = int(open(path).read()) + 1 if os.path.exists(path) else 1
        open(path, "w").write(str(n))
        if n == 2:
            os.kill(os.getpid(), signal.SIGKILL)
    real(src, dst, *a, **k)
os.replace = replace
'''


class KeptApproval(LivingBase):
    def setUp(self):
        super().setUp()
        self.configure(send={"not_delivered_exit": [1]})

    def approvals(self, mid):
        path = self.odir / "approvals.jsonl"
        return [r for r in (json.loads(x) for x in path.read_text().splitlines() if x.startswith("{")) if r["id"] == mid]

    def refused(self, mid):
        self.ready(mid)
        card, _ = self.approve(mid)
        self.answer_with(PROOF, 1)
        out = self.send(mid, rc=1)
        return card, out

    def test_a_proven_non_delivery_keeps_the_approval_for_a_retry(self):
        card, out = self.refused("d1")
        self.assertEqual(len(self.sent()), 1)
        self.assertNotEqual(self.row("d1")["state"], "delivery-unclear")
        self.assertIn("send it again", out)
        self.assertNotIn("new preview", out)
        self.assertIn("send it again", self.inbox("DECIDE", "result")[-1])
        # the same card still counts: the retry runs the adapter once more, with no new approve
        self.answer_with(SENT)
        self.assertIn("OK sent d1", self.send("d1"))
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (2, "sent"))
        self.assertEqual(self.row("d1")["sendPreview"]["number"], card["number"])
        # the retry ran on a new attempt id; the refused one is settled as not sent
        rows = self.approvals("d1")
        first, second = rows[0]["approval"], rows[-1]["approval"]
        self.assertNotEqual(first, second)
        self.assertEqual(rows[-1].get("retryOf"), first)
        self.assertTrue(any(r["approval"] == first and r.get("outcome") == "not-sent" for r in rows))
        # and a sent draft can't use it again
        self.assertEqual(len(self.sent()), 2)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_only_one_retry_keeps_it(self):
        # issue #630: the retry's own proven refusal spends the approval; a new card and send N are needed
        self.refused("d1")
        self.assertIn("needs a new preview", self.send("d1", rc=1))
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)
        self.approve("d1")
        self.send("d1")
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (3, "sent"))

    def test_an_unclear_failure_still_spends_it(self):
        # unconfirmed, and a refusal whose exit code the config doesn't call proof
        for mid, receipt, rc in (("u3", "no idea", 3), ("u9", PROOF, 9)):
            with self.subTest(rc=rc):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.answer_with(receipt, rc)
                self.send(mid, rc=None)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                before = len(self.sent())
                self.answer_with(SENT)
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before)

    def test_a_retry_that_goes_unclear_is_blocked_and_asked_about_on_its_own_attempt(self):
        self.refused("d1")
        first = self.approvals("d1")[0]["approval"]
        self.answer_with("no idea", 3)
        self.send("d1")
        self.assertEqual((self.row("d1")["state"], len(self.sent())), ("delivery-unclear", 2))
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)
        self.tick(int(time.time()) + HOUR)
        this = re.match(r"\[outbox d1 (\S+)\]", self.questions()[0]["question"]).group(1)
        self.assertNotEqual(this, first)
        # an answer about the first, refused attempt changes nothing
        self.assertIn("older attempt", self.fleet("answer", "d1", "not-sent", "--attempt", first, desk="decide", rc=1))
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")

    def test_an_earlier_text_found_sent_during_the_refusal_voids_it(self):
        # review finding: h and h-2 are combined in h and approved; while h's send runs the chat app says h-2's own
        # text went out. sync only notes it on the unclear host, so the proven refusal must void the approval,
        # or the retry sends h-2's text a second time under no human check
        self.merged("h")
        self.answer_with(PROOF, 1)
        (self.root / "hold").touch()
        p = self.start("send", "h", desk="outbox", signal="sending")
        (self.root / "list.json").write_text(json.dumps([{"id": "h-2", "state": "sent", "messageId": "late-h-2"}]))
        self.assertIn("late-h-2", self.fleet("sync"))
        (self.root / "hold").unlink()
        out, _ = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0, out)
        self.assertIn("needs a new preview", out)
        self.assertNotIn("still counts", out)
        self.assertEqual(self.row("h").get("sentOutside"), {"h-2": "late-h-2"})
        self.answer_with(SENT)
        out = self.send("h", rc=None)
        self.assertNotIn("OK sent", out)
        self.assertEqual(len(self.sent()), 1, out)

    def test_a_changed_draft_still_needs_a_new_card(self):
        self.refused("d1")
        self.add("d1", "The report is done, corrected.\n")
        self.fleet("verify", "d1")
        self.answer_with(SENT)
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertEqual(len(self.sent()), 1)

    def test_the_same_card_approved_again_names_the_kept_approval(self):
        card, _ = self.refused("d1")
        kept = self.approvals("d1")[-1]["approval"]
        out = self.fleet("approve", "d1", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide")
        self.assertIn("already approved, %s" % kept, out)

    def test_another_text_for_the_same_thread_stays_apart_and_keeps_the_approval(self):
        # #628: a draft for d1's thread no longer folds into d1 on a not-sent return, so what was approved is still what goes
        self.ready("d1")
        self.approve("d1")
        self.assertIn("stays apart from d1", self.add("d2", "and one more thing"))
        self.answer_with(PROOF, 1)
        out = self.send("d1", rc=1)
        self.assertIn("send it again", out)
        self.assertNotIn("new preview", out)
        self.assertEqual((self.row("d2")["state"], "mergedInto" in self.row("d2")), ("drafted", False))
        self.assertNotIn("merge", self.row("d1"))
        self.assertTrue(any(r.get("retryOf") is None and r.get("outcome") == "not-sent" for r in self.approvals("d1")))
        self.answer_with(SENT)
        self.assertIn("OK sent d1", self.send("d1"))
        self.assertEqual(len(self.sent()), 2)

    def test_a_crash_between_the_journal_and_the_ledger_ends_the_same_way(self):
        site = self.root / "site2"
        site.mkdir()
        (site / "sitecustomize.py").write_text(CRASH_SECOND_LEDGER)
        self.ready("d1")
        self.approve("d1")
        self.answer_with(PROOF, 1)
        self.send("d1", rc=None, PYTHONPATH=str(site), COUNT=str(self.root / "count"))
        self.assertTrue(any(r.get("retryOf") for r in self.approvals("d1")), "the crash came too early")
        shown = [json.loads(self.fleet("show", "d1", "--json")) for _ in range(2)]
        self.assertEqual(shown[0], shown[1])
        self.assertEqual(shown[0]["state"], "verified")
        self.answer_with(SENT)
        self.send("d1")
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (2, "sent"))


if __name__ == "__main__":
    unittest.main()
