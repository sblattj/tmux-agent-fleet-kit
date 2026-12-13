#!/usr/bin/env python3
"""Issue #634: OUTBOX finds out by itself whether a Teams draft went out, from whosaid's `drafts arrived` (whosaid
1.68.0+, adapter.arrived), a read-only look at the chat open on the Teams page.

The failure it replays: a send ends unclear, or the human pastes a copy-only draft and sends it by hand, and OUTBOX asks
the human whether it went out (or never notices), though the chat itself can tell.

After the fix the tick reads the chat for an unclear send and a copied draft: adapter.posted first, then adapter.arrived
when posted is missing, fails or finds nothing.
- arrived exit 0, one post of the human's with the text: recorded sent with its message id, nobody is asked.
- arrived exit 1, the chat is open back to the send and the text isn't there: an unclear send is recorded not sent (it
  needs a new card and a new send); a copied draft just stays as it is.
- exit 3 (two copies, a near miss) asks the human at once; exit 4 stays "couldn't be checked" and is asked after the
  grace, as before.
- A record never sends: nothing is dispatched again, and a not sent needs a new approval.
Everything runs with a fake whosaid and scratch state."""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

# A fake whosaid for `drafts posted` and `drafts arrived`: logs its argv and body, prints <verb>-output, exits its rc.
WHOSAID = r'''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
verb, args = sys.argv[1], sys.argv[2:]
if (root / (verb + "-hangs")).exists():
    with (root / "chat-calls").open("a") as f:
        f.write(json.dumps({"verb": verb, "argv": args, "body": "", "hung": True}) + "\n")
    time.sleep(120)
body = Path(args[args.index("--body-file") + 1]).read_text()
with (root / "chat-calls").open("a") as f:
    f.write(json.dumps({"verb": verb, "argv": args, "body": body}) + "\n")
answer = json.loads((root / (verb + "-output")).read_text())
print(answer["print"], end="")
sys.exit(answer["rc"])
'''

NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # noqa: E731
FIELDS = ["--thread", "{thread}", "--since", "{since}", "--body-file", "{body_file}", "--json"]


