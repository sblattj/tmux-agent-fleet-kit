#!/usr/bin/env python3
"""Issue #608: a draft whose text lives in whosaid is closed there too whenever this ledger records it sent, so whosaid
never keeps it open and folds the next draft for the same chat into it. The close only records: it never sends, a
failure is logged and printed, and nothing retries it as a send."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

# A fake `whosaid drafts mark-sent ID [--message MID]`: logs its argv, answers from close-answer.json.
CLOSE = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
with (root / "close-calls").open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
answer = root / "close-answer.json"
a = json.loads(answer.read_text()) if answer.exists() else {"rc": 0, "out": sys.argv[1] + ": sent"}
answers = a if isinstance(a, list) else [a]
n = len((root / "close-calls").read_text().splitlines())
a = answers[min(n, len(answers)) - 1]
print(a.get("out", ""))
print(a.get("err", ""), file=sys.stderr, end="")
sys.exit(a["rc"])
'''

POSTED = r'''
import json, os, sys
from pathlib import Path
print(json.loads((Path(os.environ["FIXTURE"]) / "posted-output").read_text()), end="")
'''


class CloseInWhosaid(LivingBase):
    def held(self, *rows, close=True, posted=False):
        """whosaid drafts as listed by the fake adapter, plus adapter.close (and adapter.posted) in outbox.json."""
        self.whosaid(*({"state": "verified", **r} for r in rows))
        (self.root / "close.py").write_text(CLOSE)
        cfg = json.loads(self.config.read_text())
        if close:
            cfg["adapter"]["close"] = [sys.executable, str(self.root / "close.py"), "{id}"]
        if posted:
            (self.root / "posted.py").write_text(POSTED)
            cfg["adapter"]["posted"] = [sys.executable, str(self.root / "posted.py"), "{thread}", "{since}", "{body_file}"]
        self.config.write_text(json.dumps(cfg))

    def closes(self):
        return [json.loads(x) for x in self.lines("close-calls")]

    def events(self, mid):
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines()]
        return [r for r in rows if r["id"] == mid and r["event"].startswith("whosaid-")]

    def test_every_sent_record_closes_the_whosaid_draft(self):
        self.held({"id": "c-mark"}, {"id": "c-word"}, {"id": "c-send", "state": "staged"}, {"id": "c-unclear", "state": "staged"},
                  {"id": "c-posted", "thread_id": "19:cposted@thread.v2"}, posted=True)
        # The human's own shell, with the message id.
        self.fleet("mark-sent", "c-mark", "--message", "1765400000101", desk="human")
        # DECIDE's `sent N` for an approved card (#607): no message id.
        card, _ = self.approve("c-word")
        self.typed("sent %d" % card["number"], run_rc=3)  # #619: no post of the human's yet, so it asks
        self.typed("confirm sent %d" % card["number"])
        # A confirmed adapter send.
        self.approve("c-send")
        self.answer_with('{"sent":true,"mid":"1765400000103"}')
        self.send("c-send")
        # The human's answer for an unclear delivery.
        self.approve("c-unclear")
        self.answer_with("no idea", 3)
        self.send("c-unclear")
        self.assertEqual(self.row("c-unclear")["state"], "delivery-unclear")
        self.fleet("answer", "c-unclear", "sent", "--attempt", self.row("c-unclear")["approval"], desk="decide")
        # Sync's chat check (#595, #607).
        self.approve("c-posted")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (self.root / "posted-output").write_text(json.dumps(json.dumps({
            "posts": [{"mid": "1765400000105", "message_id": "1765400000105", "mine": True, "matches": True, "at": now}],
            "match": {"matched": ["1765400000105"], "count": 1}})))
        self.fleet("sync")
        for mid in ("c-mark", "c-word", "c-send", "c-unclear", "c-posted"):
            self.assertEqual(self.row(mid)["state"], "sent", mid)
        self.assertEqual(self.closes(), [["c-mark", "--message", "1765400000101"], ["c-word"],
                                         ["c-send", "--message", "1765400000103"], ["c-unclear"],
                                         ["c-posted", "--message", "1765400000105"]])
        for mid in ("c-mark", "c-word", "c-send", "c-unclear", "c-posted"):
            self.assertEqual([e["event"] for e in self.events(mid)], ["whosaid-closed"], mid)
        self.assertEqual(len(self.sent()), 2)  # c-send and c-unclear's one send each; a close never sends

    def test_a_failed_close_is_logged_and_never_retried_as_a_send(self):
        self.held({"id": "c-fail"}, {"id": "c-other"}, {"id": "c-done"})
        # whosaid refuses the message id: one close without it, then the failure is logged.
        (self.root / "close-answer.json").write_text(json.dumps(
            [{"rc": 1, "err": "whosaid drafts: message 1765400000201 is in no chat"},
             {"rc": 1, "err": "whosaid drafts: the outbox lock is held"}]))
        out = self.fleet("mark-sent", "c-fail", "--message", "1765400000201", desk="human")
        self.assertIn("WARN", out)
        self.assertIn("whosaid drafts mark-sent c-fail", out)
        self.assertEqual(self.row("c-fail")["state"], "sent")
        self.assertEqual(self.closes(), [["c-fail", "--message", "1765400000201"], ["c-fail"]])
        [failed] = self.events("c-fail")
        self.assertEqual(failed["event"], "whosaid-close-failed")
        self.assertIn("exited 1", failed["reason"])
        self.assertIn("lock is held", out)
        # Nothing tries it again: not a later sync, not a send (refused, nothing dispatched).
        self.fleet("sync")
        self.assertEqual(len(self.closes()), 2)
        self.send("c-fail", rc=1)
        self.assertEqual(self.sent(), [])
        # A draft whosaid already has as sent counts as closed.
        (self.root / "close-answer.json").write_text(json.dumps({"rc": 1, "err": "whosaid drafts: c-done is already sent"}))
        self.assertNotIn("WARN", self.fleet("mark-sent", "c-done", desk="human"))
        self.assertEqual([e["event"] for e in self.events("c-done")], ["whosaid-closed"])

    def test_only_drafts_held_in_whosaid_are_closed(self):
        # A draft added here, one whosaid itself lists sent, and a config with the close turned off: no close runs.
        self.held({"id": "c-listed"})
        self.ready("c-local", chat="Sam", thread="t-9")
        self.fleet("mark-sent", "c-local", desk="human")
        rows = json.loads((self.root / "list.json").read_text())
        rows[0].update(state="sent", sent_message={"mid": "1765400000301"})
        (self.root / "list.json").write_text(json.dumps(rows))
        self.fleet("sync")
        self.assertEqual(self.row("c-listed")["state"], "sent")
        self.assertEqual(self.closes(), [])
        self.held({"id": "c-off"}, close=False)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["close"] = False
        self.config.write_text(json.dumps(cfg))
        self.fleet("mark-sent", "c-off", desk="human")
        self.assertEqual(self.row("c-off")["state"], "sent")
        self.assertEqual(self.closes(), [])

    def test_the_close_setting_is_checked(self):
        self.held({"id": "c-bad"})
        cfg = json.loads(self.config.read_text())
        for bad in (["whosaid", "drafts", "mark-sent"], "whosaid", [], True):
            with self.subTest(bad=bad):
                cfg["adapter"]["close"] = bad
                self.config.write_text(json.dumps(cfg))
                self.assertIn("adapter.close", self.fleet("sync", rc=1))


if __name__ == "__main__":
    unittest.main()
