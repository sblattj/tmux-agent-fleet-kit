#!/usr/bin/env python3
"""The outbox's own sender for the Messages app (issue #512).

Everything runs through a scratch copy of the kit in which the sender's one osascript path is a fake, so the code under test
doesn't have the real path at all. HOME is a scratch folder with a made-up Messages database. Names and numbers are made up.
usage: test_messages_send.py [unittest args]
"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRATCH = tempfile.TemporaryDirectory(prefix="messages kit ")  # the space is on purpose
KIT, FAKE = Path(SCRATCH.name).resolve() / "kit", Path(SCRATCH.name).resolve() / "osascript"


def copy_kit():
    KIT.mkdir()
    for part in HERE.parent.iterdir():
        if part.name in ("bin", "lib"):
            shutil.copytree(str(part), str(KIT / part.name), symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        elif part.name != ".git":
            (KIT / part.name).symlink_to(part)
    path = KIT / "lib" / "fleet_messages_send.py"
    code, real = path.read_text(encoding="utf-8"), '"/usr/bin/osascript"'
    if code.count("osascript\"") != 1 or "OSASCRIPT = " + real not in code:
        sys.exit("the sender must name osascript exactly once, or these tests could start the real one")
    path.write_text(code.replace(real, repr(str(FAKE))), encoding="utf-8")


copy_kit()
sys.path[:0] = [str(HERE), str(KIT / "lib")]
import fleet_messages_send as sender  # noqa: E402
import outbox_living_base as living  # noqa: E402
living.FLEET = str(KIT / "bin" / "fleet")
from no_host_tick import no_host_tick  # noqa: E402

PERSON, GROUP, HANDLE = "iMessage;-;+15555550100", "iMessage;+;chat5550101", "+15555550100"
SMS = "SMS;-;" + HANDLE
NEW = "+15555550123"  # a number with no chat yet (#1228)
FIRST = "first;-;" + NEW
TRICKY = 'Say "hi" \\ it\'s $HOME `x`\n\nline two \U0001F44D\U0001F3FD é\n'

# The fake app. mode.json steers it; finds and presses are logged, with argv and environment-free copies of what it was given.
OSASCRIPT = r'''
import json, os, signal, sqlite3, subprocess, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
mode = json.loads((root / "mode.json").read_text())
script = sys.stdin.buffer.read().decode("utf-8")
pressing = "send messageText to " in script
checking = not pressing and "participant " in script
with (root / "argv").open("a") as f:
    f.write(json.dumps(sys.argv) + "\n")
def die(when):
    if mode.get("killed") == when:
        os.kill(os.getpid(), signal.SIGKILL)
files = [Path(p).read_bytes().decode("utf-8") for p in sys.argv[2:]]
with (root / ("presses" if pressing else "checks" if checking else "finds")).open("a") as f:
    if pressing and mode.get("die") == "before":
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(1)
    f.write(json.dumps(files) + "\n")
def opened():
    return sqlite3.connect(str(Path(os.environ["HOME"]) / "Library/Messages/chat.db"))
def new_chat(db, guid):
    return db.execute("INSERT INTO chat (guid, style, chat_identifier) VALUES (?,45,?)", (guid, guid.split(";")[2])).lastrowid
if checking:
    if mode.get("check-error"):
        sys.stderr.write("execution error: private +15555550100 (%s)\n" % mode["check-error"])
        sys.exit(1)
    if mode.get("appears"):  # the other person writes first, at the last moment
        db = opened()
        new_chat(db, mode["appears"])
        db.commit()
        db.close()
    print(mode.get("check", "ready"))
    sys.exit(0)
if not pressing:
    die("find")
    if mode.get("break-database"):
        (Path(os.environ["HOME"]) / "Library/Messages/chat.db").chmod(0)
    if mode.get("find-slow"):
        time.sleep(60)
    if mode.get("find-error"):
        sys.stderr.write("execution error: private +15555550100 (%s)\n" % mode["find-error"])
        sys.exit(1)
    print("".join("1" if x in mode["chats"] else "0" for x in files[0].split("\n")))
    sys.exit(0)
text, chat = files
if chat.startswith("+") and "1st account whose service type = iMessage\n" not in script:
    sys.exit("a first message goes through the iMessage account only")
die("press")
if mode.get("late"):  # the chat and its row turn up after osascript is gone
    if os.fork():
        sys.exit(0)
    os.setsid()
    for fd in range(3, 64):
        try:
            os.close(fd)
        except OSError:
            pass
    null = os.open(os.devnull, os.O_RDWR)
    for fd in range(3):
        os.dup2(null, fd)
    time.sleep(mode["late"])
if chat.startswith("+"):  # a press to a number: Messages makes the chat
    db = opened()
    made = [mode.get("makes", "any;-;" + chat)] if isinstance(mode.get("makes", ""), str) else mode["makes"]
    for guid in made:
        new_chat(db, guid)
    db.commit()
    db.close()
    mode.setdefault("lands-in", made[0] if made else None)
if mode.get("rows", 1):
    db = opened()
    where = db.execute("SELECT ROWID FROM chat WHERE guid = ?", (mode.get("lands-in", chat),)).fetchone()[0]
    body = mode.get("text", text)
    raw = body.encode("utf-8")
    size = bytes([len(raw)]) if len(raw) < 128 else b"\x81" + len(raw).to_bytes(2, "little")
    blob = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85" \
        b"\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + size + raw + b"\x86\x84\x02iI\x01"
    before = db.execute("SELECT COUNT(*) FROM message WHERE guid LIKE 'AAAA0000-NEW-%'").fetchone()[0]
    for n in range(mode.get("rows", 1)):
        row = db.execute("INSERT INTO message (guid, text, attributedBody, is_from_me, is_sent, error, date, service) VALUES (?,?,?,?,?,?,?,?)",
                         ("AAAA0000-NEW-%d" % (before + n), None if mode.get("blob") else body, blob if mode.get("blob") else None,
                          mode.get("from-me", 1), mode.get("is-sent", 1), mode.get("error", 0),
                          int((time.time() - 978307200 - mode.get("age", 0)) * 10 ** 9), mode.get("service", "iMessage"))).lastrowid
        db.execute("INSERT INTO chat_message_join VALUES (?, ?)", (where, row))
        if mode.get("joined-twice"):
            db.execute("INSERT INTO chat_message_join SELECT ROWID, ? FROM chat WHERE guid = ?", (row, mode["joined-twice"]))
    db.commit()
    db.close()
die("after the row")
outbox = subprocess.run(["ps", "-o", "ppid=", "-p", str(os.getppid())], stdout=subprocess.PIPE).stdout
(root / "pids").write_text(json.dumps([int(outbox), os.getppid(), os.getpid()]))
(root / "pressed").touch()
while (root / "hold").exists():
    time.sleep(.02)
if mode.get("die") == "after":
    os.kill(os.getppid(), signal.SIGKILL)
if mode.get("press-error"):
    sys.stderr.write("execution error: private +15555550100 (-1700)\n")
    sys.exit(1)
'''

# KILL_AT=spawn kills the outbox right before it starts the sender. PLATFORM pretends to be another system.
SITE = r'''
import os, signal, subprocess, sys
if os.environ.get("PLATFORM"):
    sys.platform = os.environ["PLATFORM"]
if os.environ.get("KILL_AT") == "spawn":
    start = subprocess.Popen.__init__
    def started(self, argv, *a, **k):
        if any("fleet_messages_send" in str(x) for x in argv):
            os.kill(os.getpid(), signal.SIGKILL)
        start(self, argv, *a, **k)
    subprocess.Popen.__init__ = started
if os.environ.get("NEW_CONFIG"):  # the settings change right after the outbox read them, before it has the draft's text
    import pathlib
    read = pathlib.Path.read_bytes
    def read_bytes(self):
        if self.name == "m1.md" and os.path.exists(os.environ["NEW_CONFIG"]):
            os.replace(os.environ["NEW_CONFIG"], os.environ["FLEET_OUTBOX_CONFIG"])
        return read(self)
    pathlib.Path.read_bytes = read_bytes
if os.environ.get("FIXTURE"):  # note each time the kit opens the Messages database; FAIL_CHATS: so many chat lookups fail
    import sqlite3
    connect, left = sqlite3.connect, [int(os.environ.get("FAIL_CHATS", 0))]
    class Database(sqlite3.Connection):
        def execute(self, sql, *a):
            if "FROM chat WHERE" in sql and left[0]:
                left[0] -= 1
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *a)
    def opened(path, *a, **k):
        if "chat.db?mode=ro" not in str(path):
            return connect(path, *a, **k)
        with open(os.path.join(os.environ["FIXTURE"], "opens"), "a") as f:
            f.write("open\n")
        return connect(path, *a, factory=Database, **k)
    sqlite3.connect = opened
'''


class Scratch(unittest.TestCase):
    argv, fleet, ledger, row = living.LivingBase.argv, living.LivingBase.fleet, living.LivingBase.ledger, living.LivingBase.row
    preview, approve, send = living.LivingBase.preview, living.LivingBase.approve, living.LivingBase.send
    lines, sent, tick, questions = living.LivingBase.lines, living.LivingBase.sent, living.LivingBase.tick, living.LivingBase.questions
    answer_with, card = living.LivingBase.answer_with, living.LivingBase.card
    inbox = living.LivingBase.inbox

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="messages-send-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state, self.config, self.home = self.root / "state", self.root / "outbox.json", self.root / "home"
        self.odir, self.db = self.state / "outbox", self.home / "Library" / "Messages" / "chat.db"
        for d in (self.state, self.db.parent, self.root / "bin", self.root / "site", self.root / "tmux"):
            d.mkdir(parents=True)
        (self.root / "adapter.py").write_text(living.ADAPTER)
        (self.root / "site" / "sitecustomize.py").write_text(SITE)
        (self.root / "app.py").write_text(OSASCRIPT, encoding="utf-8")
        self.fake('exec %s "$FIXTURE/app.py" "$@"' % shlex.quote(sys.executable))
        guard = self.root / "bin" / "osascript"  # on PATH, where the sender must never look
        guard.write_text('#!/bin/sh\necho "$@" >> "$FIXTURE/guard"\nexit 1\n')
        guard.chmod(0o755)
        self.addCleanup(lambda root: self.assertFalse((root / "guard").exists(), "osascript was taken from PATH"), self.root)
        self.env = no_host_tick({k: v for k, v in os.environ.items() if k not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "FLEET_DECIDE", "FLEET_ROUTE", "TMUX", "TMUX_PANE")},
            str(self.root))
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.config), FLEET_OUTBOX_TIMEOUT="20",
                        FIXTURE=str(self.root), HOME=str(self.home), TMUX_TMPDIR=str(self.root / "tmux"),
                        FLEET_TMUX_SOCKET="messages-send-%d" % os.getpid(), PYTHONDONTWRITEBYTECODE="1",
                        PYTHONPATH=str(self.root / "site"), FLEET_MESSAGES_PROOF_WAIT="0",
                        PATH=str(self.root / "bin") + os.pathsep + self.env["PATH"])
        # No wait for a late row: the fake osascript commits its row before it exits, so the one check made right after
        # the press sees it. A test that wants the wait itself sets "1" (see test_a_row_that_proves_nothing_is_unclear_an_old_row).
        # The public layout of the tables, only the columns the sender reads.
        with sqlite3.connect(str(self.db)) as db:
            db.executescript(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, text TEXT, attributedBody BLOB,"
                " is_from_me INTEGER, is_sent INTEGER, error INTEGER, date INTEGER, service TEXT);"
                "CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, style INTEGER, chat_identifier TEXT);"
                "CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);")
            for guid, style in ((PERSON, 45), (GROUP, 43), ("iMessage;-;+15555550199", 45)):
                db.execute("INSERT INTO chat (guid, style, chat_identifier) VALUES (?,?,?)", (guid, style, guid.split(";")[2]))
            # An older message with the same text: never proof.
            db.execute("INSERT INTO message (guid, text, is_from_me, is_sent, error) VALUES ('OLD', 'Lunch at one?', 1, 1, 0)")
            db.execute("INSERT INTO chat_message_join VALUES (1, 1)")
        db.close()
        self.answer_with('{"sent":true,"mid":"teams-mid"}')
        (self.root / "list.json").write_text("[]")
        self.mode()
        self.configure()

    def fake(self, line, shell="/bin/sh"):
        FAKE.write_text("#!%s\n%s\n" % (shell, line))
        FAKE.chmod(0o755)

    def chats(self, *ids):
        """The chats Messages has from now on."""
        db = sqlite3.connect(str(self.db))
        db.execute("DELETE FROM chat")
        for guid in ids:
            db.execute("INSERT INTO chat (guid, style, chat_identifier) VALUES (?,?,?)",
                       (guid, 43 if ";+;" in guid else 45, guid.split(";")[2]))
        db.commit()
        db.close()
        self.mode(chats=list(ids))

    def mode(self, **kw):
        (self.root / "mode.json").write_text(json.dumps({"chats": [PERSON, GROUP, "iMessage;-;+15555550199"], **kw}))

    def configure(self, send=None, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        cfg = {"switches": {"teams": True, "messages": True}, "copy": {"command": run + ["copy", "{body_file}"]},
               "replies": {a: {"command": [sys.executable, str(HERE / "outbox_reader.py"), "{thread}"]} for a in ("teams",)},
               "send": {"enabled": True, "apps": [], "builtin": ["messages"], **(send or {})}, **top}
        self.config.write_text(json.dumps(cfg))

    def two_apps(self, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        self.configure(adapter={"list": run + ["list"]}, send={
            "apps": ["teams"], "snapshot": True, "command": run + ["send", "{id}", "{approval_file}"],
            "unconfirmed_exit": [3]}, **top)

    def ready(self, mid, text="Lunch at one?", thread=PERSON, app="messages", *extra):
        self.fleet("add", mid, "--chat", "Pat", "--app", app, "--thread", thread, *extra, "--text-file", "-", text=text)
        self.fleet("verify", mid)

    def go(self, mid="m1", rc=0, **kw):
        self.ready(mid, **kw)
        self.approve(mid)
        return self.send(mid, rc=rc)

    def arrives(self, n, text="private reply", chat=PERSON, from_me=0):
        with sqlite3.connect(str(self.db)) as db:
            where = db.execute("SELECT ROWID FROM chat WHERE guid = ?", (chat,)).fetchone()[0]
            row = db.execute("INSERT INTO message (guid, text, is_from_me, is_sent, error, date) VALUES (?,?,?,1,0,?)", (
                "REPLY-%d" % n, text, from_me, int((time.time() - 978307200) * 10 ** 9))).lastrowid
            db.execute("INSERT INTO chat_message_join VALUES (?, ?)", (where, row))
        db.close()

    def presses(self):
        return [json.loads(x) for x in self.lines("presses")]

    def state_of(self, mid="m1"):
        return self.row(mid)["state"]

    def assert_not_sent(self, out, code, mid="m1"):
        self.assertIn(sender.REASONS[code], out)
        self.assertNotIn("private", out)
        self.assertEqual((self.presses(), self.state_of(mid)), ([], "verified"))
        # the approval still counts (nothing went out), so a retry runs again; here it is refused again, or by exit 4
        # when the way changed meanwhile, and nothing is pressed
        retry = subprocess.run(self.argv("send", mid, desk="outbox"), env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertIn(retry.returncode, (1, 4), retry.stdout)
        self.assertEqual(self.presses(), [])


@unittest.skipUnless(sys.platform == "darwin", "the sender only runs on a Mac; OtherSystem covers the refusal")
class Messages(Scratch):
    # ---- sent once

    def test_a_reply_after_the_card_stops_the_press(self):
        """#890: the kit's own Messages sender, with the Mac's database as the reader."""
        for n, own in enumerate((0, 1)):  # his own message, typed on the phone, counts too
            with self.subTest(own=own):
                self.arrives(10 * n)
                self.ready("r%d" % n)
                self.approve("r%d" % n)
                self.arrives(10 * n + 1, from_me=own)
                out = self.send("r%d" % n, rc=1)
                self.assertIn("1 new message", out)
                self.assertNotIn("private", out)
                self.send("r%d" % n, rc=1)
                self.assertEqual(self.state_of("r%d" % n), "verified")
        self.assertEqual(self.presses(), [])
        with sqlite3.connect(str(self.db)) as db:  # the same number answers by SMS: another chat in the database
            sms = "SMS;-;" + PERSON.split(";")[2]
            db.execute("INSERT INTO chat (guid, style, chat_identifier) VALUES (?,45,?)", (sms, PERSON.split(";")[2]))
        db.close()
        self.ready("sms")
        self.approve("sms")
        self.arrives(40, chat=sms)
        self.assertIn("1 new message", self.send("sms", rc=1))
        self.assertEqual(self.presses(), [])
        self.ready("other", thread=GROUP)  # control: a reply in another chat stops nothing
        self.approve("other")
        self.arrives(50)
        self.send("other")
        self.assertEqual(len(self.presses()), 1)

    def test_an_approved_draft_goes_out_once(self):
        out = self.go()
        self.assertIn("OK sent m1 (message AAAA0000-NEW-0)", out)
        self.assertEqual(self.presses(), [["Lunch at one?", PERSON]])
        self.assertEqual((self.state_of(), self.row("m1")["messageId"]), ("sent", "AAAA0000-NEW-0"))
        self.send("m1", rc=1)
        self.assertEqual(len(self.presses()), 1)
        self.assertEqual(list(self.odir.glob("send-*")), [])

    def test_the_card_and_the_typed_send(self):
        for mid, thread, kind in (("p1", PERSON, "one person"), ("p2", HANDLE, "one person"), ("m1", GROUP, "a group")):
            self.ready(mid, thread=thread)
            card, number = self.card(mid)
            self.assertEqual([x for x in card.splitlines() if x.startswith("Goes to")], ["Goes to: " + kind])
        self.ready("t1", thread="t-1", app="teams")
        self.assertNotIn("Goes to", self.card("t1")[0])
        shown = card.splitlines()[-1].split(": ")[1].split()  # DECIDE passes the card's last line on
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--send-card", *shown, "--", "send %d" % number]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, encoding="utf-8", timeout=90)
        route = json.loads(p.stdout)
        self.assertEqual((route["route"], route["id"]), ("send", "m1"))
        self.fleet("approve", route["id"], "--version", route["version"], "--words", route["words"], desk="decide")
        self.assertEqual(self.lines("argv"), [])  # the approval alone sends nothing
        self.send("m1")
        self.assertEqual(self.presses(), [["Lunch at one?", GROUP]])

    def test_nothing_goes_out_without_the_approval_of_the_shown_version(self):
        self.ready("m1")
        self.send("m1", rc=1)
        self.preview("m1")
        self.send("m1", rc=1)
        self.approve("m1")
        self.ready("m1", text="Lunch at two?")
        self.send("m1", rc=1)
        self.assertEqual((self.lines("argv"), self.state_of()), ([], "verified"))
        self.approve("m1")
        self.send("m1")
        self.assertEqual(self.presses(), [["Lunch at two?", PERSON]])

    def test_tricky_text_goes_out_exactly_and_nothing_private_is_in_argv_or_output(self):
        for blob in (False, True):
            self.mode(blob=blob)
            mid = "m%d" % blob
            out = self.go(mid, text=TRICKY)
            self.assertEqual(self.presses()[-1], [TRICKY.rstrip(), PERSON])  # never a final blank line (#870)
            self.assertEqual(self.state_of(mid), "sent")
            self.assertNotIn("555555", out)
        log = self.fleet("log", "--json")
        self.assertIn("send-start", log)
        for private in ("5555550100", "line two"):
            self.assertNotIn(private, "\n".join(self.lines("argv")))
            self.assertNotIn(private, log)

    def test_a_lone_surrogate_is_never_sent(self):
        path = self.root / "bad.txt"
        path.write_bytes(b"hi \xed\xa0\xbd there")
        add = ("add", "m1", "--chat", "Pat", "--app", "messages", "--thread", PERSON, "--text-file", str(path))
        self.assertIn("isn't UTF-8; nothing was written", self.fleet(*add, rc=1))
        self.send("m1", rc=1)
        self.assertEqual(self.lines("argv"), [])
        path.write_bytes("hi \U0001F44D there".encode("utf-8"))
        self.fleet(*add)  # the control: a whole emoji is fine

    def test_a_control_character_is_refused_before_the_press(self):
        self.assert_not_sent(self.go(text="hi \x07 there", rc=1), "text")

    # ---- the recipient

    def test_a_group_and_a_person_are_told_apart(self):
        self.ready("m1", thread=GROUP)
        self.assertIn("to a group", self.preview("m1")["delivery"]["reason"])
        self.ready("m2")
        self.assertIn("to one person", self.preview("m2")["delivery"]["reason"])
        self.approve("m1")
        self.send("m1")
        self.assertEqual(self.presses(), [["Lunch at one?", GROUP]])

    def test_a_handle_needs_exactly_one_chat(self):
        self.go("m1", thread=HANDLE)
        self.assertEqual(self.presses(), [["Lunch at one?", PERSON]])
        self.ready("m2", thread=HANDLE)
        self.ready("m3", thread="pat@example.com")
        for mid, ids, code in (("m2", (PERSON, SMS), "several-chats"), ("m3", (GROUP,), "no-chat")):
            self.chats(*ids)
            self.assertEqual(self.preview(mid)["delivery"], {"way": "copy", "reason": sender.REASONS[code]})
        self.assertEqual(len(self.presses()), 1)

    def test_a_handle_that_means_another_chat_than_on_the_card_is_refused(self):
        self.ready("m1", thread=HANDLE)
        card, _ = self.approve("m1")
        self.assertEqual(card["chatId"], PERSON)
        self.chats(SMS)
        self.assertIn("show a fresh preview", self.send("m1", rc=1))
        self.assertEqual((self.lines("argv"), self.state_of()), ([], "verified"))
        card = self.preview("m1")  # the same change between the card and the typed send
        self.chats(PERSON)
        self.fleet("approve", "m1", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=4)
        self.chats(SMS)
        self.approve("m1")
        self.send("m1")
        self.assertEqual(self.presses(), [["Lunch at one?", SMS]])

    def test_a_missing_chat_sends_nothing(self):
        self.mode(chats=[GROUP])
        out = self.go(rc=1)
        told = [x for x in json.dumps(self.inbox("DECIDE")).split("[outbox result") if "not sent" in x]
        self.assertEqual(len(told), 1, told)
        self.assertIn("send it again", told[0])
        self.assert_not_sent(out, "no-chat")
        self.assertIn("no chat with exactly that id", told[0])
        self.assertNotIn("5555550100", told[0])

    def test_a_name_is_no_recipient(self):
        for n, thread in enumerate(("Pat Example", "iMessage;-;Pat", "iMessage;+;+15555550100", "chat5550101", PERSON + ";x")):
            mid = "m%d" % n
            self.ready(mid, thread=thread)
            card = self.preview(mid)
            self.assertEqual(card["delivery"]["way"], "copy", thread)
            self.fleet("approve", mid, "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=1)
        self.assertEqual(self.lines("argv"), [])

    def test_an_attachment_is_refused_before_the_approval(self):
        page = self.root / "page.txt"
        page.write_text("made up")
        self.ready("m1", "See the page", PERSON, "messages", "--attach", str(page))
        card = self.preview("m1")
        self.assertEqual((card["delivery"]["way"], card["attachments"]), ("copy", ["page.txt"]))
        self.assertIn("attachments", card["delivery"]["reason"])
        self.fleet("approve", "m1", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=1)
        self.fleet("copy", "m1")
        self.assertEqual(self.lines("argv"), [])

    # ---- switches and two apps

    def test_off_by_default_and_off_starts_no_process(self):
        self.ready("m1")
        for n, (send, switch) in enumerate((({}, False), ({}, "true"), ({"enabled": False}, True), ({"builtin": []}, True))):
            self.configure(send=send, switches={"messages": switch})
            if n == 3:
                self.config.write_text(json.dumps({"switches": {"messages": True}}))
            card = self.preview("m1")
            self.assertEqual(card["delivery"]["way"], "copy")
            self.card("m1")
            self.fleet("show", "m1", "--body", "--version", card["version"])
            self.fleet("status")
            self.fleet("switches")
            self.send("m1", rc=1)
            self.assertEqual(self.lines("opens"), [])  # off doesn't read the database either
        self.configure()
        self.approve("m1")
        before = self.lines("opens")
        self.assertTrue(before)  # the control
        self.configure(switches={"messages": False})
        self.assertIn("switch is off", self.send("m1", rc=4))  # turned off after the approval
        self.assertEqual((self.lines("argv"), self.lines("opens")), ([], before))
        self.configure()
        self.send("m1")
        self.assertEqual(len(self.presses()), 1)

    def test_teams_and_messages_on_one_box(self):
        self.two_apps()
        self.ready("t1", text="For Teams", thread="t-1", app="teams")
        self.ready("m1", text="For Messages")
        self.approve("t1")
        self.approve("m1")
        self.send("m1")
        self.assertEqual((self.presses(), self.sent()), ([["For Messages", PERSON]], []))
        self.send("t1")
        self.assertEqual((len(self.presses()), [x["text"] for x in self.sent()]), (1, ["For Teams"]))
        self.assertEqual((self.row("t1")["messageId"], self.row("m1")["messageId"]), ("teams-mid", "AAAA0000-NEW-0"))

    def test_a_stage_file_stager_never_holds_back_a_messages_send(self):
        # Issue #593: with adapter.stage fed by {stage_file}, send refuses a Teams draft that isn't staged; the kit's
        # own Messages sender stages nothing, so a Messages draft beside it still goes out.
        self.two_apps()
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["stage"] = [sys.executable, str(self.root / "adapter.py"), "stage", "{stage_file}"]
        self.config.write_text(json.dumps(cfg))
        self.ready("t1", text="For Teams", thread="t-1", app="teams")
        self.ready("m1", text="For Messages")
        self.approve("t1")
        self.approve("m1")
        self.assertIn("fleet outbox stage t1", self.send("t1", rc=1))
        self.assertEqual((self.presses(), self.sent(), self.state_of("t1")), ([], [], "verified"))
        self.send("m1")
        self.assertEqual((self.presses(), self.state_of("m1")), ([["For Messages", PERSON]], "sent"))

    def test_a_messages_draft_goes_out_beside_a_whosaid_adapter(self):
        run = [sys.executable, str(self.root / "adapter.py")]
        self.configure(adapter={"format": "whosaid", "list": run + ["list"], "show": run + ["show", "{id}"]}, send={
            "apps": ["teams"], "snapshot": True, "command": run + ["send", "{id}", "{approval_file}"]})
        self.ready("t1", thread="t-1", app="teams")
        self.assertEqual(self.preview("t1")["delivery"]["way"], "copy")  # a local Teams draft still can't go through whosaid
        self.go()
        self.assertEqual(self.state_of(), "sent")

    def test_turning_messages_on_keeps_a_teams_approval(self):
        self.two_apps()
        with_it = json.loads(self.config.read_text())
        without = json.loads(self.config.read_text())
        del without["send"]["builtin"]
        self.config.write_text(json.dumps(without))
        self.ready("t1", text="For Teams", thread="t-1", app="teams")
        self.approve("t1")
        self.config.write_text(json.dumps(with_it))
        self.send("t1")
        self.assertEqual(len(self.sent()), 1)

    def test_an_old_config_still_sends_messages_with_its_own_command(self):
        self.two_apps()
        cfg = json.loads(self.config.read_text())
        del cfg["send"]["builtin"]
        cfg["send"]["apps"] = ["teams", "messages"]
        cfg["replies"]["messages"] = cfg["replies"]["teams"]  # its own command sends, so its own command reads too
        self.config.write_text(json.dumps(cfg))
        for mid, thread in (("m1", "1234"), ("m2", HANDLE)):  # ids of that command; what they stand for isn't known here
            self.ready(mid, thread=thread)
            self.assertNotIn("Goes to", self.card(mid)[0])
        self.approve("m1")
        self.send("m1")
        self.assertEqual((len(self.sent()), self.lines("argv")), (1, []))

    def test_settings_that_change_while_a_send_starts_stop_it(self):
        self.two_apps()
        self.ready("m1")
        self.approve("m1")
        cfg = json.loads(self.config.read_text())
        cfg["send"].update(apps=["teams", "messages"], builtin=[])  # still a send, but with the box's own command
        (self.root / "new.json").write_text(json.dumps(cfg))
        self.assertIn("changed just now", self.send("m1", rc=1, NEW_CONFIG=str(self.root / "new.json")))
        self.assertFalse((self.root / "new.json").exists())
        self.assertEqual((self.lines("argv"), self.sent(), self.state_of()), ([], [], "verified"))

    def test_a_config_that_names_two_senders_or_another_app_is_refused(self):
        for send in ({"apps": ["messages"], "command": ["x"]}, {"builtin": ["teams"]}, {"builtin": "messages"}):
            self.configure(send=send)
            self.assertIn("send.", self.fleet("switches", rc=1))
        self.configure(send={"apps": ["teams"]})
        self.assertIn("send.command", self.fleet("switches", rc=1))  # Teams still needs its command

    # ---- unclear and proof

    def unclear(self, mid="m1", rc=0, **mode):
        self.mode(**mode)
        out = self.go(mid, rc=rc)
        self.assertEqual((self.state_of(mid), len(self.presses())), ("delivery-unclear", 1), mode)
        self.assertNotIn("private", out)
        self.send(mid, rc=1)
        self.assertEqual(len(self.presses()), 1)

    def test_no_row_is_unclear_and_is_asked_once(self):
        self.two_apps()
        (self.root / "list-fails").touch()  # the Teams check is broken, which says nothing about Messages
        self.unclear(rows=0)
        self.tick()
        self.tick()
        q, = self.questions()
        self.assertIn("the fleet can't check this chat", q["question"])
        self.assertNotIn("the chat was checked", q["question"])
        self.assertEqual(len(self.presses()), 1)

    def test_the_question_claims_no_check_that_did_not_run(self):
        self.two_apps()
        self.unclear(rows=0)
        cfg = json.loads(self.config.read_text())
        del cfg["send"]["builtin"]
        self.config.write_text(json.dumps(cfg))
        self.tick()
        q, = self.questions()
        self.assertIn("list", self.lines("calls"))  # the Teams adapter was asked, and it knows nothing about this draft
        self.assertIn("the fleet can't check this chat", q["question"])
        self.assertNotIn("the chat was checked", q["question"])

    def proves_nothing(self, mode):
        self.chats(PERSON, GROUP, OTHER, SMS)  # SMS: the same number, but not the chat that was pressed
        self.unclear(**mode)

    def test_a_row_that_proves_nothing_is_unclear_an_old_row(self):
        # The one no-proof press that keeps the real wait: the sender must wait the bound out before it gives up.
        self.env["FLEET_MESSAGES_PROOF_WAIT"] = "1"
        self.chats(PERSON, GROUP, OTHER, SMS)
        self.mode(age=3600)
        self.ready("m1")
        self.approve("m1")
        out = self.send("m1")
        # From the press (the fake touches "pressed" once its row is in) to the end of the send: the wait itself.
        waited = time.time() - (self.root / "pressed").stat().st_mtime
        self.assertGreaterEqual(waited, 1.0, "the proof wait was skipped")
        self.assertEqual((self.state_of("m1"), len(self.presses())), ("delivery-unclear", 1))
        self.assertNotIn("private", out)
        self.send("m1", rc=1)
        self.assertEqual(len(self.presses()), 1)

    def test_a_press_error_with_a_row_is_sent_and_without_one_is_unclear(self):
        self.mode(**{"press-error": True})
        self.go()
        self.assertEqual(self.state_of(), "sent")
        self.setUp()
        self.unclear(**{"press-error": True, "rows": 0})

    def test_a_killed_osascript_on_each_side_of_the_press(self):
        self.mode(killed="find")
        self.assert_not_sent(self.go(rc=1), "no-answer")
        self.setUp()
        self.unclear(killed="press")  # the press had started, so it counts as maybe sent even with no row
        self.setUp()
        self.mode(**{"killed": "after the row"})
        self.go()
        self.assertEqual((self.state_of(), len(self.presses())), ("sent", 1))  # the row is the proof

    def test_a_lookup_that_hangs_is_not_sent_and_a_press_that_hangs_is_unclear(self):
        folder = self.root / "snap"
        folder.mkdir()
        (folder / "body").write_text("hi")
        calls = []

        def hangs(script, files, timeout, lease):
            calls.append(script)
            raise subprocess.TimeoutExpired("osascript", timeout)
        for name, fake in (("osascript", hangs), ("look", lambda ids: (ids[0], 1)), ("proof_wait", lambda: 0),
                           ("query", lambda *a: None)):  # never the real database in this process
            self.addCleanup(setattr, sender, name, getattr(sender, name))
            setattr(sender, name, fake)
        with self.assertRaisesRegex(sender.NotSent, "no-answer"):
            sender.find_chat(str(folder), PERSON, 0)
        self.assertEqual(sender.press(str(folder), PERSON, "hi", 0), sender.UNCLEAR)
        self.assertEqual(calls, [sender.FIND_SCRIPT, sender.PRESS_SCRIPT])

    def break_database(self, how):
        if how == "locked out":
            self.db.chmod(0)
        elif how == "missing":
            self.db.unlink()
        elif how == "garbage":
            self.db.write_bytes(b"not a database " * 100)
        else:
            db = sqlite3.connect(str(self.db))
            db.execute("DROP TABLE chat_message_join")
            db.commit()
            db.close()

    def refuses_an_unreadable_database(self, how):
        self.ready("m1")
        self.approve("m1")
        self.break_database(how)
        out = self.send("m1", rc=4)
        self.assertIn("Full Disk Access", out)
        self.assertEqual((self.lines("argv"), self.state_of()), ([], "verified"))
        self.assertEqual(self.preview("m1")["delivery"], {"way": "copy", "reason": sender.REASONS["no-database"]})
        self.fleet("copy", "m1")
        self.assertEqual((self.root / "clipboard").read_text(), "Lunch at one?")

    def test_a_failed_chat_lookup_is_a_copy_and_uses_up_no_approval(self):
        self.ready("m1", thread=HANDLE)
        out = self.fleet("preview", "m1", "--card", desk="decide", FAIL_CHATS="1")  # the same lookup would work a moment later
        self.assertIn("Draft 1: copy", out)
        self.assertIn("can't read the Messages database", out)
        self.approve("m1")
        self.assertIn("can't read the Messages database", self.send("m1", rc=4, FAIL_CHATS="1"))
        self.chats(GROUP)  # now it would be a first message, which the card didn't say (#1228)
        self.assertIn("show a fresh preview", self.send("m1", rc=1))
        self.assertEqual((self.lines("argv"), self.state_of()), ([], "verified"))
        self.chats(PERSON)
        self.send("m1")  # the same approval is still good
        self.assertEqual(self.presses(), [["Lunch at one?", PERSON]])

    def test_an_unreadable_database_is_tried_once_per_command(self):
        for mid, thread in (("m1", PERSON), ("m2", GROUP), ("m30", HANDLE)):
            self.ready(mid, thread=thread)
        self.db.chmod(0)
        for args in (("status",), ("preview", "m1", "--card")):
            before = len(self.lines("opens"))
            self.fleet(*args, desk="decide")
            self.assertEqual(len(self.lines("opens")) - before, 1, args)

    def test_a_masked_draft_can_be_read_in_full(self):
        self.two_apps()
        text = "Lunch at one? password=Xk29vLq8Zt71Bn"
        for mid, app, thread in (("m1", "messages", HANDLE), ("t1", "teams", "t-1"),
                                 ("m2", "messages", PERSON), ("t2", "teams", "t-2")):
            with self.subTest(mid):
                self.ready(mid, text=text, app=app, thread=thread)
                card, _ = self.approve(mid)
                self.assertNotIn("Xk29vLq8Zt71Bn", card["text"])
                show = shlex.split(card["fullTextCommand"])[2:]
                self.assertEqual(self.fleet(*show), text)
                if mid.endswith("2"):
                    self.fleet("copy", mid)  # ends the old card for every app; the next one has its own command
                    self.fleet(*show, rc=1)
                    self.assertEqual(self.fleet(*shlex.split(self.preview(mid)["fullTextCommand"])[2:]), text)
                    continue
                self.send(mid)  # the approval from before the show still counts
                self.assertEqual(self.state_of(mid), "sent")
                self.assertEqual(self.fleet(*show), text)
        self.assertEqual((self.presses(), [x["text"] for x in self.sent()]), ([[text, PERSON]], [text]))

    def test_a_database_that_goes_away_during_the_lookup_is_refused_before_the_press(self):
        self.mode(**{"break-database": True})
        self.assert_not_sent(self.go(rc=1), "no-database")
        self.assertEqual(len(self.lines("finds")), 1)

    def test_an_osascript_that_cannot_start_is_never_replaced_by_another(self):
        self.ready("m1")
        self.approve("m1")
        self.fake("", shell="/no such/shell")
        self.assert_not_sent(self.send("m1", rc=1), "failed")  # the guard on PATH is checked after every test

    # ---- permission, crashes, timeouts

    def test_no_automation_permission_is_one_plain_line(self):
        self.mode(**{"find-error": "-1743"})
        out = self.go(rc=1)
        # no DECIDE runs here, so the mesh says that its result line waits
        self.assertEqual(len([x for x in out.splitlines() if not x.startswith("fleet-mesh: deliver OUTBOX")]), 1, out)
        self.assert_not_sent(out, "no-automation")
        self.fleet("copy", "m1")
        self.assertEqual((self.root / "clipboard").read_text(), "Lunch at one?")

    def test_another_error_while_looking_for_the_chat_sends_nothing(self):
        self.mode(**{"find-error": "-600"})
        self.assert_not_sent(self.go(rc=1), "no-answer")

    def test_a_crash_before_the_sender_starts_is_unclear_and_sends_nothing(self):
        self.ready("m1")
        self.approve("m1")
        self.send("m1", rc=None, KILL_AT="spawn")
        self.assertEqual((self.state_of(), self.lines("argv")), ("delivery-unclear", []))
        self.send("m1", rc=1)
        self.assertEqual(self.lines("argv"), [])

    def test_a_sender_that_dies_around_the_press_is_unclear(self):
        for when, count in (("before", 0), ("after", 1)):
            self.setUp()
            self.mode(die=when)
            self.go(rc=1)
            self.assertEqual((self.state_of(), len(self.presses())), ("delivery-unclear", count))
            self.mode()
            self.send("m1", rc=1)
            self.assertEqual(len(self.presses()), count)

    def press_outlives(self, count):  # the outbox alone, then the outbox and the sender
        self.mode(rows=0)
        self.ready("m1")
        self.approve("m1")
        hold = self.root / "hold"
        hold.touch()
        self.addCleanup(lambda path=hold: path.exists() and path.unlink())
        p = living.LivingBase.start(self, "send", "m1", desk="outbox", signal="pressed")
        pids = json.loads((self.root / "pids").read_text())
        for pid in pids[:count]:
            os.kill(pid, signal.SIGKILL)
        p.communicate(timeout=30)
        os.kill(pids[2], 0)  # osascript still runs
        this = self.row("m1")["approval"]
        answer = ("answer", "m1", "not-sent", "--attempt", this)
        self.assertIn("is being sent right now", self.fleet(*answer, desk="decide", rc=1))
        self.tick()
        self.assertEqual(self.questions(), [])
        self.send("m1", rc=1)
        self.assertEqual((self.state_of(), len(self.presses())), ("delivery-unclear", 1))
        hold.unlink()
        due = time.monotonic() + 20
        while time.monotonic() < due and subprocess.run(["ps", "-p", ",".join(map(str, pids))],
                                                        stdout=subprocess.DEVNULL).returncode == 0:
            time.sleep(.05)
        self.fleet(*answer, desk="decide")  # the control: nothing runs any more
        self.assertEqual((self.state_of(), len(self.presses())), ("verified", 1))

    def test_a_timeout_during_the_press_is_unclear(self):
        self.env["FLEET_OUTBOX_TIMEOUT"] = "3"
        (self.root / "hold").touch()
        self.unclear(rc=1)
        (self.root / "hold").unlink()

    def test_a_timeout_before_the_press_is_stopped(self):
        self.env["FLEET_OUTBOX_TIMEOUT"] = "3"
        self.mode(**{"find-slow": True})
        self.go(rc=1)
        self.assertEqual((self.state_of(), self.presses()), ("delivery-unclear", []))

    # ---- no second path

    def test_the_sender_run_by_hand_sends_nothing(self):
        odir = self.root / "by-hand"
        snap = odir / "send-abcdefgh"
        snap.mkdir(parents=True)
        ap = {"id": "m1", "approval": "ap-1", "fingerprint": "f", "app": "messages", "threadId": PERSON, "chatId": PERSON,
              "attachments": [],
              "bodyHash": hashlib.sha256(b"hi").hexdigest(), "used": False}
        (snap / "body").write_text("hi")
        (snap / "approval.json").write_text(json.dumps(ap))
        (snap / ".lease").touch()

        def run(used, body=b"hi", fds=()):
            ap["bodyHash"] = hashlib.sha256(body).hexdigest()
            (snap / "approval.json").write_text(json.dumps(ap))
            (odir / "approvals.jsonl").write_text(json.dumps(dict(ap, used=used)) + "\n")
            p = subprocess.run([sys.executable, sender.__file__, str(snap / "approval.json")], env=self.env, pass_fds=fds,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
            return p.returncode, p.stdout

        refused = (3, json.dumps({"ok": False, "sent": False, "reason": "not-approved"}) + "\n")
        self.assertEqual(run(True), refused)  # nobody holds the lease
        with (snap / ".lease").open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            mine = (lease.fileno(),)
            self.assertEqual(run(True), refused)  # held, but not handed to this process
            self.assertEqual(run(False, fds=mine), refused)  # not spent
            (snap / "body").write_text("changed")
            self.assertEqual(run(True, fds=mine), refused)
            surrogate = b"hi \xed\xa0\xbd there"  # approved and unchanged, but not UTF-8
            (snap / "body").write_bytes(surrogate)
            self.assertEqual(run(True, surrogate, mine), (3, refused[1].replace("not-approved", "text")))
            self.assertEqual(self.lines("argv"), [])
            (snap / "body").write_text("hi")
            self.assertEqual(run(True, fds=mine)[0], 0)  # the control: all facts hold
            self.assertEqual(run(True, fds=mine)[0], 4)  # the same snapshot never presses twice
            (snap / "started").unlink()
            (snap / "chat").unlink()
            (snap / "message").unlink()  # the trimmed text the sender pressed (#870)
            (self.root / "hold").touch()
            (self.root / "pressed").unlink()
            with ThreadPoolExecutor() as pool:
                first = pool.submit(run, True, b"hi", mine)
                due = time.monotonic() + 20
                while not (self.root / "pressed").exists() and time.monotonic() < due:
                    time.sleep(.02)
                second = run(True, fds=mine)
                (self.root / "hold").unlink()
                first.result()
            self.assertEqual(second, (4, ""))  # while another one presses, "nothing was sent" would be untrue
        self.assertEqual(len(self.presses()), 2)


@unittest.skipUnless(sys.platform == "darwin", "the sender only runs on a Mac; OtherSystem covers the refusal")
class FirstMessage(Scratch):
    """#1228: a full + number that has no chat in Messages yet."""

    def refused(self, mid, code):
        card = self.preview(mid)
        self.assertEqual(card["delivery"], {"way": "copy", "reason": sender.REASONS[code]})
        self.assertNotIn("New chat:", self.card(mid)[0])
        self.fleet("approve", mid, "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=1)
        self.assertEqual((self.lines("argv"), self.presses()), ([], []))

    def unclear(self, **mode):
        """One press, never called sent, and nothing presses again: not a second send, not the tick, not the card."""
        self.mode(**mode)
        out = self.go(thread=NEW, rc=None)
        self.assertEqual((self.state_of(), self.presses()), ("delivery-unclear", [["Lunch at one?", NEW]]), mode)
        self.assertNotIn("OK sent", out)
        self.assertNotIn("private", out)
        self.mode()
        self.send("m1", rc=1)
        self.tick()
        self.assertEqual((self.state_of(), len(self.presses())), ("delivery-unclear", 1))

    def not_sent(self, code, **mode):
        self.mode(**mode)
        self.assert_not_sent(self.go(thread=NEW, rc=1), code)

    def test_the_card_says_so_and_it_goes_out_once(self):
        for n, guid in enumerate(("any;-;" + NEW, "iMessage;-;+15555550124")):
            number, mid = guid.split(";")[2], "m%d" % n
            self.mode(makes=guid)
            self.ready(mid, thread=number)
            self.send(mid, rc=1)  # no approval
            shown = self.preview(mid)
            self.assertEqual((shown["delivery"]["way"], shown["chatId"]), ("send", "first;-;" + number))
            self.assertIn("first message", shown["delivery"]["reason"])
            card = self.card(mid)[0].splitlines()
            self.assertIn("Goes to: one person, as the first message to %s, by iMessage only" % number, card)
            line, = [x for x in card if x.startswith("New chat:")]
            self.assertIn("Messages on this Mac has no chat with this number", line)
            self.send(mid, rc=1)  # a card alone is no approval
            self.assertEqual(len(self.presses()), n)
            self.approve(mid)
            self.assertEqual(len(self.presses()), n)  # the approval alone sends nothing
            self.assertIn("OK sent %s (message AAAA0000-NEW-%d)" % (mid, n), self.send(mid))
            self.assertEqual((self.presses()[-1], self.state_of(mid)), (["Lunch at one?", number], "sent"))
            self.send(mid, rc=1)
            self.assertEqual(len(self.presses()), n + 1)
        self.ready("m9", thread=NEW)  # the next one is an ordinary message
        self.assertNotIn("first message", self.card("m9")[0])
        self.assertEqual(self.preview("m9")["chatId"], "any;-;" + NEW)
        self.assertNotIn("5555550123", "\n".join(self.lines("argv")) + self.fleet("log", "--json"))

    def test_only_a_full_number_can_be_a_first_message(self):
        for n, thread in enumerate((NEW[1:], "5555550123", "+05555550123", "+1555555", "+1555555012345678", "12345",
                                    "pat@example.com", "iMessage;-;" + NEW, "any;-;" + NEW, "tel:" + NEW,
                                    "+1 555 555 0123", "\uff0b15555550123", "+1555555012\u0663")):
            with self.subTest(thread=thread):
                self.ready("m%d" % n, thread=thread)
                self.assertEqual(self.preview("m%d" % n)["delivery"]["way"], "copy")
        self.ready("m90", thread=FIRST)  # the kit's own mark for such a send is no thread id
        self.assertEqual(self.preview("m90")["delivery"]["way"], "copy")
        self.assertEqual(self.lines("argv"), [])

    def test_a_chat_with_the_number_in_another_form_is_no_first_message(self):
        self.ready("m1", thread=NEW)
        for guid in ("iMessage;-;5555550123", "any;-;15555550123", "iMessageLite;-;" + NEW):
            self.chats(GROUP, guid)
            self.refused("m1", "has-chat")
        self.chats(GROUP, "any;-;5555550199", "any;-;50123", "any;-;+5555550123")  # the last one: another full number
        self.assertEqual(self.preview("m1")["chatId"], FIRST)  # the control: other numbers don't count

    def test_a_chat_that_turns_up_after_the_card_stops_the_send(self):
        there = "any;-;" + NEW
        self.ready("m1", thread=NEW)
        card = self.preview("m1")
        self.chats(there)
        self.fleet("approve", "m1", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=4)
        self.chats(GROUP)
        self.approve("m1")
        self.chats(there)
        self.assertIn("show a fresh preview", self.send("m1", rc=1))
        self.assertEqual((self.lines("argv"), self.state_of()), ([], "verified"))
        self.assertIn("Goes to: one person", self.card("m1")[0].splitlines())  # the usual card, and the usual way
        self.approve("m1")
        self.send("m1")
        self.assertEqual((self.presses(), self.state_of()), ([["Lunch at one?", there]], "sent"))

    def test_a_chat_only_messages_knows_stops_the_press(self):
        self.not_sent("has-chat", chats=["any;-;" + NEW])

    def test_a_chat_that_turns_up_while_the_sender_looks_stops_the_press(self):
        self.mode(appears="any;-;" + NEW)
        out = self.go(thread=NEW, rc=1)
        self.assertIn(sender.REASONS["has-chat"], out)
        self.assertEqual((self.presses(), self.state_of()), ([], "verified"))

    def test_no_imessage_account_sends_nothing(self):
        self.not_sent("no-imessage", check="account")

    def test_a_number_messages_cannot_resolve_sends_nothing(self):
        self.not_sent("no-person", check="participant")

    def test_an_odd_answer_sends_nothing(self):
        self.not_sent("no-answer", check="")

    def test_no_permission_sends_nothing(self):
        self.not_sent("no-automation", **{"check-error": "-1743"})

    def test_a_press_error_with_a_row_is_sent(self):
        for mode in ({"press-error": True}, {"killed": "after the row"}):
            self.mode(**mode)
            self.go(thread=NEW)
            self.assertEqual((self.state_of(), len(self.presses())), ("sent", 1))
            self.setUp()

    def test_a_chat_that_appears_late_is_waited_for(self):
        self.env["FLEET_MESSAGES_PROOF_WAIT"] = "15"
        self.mode(late=1)
        self.go(thread=NEW)
        self.assertEqual((self.state_of(), len(self.presses())), ("sent", 1))

    def test_an_unclear_first_message_holds_the_next_one_to_that_number(self):
        self.unclear(makes=[], rows=0)
        self.ready("m2", "Dinner?", NEW, "messages", "--separate")
        self.ready("m3", "Dinner?", "+15555550124", "messages", "--separate")
        card = self.preview("m2")
        self.assertIn("Chat NOT READ", self.card("m2")[0])
        self.fleet("approve", "m2", "--version", card["version"], "--words", "send %d" % card["number"], desk="decide", rc=1)
        self.assertIn("New chat:", self.card("m3")[0])  # the control: another number
        self.fleet("answer", "m1", "not-sent", "--attempt", self.row("m1")["approval"], desk="decide")
        self.assertIn("New chat:", self.card("m2")[0])
        self.approve("m2")
        self.send("m2")
        self.assertEqual(self.presses(), [["Lunch at one?", NEW], ["Dinner?", NEW]])

    def test_an_error_on_the_row_is_named_and_a_no_frees_the_number(self):
        self.mode(error=22, **{"is-sent": 0})
        said = "Messages shows an error (22); the number may have no iMessage"
        self.assertIn(said, self.go(thread=NEW))
        self.assertEqual(self.state_of(), "delivery-unclear")
        self.assertIn(said, json.dumps(self.inbox("DECIDE")))
        self.mode(chats=["any;-;" + NEW])  # Messages made the chat all the same
        self.fleet("answer", "m1", "not-sent", "--attempt", self.row("m1")["approval"], desk="decide")
        for mid in ("m1", "m2"):  # the same draft, or another one to that number: an ordinary card into that chat
            if mid == "m2":
                self.ready(mid, text="Dinner?", thread=NEW)
            self.assertEqual((self.preview(mid)["chatId"], self.preview(mid)["delivery"]["way"]), ("any;-;" + NEW, "send"))
            self.approve(mid)
            self.assertIn("OK sent", self.send(mid))
        self.assertEqual([x[1] for x in self.presses()], [NEW, "any;-;" + NEW, "any;-;" + NEW])

    def test_a_row_that_went_as_sms_is_named(self):
        self.mode(service="SMS")
        said = "Messages shows it as SMS, not iMessage"
        self.assertIn(said, self.go(thread=NEW))
        self.assertEqual((self.state_of(), len(self.presses())), ("delivery-unclear", 1))
        self.assertIn(said, json.dumps(self.inbox("DECIDE")))

    def test_read_check_says_there_is_no_chat(self):
        out = self.fleet("read-check", "--app", "messages", "--thread", NEW, desk="outbox", rc=1)
        self.assertIn("FAIL the messages chat can't be read: Messages has no chat with this number", out)
        self.assertIn("OK ", self.fleet("read-check", "--app", "messages", "--thread", PERSON, desk="outbox"))

    def test_an_approval_without_a_chat_is_refused_as_target(self):
        for thread in (NEW, PERSON, GROUP, "pat@example.com"):
            self.assertEqual(self.sender_alone(thread, None), (3, 0, "target"), thread)

    def test_what_counts_as_no_chat(self):
        """Per chat that is there: the chat a send to the number goes to."""
        for n, (there, goes) in enumerate((
                ("iMessage;+;chat" + NEW[1:], FIRST),  # only in a group: a first message
                ("any;+;chat5550101", FIRST),
                ("iMessage;-;pat@example.com", FIRST),  # only under an email address: the kit can't tell it's them
                ("SMS;-;" + NEW, "SMS;-;" + NEW),  # only by SMS or RCS: the usual way, into that chat
                ("RCS;-;" + NEW, "RCS;-;" + NEW),
                ("any;-;" + NEW, "any;-;" + NEW))):  # all its messages deleted: the usual way
            with self.subTest(there=there):
                self.chats(there)
                mid = "m%d" % n
                self.ready(mid, thread=NEW)
                self.assertEqual((self.preview(mid)["chatId"], self.preview(mid)["delivery"]["way"]), (goes, "send"))
                self.mode(chats=[there])
                self.approve(mid)
                self.send(mid)
                self.assertEqual(self.presses()[-1][1], NEW if goes == FIRST else goes)

    def test_the_second_of_two_drafts_needs_a_fresh_card(self):
        self.ready("m1", thread=NEW)
        self.ready("m2", text="Dinner?", thread=NEW)
        self.approve("m1")
        self.approve("m2")
        self.send("m1")
        self.mode(chats=["any;-;" + NEW])
        self.assertIn("show a fresh preview", self.send("m2", rc=1))
        self.assertEqual((len(self.presses()), self.state_of("m2")), (1, "verified"))
        self.assertNotIn("first message", self.card("m2")[0])
        self.approve("m2")
        self.send("m2")
        self.assertEqual(self.presses(), [["Lunch at one?", NEW], ["Dinner?", "any;-;" + NEW]])

    def test_two_sends_at_the_same_time_press_once(self):
        mids, hold = ("m1", "m2"), self.root / "hold"
        for mid in mids:
            self.ready(mid, text="Dinner %s?" % mid, thread=NEW)
            self.approve(mid)
        self.addCleanup(lambda: hold.exists() and hold.unlink())
        hold.touch()
        one = self.argv("send", "ID", desk="outbox")  # one desk, both sends in its shell
        line = " & ".join("{ %s > %s/out-%s 2>&1; echo $? > %s/rc.%s; mv %s/rc.%s %s/rc-%s; }" % (
            " ".join(map(shlex.quote, one[4:-1] + [mid])), *[x for _ in range(4) for x in (self.root, mid)]) for mid in mids)
        p = subprocess.Popen(one[:4] + ["/bin/sh", "-c", line + " & wait"], env=self.env, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: p.poll() is None and p.kill())

        def codes():
            return [(self.root / ("rc-" + mid)).exists() and int((self.root / ("rc-" + mid)).read_text()) for mid in mids]
        due = time.monotonic() + 15
        while codes() == [False, False] and time.monotonic() < due:
            time.sleep(.05)
        early = codes()
        hold.unlink()
        p.wait(timeout=60)
        outs = [(self.root / ("out-" + mid)).read_text() for mid in mids]
        self.assertIn(early, ([1, False], [False, 1]), outs)  # one was refused while the other was at Messages
        lost = early.index(1)
        self.assertEqual((codes()[1 - lost], len(self.presses())), (0, 1), outs)
        self.assertEqual((self.state_of(mids[1 - lost]), self.state_of(mids[lost])), ("sent", "verified"))
        self.assertIn("settle it first", outs[lost])
        self.mode(chats=["any;-;" + NEW])
        self.send(mids[lost], rc=1)  # no second press on the old card
        self.assertEqual(len(self.presses()), 1)

    def test_the_last_look_under_the_lock_sees_another_first_message(self):
        """Both read the chat before either was marked as started; the ledger lock then lets one through."""
        import fleet_outbox_replies as replies
        core = mock.patch.object(replies, "ob", types.SimpleNamespace(UNCLEAR="delivery-unclear"))
        core.start()
        self.addCleanup(core.stop)
        rows = {"m1": {"id": "m1", "app": "messages", "threadId": NEW, "state": "delivery-unclear"}}
        with self.assertRaises(replies.Unread):
            replies.first_alone(rows, FIRST, "m2")
        for chat, mid in ((FIRST, "m1"), ("first;-;+15555550124", "m2"), ("any;-;" + NEW, "m2"), (None, "m2")):
            replies.first_alone(rows, chat, mid)
        rows["m1"]["state"] = "sent"
        replies.first_alone(rows, FIRST, "m2")

    def test_a_first_message_that_starts_after_the_chat_was_read_stops_the_send(self):
        """The order two sends at once can't be made to take: the first is marked as started right after the second looked."""
        for mid in ("m1", "m2"):
            self.ready(mid, text="Dinner %s?" % mid, thread=NEW)
            self.approve(mid)
        self.mode(makes=[], rows=0)
        self.send("m1", rc=None)
        self.assertEqual((self.state_of("m1"), len(self.presses())), ("delivery-unclear", 1))
        path = KIT / "lib" / "fleet_outbox_replies.py"
        code, look = path.read_text(encoding="utf-8"), "        first_alone(ob.load_ledger(), chat, mid)\n"
        self.assertEqual(code.count(look), 1)
        self.addCleanup(path.write_text, code, encoding="utf-8")
        path.write_text(code.replace(look, "        pass  # looked before m1 started\n"), encoding="utf-8")
        out = self.send("m2", rc=1)
        self.assertIn("settle it first; nothing was sent and the approval still counts", out)
        self.assertEqual((self.state_of("m2"), len(self.presses())), ("verified", 1))

    def test_an_unreadable_database_is_refused_before_the_press(self):
        self.ready("m1", thread=NEW)
        self.approve("m1")
        self.db.chmod(0)
        self.assertIn("Full Disk Access", self.send("m1", rc=4))
        self.assertEqual(self.lines("argv"), [])

    def test_a_database_without_the_service_is_refused_before_the_press(self):
        db = sqlite3.connect(str(self.db))
        db.execute("ALTER TABLE message RENAME COLUMN service TO something")
        db.commit()
        db.close()
        self.ready("m1", thread=NEW)
        self.refused("m1", "no-database")

    def sender_alone(self, thread, chat):
        """(exit code, presses, reason) of the sender on a spent approval made by hand."""
        snap = Path(tempfile.mkdtemp(dir=str(self.root))) / "send-abcdefgh"
        snap.mkdir()
        ap = {"id": "m1", "approval": "ap-1", "fingerprint": "f", "app": "messages", "threadId": thread, "chatId": chat,
              "attachments": [], "bodyHash": hashlib.sha256(b"hi").hexdigest(), "used": True}
        (snap / "body").write_text("hi")
        (snap / "approval.json").write_text(json.dumps(ap))
        (snap.parent / "approvals.jsonl").write_text(json.dumps(ap) + "\n")
        (snap / ".lease").touch()
        before = len(self.presses())
        with (snap / ".lease").open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            p = subprocess.run([sys.executable, sender.__file__, str(snap / "approval.json")], env=self.env,
                               pass_fds=(lease.fileno(),), stdout=subprocess.PIPE, encoding="utf-8", timeout=60)
        return p.returncode, len(self.presses()) - before, json.loads(p.stdout).get("reason")

    def test_the_mark_only_fits_its_own_number(self):
        for thread, chat, ok in ((NEW, FIRST, True), (PERSON, FIRST, False), ("+15555550124", FIRST, False),
                                 (NEW[1:], "first;-;" + NEW[1:], False), (NEW, "first;-;+15555550124", False)):
            got = self.sender_alone(thread, chat)
            self.assertEqual(got[:2], (0, 1) if ok else (3, 0), (thread, chat, got))
            self.chats(GROUP)


# Each is one press that can't be proven. makes: the chats the press made.
FIRST_UNPROVEN = (
    ("error_22", {"error": 22, "is-sent": 0}), ("error_22_marked_sent", {"error": 22}), ("is_sent_0", {"is-sent": 0}),
    ("no_chat", {"makes": [], "rows": 0}), ("a_chat_without_a_row", {"rows": 0}),
    ("a_press_error", {"press-error": True, "rows": 0, "makes": []}), ("killed_at_the_press", {"killed": "press"}),
    ("went_as_sms", {"service": "SMS"}), ("in_an_sms_chat", {"makes": "SMS;-;" + NEW, "service": "SMS"}),
    ("two_rows", {"rows": 2}), ("other_text", {"text": "Something else"}), ("not_from_me", {"from-me": 0}),
    ("an_old_row", {"age": 3600}), ("in_another_chat", {"lands-in": "iMessage;-;+15555550199"}),
    ("in_two_chats", {"makes": ["any;-;" + NEW, "iMessage;-;" + NEW], "joined-twice": "iMessage;-;" + NEW}))

# One method per case, so that each runs from a fresh setUp and the test shards balance.
OTHER = "iMessage;-;+15555550199"
NOTHING_PROVED = (("is_sent_0", {"is-sent": 0}), ("error_22", {"error": 22}), ("not_from_me", {"from-me": 0}),
                  ("other_text", {"text": "Something else"}), ("lands_in_another_person", {"lands-in": OTHER}),
                  ("lands_in_the_group", {"lands-in": GROUP}), ("lands_in_sms", {"lands-in": SMS}), ("two_rows", {"rows": 2}))
# The ninth mode, {"age": 3600}, is test_a_row_that_proves_nothing_is_unclear_an_old_row (it keeps the proof wait).
UNREADABLE = ("locked out", "missing", "garbage", "another layout")
OUTLIVES = ((1, "the_outbox_alone"), (2, "the_outbox_and_the_sender"))


def _nothing(mode):
    return lambda self: self.proves_nothing(mode)


def _unreadable(how):
    return lambda self: self.refuses_an_unreadable_database(how)


def _outlives(count):
    return lambda self: self.press_outlives(count)


for _name, _mode in NOTHING_PROVED:
    setattr(Messages, "test_a_row_that_proves_nothing_is_unclear_" + _name, _nothing(_mode))
for _name, _mode in FIRST_UNPROVEN:
    setattr(FirstMessage, "test_unclear_" + _name, lambda self, mode=_mode: self.unclear(**mode))
for _how in UNREADABLE:
    setattr(Messages, "test_an_unreadable_database_is_refused_before_the_press_" + _how.replace(" ", "_"), _unreadable(_how))
for _count, _name in OUTLIVES:
    setattr(Messages, "test_a_press_that_outlives_the_outbox_still_counts_as_running_" + _name, _outlives(_count))


class OtherSystem(Scratch):
    def test_not_a_mac_is_one_plain_line_and_the_copy_stays(self):
        self.ready("m1")
        for env in ({"PLATFORM": "linux"},) if sys.platform == "darwin" else ({},):
            self.env.update(env)
            card = self.preview("m1")
            self.assertEqual(card["delivery"], {"way": "copy", "reason": "Messages can only send on a Mac"})
            out = self.fleet("approve", "m1", "--version", card["version"], "--words", "send %d" % card["number"],
                             desk="decide", rc=1)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
            self.fleet("copy", "m1")
        self.assertEqual(self.lines("argv"), [])


class Text(unittest.TestCase):
    def test_the_text_of_an_archived_string(self):
        head = b"\x04\x0bstreamtyped\x81\xe8\x03NSString\x01\x94\x84\x01+"
        for text in ("hi", "x" * 127, "é" * 100, "y" * 70000):
            raw = text.encode("utf-8")
            size = (bytes([len(raw)]) if len(raw) < 128 else b"\x81" + len(raw).to_bytes(2, "little") if len(raw) < 65536
                    else b"\x82" + len(raw).to_bytes(4, "little"))
            self.assertEqual(sender.blob_text(head + size + raw + b"\x86\x84"), text)
        for bad in (None, b"", head, b"NSString", "text"):
            self.assertFalse(sender.blob_text(bad))


if __name__ == "__main__":
    unittest.main(verbosity=2)