class DetectSentViaArrived(LivingBase):
    def chat(self, posted=False, arrived=True):
        (self.root / "whosaid.py").write_text(WHOSAID)
        cfg = json.loads(self.config.read_text())
        run = [sys.executable, str(self.root / "whosaid.py")]
        for verb, on in (("posted", posted), ("arrived", arrived)):
            if on:
                cfg["adapter"][verb] = run + [verb] + FIELDS
        self.config.write_text(json.dumps(cfg))

    def says(self, verb, rc, *mids, near=(), at=None):
        """What whosaid drafts <verb> answers: the human's own posts mids, each the body; near: near misses."""
        rows = [{"mid": mid, "message_id": mid, "mine": True, "matches": True, "at": at or NOW(), "text": "x"}
                for mid in mids]
        answer = {"posts": rows, "match": {"matched": list(mids), "count": len(mids),
                                           "near": [{"message_id": x, "ratio": .9} for x in near], "unidentified": 0},
                  "exit": rc, "result": {0: "arrived", 1: "not_found", 3: "several", 4: "cannot_tell"}[rc]}
        (self.root / (verb + "-output")).write_text(json.dumps({"rc": rc, "print": json.dumps(answer)}))

    def calls(self, verb=None):
        return [c for c in map(json.loads, self.lines("chat-calls")) if verb is None or c["verb"] == verb]

    def copy_only(self):
        cfg = json.loads(self.config.read_text())
        cfg["switches"]["teams"] = False
        self.config.write_text(json.dumps(cfg))

    def events(self, mid):
        path = self.odir / "log.jsonl"
        return [r.get("event") for r in map(json.loads, path.read_text().splitlines()) if r.get("id") == mid]

    # ---- after a send attempt --------------------------------------------------------------------------------

    def test_an_unclear_send_the_chat_shows_is_recorded_sent_without_asking(self):
        self.chat()
        this = self.unclear("u1", text="Report is done.\n", thread="19:u1@thread.v2")
        self.says("arrived", 0, "1765400000101")
        self.tick()
        row = self.row("u1")
        self.assertEqual((row["state"], row.get("messageId")), ("sent", "1765400000101"))
        self.assertEqual(self.questions(), [])
        call = self.calls("arrived")[-1]
        self.assertEqual(call["argv"][1], "19:u1@thread.v2")
        self.assertEqual(call["body"], "Report is done.\n")
        self.assertNotIn("Report is done", (self.odir / "log.jsonl").read_text())
        self.assertIn(this, json.dumps([r for r in map(json.loads, (self.odir / "log.jsonl").read_text().splitlines())
                                        if r.get("event") == "sent"]))
        self.assertEqual(len(self.sent()), 1)  # the record sent nothing
        self.tick()
        self.assertEqual((self.row("u1")["state"], self.questions()), ("sent", []))

    def test_an_unclear_send_the_open_chat_lacks_is_recorded_not_sent(self):
        self.chat()
        self.unclear("u2", thread="19:u2@thread.v2")
        self.says("arrived", 1)
        self.tick()
        row = self.row("u2")
        self.assertEqual((row["state"], "sendPreview" in row, self.questions()), ("verified", False, []))
        self.assertEqual(row["notSent"][-1]["by"], "chat")
        self.assertIn("not-sent", self.events("u2"))
        told = self.inbox("DECIDE", "not sent")  # the human typed send N: DECIDE hears which way it went
        self.assertEqual(len(told), 1)
        self.assertIn("u2 ", told[0])
        self.assertIn("new card and a new send", told[0])
        # nothing goes out by itself: the same approval is spent, a send needs a new card
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        self.send("u2", rc=1)
        self.assertEqual(len(self.sent()), 1)
        self.approve("u2")
        self.send("u2")
        self.assertEqual((len(self.sent()), self.row("u2")["state"]), (2, "sent"))

    def test_a_near_miss_or_two_copies_asks_the_human_at_once(self):
        self.chat()
        for mid, (rc, mids, near) in (("u3", (1, (), ("1765400000103",))),
                                      ("u4", (3, ("1765400000104", "1765400000105"), ()))):
            with self.subTest(mid):
                self.unclear(mid, thread="19:%s@thread.v2" % mid, chat=mid)
                self.says("arrived", rc, *mids, near=near)
                self.tick()
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                asked = [q for q in self.questions() if "%s " % mid in q["question"]]
                self.assertEqual(len(asked), 1)
                self.assertIn("doesn't confirm it", asked[0]["question"])
        self.assertEqual(len(self.sent()), 2)

    def test_a_chat_that_cannot_be_told_is_asked_after_the_grace_as_before(self):
        self.chat()
        self.unclear("u5", thread="19:u5@thread.v2")
        self.says("arrived", 4)
        t = int(time.time())
        self.tick(t)
        self.tick(t + 60)  # between two looks: still the last look's "can't tell"
        self.tick(t + 600)
        self.assertEqual((self.row("u5")["state"], self.questions()), ("delivery-unclear", []))
        self.tick(t + 1801)
        self.assertEqual(len(self.questions()), 1)
        self.assertIn("couldn't be checked", self.questions()[0]["question"])
        self.assertGreaterEqual(len(self.calls("arrived")), 3)

    def test_an_unclear_send_of_a_whosaid_draft_is_read_with_whosaids_text(self):
        self.whosaid({"id": "w1", "thread_id": "19:w1@thread.v2"})
        self.chat()
        self.approve("w1")
        self.answer_with("no idea", 3)
        self.send("w1")
        self.assertEqual(self.row("w1")["state"], "delivery-unclear")
        self.says("arrived", 0, "1765400000301")
        self.tick()
        self.assertEqual(self.calls("arrived")[-1]["body"], "Text of w1.")
        self.assertEqual((self.row("w1")["state"], self.row("w1")["messageId"]), ("sent", "1765400000301"))
        self.assertEqual((len(self.sent()), self.questions()), (1, []))

    def test_a_whosaid_draft_with_mentions_is_never_not_sent_from_arrived_alone(self):
        # arrived is given no --mention, so its "not found" can't rule out the mention-led text: the human is asked.
        self.whosaid({"id": "w3", "thread_id": "19:w3@thread.v2", "mentions": ["Pat Doe"]})
        self.chat()
        self.approve("w3")
        self.answer_with("no idea", 3)
        self.send("w3")
        self.says("arrived", 1)
        self.tick()
        self.assertEqual(self.row("w3")["state"], "delivery-unclear")
        self.assertEqual(len([q for q in self.questions() if "w3 " in q["question"]]), 1)
        self.says("arrived", 0, "1765400000303")
        self.tick(int(time.time()) + 600)
        self.assertEqual((self.row("w3")["state"], self.row("w3")["messageId"]), ("sent", "1765400000303"))

    def test_a_whosaid_draft_whosaid_holds_as_sent_is_read_with_no_adapter_list(self):
        # After an unconfirmed send whosaid holds the draft as sent; a config like the whosaid-ledger example has no list.
        self.whosaid({"id": "w2", "thread_id": "19:w2@thread.v2"})
        self.approve("w2")
        self.answer_with("no idea", 3)
        self.send("w2")
        rows = json.loads((self.root / "list.json").read_text())
        (self.root / "list.json").write_text(json.dumps([dict(r, state="sent") for r in rows]))
        cfg = json.loads(self.config.read_text())
        del cfg["adapter"]["list"]
        self.config.write_text(json.dumps(cfg))
        self.chat()
        self.says("arrived", 3, "1765400000302", "1765400000312")
        self.tick()
        asked = [q for q in self.questions() if "w2 " in q["question"]]
        self.assertEqual(len(asked), 1)
        self.assertIn("doesn't confirm it", asked[0]["question"])
        self.assertEqual(self.calls("arrived")[-1]["body"], "Text of w2.")
        self.says("arrived", 0, "1765400000302")
        self.tick(int(time.time()) + 600)
        self.assertEqual((self.row("w2")["state"], self.row("w2")["messageId"]), ("sent", "1765400000302"))

    def test_a_typed_answer_wins_over_a_look_in_the_same_tick(self):
        self.chat()
        self.unclear("u9", thread="19:u9@thread.v2")
        self.says("arrived", 3, "1765400000109", "1765400000119")
        t = int(time.time())
        self.tick(t)
        asked = self.questions()[-1]
        self.decide(asked["id"], "sent")
        self.says("arrived", 1)
        self.tick(t + 600)
        self.assertEqual(self.row("u9")["state"], "sent")
        self.assertEqual(self.inbox("DECIDE", "not sent"), [])

    def test_a_hanging_chat_read_does_not_hold_the_questions_up(self):
        self.chat()
        for mid in ("h1", "h2", "h3"):
            self.unclear(mid, thread="19:%s@thread.v2" % mid, chat=mid)
        (self.root / "arrived-hangs").touch()
        start = time.monotonic()
        # The hung look is cut off at the tick's adapter timeout (2 s), which is past the look budget (1 s): no second look
        # starts. Without the tick's cut it falls to the plain adapter timeout, 60 s here, so the bound below fails it; the
        # fleet call's own 90 s timeout stops it from hanging.
        self.tick(FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT="2", FLEET_OUTBOX_LOOK_BUDGET="1", FLEET_OUTBOX_TIMEOUT="60")
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(len(self.calls("arrived")), 1)  # no new look starts once the budget is spent
        hung = self.calls("arrived")[0]["argv"][1].split(":")[1].split("@")[0]
        asked = sorted(q["question"].split("Draft ")[1].split()[0] for q in self.questions())
        self.assertEqual(asked, sorted({"h1", "h2", "h3"} - {hung}))
        self.assertEqual(len(self.sent()), 3)

    def test_posted_first_and_arrived_when_posted_finds_nothing(self):
        self.chat(posted=True)
        self.unclear("u6", thread="19:u6@thread.v2")
        self.says("posted", 0, "1765400000106")
        self.says("arrived", 0, "1765400000999")
        self.tick()
        self.assertEqual(self.row("u6")["messageId"], "1765400000106")
        self.assertEqual(self.calls("arrived"), [])  # posted settled it: the page isn't read
        self.unclear("u7", thread="19:u7@thread.v2", chat="Sam")
        self.says("posted", 1)  # the desktop cache hasn't caught up
        self.says("arrived", 0, "1765400000107")
        self.tick()
        self.assertEqual((self.row("u7")["state"], self.row("u7")["messageId"]), ("sent", "1765400000107"))
        self.assertEqual(self.questions(), [])

    def test_posted_alone_finding_nothing_records_nothing(self):
        # Control: the desktop cache can lag, so posted's "none" alone is never a not sent.
        self.chat(posted=True, arrived=False)
        self.unclear("u8", thread="19:u8@thread.v2")
        self.says("posted", 1)
        self.tick()
        self.assertEqual(self.row("u8")["state"], "delivery-unclear")

    # ---- a copy-only draft the human pasted by hand ------------------------------------------------------------

    def test_a_copied_draft_the_human_sent_by_hand_is_recorded_sent(self):
        self.copy_only()
        self.chat()
        self.ready("c1", "Can you look at it?\n", thread="19:c1@thread.v2")
        self.fleet("copy", "c1", desk="outbox")
        self.says("arrived", 1)
        before = self.ledger()
        self.tick()
        self.assertEqual(self.ledger(), before)  # not in the chat yet: a copied draft just waits
        self.says("arrived", 0, "1765400000201")
        self.tick(int(time.time()) + 600)
        row = self.row("c1")
        self.assertEqual((row["state"], row["sentBy"], row["messageId"]), ("sent", "sync", "1765400000201"))
        self.assertEqual(self.calls("arrived")[-1]["body"], "Can you look at it?\n")
        self.assertEqual((self.sent(), self.questions()), ([], []))

    def test_a_draft_that_was_never_copied_or_sent_is_not_looked_at(self):
        self.copy_only()
        self.chat()
        self.ready("c2", thread="19:c2@thread.v2")
        self.says("arrived", 0, "1765400000202")
        self.tick()
        self.assertEqual((self.row("c2")["state"], self.calls()), ("verified", []))


if __name__ == "__main__":
    unittest.main()
