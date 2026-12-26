#!/usr/bin/env python3
"""send N for a Teams channel: a new post, or a reply in one thread, with the checks a chat gets (#1047).

The card offers send N only when the installed whosaid lists that kind in `drafts targets` and the channel (or the one
thread) can be read. The team, channel, kind and root post are part of what is approved, so a change of any needs a new
card. A new message since the card stops the send. The send counts only when the result names the approved place.

A stub `whosaid` (the only one on PATH) models contract 1; no real Teams is read, staged or sent to. All names are made up.
WHOSAID_REAL_LIB=<a whosaid checkout> makes the stub also run whosaid's own read_stage_file, read_snapshot and
snapshot_approval on the kit's files, and refuse when they refuse or echo otherwise.
usage: test_outbox_channel_send.py [unittest args]
"""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402

CHANNEL = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.tacv2"
OTHER = "19:ffffffffffffffffffffffffffffffff@thread.tacv2"
OLD = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.skype"
TEAM, NAME = "Paper Kites", "Build notes"
WHERE = "%s > %s" % (TEAM, NAME)
ROOT, ROOT2 = "1700000000001", "1700000500002"

# The stub. channel.json holds the messages {id, rootId, own, hash}, ids are times in ms. Modes are files in $FIXTURE:
# targets (what `drafts targets` prints), kind (target-kind's answer), age (seconds since the cache was written), unread
# (a reason), read-says (JSON merged into the read), result-says (JSON merged into the send result), echo-short,
# echo-says (JSON merged into the approval echo), bare-result (JSON printed instead of the result), send-rc.
WHOSAID = r'''
import hashlib, json, os, sys, time
from pathlib import Path
fx = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
with (fx / "whosaid-calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
def mode(name, default=None):
    return json.loads((fx / name).read_text()) if (fx / name).exists() else default
def out(rc, **r):
    print(json.dumps(r))
    sys.exit(rc)
def opt(name):
    return args[args.index(name) + 1] if name in args else None
def iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + ".%03dZ" % (ms % 1000)
if args == ["drafts", "targets", "--json"]:
    if (fx / "no-targets").exists():
        sys.exit(2)
    print(json.dumps(mode("targets", {"contract": 1, "targets": ["chat", "channel-post", "channel-reply"],
                                      "unavailable": {}})))
    sys.exit(0)
if args[:2] == ["teams", "target-kind"]:
    kind = mode("kind", "unknown")
    out(4 if kind == "unknown" else 0, id=opt("--id"), kind=kind, **{"from": None if kind == "unknown" else "cache"})
if args[:2] == ["teams", "cache-status"]:
    out(0, written_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
if args[:2] == ["teams", "live"]:
    out(0, total=1, messages=[{"message_id": "1", "epoch_ms": int(time.time() * 1000) - 9000000, "self": False,
                               "author": "Bo Park", "text": "hi", "chat_id": opt("--chat")}])
if args[:2] == ["teams", "channel-newest"]:
    root, age = opt("--root"), mode("age", 5)
    reason = mode("unread") or ("stale" if age > int(opt("--max-age") or 900) else None)
    rows = [m for m in mode("channel.json") if root in (None, m["rootId"])]
    if reason or not rows:
        out(4, ok=False, state="unknown", reason=reason or "no_thread", error="unknown")
    rows = [dict(m, at=iso(int(m["id"]))) for m in sorted(rows, key=lambda m: -int(m["id"]))]
    now = int(time.time() * 1000) - age * 1000
    out(0, **dict({"ok": True, "state": "known", "channelId": opt("--channel"), "rootId": root, "as_of": iso(now),
                   "age_seconds": age, "total": len(rows), "newest": {k: rows[0][k] for k in ("id", "at", "rootId")},
                   "messages": rows[:50]}, **mode("read-says", {})))
if args[:2] == ["drafts", "list"]:
    print("[]")
    sys.exit(0)
if args[:1] != ["drafts"] or args[1] not in ("stage-file", "send"):
    sys.exit(2)
verb, rest = args[1], args[2:]
REAL = os.environ.get("WHOSAID_REAL_LIB")
if REAL:
    sys.path[:0] = [REAL, os.path.join(REAL, "lib")]
    from lib import drafts as real_drafts, drafts_sender as real_sender
def real_check(what):
    with (fx / "real-checks").open("a") as f:
        f.write(what + "\n")
rec = json.loads(Path(rest[0] if verb == "stage-file" else opt("--approval-file")).read_text())
place = {k: rec.get(k, "absent") for k in ("threadId", "channelTarget", "destination", "members")}
h = hashlib.sha256(Path(rec["body_file"]).read_bytes()).hexdigest()
if verb == "stage-file":
    with (fx / "staged.jsonl").open("a") as f:
        f.write(json.dumps(place) + "\n")
    if REAL:
        real_drafts.read_stage_file(rest[0])
        real_check("stage-file")
    if rec["bodyHash"] != h or place["threadId"] is not None:
        out(1, staged=False, exit=1, error="refused")
    (fx / "box").write_text(h)
    out(0, id=rec["id"], to=rec["destination"], thread_id=rec["channelTarget"]["channelId"], bodyHash=h, staged=True,
        channelTarget=rec["channelTarget"], exit=0, result="staged", surface="browser", target=opt("--tab"))
target = rec["channelTarget"]
if "--dry-run" in rest:
    out(0, ok=True, result="dry-run", sent=False, id=rest[0], chat=rec["destination"], thread_id=target["channelId"],
        hash=h, target=opt("--tab") or "A" * 32)
if not (fx / "box").exists() or (fx / "box").read_text() != h or rec["hash"] != h:
    out(1, ok=False, sent=False, exit=1, error="the box is not the staged draft")
with (fx / "presses").open("a") as f:
    f.write(json.dumps(place) + "\n")
echo = {k: rec[k] for k in ("id", "hash", "by", "words", "decision_id")}
echo["file"] = os.path.abspath(opt("--approval-file"))
if "mentions" in rec and not (fx / "echo-short").exists():
    echo.update({k: rec[k] for k in ("threadId", "app", "destination", "bodyHash", "mentions", "channelTarget")},
                attachments=[{"name": a["name"], "hash": a["hash"]} for a in rec["attachments"]])
if REAL:
    real = real_sender.snapshot_approval(real_sender.read_snapshot(rest[0], opt("--approval-file")))
    if {k: v for k, v in real.items() if k != "session"} != echo:
        out(1, ok=False, sent=False, exit=1, error="real whosaid echoes %s, the stub %s" % (real, echo))
    real_check("send")
echo.update(mode("echo-says", {}), session=None)
if (fx / "bare-result").exists():
    out(0, **mode("bare-result"))
rc = mode("send-rc", 0)
out(rc, **dict({"id": rest[0], "chat": rec["destination"], "thread_id": target["channelId"], "channelTarget": target,
                "hash": h, "target": "T" * 32, "title": "Build notes", "approval": echo, "exit": rc, "ok": True,
                "attempt_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "result": "sent", "sent": True,
                "box_emptied": True, "message_shown": True, "mid": "1800000000009"}, **mode("result-says", {})))
'''


