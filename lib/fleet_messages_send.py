"""The outbox's own sender for the Messages app on a Mac (issue #512).

The outbox's send verb starts it with the private snapshot of an approval that is already spent. It finds the exact chat,
presses send once and looks for proof in the Messages database, read-only. The text and the recipient reach osascript as
files, and nothing osascript prints is passed on.

A full + number that has no chat yet gets its first message (issue #1228): the card says so, and the press goes to that
participant of the Mac's iMessage account, as openclaw/imsg does it. iMessage only: an SMS after it would be a second send.

  exit 0  sent, proven: {"ok": true, "messageId": GUID}
  exit 3  nothing was sent, proven, because it stopped before the press: {"ok": false, "sent": false, "reason": CODE}
  exit 4  unclear: the press started and there is no proof

usage: fleet_messages_send.py APPROVAL_FILE
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

BUILTIN = "builtin:messages"  # stands for this file in the settings an approval is bound to, so a moved kit changes nothing
OSASCRIPT = "/usr/bin/osascript"  # never from PATH; the tests run a copy of the kit with another path here
NOT_SENT, UNCLEAR = 3, 4
ANSWER_TIMEOUT, PRESS_TIMEOUT, PROOF_WAIT = 25, 30, 20  # seconds; together (a first message asks twice) below the outbox's 120
EPOCH_2001 = 978307200

REASONS = {
    "not-approved": "this isn't an approved send that is running",
    "text": "the text is empty, isn't UTF-8 or has control characters",
    "target": "the thread id isn't a Messages chat id, a phone number or an email address",
    "no-chat": "Messages has no chat with exactly that id",
    "several-chats": "that number or address has more than one chat; use the chat id",
    "has-chat": "Messages has a chat with this number now, or one with another form of it; show a new card, or give the draft "
                "that chat's id as its thread",
    "no-imessage": "Messages has no iMessage account on this Mac, and a first message goes by iMessage only",
    "no-person": "Messages can't find that number for iMessage",
    "no-automation": "macOS doesn't let the fleet control Messages (System Settings, Privacy & Security, Automation)",
    "no-database": "the fleet can't read the Messages database, so it couldn't tell whether a message arrived; give the app "
                   "that runs the fleet Full Disk Access (System Settings, Privacy & Security)",
    "no-answer": "Messages didn't answer",
    "failed": "the Messages sender failed before it pressed send",
}

SERVICES = ("any", "iMessage", "SMS", "RCS")
HANDLE = r"(?:\+?[0-9]{3,15}|[^\s;@\"\\]+@[^\s;@\"\\]+)"
CHAT = re.compile(r"(?:%s);(?:-;(?P<person>%s)|\+;(?P<group>(?![0-9]+\Z)[A-Za-z0-9]{1,100}))" % ("|".join(SERVICES), HANDLE))

FULL = re.compile(r"\+[1-9][0-9]{7,14}")  # E.164
FIRST = "first;-;"  # FIRST + number stands for the chat id on a card for a first message. No thread id looks like it.

READ = "(read (POSIX file (item %d of argv)) as «class utf8»)"
# Prints 1 for each id in the file that is a chat with exactly that id, else 0. It changes nothing.
FIND_SCRIPT = """on run argv
	set wanted to paragraphs of """ + READ % 1 + """
	set found to ""
	considering case
		repeat with one in wanted
			set chatId to one as text
			try
				tell application "Messages" to set seen to id of chat id chatId
				if seen is chatId then
					set found to found & "1"
				else
					set found to found & "0"
				end if
			on error number n
				if n is not -1728 then error number n
				set found to found & "0"
			end try
		end repeat
	end considering
	return found
end run
"""
PRESS_SCRIPT = """on run argv
	set messageText to """ + READ % 1 + """
	set chatId to """ + READ % 2 + """
	tell application "Messages" to send messageText to chat id chatId
end run
"""
# Resolves what the first message goes to, before the press, so that a failure there is proven not sent. It changes nothing.
CHECK_SCRIPT = """on run argv
	set handleId to """ + READ % 1 + """
	tell application "Messages"
		try
			set service1 to 1st account whose service type = iMessage
			set accountId to id of service1
		on error number n
			if n is -1728 or n is -1719 then return "account"
			error number n
		end try
		try
			set person to participant handleId of service1
		on error number n
			if n is -1728 then return "participant"
			error number n
		end try
	end tell
	return "ready"
