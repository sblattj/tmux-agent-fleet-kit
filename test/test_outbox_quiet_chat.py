#!/usr/bin/env python3
"""A chat with nothing in the last 30 days can be approved: its newest held message is the baseline.

whosaid answers an empty list both for a quiet chat and for one it doesn't hold, so only a message proves the chat is
held. The card's first read looks again without the 30 days, once, to find the newest held message, and the card and
the send read from just before it. A stub `whosaid` that honours --chat and --since like the real one (the only one on
PATH) reads a made-up store; no real Teams is read, staged or sent to.
usage: test_outbox_quiet_chat.py [unittest args]
"""
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402

CHAT = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"
DAY = 86400

STUB = r'''#!%s
import calendar, json, os, sys, time
a, fix = sys.argv[1:], os.environ["FIXTURE"]
def has(name):
    p = os.path.join(fix, name)
    return json.load(open(p)) if os.path.exists(p) else None
if a[:2] == ["teams", "cache-status"]:
    print(json.dumps({"written_at": time.strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ", time.gmtime())}))
elif a[:2] == ["teams", "live"]:
    chat, since = a[a.index("--chat") + 1], a[a.index("--since") + 1]
    with open(os.path.join(fix, "live-reads"), "a") as f:
        f.write(since + "\n")
    n = len(open(os.path.join(fix, "live-reads")).readlines())
    plan = (has("plan.json") or {}).get(str(n), {})
    if plan.get("fail"):
        sys.exit(9)
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    store = has("live.json") + plan.get("arrive", [])
    if plan.get("arrive"):
        json.dump(store, open(os.path.join(fix, "live.json"), "w"))
    at = calendar.timegm(time.strptime(since, "%%Y-%%m-%%dT%%H:%%M:%%SZ"))
    rows = sorted((m for m in store if m["chat_id"] == chat and m["epoch_ms"] >= at * 1000), key=lambda m: m["epoch_ms"])
    print(json.dumps(plan.get("say") or {"total": len(rows), "messages": rows[-200:]}))
elif a[:2] == ["drafts", "list"]:
    print("[]")
else:
    sys.exit(1)
''' % sys.executable


def message(n, ago, text="hi"):
    return {"message_id": str(n), "epoch_ms": int(time.time() - ago) * 1000, "self": False, "author": "Alex Example",
            "text": text, "chat_id": CHAT, "edited": False}


