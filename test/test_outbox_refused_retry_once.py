#!/usr/bin/env python3
"""A send the adapter refused before anything was typed is recorded as "not sent, nothing typed", and the same approval
gets exactly one retry (issue #630).

whosaid's `drafts send` exits 1 with {"ok": false, "sent": false, "result": "not_sent", "exit": 1} when the compose box
doesn't hold the staged draft, before it presses Send. That receipt is the proof: with send.not_delivered_exit listing
the code, or with no list at all. A second proven refusal spends the approval (a new card and a new send N), and anything
unclear still spends it on the first try. Everything runs through bin/fleet with scratch state and a fake chat adapter.
usage: test_outbox_refused_retry_once.py [unittest args]
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

# what whosaid 1.66.0 prints on a compose mismatch, before any press
REFUSED = json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "id": "d1",
                      "error": "the compose box is not the staged draft: the compose box text differs at character 0"})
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


class RefusedRetryOnce(LivingBase):
    def setUp(self):
        super().setUp()
        self.configure(send={"not_delivered_exit": [1, 2]})

    def without_list(self, value):
        c = json.loads(self.config.read_text())
        c["send"].pop("not_delivered_exit", None)
        if value is not None:
            c["send"]["not_delivered_exit"] = value
        self.config.write_text(json.dumps(c))

    def entry(self, mid):
        found = json.loads(self.fleet("status", "--json"))["drafts"]
        return next(e for e in found if e["id"] == mid)

    def log_rows(self, event):
        path = self.odir / "log.jsonl"
        return [r for r in (json.loads(x) for x in path.read_text().splitlines() if x.startswith("{"))
                if r.get("event") == event]

    def refuse(self, mid="d1", rc=1, receipt=REFUSED):
        self.answer_with(receipt, rc)
        return self.send(mid, rc=None)

    def assert_recorded_not_sent(self, mid, out):
        self.assertIn("not sent, nothing typed", out)
        self.assertNotEqual(self.row(mid)["state"], "delivery-unclear")
        last = self.row(mid)["notSent"][-1]
        self.assertTrue(last.get("nothingTyped"), last)
        self.assertTrue(last.get("kept"), last)
        e = self.entry(mid)
        self.assertEqual((e["state"], e.get("notSent")), ("approved", "nothing typed"), e)
        self.assertIn("not sent, nothing typed", self.fleet("status"))
        self.assertIn("nothing typed", self.inbox("DECIDE", "result")[-1])
        self.assertTrue(self.log_rows("not-sent")[-1].get("nothingTyped"))

    def test_a_refusal_is_recorded_not_sent_nothing_typed_and_the_retry_sends_once(self):
        self.ready("d1")
        card, _ = self.approve("d1")
        self.assert_recorded_not_sent("d1", self.refuse())
        self.answer_with(SENT)
        self.assertIn("OK sent d1", self.send("d1"))
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (2, "sent"))
        self.assertEqual(self.row("d1")["sendPreview"]["number"], card["number"])
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_the_adapters_refusal_reason_reaches_the_output_decide_and_the_log(self):
        # whosaid names why it refused in "error"; the human and the log get that, not only "nothing went out"
        self.ready("d1")
        self.approve("d1")
        hidden = "the Teams page is hidden; bring it to the front and send again (the sender never raises it)"
        out = self.refuse(receipt=json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
                                              "id": "d1", "error": hidden}))
        self.assertIn(hidden, out)
        self.assertNotIn("the adapter proved that nothing went out", out)
        self.assertIn(hidden, self.inbox("DECIDE", "result")[-1])
        self.assertEqual(self.log_rows("not-sent")[-1].get("reason"), hidden)

    def test_a_refusal_reason_that_quotes_the_draft_is_masked(self):
        self.ready("d1", text="The quarterly numbers are final now.\n")
        self.approve("d1")
        out = self.refuse(receipt=json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "id": "d1",
                                              "error": "box holds 'The quarterly numbers are final' and\nmore"}))
        self.assertIn("box holds '[message text]", out)
        self.assertNotIn("quarterly numbers", out)
        self.assertNotIn("quarterly numbers", json.dumps(self.log_rows("not-sent")[-1]))
        self.assertNotIn("quarterly numbers", self.inbox("DECIDE", "result")[-1])

    def test_a_refusal_with_no_error_keeps_the_generic_reason(self):
        self.ready("d1")
        self.approve("d1")
        out = self.refuse(receipt=json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "id": "d1"}))
        self.assertIn("the adapter proved that nothing went out", out)
        self.assertEqual(self.log_rows("not-sent")[-1].get("reason"), "the adapter proved that nothing went out")

    def test_a_refusal_the_same_text_always_gets_offers_no_retry(self):
        # the compose box holds formatting the check rejects: the same staged text is refused again, so the one retry
        # would only burn the approval; it needs a fixed draft, a new card and a new send
        self.ready("d1")
        self.approve("d1")
        why = ("the compose box is not the staged draft: the compose box contains unexpected elements or "
               "formatting: class on code")
        out = self.refuse(receipt=json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
                                              "id": "d1", "error": why}))
        self.assertIn(why, out)
        self.assertIn("needs a new preview", out)
        self.assertNotIn("still counts", out)
        self.assertNotIn("retry", self.inbox("DECIDE", "result")[-1])
        self.assertNotIn("kept", self.row("d1")["notSent"][-1])
        self.assertNotEqual(self.entry("d1")["state"], "approved")
        self.assertNotIn("retry left", self.fleet("status"))
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_an_expired_retry_says_so_and_offers_no_retry(self):
        self.ready("d1")
        self.approve("d1")
        self.refuse()
        path = self.odir / "approvals.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.startswith("{")]
        path.write_text("".join(json.dumps({**r, "at": "2026-01-01T00:00:00Z"}) + "\n" for r in rows))
        self.assertEqual(self.entry("d1")["state"], "expired")
        line = next(x for x in self.fleet("status").splitlines() if "d1" in x)
        self.assertIn("not sent, nothing typed", line)
        self.assertNotIn("retry left", line)
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_second_proven_refusal_spends_the_approval(self):
        self.ready("d1")
        self.approve("d1")
        self.refuse()
        out = self.refuse()
        self.assertEqual(len(self.sent()), 2)
        self.assertIn("not sent, nothing typed", out)
        self.assertIn("needs a new preview", out)
        self.assertNotIn("still counts", out)
        self.assertNotEqual(self.row("d1")["state"], "delivery-unclear")
        self.assertNotIn("kept", self.row("d1")["notSent"][-1])
        self.assertNotEqual(self.entry("d1")["state"], "approved")
        # a third send on the same send N doesn't reach the adapter
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)
        # a new card and a new send N work as before
        self.approve("d1")
        self.assertIn("OK sent d1", self.send("d1"))
        self.assertEqual(len(self.sent()), 3)

    def test_a_crash_on_the_capped_refusal_leaves_it_unclear(self):
        # killed at the retry's second ledger write (after the not-sent journal rows): no successor approval exists,
        # so nothing reopens the draft with a card; it stays unclear and the human is asked
        self.ready("d1")
        self.approve("d1")
        self.refuse()
        site = self.root / "crash"
        site.mkdir()
        (site / "sitecustomize.py").write_text(CRASH_SECOND_LEDGER)
        self.answer_with(REFUSED, 1)
        self.send("d1", rc=None, PYTHONPATH=str(site), COUNT=str(self.root / "count"))
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")
        self.assertEqual(json.loads(self.fleet("show", "d1", "--json"))["state"], "delivery-unclear")
        self.answer_with(SENT)
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_the_receipt_alone_proves_it_when_no_exit_list_is_set(self):
        for i, value in enumerate((None, [])):
            with self.subTest(not_delivered_exit=value):
                mid = "n%d" % i
                self.without_list(value)
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.assert_recorded_not_sent(mid, self.refuse(mid, receipt=REFUSED.replace('"d1"', '"%s"' % mid)))
                self.answer_with(SENT)
                self.assertIn("OK sent %s" % mid, self.send(mid))

    def test_control_anything_unclear_still_spends_it(self):
        self.without_list(None)
        cases = (
            ("c3", 3, REFUSED.replace('"exit": 1', '"exit": 3')),                     # an unconfirmed exit
            ("c1", 1, json.dumps({"ok": False, "sent": False, "exit": 1})),          # no result word
            ("cn", 1, json.dumps({"ok": False, "sent": None, "result": "not_sent", "exit": 1})),
            ("cm", 1, json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "mid": "m-9"})),
            ("cx", 1, REFUSED.replace('"exit": 1', '"exit": 2')),                    # its exit isn't the real one
            ("cl", 1, REFUSED + "\nsomething after"),                                # not the last line
        )
        for mid, rc, receipt in cases:
            with self.subTest(mid=mid):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                out = self.refuse(mid, rc=rc, receipt=receipt)
                self.assertNotIn("nothing typed", out)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear", out)
                before = len(self.sent())
                self.answer_with(SENT)
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before)

    def test_control_a_configured_list_still_decides(self):
        # with a list set, a not_sent receipt on a code outside it is unclear, as before
        self.configure(send={"not_delivered_exit": [2]})
        self.ready("d1")
        self.approve("d1")
        self.assertNotIn("nothing typed", self.refuse())
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")


if __name__ == "__main__":
    unittest.main()
