#!/usr/bin/env python3
"""Issue #607: the human approves a Teams draft (`send N`), then sends the same text by hand before OUTBOX sends it.
Two sanctioned paths record it, and neither ever sends it a second time:
- the human's own word, `sent N` in DECIDE, for the approved draft shown as N;
- `fleet outbox sync`, from exactly one post of the human's own in the chat with the same text, at or after the
  approval (adapter.posted), for a draft kept in this ledger and for one whose text lives in whosaid."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

# adapter.posted: logs its argv and the body it was given, prints posted-output, exits with its rc.
POSTED = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
body = Path(args[args.index("--body-file") + 1]).read_text()
with (root / "posted-calls").open("a") as f:
    f.write(json.dumps({"argv": args, "body": body}) + "\n")
answer = json.loads((root / "posted-output").read_text())
print(answer["print"], end="")
sys.exit(answer["rc"])
'''

NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # noqa: E731


class HandSentAfterApproval(LivingBase):
    def with_posted(self):
        (self.root / "posted.py").write_text(POSTED)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["posted"] = [sys.executable, str(self.root / "posted.py"), "--thread", "{thread}",
                                    "--since", "{since}", "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))
        self.posts()

    def posts(self, *posts, count=None, rc=None):
        """What whosaid drafts posted answers: each post is (mid, mine, matches, at)."""
        rows = [{"mid": mid, "message_id": mid, "mine": mine, "matches": matches, "at": at or NOW(), "text": "x"}
                for mid, mine, matches, at in posts]
        matched = [p["mid"] for p in rows if p["matches"]]
        count = len(matched) if count is None else count
        answer = {"posts": rows, "match": {"matched": matched, "count": count, "near": []}, "exit": 0}
        rc = (0 if count == 1 else 1 if count == 0 else 3) if rc is None else rc
        (self.root / "posted-output").write_text(json.dumps({"rc": rc, "print": json.dumps(answer)}))

    def calls(self):
        return [json.loads(x) for x in self.lines("posted-calls")]

    def status(self, mid):
        return next(d for d in json.loads(self.fleet("status", "--json"))["drafts"] if d["id"] == mid)

    def approved_at(self, mid):
        rows = [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]
        return [r for r in rows if r["id"] == mid][-1]["at"]

    def no_second_send(self, mid):
        out = self.send(mid, rc=1)
        self.assertEqual(self.sent(), [], out)
        self.assertEqual(self.row(mid)["state"], "sent")

    # ---- the human's word ------------------------------------------------------------------------------------

    def test_sent_number_records_an_approved_draft_the_human_sent_by_hand(self):
        self.ready("hand-1")
        card, _ = self.approve("hand-1")
        self.assertEqual(self.status("hand-1")["state"], "approved")
        before = self.ledger()
        # Controls: the bare word names no card, "not sent" records nothing, another number matches nothing.
        self.assertIsNone(self.typed("sent").get("run"))
        self.typed("sent %d" % (card["number"] + 7), rc=1)
        route = self.typed("not sent %d" % card["number"])
        self.assertIsNone(route["run"])
        self.assertEqual(self.ledger(), before)
        # Issue #619: `sent N` alone records nothing; with no post of the human's to match, the kit asks first.
        route = self.typed("sent %d" % card["number"], run_rc=3)
        self.assertEqual(route["run"], ["fleet", "outbox", "mark-sent", "hand-1", "--version", card["version"]])
        self.assertEqual(self.status("hand-1")["state"], "approved")
        route = self.typed("confirm sent %d" % card["number"])
        self.assertEqual(route["run"][-1], "--confirmed")
        row = self.row("hand-1")
        self.assertEqual((row["state"], row["sentBy"], row["sentProof"]), ("sent", "decide", "confirmed"))
        self.no_second_send("hand-1")

    def test_outbox_still_cannot_record_a_send(self):
        self.ready("hand-2")
        card, _ = self.approve("hand-2")
        out = self.fleet("mark-sent", "hand-2", "--version", card["version"], desk="outbox", rc=1)
        self.assertIn("only DECIDE", out)
        self.assertEqual(self.status("hand-2")["state"], "approved")

    def test_sent_number_does_not_close_a_draft_whose_send_is_under_way(self):
        # Control: once the send spent the approval the draft is no longer approved. Its delivery is unclear, and
        # `sent N` answers that only from the unclear card, as before.
        self.ready("hand-3")
        card, _ = self.approve("hand-3")
        self.answer_with("no idea", 3)
        self.send("hand-3")
        self.assertIn("No ", self.typed("sent %d" % card["number"], rc=1))
        self.assertEqual(self.row("hand-3")["state"], "delivery-unclear")

    # ---- the chat app's evidence -----------------------------------------------------------------------------

    def test_sync_settles_an_approved_draft_from_the_humans_own_post(self):
        self.with_posted()
        self.ready("hand-4", "Report is done.\n", thread="19:hand4@thread.v2")
        self.ready("hand-idle", "Not approved.\n", thread="19:idle@thread.v2", chat="Sam")
        self.approve("hand-4")
        since = self.approved_at("hand-4")
        cases = (
            ("a near miss", [("1765400000001", True, False, None)], {}),
            ("someone else's identical post", [("1765400000002", False, True, None)], {}),
            ("a post from before the approval", [("1765400000003", True, True, "2000-01-01T00:00:00Z")], {}),
            ("two matching posts", [("1765400000004", True, True, None), ("1765400000005", True, True, None)], {}),
        )
        for name, posts, kw in cases:
            with self.subTest(name):
                self.posts(*posts, **kw)
                before = self.ledger()
                self.fleet("sync")
                self.assertEqual(self.ledger(), before)
        self.posts(("1765400000009", True, True, None))
        self.assertIn("hand-4", self.fleet("sync"))
        row = self.row("hand-4")
        self.assertEqual((row["state"], row["sentBy"], row["messageId"]), ("sent", "sync", "1765400000009"))
        calls = self.calls()
        self.assertEqual({c["argv"][1] for c in calls}, {"19:hand4@thread.v2"})  # the draft never approved: not looked at
        self.assertEqual(calls[-1]["argv"][3], since)
        self.assertEqual(calls[-1]["body"], "Report is done.\n")
        self.assertNotIn("Report is done", (self.odir / "log.jsonl").read_text())
        self.no_second_send("hand-4")

    def test_sync_leaves_a_draft_whose_send_is_under_way(self):
        self.with_posted()
        self.ready("hand-5", thread="19:hand5@thread.v2")
        self.approve("hand-5")
        (self.root / "hold").touch()
        p = self.start("send", "hand-5", desk="outbox", signal="sending")
        try:
            self.posts(("1765400000011", True, True, None))
            self.fleet("sync")
            self.assertEqual(self.row("hand-5")["state"], "delivery-unclear")
            self.assertNotIn("sentBy", self.row("hand-5"))
        finally:
            (self.root / "hold").unlink()
            p.communicate(timeout=30)
        self.assertEqual(len(self.sent()), 1)

    def test_sync_settles_an_approved_whosaid_draft_from_the_humans_own_post(self):
        # A draft whose text lives in whosaid: its text is read through adapter.show for the check. whosaid itself
        # still lists it verified (a stage refused before it marked it), so only the post can settle it.
        self.whosaid({"id": "hand-w", "state": "verified", "thread_id": "19:handw@thread.v2"})
        self.with_posted()
        self.approve("hand-w")
        self.assertEqual(self.status("hand-w")["state"], "approved")
        self.posts(("1765400000012", False, True, None))
        self.fleet("sync")
        self.assertEqual(self.row("hand-w")["state"], "verified")
        self.posts(("1765400000013", True, True, None))
        self.fleet("sync")
        row = self.row("hand-w")
        self.assertEqual((row["state"], row["sentBy"], row["messageId"]), ("sent", "sync", "1765400000013"))
        self.assertEqual(self.calls()[-1]["body"], "Text of hand-w.")
        self.assertEqual(self.calls()[-1]["argv"][3], self.approved_at("hand-w"))
        # A later list that still says verified doesn't reopen it.
        self.fleet("sync")
        self.assertEqual(self.row("hand-w")["state"], "sent")
        self.no_second_send("hand-w")


if __name__ == "__main__":
    unittest.main()