class QuietChat(LivingBase):
    def setUp(self):
        super().setUp()
        folder = self.root / "stub"
        folder.mkdir()
        (folder / "whosaid").write_text(STUB)
        (folder / "whosaid").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (folder, self.env["PATH"])
        whosaid = {"command": ["whosaid", "teams", "live", "--chat", "{thread}", "--since", "{since}", "--limit", "200",
                               "--json"], "format": "whosaid", "status": ["whosaid", "teams", "cache-status", "--json"]}
        self.configure(replies={"teams": whosaid})
        self.store()

    def store(self, *rows):
        (self.root / "live.json").write_text(json.dumps(list(rows)))

    def held(self):
        return json.loads((self.root / "live.json").read_text())

    def plan(self, **steps):
        """What the n-th live read from now on does: r1={"fail": 1} is the next one."""
        done = len(self.lines("live-reads"))
        (self.root / "plan.json").write_text(json.dumps({str(done + int(k[1:])): v for k, v in steps.items()}))

    def reads(self):
        """The --since of every live read, as epoch seconds."""
        return [int(time.mktime(time.strptime(x, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone) for x in self.lines("live-reads")]

    def shown(self, **env):
        self.ready("d", thread=CHAT, chat="Alex Example")
        return self.fleet("preview", "d", "--card", desk="decide", **env)

    def approved(self):
        card = self.shown()
        self.assertIn("type send 1", card)
        self.approve("d")
        return card

    def assert_sends(self):
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    def assert_stops(self, *said):
        out = self.send("d", rc=1)
        self.assertIn("STOPPED d: not sent", out)
        for words in said:
            self.assertIn(words, out)
        self.assertEqual(self.sent(), [])

    def assert_refused(self, card):
        self.assertIn("Chat NOT READ", card)
        self.assertNotIn("type send", card)
        self.assertNotIn("ready:", self.fleet("ll"))
        version = self.preview("d")["version"]
        said = self.fleet("approve", "d", "--version", version, "--words", "send 1", desk="decide", rc=1)
        self.assertIn("the chat wasn't read", said)

    # ---- a quiet chat that whosaid holds

    def test_it_is_approved_and_sends(self):
        old = message(1, 40 * DAY)
        self.store(old)
        card = self.approved()
        self.assertIn("newest message %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(old["epoch_ms"] / 1000)), card)
        start = old["epoch_ms"] // 1000 - 1
        first, long, *_ = self.reads()
        self.assertAlmostEqual(first, time.time() - 30 * DAY, delta=600)
        self.assertEqual(long, 0)
        before = len(self.reads())
        self.assert_sends()
        self.assertEqual(self.reads()[before:], [start], "the send reads once, from just before that message")

    def test_showing_the_card_again_keeps_its_number(self):
        self.store(message(1, 40 * DAY))
        self.shown()
        first = self.preview("d")
        again = self.preview("d")
        self.assertEqual((first["number"], first["version"]), (again["number"], again["version"]))

    def test_older_history_loading_before_the_send_still_sends(self):
        self.store(message(100, 40 * DAY))
        self.approved()
        self.store(*[message(n, 90 * DAY - n * 60) for n in range(60)], *self.held())
        self.assert_sends()

    def test_more_old_messages_than_a_baseline_keeps(self):
        self.store(*[message(n, 90 * DAY - n * 3600) for n in range(60)])
        self.approved()
        self.assert_sends()

    def test_read_check_says_the_chat_can_be_read(self):
        self.store(message(1, 40 * DAY))
        self.assertIn("OK the teams chat can be read: 1 message",
                      self.fleet("read-check", "--app", "teams", "--thread", CHAT, desk="outbox"))

    # ---- every change still stops the send

    def test_a_new_message_stops_it(self):
        self.store(message(1, 40 * DAY))
        self.approved()
        self.store(*self.held(), message(2, 1))
        self.assert_stops("1 new message")

    def test_a_late_message_dated_after_the_newest_one_stops_it(self):
        self.store(message(1, 40 * DAY))
        self.approved()
        self.store(*self.held(), message(2, 39 * DAY))
        self.assert_stops("1 new message")

    def test_an_edit_of_the_old_message_stops_it(self):
        self.store(message(1, 40 * DAY))
        self.approved()
        self.store(dict(self.held()[0], text="no", edited=True))
        self.assert_stops("1 message edited")

    def test_removing_the_old_message_stops_it(self):
        for older in ([], [message(1, 60 * DAY)]):
            with self.subTest(older=len(older)):
                (self.root / "plan.json").unlink(missing_ok=True)
                mid = "d%d" % len(older)
                self.store(*older, message(2, 40 * DAY))
                self.ready(mid, thread=CHAT, chat="Alex Example")
                self.approve(mid)
                self.store(*older)
                out = self.send(mid, rc=1)
                self.assertIn("STOPPED %s: not sent" % mid, out)
                self.assertIn("found no message of this chat", out)
                self.assertNotIn("30 days", out)
                self.assertEqual(self.sent(), [])

    # ---- the first read

    def test_a_chat_whosaid_does_not_hold_stays_refused(self):
        card = self.shown()
        self.assert_refused(card)
        self.assertEqual(self.reads()[1], 0)

    def test_a_reply_between_the_two_first_reads_is_on_the_card(self):
        self.store(message(1, 40 * DAY))
        self.plan(r2={"arrive": [message(2, 5)]})
        card = self.approved()
        self.assertIn("newest message %s" % time.strftime("%Y-%m-%d", time.localtime(time.time() - 5)), card)
        self.assert_sends()
        self.assertAlmostEqual(self.reads()[-1], time.time() - 30 * DAY, delta=600, msg="never a later start than 30 days")

    def test_replies_between_the_two_first_reads_are_all_watched(self):
        """A start just before the newest reply would leave the ones before it unread by the send."""
        a, b = message(2, 9, "yes go ahead"), message(3, 5, "thanks")
        for name, change, said in (
                ("edited", lambda rows: [dict(x, text="no, stop", edited=True) if x == a else x for x in rows], "edited"),
                ("removed", lambda rows: [x for x in rows if x != a], "removed"),
                ("late", lambda rows: rows + [message(4, 20)], "new message")):
            with self.subTest(name):
                (self.root / "plan.json").unlink(missing_ok=True)
                self.store(message(1, 40 * DAY))
                self.plan(r2={"arrive": [a, b]})
                self.ready(name, thread=CHAT, chat="Alex Example")
                self.approve(name)
                self.store(*change(self.held()))
                out = self.send(name, rc=1)
                self.assertIn("STOPPED %s: not sent" % name, out)
                self.assertIn(said, out)
                self.assertEqual(self.sent(), [])

    def test_a_first_read_that_errors_is_not_an_empty_one(self):
        self.store(message(1, DAY))
        self.plan(r1={"fail": 1})
        card = self.shown()
        self.assertIn("the read failed with exit 9", card)
        self.assertEqual(len(self.reads()), 1, "no second read after an error")

    def test_a_first_read_that_times_out_is_not_an_empty_one(self):
        self.store(message(1, DAY))
        self.plan(r1={"sleep": 60})
        card = self.shown(FLEET_OUTBOX_TIMEOUT="3")
        self.assertIn("Chat NOT READ: the read failed", card)
        self.assertEqual(len(self.reads()), 1)

    def test_an_empty_list_that_counts_messages_is_not_an_empty_chat(self):
        self.store(message(1, 40 * DAY))
        self.plan(r1={"say": {"total": 5, "messages": []}})
        self.assertIn("Chat NOT READ", self.shown())
        self.assertEqual(len(self.reads()), 1)

    def test_a_second_read_that_errors_refuses(self):
        self.store(message(1, 40 * DAY))
        self.plan(r2={"fail": 1})
        self.assertIn("the read failed with exit 9", self.shown())

    def test_a_second_read_that_hangs_is_cut_off_and_refuses(self):
        self.store(message(1, 40 * DAY))
        self.plan(r2={"sleep": 60})
        start = time.monotonic()
        card = self.shown(FLEET_OUTBOX_TIMEOUT="3")
        self.assertIn("Chat NOT READ: the read failed", card)
        self.assertLess(time.monotonic() - start, 30)

    def test_the_send_never_reads_without_a_start_time(self):
        """An empty read before the send is a chat that can't be read, not a reason to look further back."""
        self.store(message(1, DAY))
        self.approved()
        self.store(message(1, 40 * DAY))
        before = len(self.reads())
        self.assert_stops("found no message of this chat")
        self.assertEqual(len(self.reads()), before + 1)


if __name__ == "__main__":
    unittest.main()
