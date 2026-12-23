#!/usr/bin/env python3
"""A Teams draft to a group chat that doesn't exist yet (no thread id) can be approved and sent (#948).

The draft names its members (--member, no --thread). Before the card, the kit looks for a chat with exactly those members:
in its own ledger and through replies.teams.find. One exact match binds that thread, read like any chat; none gives a
card that says "New chat with ..." and is approvable by the human's own send N; a failed lookup or two matches can't be
approved. The send looks again, and creates the chat inside the one adapter send, whose receipt names the new thread id.

Everything runs through bin/fleet with scratch state and fakes: a fake sender that "creates" a chat by adding it to
chats.json, and a fake lookup that prints chats.json. No real chat is read, made or sent to.
usage: test_outbox_new_group_chat.py [unittest args]
"""
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402

# The fake Teams for a new chat. find: the chats in chats.json (find-fails: exit 5; find-lags: none yet). send: like the
# base adapter, plus a draft with members and no thread "creates" t-new-N in chats.json and names it in its receipt.
NEWCHAT = r'''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
verb = sys.argv[1]
chats = root / "chats.json"
if verb == "find":
    with (root / "finds").open("a") as f:
        f.write(Path(sys.argv[2]).read_text() + "\n")
    if (root / "find-fails").exists():
        sys.exit(5)
    found = [] if (root / "find-lags").exists() else json.loads(chats.read_text())
    print(json.dumps({"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "chats": found}))
if verb == "send":
    receipt = json.loads(Path(sys.argv[3]).read_text())
    with (root / "dispatches").open("a") as f:
        f.write(json.dumps({"id": sys.argv[2], "text": Path(receipt["body_file"]).read_text(),
                            "threadId": receipt.get("threadId"), "members": receipt.get("members")}) + "\n")
    raw = (root / "receipt").read_text()
    rc = int((root / "rc").read_text())
    if rc != 0:
        print(raw)
        sys.exit(rc)
    answer = json.loads(raw)
    if receipt.get("members") and not receipt.get("threadId"):
        rows = json.loads(chats.read_text())
        thread = "t-new-%d" % (len(rows) + 1)
        chats.write_text(json.dumps(rows + [{"thread": thread, "members": receipt["members"]}]))
        with (root / "created").open("a") as f:
            f.write(thread + "\n")
        if not (root / "no-thread-in-receipt").exists():
            answer["threadId"] = thread
    print(json.dumps(answer))
    sys.exit(rc)
'''


