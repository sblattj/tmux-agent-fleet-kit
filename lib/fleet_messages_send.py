"""The outbox's own sender for the Messages app on a Mac (issue #512).

The outbox's send verb starts it with the private snapshot of an approval that is already spent. It finds the exact chat,
presses send once and looks for proof in the Messages database, read-only. The text and the recipient reach osascript as
files, and nothing osascript prints is passed on.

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
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse

BUILTIN = "builtin:messages"  # stands for this file in the settings an approval is bound to, so a moved kit changes nothing
NOT_SENT, UNCLEAR = 3, 4
ANSWER_TIMEOUT, PRESS_TIMEOUT, PROOF_WAIT = 25, 30, 20  # seconds; together below the outbox's 120
EPOCH_2001 = 978307200

REASONS = {
    "not-approved": "this isn't an approved send that is running",
    "text": "the text is empty, isn't UTF-8 or has control characters",
    "target": "the thread id isn't a Messages chat id, a phone number or an email address",
    "no-chat": "Messages has no chat with exactly that id",
    "several-chats": "that number or address has more than one chat; use the chat id",
    "no-automation": "macOS doesn't let the fleet control Messages (System Settings, Privacy & Security, Automation)",
    "no-answer": "Messages didn't answer",
    "failed": "the Messages sender failed before it pressed send",
}

SERVICES = ("any", "iMessage", "SMS", "RCS")
HANDLE = r"(?:\+?[0-9]{3,15}|[^\s;@\"\\]+@[^\s;@\"\\]+)"
CHAT = re.compile(r"(?:%s);(?:-;(?P<person>%s)|\+;(?P<group>(?![0-9]+\Z)[A-Za-z0-9]{1,100}))" % ("|".join(SERVICES), HANDLE))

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


def refusal(m=None):
    """Why this Mac or this draft can't use the sender, or None. Starts no process."""
    if sys.platform != "darwin":
        return "Messages can only send on a Mac"
    if not shutil.which("osascript"):
        return "osascript isn't there, so Messages can't be used"
    if m is None:
        return None
    if m.get("source") == "adapter":
        return "this draft lives in the chat adapter, and the Messages sender can't send it"
    if m.get("attachments"):
        return "the Messages sender can't send attachments"
    if not target(m.get("threadId")):
        return "%s; add the draft with the exact --thread" % REASONS["target"]
    return None


def reason_of(out):
    """The fixed sentence for the code in the sender's last line. No other text of it is ever shown."""
    try:
        return REASONS.get(json.loads(out.splitlines()[-1]).get("reason"))
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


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
                pass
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
                and last.get("threadId") == ap["threadId"] and last.get("bodyHash") == ap["bodyHash"]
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
    return folder, text, ap["threadId"]


def osascript(script, files, timeout):
    return subprocess.run(["osascript", "-"] + files, input=script.encode("utf-8"), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout)


def write(folder, name, text):
    path = os.path.join(folder, name)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(text.encode("utf-8"))
    return path


def find_chat(folder, ids):
    try:
        p = osascript(FIND_SCRIPT, [write(folder, "wanted", "\n".join(ids))], ANSWER_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise NotSent("no-answer")
    if p.returncode:
        code = re.search(rb"\((-?[0-9]+)\)\s*\Z", p.stderr)
        raise NotSent("no-automation" if code and code[1] == b"-1743" else "no-answer")
    found = p.stdout.decode("ascii", "replace").strip()
    if not re.fullmatch("[01]{%d}" % len(ids), found):
        raise NotSent("no-answer")
    hits = [x for x, hit in zip(ids, found) if hit == "1"]
    if len(hits) != 1:
        raise NotSent("several-chats" if hits else "no-chat")
    return hits[0]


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


def proof(mark, since, kind, identifier, text):
    """The id of the one new outgoing message with this text in this chat, once Messages marked it sent.

    An old message that syncs in late gets a new row too, so its own date counts as well (nanoseconds since 2001)."""
    rows = query("SELECT DISTINCT m.guid, m.text, m.attributedBody, m.is_sent, m.error FROM message m "
                 "JOIN chat_message_join j ON j.message_id = m.ROWID JOIN chat c ON c.ROWID = j.chat_id "
                 "WHERE m.ROWID > ? AND m.date >= ? AND m.is_from_me = 1 AND c.chat_identifier = ? AND c.style = ?",
                 (mark, int((since - 1 - EPOCH_2001) * 10 ** 9), identifier, 45 if kind == "person" else 43))
    # Whether Messages keeps the newline at the end of a text isn't known, so it doesn't count.
    same = [r for r in rows or [] if (r[1] or blob_text(r[2]) or "").rstrip("\n") == text.rstrip("\n")]
    if len(same) == 1 and same[0][3] == 1 and same[0][4] == 0:
        return same[0][0]
    return None


def proof_wait():
    try:
        return min(PROOF_WAIT, max(0, float(os.environ["FLEET_MESSAGES_PROOF_WAIT"])))  # shorter only, for tests
    except (KeyError, ValueError):
        return PROOF_WAIT


def press(folder, chat, kind, identifier, text):
    """Presses once. From the marker on, only proof counts: whatever osascript says, the message may be out."""
    chat_file, mark, since = write(folder, "chat", chat), newest(), time.time()
    write(folder, "pressed", "")
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            osascript(PRESS_SCRIPT, [os.path.join(folder, "body"), chat_file], PRESS_TIMEOUT)
        due = time.monotonic() + proof_wait()
        while mark is not None:
            guid = proof(mark, since, kind, identifier, text)
            if guid:
                print(json.dumps({"ok": True, "messageId": guid}))
                return 0
            if time.monotonic() >= due:
                break
            time.sleep(.25)
    except Exception:
        pass
    return UNCLEAR


def main(argv):
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, text, thread = load(argv[0])
        where = target(thread)
        if not where:
            raise NotSent("target")
        kind, identifier, ids = where
        if os.path.exists(os.path.join(folder, "pressed")):
            return UNCLEAR  # an earlier run of this very snapshot pressed; only the human can say what came of it
        return press(folder, find_chat(folder, ids), kind, identifier, text)
    except NotSent as e:
        code = str(e)
    except Exception:  # press() lets nothing else out once the marker is there
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