class ChannelSend(LivingBase):
    def setUp(self):
        super().setUp()
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "whosaid").write_text("#!%s\n%s" % (sys.executable, WHOSAID))
        (stub / "whosaid").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (stub, self.env["PATH"])
        self.mode("channel.json", [{"id": ROOT, "rootId": ROOT, "own": False, "hash": "h1"},
                                   {"id": ROOT2, "rootId": ROOT2, "own": None, "hash": "h2"}])
        self.setcfg()

    def setcfg(self, **send):
        shipped = json.loads((HERE.parent / "docs" / "outbox.example.json").read_text())
        self.configure(adapter={"format": "whosaid", "list": ["whosaid", "drafts", "list", "--all", "--json"],
                                "show": ["whosaid", "drafts", "show", "{id}", "--json"]},
                       teams={"stageTarget": "agent-tab"}, replies={"teams": shipped["replies"]["teams"]},
                       send=dict({"command": shipped["send"]["command"], "apps": ["teams"]}, **send))

    def mode(self, name, value=""):
        (self.root / name).write_text(json.dumps(value))

    def rows(self, name):
        return [json.loads(x) for x in self.lines(name)] if (self.root / name).exists() else []

    def calls(self, *verb):
        return [c for c in self.rows("whosaid-calls") if tuple(c[:len(verb)]) == verb]

    def new_message(self, root=None, own=False):
        mid = str(int(time.time() * 1000))
        self.mode("channel.json", json.loads((self.root / "channel.json").read_text())
                  + [{"id": mid, "rootId": root or mid, "own": own, "hash": "n" + mid}])

    def put(self, mid="d", reply=None, text="The build notes are up.\n", channel=CHANNEL, team=TEAM, name=NAME, rc=0,
            chat=None, extra=()):
        out = self.add(mid, text, "--channel-id", channel, "--team", team, "--channel", name,
                       *(["--reply-to", reply] if reply else ["--new-post"]), *extra, thread=None,
                       chat=chat or "%s > %s" % (team, name), rc=rc)
        if rc == 0:
            self.fleet("verify", mid)
        return out

    def target(self, reply=None):
        return {"kind": "channel-reply" if reply else "channel-post", "team": TEAM, "channel": NAME, "channelId": CHANNEL,
                **({"rootId": reply} if reply else {})}

    def assert_sent(self, reply=None):
        place = {"threadId": None, "channelTarget": self.target(reply), "destination": WHERE, "members": "absent"}
        self.assertEqual(self.rows("staged.jsonl"), [place])
        self.assertEqual(self.rows("presses"), [place])
        if self.env.get("WHOSAID_REAL_LIB"):
            self.assertEqual(self.lines("real-checks"), ["stage-file", "send"])
        row = self.row("d")
        self.assertEqual((row["state"], row["threadId"] if "threadId" in row else None), ("sent", None))

    def assert_no_press(self, said=None, *words):
        self.assertEqual(self.rows("presses"), [])
        for w in words:
            self.assertIn(w, said)

    def assert_copy(self, why, mid="d"):
        card = self.card(mid)[0]
        self.assertRegex(card, r"^Draft 1b?: copy\n")
        self.assertIn(why, card)
        self.assertNotRegex(card, r"type send \d")
        self.assertIn("copy: the human pastes it, then sent 1", self.fleet("ll"))
        version = self.preview(mid)["version"]
        said = self.fleet("approve", mid, "--version", version, "--words", "send 1", desk="decide", rc=None)
        self.assertIn("this draft isn't sent from here", said)
        self.assertFalse((self.odir / "approvals.jsonl").exists())

    # ---- the way it goes

    def test_a_new_post_is_approved_and_sent_once(self):
        self.put()
        card, _ = self.card("d")
        self.assertRegex(card, r"^Draft 1: send\n")
        for part in ("a new post in the channel, not a reply", CHANNEL, WHERE, "nothing newer in Teams' cache as of",
                     "type send 1"):
            self.assertIn(part, card)
        self.assertNotIn("Thread:", card)
        self.approve("d")
        self.send("d")
        self.assert_sent()
        self.send("d", rc=1)
        self.assertEqual(len(self.rows("presses")), 1)

    def test_a_reply_is_approved_and_sent_once(self):
        self.put(reply=ROOT)
        card, _ = self.card("d")
        self.assertRegex(card, r"^Draft 1: send\n")
        self.assertIn("a reply in the thread under the post", card)
        self.assertIn("(root %s), not a new post" % ROOT, card)
        self.approve("d")
        self.send("d")
        self.assert_sent(ROOT)
        self.assertTrue(all(c[c.index("--root") + 1] == ROOT for c in self.calls("teams", "channel-newest")))

    def test_the_card_names_an_owner_only_when_it_is_known(self):
        self.put()
        self.assertIn("author unknown", self.card("d")[0])
        self.put("r", reply=ROOT, text="Other\n")
        self.new_message(ROOT, own=True)
        self.assertIn("by the human", self.card("r")[0])

    def test_a_quiet_channel_and_a_quiet_thread_send(self):
        """A channel read has no 30 days, so a place with only old messages was never refused."""
        for root in (None, ROOT):
            with self.subTest(root=root):
                for name in ("staged.jsonl", "presses"):
                    (self.root / name).unlink(missing_ok=True)
                mid = "d%d" % bool(root)
                self.put(mid, reply=root, text="Text %s\n" % root)
                self.assertLess(int(ROOT2) / 1000, time.time() - 30 * 24 * 3600)
                self.approve(mid)
                self.send(mid)
                self.assertEqual(len(self.rows("presses")), 1)

    # ---- a new message

    def test_a_new_message_stops_a_post(self):
        for root in (None, ROOT):  # a new post, or a reply in any thread of the channel
            with self.subTest(root=root):
                self.put("d%s" % bool(root), text="Text %s\n" % root)
                self.approve("d%s" % bool(root))
                self.new_message(root)
                said = self.send("d%s" % bool(root), rc=1)
                self.assert_no_press(said, "channel")
                self.assertNotIn("the chat", said)

    def test_a_new_message_in_the_thread_stops_a_reply(self):
        self.put(reply=ROOT)
        self.approve("d")
        self.new_message(ROOT)
        self.assert_no_press(self.send("d", rc=1), "thread")
        self.assertNotEqual(self.row("d")["state"], "approved")

    def test_a_message_in_another_thread_does_not_stop_a_reply(self):
        self.put(reply=ROOT)
        self.approve("d")
        self.new_message(ROOT2)
        self.send("d")
        self.assert_sent(ROOT)

    def test_a_message_whose_owner_is_unknown_stops_it(self):
        self.put()
        self.approve("d")
        self.new_message(own=None)
        self.assert_no_press(self.send("d", rc=1))

    def test_a_channel_that_can_not_be_read_at_the_send_stops_it(self):
        self.put()
        self.approve("d")
        self.mode("unread", "no_cache")
        self.assert_no_press(self.send("d", rc=1))

    def test_a_cache_too_old_at_the_send_stops_it(self):
        self.mode("age", 100000)  # a card may show an old read, and says from when; the send never takes one
        self.put()
        self.assertIn("The send reads it again first", self.card("d")[0])
        self.approve("d")
        self.assert_no_press(self.send("d", rc=1))

    # ---- the place is part of the approval

    def test_a_changed_place_needs_a_new_card(self):
        for n, (field, value) in enumerate((("channel", OTHER), ("team", "Tin Boats"), ("name", "Release notes"),
                                            ("reply", ROOT2))):
            with self.subTest(field=field):
                mid = "d%d" % n
                was = {"reply": ROOT, "text": "Text %d\n" % n}
                self.put(mid, **was)
                self.approve(mid)
                self.put(mid, **dict(was, **{field: value}))
                self.assert_no_press(self.send(mid, rc=1))

    def test_an_edited_ledger_never_sends_elsewhere(self):
        """The add voids the approval by itself; this is the fingerprint's own check, with the row changed behind it."""
        for n, change in enumerate(({"channelId": OTHER}, {"rootId": ROOT2}, {"kind": "channel-post", "rootId": None})):
            with self.subTest(change=change):
                mid = "d%d" % n
                self.put(mid, reply=ROOT, text="Text %d\n" % n)
                self.approve(mid)
                target = {k: v for k, v in dict(self.target(ROOT), **change).items() if v is not None}
                self.edit(mid, channelTarget=target)
                self.assert_no_press(self.send(mid, rc=None))
                self.assertNotEqual(self.row(mid)["state"], "sent")

    def test_a_post_never_becomes_a_reply_or_the_other_way_round(self):
        self.put("p")
        self.assertIn("never becomes a reply", self.put("p", reply=ROOT, rc=1))
        self.put("r", reply=ROOT, text="Other\n")
        self.assertIn("never becomes a reply", self.put("r", text="Other\n", rc=1))
        self.assertEqual(self.row("p")["channelTarget"], self.target())
        self.assertEqual(self.row("r")["channelTarget"], self.target(ROOT))

    def test_a_malformed_target_in_the_ledger_is_refused(self):
        self.put(reply=ROOT)
        for bad in ({"kind": "channel-post"}, {"rootId": "x"}, {"channelId": "19:abc@thread.v2"}, {"extra": 1}):
            with self.subTest(bad=bad):
                self.edit("d", channelTarget=dict(self.target(ROOT), **bad))
                self.fleet("preview", "d", desk="decide", rc=1)

    def test_a_post_and_a_reply_are_kept_apart(self):
        self.put("p", text="One\n")
        self.put("r", text="Two\n", reply=ROOT)
        self.assertEqual([self.row(x)["state"] for x in "pr"], [self.row("p")["state"]] * 2)
        self.assertFalse(any(self.row(x).get("mergedInto") for x in "pr"))
        self.approve("p")
        self.assertIsNone(self.preview("r").get("sameChat"))

    # ---- add

    def test_add_needs_the_whole_place(self):
        base = ["--channel-id", CHANNEL, "--team", TEAM, "--channel", NAME]
        for extra, where in ((base, WHERE), (base[:4] + ["--new-post"], WHERE), (["--new-post"], WHERE),
                             (base + ["--new-post"], "Paper Kites / Build notes"),
                             (base + ["--new-post", "--thread", CHANNEL], WHERE),
                             (base + ["--new-post", "--member", "Ann Lee"], WHERE),
                             (base + ["--reply-to", "abc"], WHERE), (base + ["--reply-to", ""], WHERE),
                             (["--channel-id", CHANNEL + ";messageid=1"] + base[2:] + ["--new-post"], WHERE)):
            with self.subTest(extra=extra):
                self.add("d", "Hi\n", *extra, thread=None, chat=where, rc=1)
        self.assertFalse((self.odir / "ledger.json").exists() and "d" in self.ledger())

    def test_a_reply_to_for_a_chat_is_told_to_leave_it_out(self):
        """#1123: the refusal named only the channel options."""
        out = self.add("d", "Hi\n", "--reply-to", "abc", rc=1)
        self.assertIn("A chat needs none of these: leave --reply-to out", out)
        self.add("d", "Hi\n")

    def test_a_channel_draft_can_not_move_to_a_chat(self):
        self.put()
        self.add("d", "Hi\n", thread="19:0a1b@thread.v2", chat=WHERE, rc=1)
        self.assertEqual(self.row("d")["channelTarget"], self.target())

    # ---- copy when it can't

    def test_copy_when_whosaid_can_not_send_there(self):
        for n, says in enumerate(({"contract": 1, "targets": ["chat", "channel-reply"]}, {"contract": 2, "targets":
                                  ["chat", "channel-post"]}, {"contract": 1}, ["channel-post"], None)):
            with self.subTest(says=says):
                if says is None:
                    (self.root / "no-targets").touch()
                else:
                    self.mode("targets", says)
                self.put()
                self.assert_copy("the installed whosaid can't send a new post there")
        self.assertEqual(self.calls("teams", "channel-newest"), [])

    def test_copy_when_only_replies_are_missing(self):
        self.mode("targets", {"contract": 1, "targets": ["chat", "channel-post"]})
        self.put(reply=ROOT)
        self.assert_copy("the installed whosaid can't send a reply there")

    def test_whosaid_losing_the_kind_after_the_yes_stops_it(self):
        self.put()
        self.approve("d")
        self.mode("targets", {"contract": 1, "targets": ["chat"]})
        self.assert_no_press(self.send("d", rc=None))
        self.assertNotEqual(self.row("d")["state"], "sent")

    def test_copy_when_another_command_sends(self):
        self.setcfg(command=[sys.executable, str(self.root / "adapter.py"), "send", "{id}", "{approval_file}"])
        self.put()
        self.assert_copy("only whosaid's own drafts send can post there")

    def test_copy_when_the_channel_can_not_be_read_then_send_once_it_can(self):
        self.mode("unread", "no_channel")
        self.put()
        self.assert_copy("the channel can't be read, so a new message can't be ruled out (Teams' cache doesn't hold this "
                         "channel)")
        (self.root / "unread").unlink()
        self.assertRegex(self.card("d")[0], r"^Draft 1b?: send\n")
        self.approve("d")
        self.send("d")
        self.assert_sent()

    def test_an_answer_about_another_place_is_no_read(self):
        for says in ({"channelId": OTHER}, {"rootId": ROOT2}, {"total": 9}, {"messages": []}, {"state": "unknown"},
                     {"messages": [{"id": ROOT, "at": "2023-11-14T22:13:20.001Z", "rootId": ROOT2, "own": False,
                                    "hash": "h"}], "total": 1}):
            with self.subTest(says=says):
                self.mode("read-says", says)
                self.put(reply=ROOT)
                self.assert_copy("the thread can't be read")

    def test_an_old_id_goes_only_when_it_is_a_channel(self):
        for kind in ("unknown", "chat"):
            self.mode("kind", kind)
            self.put(channel=OLD)
            self.assert_copy("it isn't certain that its channel id is a channel's")
        self.mode("kind", "channel")
        self.assertRegex(self.card("d")[0], r"^Draft 1b?: send\n")

    def test_the_copy_way_from_card_to_sent(self):
        """The way every channel draft goes until whosaid can post there."""
        self.mode("targets", {"contract": 1, "targets": ["chat"], "unavailable": {
            "channel-post": "structure_unseen", "channel-reply": "structure_unseen"}})
        for n, reply in enumerate((None, ROOT)):
            with self.subTest(reply=reply):
                mid = "d%d" % n
                self.put(mid, reply=reply, text="Build notes %d are up.\n" % n)
                card = self.fleet("cards", desk="decide")
                self.assertIn("a reply in the thread" if reply else "a new post in the channel", card)
                self.assertNotRegex(card, r"type send \d")
                self.assertEqual({d["id"]: d["state"] for d in json.loads(self.fleet("status", "--json"))["drafts"]}[mid],
                                 "copy")
                self.assertIsNone(json.loads(self.fleet("show", mid, "--json")).get("threadId"))
                for verb in (("tick",), ("sync",), ("ll", "--json"), ("recheck", mid)):
                    self.assertNotIn("Traceback", self.fleet(*verb))
                self.assertNotIn("send %d" % (n + 1), self.fleet("tell", mid, "--line", "It is ready.", desk="outbox",
                                                                 rc=None))
                self.fleet("copy", mid, desk="decide")
                self.assertIn("Build notes %d are up." % n, "\n".join(self.lines("clipboard")))
                version = self.row(mid)["sendPreview"]["version"]
                self.assertIn("ASK sent", self.fleet("mark-sent", mid, "--version", version, desk="decide", rc=None))
                self.fleet("mark-sent", mid, "--version", version, "--confirmed", desk="decide")
                self.assertEqual(self.row(mid)["state"], "sent")
        self.assert_no_press()

    def test_the_kits_own_ledger_format_goes_by_copy(self):
        cfg = json.loads((HERE.parent / "docs" / "outbox.whosaid-ledger.example.json").read_text())
        cfg["send"]["enabled"] = cfg["switches"]["teams"] = True
        self.config.write_text(json.dumps(cfg))
        self.put()
        self.assert_copy("only whosaid's own drafts send can post there")

    def test_an_old_id_as_a_plain_thread(self):
        self.add("d", "Hi\n", thread=OLD, chat="Pat")
        self.fleet("verify", "d")
        self.mode("kind", "channel")
        self.assert_copy("doesn't say whether it is a new post or a reply")
        self.mode("kind", "unknown")
        self.assert_copy("its thread id can be a chat or a channel")
        self.mode("kind", "chat")
        self.assertRegex(self.card("d")[0], r"^Draft 1b?: send\n")

    # ---- the result

    def test_a_result_that_names_another_place_is_unclear(self):
        for n, (name, says) in enumerate((
                ("result-says", {"channelTarget": {**self.target(), "kind": "channel-reply", "rootId": ROOT}}),
                ("result-says", {"thread_id": OTHER}), ("result-says", {"channelTarget": None}),
                ("echo-says", {"channelTarget": self.target(ROOT)}), ("echo-says", {"threadId": CHANNEL}),
                ("echo-short", ""))):
            with self.subTest(name=name, says=says):
                mid = "d%d" % n
                self.put(mid, text="Text %d\n" % n)
                self.approve(mid)
                self.mode(name, says)
                self.send(mid, rc=None)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                self.assertEqual(len(self.rows("presses")), n + 1)
                (self.root / name).unlink()
                self.edit(mid, state="dropped")

    def test_a_loose_result_is_never_a_sent_channel_post(self):
        self.put()
        self.approve("d")
        self.mode("bare-result", {"sent": True, "mid": "1800000000009"})
        self.send("d", rc=None)
        self.assertEqual(self.row("d")["state"], "delivery-unclear")

    def test_two_copies_are_sent_and_never_pressed_again(self):
        self.put()
        self.approve("d")
        self.mode("send-rc", 3)
        self.mode("result-says", {
            "ok": False, "result": "unconfirmed", "sent": True, "mid": None, "retry": False, "error": "Post posted 2 copies "
            "of the message. Check the channel before taking any further action"})
        self.send("d", rc=None)
        self.assertEqual(self.row("d")["state"], "sent")
        self.assertIn("sent 2 times: delete the extra copies", self.fleet("ll", "--all"))
        self.assertIn("sent 2 times; delete the extra copies in the channel", self.fleet("status"))
        self.assertIn("It went out 2 times; delete the extra copies in the channel", self.inbox("DECIDE", "result")[-1])
        pane = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_info_views as v; "
                               "r = v.outbox_rows(); print(v.mark_of(r[0])[0]); "
                               "print('\\n'.join(v.OutboxView().detail_lines({'outbox': r}, 'd', 90)))",
                               str(HERE.parent / "lib")], env=self.env, stdout=subprocess.PIPE, text=True, timeout=60).stdout
        self.assertEqual(pane.splitlines()[0], "SENT x2")
        self.assertIn("it went out 2 times: delete the extra copies in the channel", pane)
        self.send("d", rc=None)
        self.assertEqual(len(self.rows("presses")), 1)

    def test_a_refusal_keeps_the_approval_only_when_whosaid_says_retry(self):
        """retry false can mean the text is already there, posted by hand: it is not offered again."""
        for n, (retry, again) in enumerate(((False, False), (None, False), (True, True))):
            with self.subTest(retry=retry):
                mid = "r%d" % n
                self.put(mid, text="Refusal %d.\n" % n)
                self.approve(mid)
                self.mode("send-rc", 1)
                self.mode("result-says", {"ok": False, "result": "not_sent", "sent": False, "mid": None, "error":
                                          "refused for the test", "retry": retry})
                said = self.send(mid, rc=None)
                self.assertEqual("still counts for one retry" in said, again, said)
                self.assertEqual("may already be in the channel" in said, not again, said)
                before = len(self.rows("presses"))
                self.mode("send-rc", 0)
                self.mode("result-says", {})
                self.send(mid, rc=None)
                self.assertEqual(len(self.rows("presses")) - before, 1 if again else 0)

    def test_an_unconfirmed_press_is_unclear_and_never_pressed_again(self):
        self.put()
        self.approve("d")
        self.mode("send-rc", 3)
        self.mode("result-says", {"ok": False, "result": "unconfirmed", "sent": None, "mid": None})
        self.send("d", rc=None)
        self.assertEqual(self.row("d")["state"], "delivery-unclear")
        self.send("d", rc=None)
        self.assertEqual(len(self.rows("presses")), 1)


if __name__ == "__main__":
    unittest.main()
