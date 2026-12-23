#!/usr/bin/env python3
"""A send adapter can say how it got its hidden tab to work, and the kit shows the step that failed.

The kit sets WHOSAID_SEND_REPORT_TAB=1 for a send, and WHOSAID_FRONT_LOCK to its own foreground lock. A whosaid that knows it adds one key to its receipt, "tab_step":
{"way": visible|quiet|front|none, "failed": null|quiet|front|put-back}; the kit takes that key off before it checks the
receipt, so nothing about what counts as sent, not sent or unclear changes. An older whosaid ignores the variable and its
receipt reads as before. Everything runs through bin/fleet with scratch state and a fake adapter; nothing is staged or
sent anywhere.
usage: test_outbox_send_tab_step.py [unittest args]"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

# whosaid's receipt for the approved snapshot; the file "step" holds the tab_step it reports when asked to, "how" the
# outcome.
SENDER = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
a = json.loads(Path(sys.argv[2]).read_text())
with (root / "dispatches").open("a") as f:
    f.write(json.dumps({"id": a["id"], "asked": os.environ.get("WHOSAID_SEND_REPORT_TAB"),
                        "lock": os.environ.get("WHOSAID_FRONT_LOCK")}) + "\n")
how = json.loads((root / "how").read_text())
r = {"id": a["id"], "chat": a["destination"], "thread_id": a["threadId"], "hash": a["hash"], "target": "TAB",
     "title": "Chat", "ok": True, "result": "sent", "sent": True, "box_emptied": True, "message_shown": True, "mid": None,
     "attempt_at": "2026-12-01T10:00:00Z", "exit": 0,
     "approval": {k: a[k] for k in ("by", "words", "decision_id")}}
r.update(how["receipt"])
step = root / "step"
if step.exists() and os.environ.get("WHOSAID_SEND_REPORT_TAB") == "1":
    r["tab_step"] = json.loads(step.read_text())
print(json.dumps(r))
sys.exit(r["exit"])
'''
REFUSED = {"ok": False, "sent": False, "result": "not_sent", "exit": 1, "box_emptied": False, "message_shown": False}
UNCLEAR = {"ok": False, "sent": True, "result": "unconfirmed", "exit": 3, "message_shown": False}
HIDDEN = "the Teams tab stayed hidden (failed step: front): the page still says hidden"


class SendTabStep(LivingBase):
    def setUp(self):
        super().setUp()
        (self.root / "sender.py").write_text(SENDER)
        self.configure(send={"command": [sys.executable, str(self.root / "sender.py"), "{id}", "{approval_file}"]})
        self.ready("d1")
        self.approve("d1")

    def go(self, step=None, rc=0, **receipt):
        (self.root / "how").write_text(json.dumps({"receipt": receipt}))
        if step is not None:
            (self.root / "step").write_text(json.dumps(step))
        return self.send("d1", rc=rc)

    def told(self):
        return self.inbox("DECIDE", "result")[-1]

    def logged(self, event):
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines() if x.startswith("{")]
        return [r for r in rows if r.get("event") == event][-1]

    def test_the_kit_asks_for_the_step_and_a_quiet_send_is_a_plain_sent(self):
        out = self.go({"way": "quiet", "failed": None})
        self.assertIn("OK sent d1", out)
        self.assertEqual(self.sent()[0]["asked"], "1")
        lock = self.sent()[0]["lock"]  # the foreground lock `fleet browse fg` takes, in a folder that exists
        self.assertEqual(lock, str(self.state / "browse" / "fg.lock"))
        self.assertTrue(Path(lock).parent.is_dir())
        self.assertEqual(self.row("d1")["state"], "sent")
        self.assertEqual(self.logged("sent")["tabStep"], {"way": "quiet", "failed": None})
        self.assertNotIn("failed step", out + self.told())

    def test_a_send_whose_tab_was_not_put_back_is_sent_and_says_so(self):
        out = self.go({"way": "front", "failed": "put-back"})
        self.assertEqual(self.row("d1")["state"], "sent")
        self.assertIn("failed step: put-back", out)
        self.assertIn("failed step: put-back", self.told())
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_front_step_that_could_not_read_the_idle_time_says_so(self):
        out = self.go({"way": "front", "failed": None, "idle": "unread"})
        self.assertIn("OK sent d1", out)
        for text in (out, self.told()):
            self.assertIn("the idle time could not be read, so it did not wait for a pause in typing", text)
        self.assertNotIn("failed step", out + self.told())

    def test_a_refusal_names_the_failed_step_once(self):
        out = self.go({"way": "none", "failed": "front"}, rc=None, error=HIDDEN, **REFUSED)
        self.assertIn("not sent, nothing typed", out)
        for text in (out, self.told()):
            self.assertIn(HIDDEN, text)
            self.assertEqual(text.count("failed step"), 1, text)
        self.assertEqual(self.logged("not-sent")["reason"], HIDDEN)

    def test_a_refusal_whose_text_does_not_name_the_step_gets_it_added(self):
        out = self.go({"way": "none", "failed": "quiet"}, rc=None, error="no agent opened this tab", **REFUSED)
        self.assertIn("no agent opened this tab (failed step: quiet)", out)
        self.assertIn("no agent opened this tab (failed step: quiet)", self.told())

    def test_a_refusal_for_another_reason_gets_no_failed_step(self):
        out = self.go({"way": "front", "failed": "quiet"}, rc=None, error="the chat header does not match", **REFUSED)
        self.assertIn("the chat header does not match", out)
        self.assertNotIn("failed step", out + self.told())

    def test_a_refusal_while_the_tab_was_in_front_names_front_and_the_put_back(self):
        out = self.go({"way": "front", "failed": "front"}, rc=None, error="not sent, you were typing", **REFUSED)
        self.assertIn("not sent, you were typing (failed step: front)", out)
        self.ready("d2", thread="t-d2", chat="Chat d2")
        self.approve("d2")
        (self.root / "step").write_text(json.dumps({"way": "front", "failed": "put-back"}))
        self.assertIn("(failed step: put-back)", self.send("d2", rc=None))

    def test_an_unclear_send_stays_unclear_and_is_never_sent_again(self):
        for step in ({"way": "front", "failed": "put-back"}, {"way": "none", "failed": "front"},
                     {"way": "front", "failed": "front"}):
            with self.subTest(step=step):
                mid = "u%s%s" % (step["way"], step["failed"])
                self.ready(mid, thread="t-" + mid, chat="Chat " + mid)
                self.approve(mid)
                (self.root / "how").write_text(json.dumps({"receipt": UNCLEAR}))
                (self.root / "step").write_text(json.dumps(step))
                before = len(self.sent())
                self.send(mid, rc=None)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                self.assertIn("failed step: " + step["failed"], self.told())
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before + 1)

    def test_the_receipts_layout_stays_so_the_verdict_does(self):
        # over several lines, no last line says "not delivered": unclear, with the step and without it
        path = self.root / "sender.py"
        path.write_text(SENDER.replace("print(json.dumps(r))", "print(json.dumps(r, indent=2))"))
        for n, step in enumerate((None, {"way": "none", "failed": "front"})):
            with self.subTest(step=step):
                mid = "l%d" % n
                self.ready(mid, thread="t-" + mid, chat="Chat " + mid)
                self.approve(mid)
                (self.root / "how").write_text(json.dumps({"receipt": REFUSED}))
                if step:
                    (self.root / "step").write_text(json.dumps(step))
                self.send(mid, rc=None)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")

    def test_a_key_twice_inside_the_step_does_not_undo_a_sent(self):
        path = self.root / "sender.py"
        path.write_text(SENDER.replace("print(json.dumps(r))", "print(json.dumps(r)[:-1] + "
                                       "', \"tab_step\": {\"way\": \"quiet\", \"way\": \"quiet\", \"failed\": null}}')"))
        self.assertIn("OK sent d1", self.go())
        self.assertNotIn("tabStep", self.logged("sent"))

    def test_an_older_whosaid_reads_as_before(self):
        out = self.go()
        self.assertIn("OK sent d1", out)
        self.assertNotIn("tabStep", self.logged("sent"))

    def test_an_older_whosaids_refusal_reads_as_before(self):
        hidden = "the Teams page is hidden; bring it to the front and send again"
        out = self.go(rc=None, error=hidden, **REFUSED)
        self.assertIn(hidden, out)
        self.assertNotIn("failed step", out + self.told())

    def test_a_step_the_kit_does_not_know_changes_nothing(self):
        out = self.go({"way": "magic", "failed": "x\ny"})
        self.assertIn("OK sent d1", out)
        self.assertNotIn("tabStep", self.logged("sent"))
        self.assertNotIn("magic", out + self.told())

    def test_the_step_never_turns_a_bad_receipt_into_a_sent_one(self):
        self.go({"way": "quiet", "failed": None}, rc=None, box_emptied=False)
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")


if __name__ == "__main__":
    unittest.main()