class NewGroupChat(LivingBase):
    def setUp(self):
        super().setUp()
        (self.root / "newchat.py").write_text(NEWCHAT)
        (self.root / "chats.json").write_text("[]")
        self.configure_new_chat()

    def configure_new_chat(self, find=True):
        run = [sys.executable, str(self.root / "adapter.py")]
        fake = [sys.executable, str(self.root / "newchat.py")]
        teams = {"command": run + ["read", "{thread}", "{since}"]}
        if find:
            teams["find"] = fake + ["find", "{members_file}"]
        self.configure(replies={"teams": teams, "messages": {"command": run + ["read", "{thread}", "{since}"]}},
                       send={"command": fake + ["send", "{id}", "{approval_file}"]})

    def new(self, mid, *members, rc=0, text="Kicking off the plan.\n", more=()):
        extra = [x for who in members for x in ("--member", who)] + list(more)
        out = self.add(mid, text, *extra, thread=None, chat="Ann and Bo", rc=rc)
        if rc == 0:
            self.fleet("verify", mid)
        return out

    def created(self):
        return self.lines("created")

    def put_chats(self, *rows):
        (self.root / "chats.json").write_text(json.dumps([{"thread": t, "members": list(m)} for t, m in rows]))

    def approvals(self, mid):
        path = self.odir / "approvals.jsonl"
        return [r for r in (json.loads(x) for x in path.read_text().splitlines() if x.startswith("{")) if r["id"] == mid]

    # ---- the card

    def test_card_names_the_members_and_takes_send_n(self):
        self.new("d", "ann@example.com", "bo@example.com")
        out, number = self.card("d")
        self.assertIn("New chat with ann@example.com and bo@example.com; nothing to read yet", out)
        self.assertIn("Members: ann@example.com, bo@example.com", out)
        self.assertNotIn("NOT READ", out)
        self.assertIn("To send exactly this, type send %d." % number, out)
        card = self.preview("d")
        self.assertEqual(card["members"], ["ann@example.com", "bo@example.com"])
        self.assertIsNone(card["threadId"])
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide")
        self.assertEqual(self.approvals("d")[-1]["members"], ["ann@example.com", "bo@example.com"])

    def test_return_looks_again_for_a_chat_created_during_the_snooze(self):
        members = ("ann@example.com", "bo@example.com")
        self.new("d", *members)
        self.assertIn("nothing to read yet", self.card("d")[0])
        self.fleet("snooze", "d", desk="human")
        self.put_chats(("t-new", members))
        self.says("new")
        self.edit("d", snooze=dict(self.row("d")["snooze"], until="2020-01-01T00:00:00Z"))
        self.tick()
        lines = [x for x in self.inbox("DECIDE") if "back from its snooze" in x]
        self.assertEqual(len(lines), 1)
        self.assertIn("1 new message", lines[0])
        self.assertEqual(self.sent(), [])

    def test_return_reports_an_unavailable_chat_lookup(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.fleet("snooze", "d", desk="human")
        (self.root / "find-fails").touch()
        out = self.fleet("unsnooze", "d", desk="human")
        self.assertIn("couldn't be read", out)
        self.assertNotIn("doesn't exist", out)

    def test_only_the_humans_own_send_n_approves_it(self):
        self.new("d", "ann@example.com", "bo@example.com")
        card = self.preview("d")
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % (card["number"] + 1),
                   desk="decide", rc=1)
        self.fleet("approve", "d", "--version", card["version"], "--words", "yes", desk="decide", rc=1)
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % card["number"], desk="worker",
                   rc=1)
        self.assertFalse((self.odir / "approvals.jsonl").exists() and self.approvals("d"))
        self.send("d", rc=1)
        self.assertEqual((self.created(), self.sent()), ([], []))

    def test_thread_and_members_do_not_mix(self):
        out = self.add("d", "x\n", "--member", "ann@example.com", thread="t-1", rc=1)
        self.assertIn("--member", out)
        for bad in ("", " ann@example.com", "ann@example.com\n"):
            with self.subTest(repr(bad)):
                self.add("e", "x\n", "--member", bad, thread=None, rc=1)

    # ---- the send

    def test_send_creates_the_chat_once_and_records_its_thread(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        out = self.send("d")
        self.assertIn("OK sent d", out)
        self.assertEqual(self.created(), ["t-new-1"])
        sent = self.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]["threadId"], sent[0]["members"]), (None, ["ann@example.com", "bo@example.com"]))
        row = self.row("d")
        self.assertEqual((row["state"], row["threadId"], row["createdChat"]), ("sent", "t-new-1", "t-new-1"))
        self.send("d", rc=1)  # nothing sends twice
        self.assertEqual(self.created(), ["t-new-1"])

    def test_a_second_draft_to_the_same_members_goes_to_that_chat(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        self.send("d")
        for lag in (False, True):  # find-lags: the lookup doesn't know the chat yet, the ledger does
            with self.subTest(lookup_lags=lag):
                mid = "e%d" % lag
                (self.root / "find-lags").unlink(missing_ok=True)
                if lag:
                    (self.root / "find-lags").touch()
                self.new(mid, "bo@example.com", "ann@example.com")
                out, _ = self.card(mid)
                self.assertNotIn("New chat", out)
                self.assertIn("Thread: t-new-1", out)
                self.assertIn("Chat read at", out)
                self.approve(mid)
                self.send(mid)
                self.assertEqual(self.created(), ["t-new-1"])
                self.assertEqual(self.sent()[-1]["threadId"], "t-new-1")

    def test_an_existing_chat_with_exactly_those_members_is_used(self):
        self.put_chats(("t-old", ["BO@example.com", "ann@example.com"]))
        self.says("m-1", "earlier talk", ago=60)
        self.new("d", "ann@example.com", "bo@example.com")
        out, _ = self.card("d")
        self.assertIn("Thread: t-old", out)
        self.assertIn("Chat read at", out)
        self.approve("d")
        self.send("d")
        self.assertEqual(self.created(), [])
        self.assertEqual(self.sent()[0]["threadId"], "t-old")

    def test_a_chat_with_more_or_fewer_members_is_not_a_match(self):
        self.put_chats(("t-big", ["ann@example.com", "bo@example.com", "cy@example.com"]), ("t-one", ["ann@example.com"]))
        self.new("d", "ann@example.com", "bo@example.com")
        out, _ = self.card("d")
        self.assertIn("New chat with", out)
        self.approve("d")
        self.send("d")
        self.assertEqual(self.created(), ["t-new-3"])

    def test_a_lookup_that_fails_or_finds_two_chats_cannot_be_approved(self):
        for n, (name, setup, said) in enumerate((
                ("the lookup fails", lambda: (self.root / "find-fails").touch(), "looked for"),
                ("two chats match", lambda: self.put_chats(("t-a", ["ann@example.com", "bo@example.com"]),
                                                           ("t-b", ["bo@example.com", "ann@example.com"])), "2 chats"),
                ("no lookup is set up", lambda: self.configure_new_chat(find=False), "find"))):
            with self.subTest(name):
                mid = "d%d" % n
                setup()
                self.new(mid, "ann@example.com", "bo@example.com", more=["--separate"] if n else [])
                out = self.fleet("preview", mid, "--card", desk="decide")
                self.assertIn("NOT READ", out)
                self.assertIn(said, out)
                self.assertNotIn("type send", out)
                card = self.preview(mid)
                self.fleet("approve", mid, "--version", card["version"], "--words", "send %d" % card["number"],
                           desk="decide", rc=1)
                (self.root / "find-fails").unlink(missing_ok=True)
                self.put_chats()
                self.configure_new_chat()
        self.assertEqual((self.created(), self.sent()), ([], []))

    def test_a_chat_that_appears_before_the_send_stops_it(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        self.put_chats(("t-meanwhile", ["ann@example.com", "bo@example.com"]))
        out = self.send("d", rc=1)
        self.assertIn("a chat with exactly these members", out)
        self.assertEqual((self.created(), self.sent()), ([], []))
        last = self.approvals("d")[-1]
        self.assertEqual((last["used"], last["outcomeBy"]), (True, "new-reply"))
        out, _ = self.card("d")  # the new card reads that chat
        self.assertIn("Thread: t-meanwhile", out)

    def test_a_failed_lookup_at_the_send_stops_it(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        (self.root / "find-fails").touch()
        self.assertIn("couldn't be read again", self.send("d", rc=1))
        self.assertEqual((self.created(), self.sent()), ([], []))

    def test_an_unclear_send_never_makes_a_second_chat(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        self.answer_with("no idea", 3)
        self.send("d")
        self.assertEqual(self.row("d")["state"], "delivery-unclear")
        self.answer_with('{"sent":true,"mid":"m-2"}')
        (self.root / "find-lags").touch()  # the lookup can't see a chat the unclear send may have made
        self.new("e", "ann@example.com", "bo@example.com", more=["--separate"])  # same label: the kit asks first
        self.assertIn("this text is held for this place by draft", self.fleet("preview", "e", "--card", desk="decide", rc=1))
        self.new("f", "ann@example.com", "bo@example.com", text="Another thing.\n", more=["--separate"])  # another text isn't held
        out = self.fleet("preview", "f", "--card", desk="decide")
        self.assertIn("NOT READ", out)
        self.assertIn("unclear", out)
        self.assertEqual(self.created(), [])

    def test_a_receipt_without_the_new_thread_is_unclear(self):
        (self.root / "no-thread-in-receipt").touch()
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        self.send("d", rc=1)
        self.assertEqual(self.row("d")["state"], "delivery-unclear")
        self.assertNotIn("threadId", self.row("d"))

    def test_changed_members_need_a_new_card(self):
        self.new("d", "ann@example.com", "bo@example.com")
        self.approve("d")
        self.new("d", "ann@example.com", "bo@example.com", "cy@example.com")
        self.send("d", rc=1)
        self.assertEqual((self.created(), self.sent()), ([], []))
        out, _ = self.card("d")
        self.assertIn("New chat with ann@example.com, bo@example.com and cy@example.com", out)

    def test_members_never_reach_a_draft_with_a_thread(self):
        """Control, green before #948 too: a draft with a thread keeps its old shape and sends."""
        self.configure_new_chat(find=False)
        self.says("m-1", "hi", ago=60)
        self.ready("d")
        card = self.preview("d")
        self.assertNotIn("members", card)
        self.approve("d")
        self.send("d")
        self.assertEqual(self.sent()[0]["threadId"], "t-1")
        self.assertEqual(self.created(), [])

    def test_whosaid_without_its_stager_says_how_to_make_a_chat(self):
        self.configure(adapter={"format": "whosaid", "list": [sys.executable, "-c", "print('[]')"]},
                       replies={"teams": {"command": ["true", "{thread}"], "find": ["true", "{members_file}"]}})
        self.add("d", "x\n", "--member", "ann@example.com", thread=None)
        self.fleet("verify", "d")
        out = self.preview("d", rc=1)
        self.assertIn("whosaid makes a new chat only when OUTBOX stages the draft", out)


if __name__ == "__main__":
    unittest.main()
