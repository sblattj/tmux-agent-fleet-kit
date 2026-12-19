#!/usr/bin/env python3
"""A reply that arrives after the card was shown stops the send, uses up that approval, and nothing goes out (#890).

Everything runs through bin/fleet with scratch state, a fake chat adapter and a fake chat (chat.json).
usage: test_outbox_new_reply_stops_send.py [unittest args]
"""
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import HOUR, LivingBase  # noqa: E402


# whosaid 1.75.5 as the reply check runs it: `teams cache-status` says how fresh the cache is, `teams status` is no
# command (argparse's "invalid choice", exit 2), `teams live` prints the chat.
WHOSAID = ('echo "$2" >> "$FIXTURE/asked"\n'
           'case "$2" in live) cat "$FIXTURE/live.json";; cache-status) cat "$FIXTURE/status.json";;\n'
           '*) echo "teams_chat.py: error: argument cmd: invalid choice: \'$2\'" >&2; exit 2;; esac\n')
TEAMS_HELP = HERE / "fixtures" / "whosaid" / "teams-help-1.75.5.txt"  # the `whosaid teams ...` lines of its --help


class NewReply(LivingBase):
    def stamp(self, ago):
        """whosaid's Teams cache was written `ago` seconds ago."""
        (self.root / "status.json").write_text(json.dumps(
            {"written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))}))

    def approvals(self, mid):
        path = self.odir / "approvals.jsonl"
        return [r for r in (json.loads(x) for x in path.read_text().splitlines() if x.startswith("{")) if r["id"] == mid]

    def approved(self, mid="d", **kw):
        """A draft in a chat with one message, its card shown and approved."""
        self.says("m-1", "can you send it?", ago=60)
        self.ready(mid, **kw)
        return self.approve(mid)[0]

    def put(self, *rows):
        (self.root / "chat.json").write_text(json.dumps(list(rows)))

    def chat(self):
        return json.loads((self.root / "chat.json").read_text())

    def results(self):
        return [x for x in self.inbox("DECIDE", "result") if "not sent" in x]

    def assert_stopped(self, mid="d", sent=0, saying=None, crashed=False):
        """Nothing went out, the approval is used up, DECIDE heard it once, and running it again sends nothing either."""
        self.assertEqual(len(self.sent()), sent)
        last = self.approvals(mid)[-1]
        self.assertEqual((last["used"], last["outcome"], last["outcomeBy"]), (True, "not-sent", "new-reply"))
        if not crashed:
            self.assertEqual(self.row(mid)["state"], "verified")
            self.assertNotIn("sendPreview", self.row(mid))
        self.assertEqual(len(self.results()), 1, self.results())
        self.assertIn("new card", self.results()[0])
        if saying:
            self.assertIn(saying, self.results()[0])
        self.send(mid, rc=None)
        self.tick()
        self.assertEqual(len(self.sent()), sent)
        self.assertEqual(len(self.results()), 1, self.results())
        self.assertIn("needs a new card", self.fleet("status"))

    # ---- the rule

    def test_control_an_unchanged_chat_sends(self):
        self.approved()
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    def test_a_reply_between_the_approval_and_the_send_stops_it(self):
        self.approved()
        self.says("m-2", "wait, ask for the other one")
        self.says("m-3", "and not today")
        out = self.send("d", rc=1)
        at = time.strftime("%H:%M", time.localtime(max(time.mktime(time.strptime(
            x["at"], "%Y-%m-%dT%H:%M:%SZ")) for x in self.chat()) - time.timezone))
        self.assertIn("2 new messages in the chat since the card, the newest at %s" % at, out)
        self.assert_stopped(saying="2 new messages in the chat since the card, the newest at %s" % at)
        private = [p.read_text() for p in (self.state / "inbox" / "DECIDE.jsonl", self.odir / "approvals.jsonl",
                                           self.odir / "ledger.json", self.odir / "log.jsonl") if p.exists()]
        self.assertFalse([x for x in private if "other one" in x or "not today" in x], "the reply's text was kept")

    def test_a_reply_between_the_card_and_the_approval_stops_it_too(self):
        self.says("m-1", ago=60)
        self.ready("d")
        card = self.preview("d")
        self.says("m-2", "wait")
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide")
        self.send("d", rc=1)
        self.assert_stopped(saying="1 new message")

    def test_what_else_counts_as_new(self):
        mine = {"id": "m-2", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "own": True, "text": "mine"}
        for name, rows, said in (
                ("the human's own message", lambda c: c + [mine], "1 new message in the chat since the card (1 by the human)"),
                ("an edit", lambda c: [dict(c[0], text="can you hold it?")], "1 message edited since the card"),
                ("a reaction", lambda c: [dict(c[0], reactions=["like"])], "1 message edited since the card"),
                ("an unsend", lambda c: [], "1 message removed since the card")):
            with self.subTest(name):
                mid = "d%d" % len(said)
                self.put()
                self.approved(mid, thread=mid, chat=mid)
                self.put(*rows(self.chat()))
                self.assertIn(said, self.send(mid, rc=1))
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.approvals(mid)[-1]["outcomeBy"], "new-reply")

    def test_a_message_with_an_old_date_stops_it(self):
        """One that synced late, with more messages in the chat than a card keeps ids of."""
        z = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))  # noqa: E731
        many = [{"id": "o-%d" % i, "at": z(HOUR - i), "own": False, "text": "t"} for i in range(60)]
        late = {"id": "late", "at": z(2 * HOUR), "own": False, "text": "wait"}
        for n, (rows, said) in enumerate((
                (many + [late], "1 message with an old date turned up since the card, seen at "),
                ([dict(many[0], text="no")] + many[1:], "an older message changed since the card, seen at "))):
            with self.subTest(said):
                mid = "d%d" % n
                self.put(*many)
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.put(*rows)
                self.assertIn(said, self.send(mid, rc=1))
                self.assertEqual(self.sent(), [])
        self.put(*many)  # control: 60 messages that stay the same
        self.ready("d9", thread="d9", chat="d9")
        self.approve("d9")
        self.send("d9")
        self.assertEqual(len(self.sent()), 1)

    def test_an_edit_is_told_with_the_time_it_was_seen(self):
        self.approved()
        self.says("m-1", "no, hold it", ago=60)
        self.assertRegex(self.send("d", rc=1), r"1 message edited since the card, seen at \d\d:\d\d")
        self.assertRegex(self.results()[0], r"seen at \d\d:\d\d")

    def test_a_new_card_and_a_new_send_go_out(self):
        first = self.approved()
        self.says("m-2", "wait")
        self.send("d", rc=1)
        card = self.preview("d")
        self.assertNotEqual((card["number"], card["version"]), (first["number"], first["version"]))
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % first["number"], desk="decide",
                   rc=1)
        self.send("d", rc=1)
        self.assertEqual(self.sent(), [])
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide")
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    def test_a_card_shown_again_after_a_reply_is_another_version(self):
        first = self.approved()
        self.says("m-2", "wait")
        second = self.preview("d")
        self.assertEqual(first["number"], second["number"])  # #950: the number stays with its draft
        self.assertNotEqual(first["version"], second["version"])
        self.send("d", rc=1)  # the approval was for the first card
        self.assertEqual(self.sent(), [])

    # ---- a chat that can't be read

    def test_a_chat_that_cannot_be_read_stops_the_send(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - HOUR))
        for n, (name, says) in enumerate((
                ("the read fails", None), ("an old read", {"as_of": old}), ("no time", {"as_of": None}),
                ("another chat", {"chat": "t-other"}), ("no list", {"messages": None}),
                ("a time without its zone", {"as_of": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())}),
                ("an old read in another zone", {"as_of": time.strftime("%Y-%m-%dT%H:%M:%S+05:00", time.gmtime())}),
                ("older than the card's read", {"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100))}),
                ("no such month", {"messages": [{"id": "x", "at": "2026-13-01T00:00:00Z", "own": False}]}),
                ("a number for a time", {"as_of": 12345}), ("a list for an id", {"messages": [{"id": [], "at": old, "own": False}]}),
                ("a message without an owner", {"messages": [{"id": "x", "at": old}]}))):
            with self.subTest(name):
                mid = "d%d" % n
                for f in ("read-fails", "read-says"):
                    (self.root / f).unlink(missing_ok=True)
                self.put()
                self.approved(mid, thread=mid, chat=mid)
                if says is None:
                    (self.root / "read-fails").touch()
                else:
                    (self.root / "read-says").write_text(json.dumps(says))
                self.assertIn("couldn't be read again", self.send(mid, rc=1))
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.approvals(mid)[-1]["outcomeBy"], "new-reply")

    def test_a_card_without_a_read_cannot_be_approved(self):
        self.ready("d")
        (self.root / "read-fails").touch()
        out = self.fleet("preview", "d", "--card", desk="decide")
        self.assertIn("NOT READ", out)
        self.assertNotIn("type send", out)
        card = self.preview("d")
        self.fleet("approve", "d", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide",
                   rc=None)
        self.assertFalse((self.odir / "approvals.jsonl").exists())
        (self.root / "read-fails").unlink()
        self.approve("d")
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    def test_an_approval_from_before_the_check_does_not_send(self):
        self.approved()
        path = self.odir / "approvals.jsonl"
        path.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "replies"}) + "\n"
                                for r in self.approvals("d")))
        self.assertIn("without a read of the chat", self.send("d", rc=1))
        self.assert_stopped()

    def test_teams_without_a_reader_names_the_line_to_add(self):
        self.approved()
        cfg = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(dict(cfg, replies={})))
        self.assertIn("replies.teams", self.send("d", rc=1))
        self.assert_stopped(saying="replies.teams")

    # ---- never twice

    def test_a_crash_between_the_stop_and_the_ledger(self):
        first = self.approved()
        self.says("m-2", "wait")
        self.send("d", rc=247, CRASH="before:ledger.json", PYTHONPATH=str(self.root / "site"))
        self.assertEqual(self.approvals("d")[-1]["outcomeBy"], "new-reply")
        self.send("d", rc=1)
        self.tick()
        self.assert_stopped(crashed=True)  # the journal has the stop, and every load applies it until the next write
        self.assertNotEqual(self.preview("d")["version"], first["version"])
        self.assertNotIn("approval", self.row("d"))

    def test_a_crash_before_decide_was_told(self):
        self.approved()
        self.says("m-2", "wait")
        self.send("d", rc=247, CRASH="after:ledger.json", PYTHONPATH=str(self.root / "site"))
        self.assertEqual(self.results(), [])
        self.tick()
        self.assert_stopped(saying="1 new message")

    def test_a_crash_while_reading_sends_nothing_by_itself(self):
        self.approved()
        (self.root / "read-hold").touch()
        p = self.start("send", "d", desk="outbox", signal="reading")
        p.kill()
        p.wait(10)
        (self.root / "read-hold").unlink()
        self.says("m-2", "wait")
        self.tick()
        self.assertEqual(self.sent(), [])
        self.send("d", rc=1)
        self.assert_stopped()

    def test_two_sends_at_once_send_once(self):
        self.approved()
        (self.root / "read-hold").touch()
        one = self.start("send", "d", desk="outbox", signal="reading")
        (self.root / "reading").unlink()
        two = self.start("send", "d", desk="outbox", signal="reading")
        (self.root / "read-hold").unlink()
        codes = sorted([one.wait(60), two.wait(60)])
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(codes[0], 0)
        self.assertNotEqual(codes[1], 0)
        self.assertEqual(self.row("d")["state"], "sent")
        self.assertEqual(self.results(), [])

    def test_the_message_of_another_run_is_not_taken_for_a_reply(self):
        """The second run reads the chat after the first one sent: what it finds new is this very message."""
        self.approved()
        (self.root / "read-hold").touch()
        two = self.start("send", "d", desk="outbox", signal="reading")
        one = subprocess.Popen(self.argv("send", "d", desk="outbox"), env=dict(self.env, PAUSE=""), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT)
        self.addCleanup(lambda: one.poll() is None and one.kill())
        (self.root / "read-hold").unlink()
        codes = sorted([one.wait(60), two.wait(60)])
        one.stdout.close()
        self.says("m-2", "The report is done.", own=True)
        self.send("d", rc=1)
        self.assertEqual((len(self.sent()), codes[0]), (1, 0))
        self.assertEqual(self.row("d")["state"], "sent")
        self.assertEqual([r for r in self.approvals("d") if r.get("outcomeBy") == "new-reply"], [])

    def test_a_retry_after_nothing_was_sent_is_checked_too(self):
        cfg = json.loads(self.config.read_text())
        cfg["send"]["not_delivered_exit"] = [1]
        self.config.write_text(json.dumps(cfg))
        self.approved()
        self.answer_with(json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "error": "no"}), 1)
        self.assertIn("send it again", self.send("d", rc=1))
        tried = len(self.sent())
        self.assertEqual(tried, 1)
        self.answer_with('{"sent":true,"mid":"first-mid"}')
        self.says("m-2", "wait")
        self.send("d", rc=None)
        self.assertEqual(len(self.sent()), tried, "the retry went out after a reply")
        self.assertEqual(self.approvals("d")[-1]["outcomeBy"], "new-reply")

    def test_a_check_that_is_too_old_is_not_used(self):
        self.approved()
        code = ("import sys; sys.path.insert(0, %r); sys.argv[0] = 'fleet_outbox.py'; import fleet_outbox as o; "
                "o.replies.STALE_CHECK = -1; sys.exit(o.main(['send', 'd']))" % str(HERE.parent / "lib"))
        p = subprocess.run(self.argv(desk="outbox")[:-2] + [sys.executable, "-c", code], env=self.env, timeout=60,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
        self.assertIn("too long ago", p.stdout)
        self.assertEqual(self.sent(), [])
        self.send("d")  # the approval still counts, and the next run checks again
        self.assertEqual(len(self.sent()), 1)

    # ---- the read by itself

    def test_read_check_only_reads(self):
        self.says("m-1", "a private line", ago=60)
        self.ready("d")
        before = self.tree()
        out = self.fleet("read-check", "--thread", "t-1")
        after = self.tree()
        calls = str(self.root / "calls")
        self.assertEqual({k: v for k, v in before.items() if k != calls}, {k: v for k, v in after.items() if k != calls})
        self.assertEqual(self.lines("calls")[-1], "read")
        self.assertIn("OK the teams chat can be read: 1 message", out)
        self.assertNotIn("private", out)
        (self.root / "read-fails").touch()
        self.assertIn("FAIL", self.fleet("read-check", "--thread", "t-1", rc=1))

    def test_whosaid_format(self):
        """whosaid answers an unknown chat with an empty list and exit 0, so that is no proof of an empty chat."""
        fake = self.script("whosaid", WHOSAID)
        now = time.time()
        msg = {"chat_id": "t-1", "message_id": "1", "epoch_ms": int(now - 60) * 1000, "self": False, "author": "Pat",
               "text": "hi", "edited": False}
        say = lambda *rows: (self.root / "live.json").write_text(json.dumps({"messages": rows, "total": len(rows)}))  # noqa: E731
        stamp = lambda ago: (self.root / "status.json").write_text(json.dumps(  # noqa: E731
            {"written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))}))
        cfg = json.loads(self.config.read_text())
        cfg["send"]["command"] = ["env", "X=1", fake, "drafts", "send", "{id}", "{approval_file}"]
        cfg["replies"] = {}
        self.config.write_text(json.dumps(cfg))
        say(msg)
        stamp(5)
        out = self.fleet("read-check", "--thread", "t-1")  # not set yet: it tries the line it suggests
        self.assertIn("OK the teams chat can be read: 1 message", out)
        block = json.loads("{%s}" % out[out.index('"replies": '):].strip())
        cfg["replies"] = block["replies"]
        self.config.write_text(json.dumps(cfg))
        self.assertNotIn("suggested", self.fleet("read-check", "--thread", "t-1"))
        say()
        self.assertIn("no message of this chat", self.fleet("read-check", "--thread", "t-1", rc=1))
        say(dict(msg, chat_id="t-2"))
        self.assertIn("another chat", self.fleet("read-check", "--thread", "t-1", rc=1))
        say(msg)
        stamp(HOUR)
        self.assertIn("60 minutes old", self.fleet("read-check", "--thread", "t-1", rc=1))
        stamp(5)
        say(dict(msg, epoch_ms=1e20))
        self.assertIn("without a time", self.fleet("read-check", "--thread", "t-1", rc=1))

    def test_whosaid_total_and_order(self):
        """More messages than the read shows stop the send, and the cache's age is asked before the messages are read."""
        fake = self.script("whosaid", 'echo "$2" >> "$FIXTURE/asked"\ncat "$FIXTURE/$2.json"\n')
        now = time.time()
        rows = [{"chat_id": "t-1", "message_id": str(i), "epoch_ms": int(now - 60 - i) * 1000, "self": False,
                 "author": "Pat", "text": "hi", "edited": False} for i in range(60)]
        say = lambda total: (self.root / "live.json").write_text(json.dumps({"messages": rows, "total": total}))  # noqa: E731
        (self.root / "cache-status.json").write_text(json.dumps(
            {"written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}))
        cfg = json.loads(self.config.read_text())
        cfg["replies"] = {"teams": {"command": [fake, "teams", "live", "{thread}"], "format": "whosaid",
                                    "status": [fake, "teams", "cache-status"]}}
        self.config.write_text(json.dumps(cfg))
        say(60)
        self.ready("d")
        self.approve("d")
        say(61)
        self.assertIn("1 message with an old date turned up", self.send("d", rc=1))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.lines("asked")[:2], ["cache-status", "live"])
        self.approve("d")  # control: the same total goes out
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    # ---- fleet doctor

    def doctor(self, platform="darwin", **env):
        """check_outbox_replies() as fleet doctor runs it on `platform`: the Mac by default, whose line the docs carry.
        WHOSAID_TEAMS_CACHE comes only from `env`, never from the box running the test."""
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_outbox_replies as r; r.PLATFORM = %r; "
                "import fleet_doctor as d; print(json.dumps(d.check_outbox_replies()))" % (str(HERE.parent / "lib"), platform))
        run = {k: v for k, v in self.env.items() if k != "WHOSAID_TEAMS_CACHE"}
        return json.loads(subprocess.run([sys.executable, "-c", code], env=dict(run, **env), check=True, timeout=60,
                                         stdout=subprocess.PIPE, encoding="utf-8").stdout)

    def suggested_line(self, platform, **env):
        """The replies.teams block doctor prints for a whosaid sender with no replies.teams yet."""
        cfg = json.loads(self.config.read_text())
        cfg["replies"].pop("teams", None)
        cfg["send"]["command"] = ["whosaid", "drafts", "send", "{id}", "--approval-file", "{approval_file}"]
        self.config.write_text(json.dumps(cfg))
        (found,) = [x for x in self.doctor(platform, **env) if "teams" in x["name"]]
        return json.loads("{%s}" % found["fix"][found["fix"].index('"replies": '):])["replies"]["teams"]

    def test_doctor_line_on_linux_pins_the_web_teams_cache(self):
        """Off a Mac whosaid's default cache is the Teams desktop app's, which isn't there; Teams web keeps the same store
        in a Chrome profile's IndexedDB. The outbox runs the argv with no shell, so the line pins it through `env`."""
        home = self.root / "home"
        chrome = home / ".config" / "google-chrome" / "Default" / "IndexedDB"
        chromium = home / ".config" / "chromium" / "Default" / "IndexedDB"
        pin = lambda d: ["env", "WHOSAID_TEAMS_CACHE=%s" % d, "whosaid", "teams"]  # noqa: E731
        block = self.suggested_line("linux", HOME=str(home))  # no profile yet: stock Chrome, for the human to correct
        self.assertEqual(block["command"][:5], pin(chrome) + ["live"])
        self.assertEqual(block["status"], pin(chrome) + ["cache-status", "--json"])
        chrome.mkdir(parents=True)
        (chromium / "https_teams.microsoft.com_0.indexeddb.leveldb").mkdir(parents=True)
        block = self.suggested_line("linux", HOME=str(home))  # the profile holding a Teams store beats one without
        self.assertEqual((block["command"][:4], block["status"][:4]), (pin(chromium), pin(chromium)))
        block = self.suggested_line("linux", HOME=str(home), WHOSAID_TEAMS_CACHE="/srv/teams/IndexedDB")
        self.assertEqual((block["command"][:4], block["status"][:4]), (pin("/srv/teams/IndexedDB"),) * 2)  # set: it wins
        block = self.suggested_line("darwin", HOME=str(home))  # control: on a Mac whosaid's own default is right
        self.assertEqual(block["command"][:3], ["whosaid", "teams", "live"])
        self.assertEqual(block["status"], ["whosaid", "teams", "cache-status", "--json"])

    def test_doctor_fix_keeps_the_env_prefix(self):
        """A Linux line with the old status verb: doctor's fix keeps its `env WHOSAID_TEAMS_CACHE=...` in front, and the
        probe reaches whosaid with that cache set (#904 on Linux)."""
        fake = self.script("whosaid", 'echo "$WHOSAID_TEAMS_CACHE" >> "$FIXTURE/cache"\n' + WHOSAID)
        self.stamp(5)
        cfg = json.loads(self.config.read_text())
        cfg["send"]["command"] = [fake, "drafts", "send", "{id}", "--approval-file", "{approval_file}"]
        pre = ["env", "WHOSAID_TEAMS_CACHE=/srv/teams/IndexedDB"]
        live = pre + [fake, "teams", "live", "--chat", "{thread}", "--since", "{since}", "--limit", "200", "--json"]
        put = lambda status: self.config.write_text(json.dumps(dict(cfg, replies=dict(  # noqa: E731
            cfg["replies"], teams={"command": live, "format": "whosaid", "status": pre + [fake, "teams"] + status}))))
        put(["status", "--json"])
        (found,) = self.doctor("linux")
        self.assertIn('"status": %s' % json.dumps(pre + [fake, "teams", "cache-status", "--json"]), found["fix"])
        put(["cache-status", "--json"])  # control: the line it names is clean
        self.assertEqual(self.doctor("linux"), [])
        self.assertEqual(self.lines("cache"), ["/srv/teams/IndexedDB"] * 2)
        (self.root / "live.json").write_text(json.dumps({"total": 1, "messages": [{  # the chat read runs through env too
            "chat_id": "t-1", "message_id": "1", "epoch_ms": int(time.time() - 60) * 1000, "self": False, "text": "hi"}]}))
        self.assertIn("OK the teams chat can be read: 1 message", self.fleet("read-check", "--thread", "t-1"))
        self.assertEqual(self.lines("asked")[-2:], ["cache-status", "live"])
        self.assertEqual(self.lines("cache"), ["/srv/teams/IndexedDB"] * 4)

    def test_doctor_names_the_line_to_add(self):
        self.assertEqual(self.doctor(), [])  # control: both readers are there
        cfg = json.loads(self.config.read_text())
        cfg["replies"].pop("teams")
        cfg["send"]["command"] = ["whosaid", "drafts", "send", "{id}", "--approval-file", "{approval_file}"]
        self.config.write_text(json.dumps(cfg))
        (found,) = self.doctor()
        self.assertEqual((found["verdict"], found["finding"]), ("missing", True))
        line = found["fix"][found["fix"].index('"replies": '):]
        self.assertEqual(json.loads("{%s}" % line)["replies"]["teams"]["command"][:3], ["whosaid", "teams", "live"])
        self.assertIn("fleet outbox read-check --app teams --thread THREAD-ID", found["detail"])
        for name in ("CHANGELOG.md", "docs/outbox.example.json", "docs/outbox.whosaid-ledger.example.json"):
            self.assertIn(line, (HERE.parent / name).read_text(encoding="utf-8"), name)  # one line, the same everywhere
        self.config.write_text(json.dumps(dict(cfg, **json.loads("{%s}" % line))))
        self.script("whosaid", WHOSAID)  # doctor runs the line's status command once (#904)
        self.stamp(5)
        self.env["PATH"] = "%s%s%s" % (self.root, os.pathsep, self.env.get("PATH", ""))
        self.assertEqual([x for x in self.doctor() if "teams" in x["name"]], [])  # the line it prints is the fix

    def test_doctor_only_notes_it_where_sending_is_off(self):
        cfg = json.loads(self.config.read_text())
        cfg["replies"] = {}
        for change in ({"switches": {"teams": False, "messages": False}}, {"send": dict(cfg["send"], enabled=False)}):
            self.config.write_text(json.dumps(dict(cfg, **change)))
            rows = self.doctor()
            self.assertTrue(rows)
            self.assertEqual({(x["verdict"], x["finding"], x["fix"]) for x in rows}, {("optional", False, None)}, rows)
        self.config.unlink()
        self.assertEqual(self.doctor(), [])


    def test_doctor_asks_nothing_without_a_teams_sender(self):
        """send.apps [] (only the kit's own Messages sender) sends no Teams, so doctor asks for no replies.teams (#904)."""
        cfg = json.loads(self.config.read_text())
        cfg["replies"] = {}
        cfg["send"] = dict(cfg["send"], command=["whosaid", "drafts", "send", "{id}", "--approval-file", "{approval_file}"],
                           builtin=["messages"])
        self.config.write_text(json.dumps(dict(cfg, send=dict(cfg["send"], apps=[]))))
        self.assertEqual(self.doctor(), [])
        self.config.write_text(json.dumps(dict(cfg, send=dict(cfg["send"], apps=["teams"]))))  # control: a Teams sender
        self.assertEqual([(x["name"], x["verdict"]) for x in self.doctor()],
                         [("outbox.json reads teams chats before a send", "missing")])

    def test_doctor_runs_the_status_command_once(self):
        """A replies status command that fails (the v1.0.33 line on whosaid 1.75.5 exits 2) is a doctor finding that
        names the exit and the line to use; doctor runs it once and never reads a chat (#904)."""
        fake = self.script("whosaid", WHOSAID)
        self.stamp(5)
        cfg = json.loads(self.config.read_text())
        cfg["send"]["command"] = [fake, "drafts", "send", "{id}", "--approval-file", "{approval_file}"]
        live = [fake, "teams", "live", "--chat", "{thread}", "--since", "{since}", "--limit", "200", "--json"]
        put = lambda status: self.config.write_text(json.dumps(dict(cfg, replies=dict(  # noqa: E731
            cfg["replies"], teams={"command": live, "format": "whosaid", "status": [fake, "teams"] + status}))))
        put(["status", "--json"])
        (found,) = self.doctor()
        self.assertEqual((found["kind"], found["verdict"], found["finding"]), ("outbox-replies", "invalid", True), found)
        self.assertIn("replies.teams.status", found["name"])
        self.assertIn("exit 2", found["detail"])
        self.assertIn('"status": ["%s", "teams", "cache-status", "--json"]' % fake, found["fix"])
        self.assertEqual(self.lines("asked"), ["status"])
        put(["cache-status", "--json"])  # control: the line it names
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.lines("asked"), ["status", "cache-status"])
        (self.root / "status.json").write_text("{}")
        (found,) = self.doctor()
        self.assertIn("written_at", found["detail"])

    # ---- the suggested line against the real whosaid

    def test_suggested_line_runs_on_whosaid_1_75_5(self):
        """Both commands of the suggested replies.teams line are whosaid 1.75.5 commands, with flags they take (#904).
        The fixture is the top-level --help: `whosaid teams cache-status --help` prints `usage: whosaid teams status`, so
        a subcommand's own usage line would bless the wrong name."""
        usage = {line.split()[2]: line for line in TEAMS_HELP.read_text(encoding="utf-8").splitlines() if line.strip()}
        self.assertIn("live", usage)
        self.assertNotIn("status", usage)  # control: the name v1.0.33 used is not there
        sys.path.insert(0, str(HERE.parent / "lib"))
        import fleet_outbox_replies as replies
        block = replies.suggested({"send": {"command": ["/opt/w/whosaid", "drafts", "send", "{id}"]}})
        for key in ("command", "status"):
            argv = block[key][2:] if block[key][0] == "env" else block[key]  # off a Mac the line pins the cache first
            self.assertEqual(argv[:2], ["/opt/w/whosaid", "teams"], key)
            self.assertIn(argv[2], usage, "replies.teams.%s: whosaid 1.75.5 has no `teams %s`" % (key, argv[2]))
            for flag in (x for x in argv[3:] if x.startswith("--")):
                self.assertRegex(usage[argv[2]], r"\[%s[\] ]" % re.escape(flag), "%s %s" % (key, flag))


if __name__ == "__main__":
    unittest.main()
