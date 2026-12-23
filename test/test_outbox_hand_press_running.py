#!/usr/bin/env python3
"""A reported press stays on its card through the sender's result."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

TEXT = "The report is done.\n"
NO = '{"ok":false,"sent":false,"result":"not_sent","exit":1}'
YES = '{"sent":true,"mid":"posted"}'


class Running(LivingBase):
    def begin(self, receipt=NO, rc=1, **env):
        self.ready("a", TEXT)
        self.approve("a")
        self.add("b", TEXT, "--separate")
        self.fleet("verify", "b")
        self.answer_with(receipt, rc)
        (self.root / "hold").touch()
        return self.start("send", "a", desk="outbox", signal="sending", **env)

    def report(self, text=None, rc=1):
        extra = []
        if text is not None:
            path = self.root / "readback"
            path.write_text(text)
            extra = ["--readback-file", str(path)]
        return self.fleet("hand-sent", "a", *extra, desk="outbox", rc=rc)

    def finish(self, p):
        (self.root / "hold").unlink()
        return p.communicate(timeout=45)[0]

    def held(self):
        self.answer_with(YES)
        self.send("a", rc=1)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("held", self.preview("b", rc=1))

    def check_result(self, receipt=NO, rc=1, text=None, answer="sent"):
        p = self.begin(receipt, rc)
        report = self.report(text)
        result = self.finish(p)
        with self.subTest(step="report"):
            self.assertIn("sent 1", report)
        with self.subTest(step="result"):
            self.assertNotIn("retry", result)
            self.assertIn("sent 1", result)
        with self.subTest(step="held"):
            self.held()
        if text and text != TEXT:
            self.assertNotIn("not sent 1", report)
            self.typed("not sent 1", run_rc=1)
            self.held()
        else:
            self.assertIn("not sent 1", report)
        self.assertTrue(self.typed(answer + " 1").get("run"))
        self.send("a", rc=1)
        if answer == "not sent":
            self.approve("a")
            self.send("a")
            self.assertEqual(len(self.sent()), 2)
        else:
            self.assertEqual(self.row("a")["state"], "sent")
            self.assertEqual(len(self.sent()), 1)
        self.preview("b")

    def test_not_delivered(self):
        self.check_result(answer="not sent")

    def test_matching_readback(self):
        self.check_result(text=TEXT)

    def test_other_readback(self):
        self.check_result(text="A different report.")

    def test_adapter_body(self):
        self.whosaid({"id": "a", "text": TEXT})
        self.approve("a")
        self.answer_with(NO, 1)
        (self.root / "hold").touch()
        p = self.start("send", "a", desk="outbox", signal="sending")
        report = self.report("Another report.")
        self.finish(p)
        self.assertIn("sent 1", report)
        self.assertNotIn("not sent 1", report)
        self.typed("not sent 1", run_rc=1)
        self.assertTrue(self.typed("sent 1").get("run"))

    def test_chat_checks_wait_for_answer(self):
        from test_outbox_hand_press_open_question import ABSENT
        p = self.begin("unknown", 3)
        self.report("Other words")
        self.finish(p)
        cfg = json.loads(self.config.read_text())
        script = self.root / "arrived.py"
        script.write_text(ABSENT)
        cfg["adapter"]["arrived"] = [sys.executable, str(script), "--thread", "{thread}",
                                     "--since", "{since}", "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))
        self.tick()
        with self.subTest(look="absent"):
            self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.held()

    def test_chat_match_waits_for_answer(self):
        from test_outbox_sent_needs_proof import SentNeedsProof
        p = self.begin("unknown", 3)
        self.report("Other words")
        self.finish(p)
        SentNeedsProof.with_posted(self, "12345")
        self.fleet("sync")
        self.assertTrue(self.lines("posted-calls"))
        self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.held()
        self.assertTrue(self.typed("sent 1").get("run"))

    def test_send_starts_during_report(self):
        self.delayed_show("ok")

    def test_report_lookup_fails(self):
        self.delayed_show("fail")

    def delayed_show(self, outcome):
        self.whosaid({"id": "a", "text": TEXT})
        # Only the report's show command waits. A second process may enter the ledger meanwhile.
        cfg = json.loads(self.config.read_text())
        code = cfg["adapter"]["show"][2]
        cfg["adapter"]["show"][2] = """