end run
"""
FIRST_SCRIPT = """on run argv
	set messageText to """ + READ % 1 + """
	set handleId to """ + READ % 2 + """
	tell application "Messages"
		set service1 to 1st account whose service type = iMessage
		send messageText to participant handleId of service1
	end tell
end run
"""


class NotSent(Exception):
    pass


def target(thread):
    """(kind, identifier, the chat ids it may have) for a thread id, or None. Nothing is looked up."""
    if not isinstance(thread, str):
        return None
    m = CHAT.fullmatch(thread)
    if m:
        return ("person", m["person"], [thread]) if m["person"] else ("group", m["group"], [thread])
    if re.fullmatch(HANDLE, thread):
        return "person", thread, ["%s;-;%s" % (s, thread) for s in SERVICES]
    return None


def first_id(thread):
    """What stands for the chat on the card of a first message to this thread id, or None when it is no full + number."""
    return FIRST + thread if isinstance(thread, str) and FULL.fullmatch(thread) else None


def first_number(chat):
    """The number of a first message, or None for the id of a real chat."""
    number = chat[len(FIRST):] if isinstance(chat, str) and chat.startswith(FIRST) else None
    return number if first_id(number) else None


def refusal(m=None):
    """Why this Mac or this draft can't use the sender, or None. Starts no process; reads the Messages database."""
    if sys.platform != "darwin":
        return "Messages can only send on a Mac"
    if not os.access(OSASCRIPT, os.X_OK):
        return "osascript isn't there, so Messages can't be used"
    if m is None:
        return REASONS["no-database"] if newest() is None else None
    if m.get("source") == "adapter":
        return "this draft lives in the chat adapter, and the Messages sender can't send it"
    if m.get("attachments"):
        return "the Messages sender can't send attachments"
    where = target(m.get("threadId"))
    if not where:
        return "%s; add the draft with the exact --thread" % REASONS["target"]
    return REASONS.get(lookup(m["threadId"], where)[1])


def reason_of(out):
    """The fixed sentence for the code in the sender's last line. No other text of it is ever shown."""
    try:
        return REASONS.get(json.loads(out.splitlines()[-1]).get("reason"))
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


def inherited(lease):
    """The outbox's own open lease, passed on to this process. osascript gets it too: as long as a press may still run, the
    attempt counts as running, also when the outbox and this process are gone."""
    want = os.fstat(lease.fileno())
    for name in os.listdir("/dev/fd"):
        with contextlib.suppress(OSError, ValueError):
            fd = int(name)
            if fd != lease.fileno() and os.path.samestat(os.fstat(fd), want):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # works only on the open file that holds the lock
                return fd
    raise NotSent("not-approved")


def load(path):
    """The approved text and recipient, only while the outbox holds the snapshot for a spent approval."""
    folder = os.path.dirname(os.path.abspath(path))
    try:
        with open(path, encoding="utf-8") as f:
            ap = json.load(f)
        with open(os.path.join(folder, ".lease"), "rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise NotSent("not-approved")  # nobody holds it
            except BlockingIOError:
                held = inherited(lease)
        last = None
        with open(os.path.join(os.path.dirname(folder), "approvals.jsonl"), "rb") as f:
            for line in f:
                with contextlib.suppress(ValueError, RecursionError):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("approval") == ap["approval"]:
                        last = row
        with open(os.path.join(folder, "body"), "rb") as f:
            body = f.read()
        if not (last and last.get("used") is True and not last.get("outcome") and last.get("id") == ap["id"]
                and last.get("fingerprint") == ap["fingerprint"] and ap["app"] == "messages"
                and last.get("threadId") == ap["threadId"] and last.get("chatId") == ap["chatId"]
                and last.get("bodyHash") == ap["bodyHash"]
                and hashlib.sha256(body).hexdigest() == ap["bodyHash"]):
            raise NotSent("not-approved")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise NotSent("not-approved")
    if ap.get("attachments"):
        raise NotSent("failed")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NotSent("text")
    if not text.strip() or any(unicodedata.category(c) == "Cc" and c not in "\n\r\t" for c in text):
        raise NotSent("text")
    where = target(ap["threadId"])
    if not where or ap["chatId"] is None or ap["chatId"] not in where[2] + [first_id(ap["threadId"])]:
        raise NotSent("target")
    return folder, text, ap["chatId"], held


def osascript(script, files, timeout, lease):
    return subprocess.run([OSASCRIPT, "-"] + files, input=script.encode("utf-8"), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, pass_fds=(lease,))


def write(folder, name, text):
    path = os.path.join(folder, name)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(text.encode("utf-8"))
    return path


def ask(script, path, lease):
    """What Messages answers to a script that changes nothing."""
    try:
        p = osascript(script, [path], ANSWER_TIMEOUT, lease)
    except subprocess.TimeoutExpired:
        raise NotSent("no-answer")
    if p.returncode:
        code = re.search(rb"\((-?[0-9]+)\)\s*\Z", p.stderr)
        raise NotSent("no-automation" if code and code[1] == b"-1743" else "no-answer")
    return p.stdout.strip()


def find_chat(folder, chat, lease):
    """Asks Messages itself for the approved chat, which also shows that the fleet may control it."""
    number = first_number(chat)
    if number:
        return find_nobody(folder, number, lease)
    found = ask(FIND_SCRIPT, write(folder, "chat", chat), lease)
    if found != b"1":
        raise NotSent("no-chat" if found == b"0" else "no-answer")


def find_nobody(folder, number, lease):
    """A first message: Messages must know no chat with the number, have an iMessage account and find the number there."""
    ids = target(number)[2]
    found = ask(FIND_SCRIPT, write(folder, "chats", "\n".join(ids)), lease)
    if found != b"0" * len(ids):
        raise NotSent("has-chat" if re.fullmatch(b"[01]{%d}" % len(ids), found) else "no-answer")
    found = ask(CHECK_SCRIPT, write(folder, "chat", number), lease)
    if found != b"ready":
        raise NotSent({b"account": "no-imessage", b"participant": "no-person"}.get(found, "no-answer"))


# ---- proof ----------------------------------------------------------------------------------------------------

def query(sql, args=()):
    """Rows of the Messages database, or None when it can't be read (no Full Disk Access, no file, another layout)."""
    path = os.path.join(os.path.expanduser("~"), "Library", "Messages", "chat.db")
    try:
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=2)) as db:
            return db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return None