import os, time, pathlib, sys
root = pathlib.Path(os.environ["FIXTURE"])
if os.getenv("STOP_SHOW"):
    (root / "showing").touch()
    due = time.monotonic() + 20
    while (root / "block").exists() and time.monotonic() < due:
        time.sleep(.02)
    if os.getenv("STOP_SHOW") == "fail":
        sys.exit(1)
""" + code
        self.config.write_text(json.dumps(cfg))
        self.approve("a")
        (self.root / "block").touch()
        q = self.start("hand-sent", "a", desk="outbox", signal="showing", STOP_SHOW=outcome)
        self.answer_with(NO, 1)
        (self.root / "hold").touch()
        p = self.start("send", "a", desk="outbox", signal="sending")
        (self.root / "block").unlink()
        out = q.communicate(timeout=30)[0]
        result = self.finish(p)
        self.assertIn("sent 1", out)
        self.assertNotIn("retry", result)
        self.send("a", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_confirmed(self):
        self.check_result(YES, 0)

    def test_unclear(self):
        self.check_result("unknown", 3)

    def test_adapter_crash(self):
        (self.root / "signal").touch()
        self.check_result()

    def test_sender_crash(self):
        p = self.begin()
        report = self.report()
        p.kill()
        self.finish(p)
        self.assertIn("sent 1", report)
        self.held()
        self.assertTrue(self.typed("sent 1").get("run"))
        self.assertEqual(self.row("a")["state"], "sent")

    def test_synced_receipt_keeps_the_report(self):
        p = self.begin("unknown", 3)
        self.report("Other words")
        self.finish(p)
        (self.root / "list.json").write_text(json.dumps([{"id": "a", "state": "sent", "messageId": "earlier"}]))
        self.fleet("sync")
        self.assertEqual(self.row("a")["messageId"], "earlier")
        self.held()
        self.typed("not sent 1", run_rc=1)
        self.assertTrue(self.typed("sent 1").get("run"))
        self.preview("b")

    def test_no_report(self):
        self.assertIn("one retry", self.finish(self.begin()))
        self.answer_with(YES)
        self.send("a")
        self.send("a", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_already_unclear(self):
        self.unclear("a")
        path = self.odir / "holds.json"
        before = path.read_bytes()
        self.assertIn("previous attempt is spent", self.report())
        self.assertEqual(before, path.read_bytes())

    def test_after_result(self):
        self.finish(self.begin())
        self.report(rc=0)
        self.held()

    def test_result_lock(self):
        # Stop inside the ledger replace after the adapter returned. The report must wait for that lock.
        with (self.root / "site/sitecustomize.py").open("a") as f:
            f.write("""
import os, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
original = os.replace
def barrier(src, dst):
    if str(dst).endswith("ledger.json") and (root / "sending").exists():
        (root / "writing").touch()
        due = time.monotonic() + 15
        while not (root / "paused").exists() and time.monotonic() < due:
            time.sleep(.01)
    return original(src, dst)
os.replace = barrier
""")
        site = str(self.root / "site")
        p = self.begin(PYTHONPATH=site)
        (self.root / "hold").unlink()
        due = time.monotonic() + 15
        while not (self.root / "writing").exists() and time.monotonic() < due:
            time.sleep(.01)
        self.assertTrue((self.root / "writing").exists())
        q = self.start("hand-sent", "a", desk="outbox", signal="paused", PYTHONPATH=site, PAUSE="hand-sent")
        self.assertIn("not sent", p.communicate(timeout=30)[0])
        out = q.communicate(timeout=30)[0]
        self.assertEqual(q.returncode, 0, out)
        self.held()


if __name__ == "__main__":
    unittest.main()