def blob_text(blob):
    """The plain text in an attributedBody: an archived NSAttributedString, whose first string is the text."""
    if not isinstance(blob, bytes):
        return None
    at = blob.find(b"\x84\x01+", max(0, blob.find(b"NSString")))
    if at < 0 or len(blob) < at + 4:
        return None
    at += 4
    size = blob[at - 1]
    if size in (0x81, 0x82):
        width = 2 if size == 0x81 else 4
        size = int.from_bytes(blob[at:at + width], "little")
        at += width
    return blob[at:at + size].decode("utf-8", "replace")


def newest():
    rows = query("SELECT COALESCE(MAX(ROWID), 0) FROM message")
    return rows[0][0] if rows else None


def new_rows(mark, since, chat):
    """Outgoing messages in exactly this chat after the mark, or None when the database can't be read.

    An old message that syncs in late gets a new row too, so its own date counts as well (nanoseconds since 2001).
    After a first message it is any chat of that number, with the service and the chat in each row."""
    number = first_number(chat)
    ids = target(number)[2] if number else [chat]
    return query("SELECT DISTINCT m.guid, m.text, m.attributedBody, m.is_sent, m.error%s FROM message m "
                 "JOIN chat_message_join j ON j.message_id = m.ROWID JOIN chat c ON c.ROWID = j.chat_id "
                 "WHERE m.ROWID > ? AND m.date >= ? AND m.is_from_me = 1 AND c.guid IN (%s)"
                 % (", m.service, c.guid" if number else "", ",".join("?" * len(ids))),
                 [mark, int((since - 1 - EPOCH_2001) * 10 ** 9)] + ids)


def look(ids):
    """(the one chat that has one of these ids, the newest message row). Read-only and starts no process."""
    mark = newest()
    chats = None if mark is None else query(
        "SELECT DISTINCT guid FROM chat WHERE guid IN (%s)" % ",".join("?" * len(ids)), ids)
    if chats is None or new_rows(mark, time.time(), ids[0]) is None:
        raise NotSent("no-database")  # there could be no proof, so nothing may be pressed
    if len(chats) != 1:
        raise NotSent("several-chats" if chats else "no-chat")
    return chats[0][0], mark


def look_first(number):
    """The newest message row, when no chat in the database can be this number's. Read-only and starts no process.

    A chat made from a number without its country code has those shorter digits as its id, so they count too. An id with a +
    is a full number: another one with the same ending is another person's."""
    mark = newest()
    chats = None if mark is None else query("SELECT guid, chat_identifier FROM chat")
    if chats is None or new_rows(mark, time.time(), FIRST + number) is None:
        raise NotSent("no-database")
    for guid, name in chats:
        kind, _, rest = (guid or "").partition(";")[2].partition(";")
        for have in (rest, name or "") if kind != "+" else ():
            digits = re.sub(r"[^0-9]", "", have).lstrip("0")
            same = number[1:] == digits if have.startswith("+") else len(digits) >= 7 and number.endswith(digits)
            if "@" not in have and same:
                raise NotSent("has-chat")
    return mark


SEEN = {}


def lookup(thread, where):
    """(the chat a send to this thread id goes to now, or what stands for a first message; None), or (None, why not)."""
    chat, why = seen(where[2])
    first = first_id(thread)
    return seen([first]) if first and why == "no-chat" else (chat, why)


def seen(ids):
    """(the one chat, None) or (None, the code why not), looked up once per command. So the chat on a card and its way come
    from the same answer, and a locked database is waited for once. The sender itself looks again right before the press."""
    key = tuple(ids)
    if key not in SEEN:
        try:
            if (None, "no-database") in SEEN.values():
                raise NotSent("no-database")
            number = first_number(ids[0])
            if number:
                look_first(number)
            SEEN[key] = ids[0] if number else look(ids)[0], None
        except NotSent as e:
            SEEN[key] = None, str(e)
    return SEEN[key]


def chat_of(thread):
    """The chat a send to this thread id goes to now, or None."""
    where = target(thread)
    return lookup(thread, where)[0] if where else None


def proof(mark, since, chat, text):
    """The id of the one new outgoing message with this text in this chat, once Messages marked it sent."""
    # Whether Messages keeps the newline at the end of a text isn't known, so it doesn't count.
    same = [r for r in new_rows(mark, since, chat) or []
            if (r[1] or blob_text(r[2]) or "").rstrip("\n") == text.rstrip("\n")]
    if len(same) == 1 and same[0][3] == 1 and same[0][4] == 0 and (
            not first_number(chat) or (same[0][5] or "").lower() in ("imessage", "imessagelite")):
        return same[0][0]
    return None


def row_says(mark, since, chat, text):
    """What Messages put on the row of a first message that isn't proven: an error, or SMS or RCS as its service; {} when
    neither. It proves nothing: only the words get better."""
    same = [r for r in new_rows(mark, since, chat) or []
            if (r[1] or blob_text(r[2]) or "").rstrip("\n") == text.rstrip("\n")]
    for r in same:
        if r[4]:
            return {"error": r[4]}
    return next(({"service": r[5].upper()} for r in same if (r[5] or "").upper() in ("SMS", "RCS")), {})


def unclear_of(out):
    """What the human reads with an unclear first message, from the sender's own line; None when it says nothing."""
    try:
        said = json.loads(out)
        error, service = said.get("error"), said.get("service")
    except (ValueError, AttributeError, RecursionError):
        return None
    if type(error) is int:
        return "Messages shows an error (%d); the number may have no iMessage" % error
    return "Messages shows it as %s, not iMessage" % service if service in ("SMS", "RCS") else None


def proof_wait():
    try:
        return min(PROOF_WAIT, max(0, float(os.environ["FLEET_MESSAGES_PROOF_WAIT"])))  # shorter only, for tests
    except (KeyError, ValueError):
        return PROOF_WAIT


def press(folder, chat, text, lease):
    """Presses once. From then on only proof counts: whatever osascript says, the message may be out.

    Messages gets the text without trailing whitespace: a body stored with a final newline would post a blank line (#870).
    The approved body file stays as it is, so its hash still matches the approval."""
    text = text.rstrip()
    message = write(folder, "message", text)
    number = first_number(chat)
    mark, since = look_first(number) if number else look([chat])[1], time.time()
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            osascript(FIRST_SCRIPT if number else PRESS_SCRIPT, [message, os.path.join(folder, "chat")], PRESS_TIMEOUT, lease)
        due = time.monotonic() + proof_wait()
        while True:
            guid = proof(mark, since, chat, text)
            if guid:
                print(json.dumps({"ok": True, "messageId": guid}))
                return 0
            if time.monotonic() >= due:
                break
            time.sleep(.25)
        said = row_says(mark, since, chat, text) if number else None
        if said:
            print(json.dumps({"ok": False, **said}))
    except Exception:
        pass
    return UNCLEAR


def main(argv):
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, text, chat, lease = load(argv[0])
        try:
            write(folder, "started", "")
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have pressed; only the human can say what came of it
        find_chat(folder, chat, lease)
        return press(folder, chat, text, lease)
    except NotSent as e:
        code = str(e)
    except Exception:  # press() lets nothing out once osascript may have started
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
