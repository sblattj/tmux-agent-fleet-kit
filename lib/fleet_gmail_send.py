"""The outbox's own sender for an email through the Gmail API: one approved draft becomes one email (issue #1003).

Off by default: it runs only with "email" in send.builtin, switches.email true and send.enabled. outbox.json's `email`
block names the account and where the token comes from. A draft is an email of this kind when `add` was given --account and
--to; its `email` object {account, to, cc, replyThread, replyMessage} and its subject are part of what send N approves. An
`--app email` draft without them is text to copy, as before.

The outbox's send verb starts it with the private snapshot of an approval that is already spent. Then, in this order:
  1. the approval, the draft's fields and outbox.json are checked again, and the token's own mailbox must be the account on
     the card;
  2. one POST with the message, never repeated, whatever comes back. No redirect is followed, no proxy from the environment
     is used and the certificate is always checked;
  3. that one message is looked up: by the id Gmail answered with, else by the Message-ID this file gave it. It counts as
     sent only when it is in Sent with the same account, recipients, subject and thread. Only these reads may repeat.

  exit 0  sent, found in Sent: {"ok": true, "messageId": "gmail:ID"}
  exit 3  nothing was sent, proven: no byte of the request had left, or Gmail refused it with a complete answer that says
          so: {"ok": false, "sent": false, "reason": CODE}
  exit 4  unclear: everything else. Only the human can say what came of it

The token is read from the stdout of a command or the keychain and stays in this process's memory. The text, the addresses
and the token are never in argv, and nothing Gmail answers is printed.

usage: fleet_gmail_send.py APPROVAL_FILE
"""
import base64
import contextlib
import email.errors
import email.header
import email.utils
import fcntl
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
import unicodedata
import urllib.parse
import uuid

import fleet_jira_send as jira  # the lease, the token reference and the place of outbox.json: one rule for both senders

NotSent = jira.NotSent
BUILTIN = "builtin:gmail"  # stands for this file in the settings an approval is bound to, so a moved kit changes nothing
NOT_SENT, UNCLEAR = 3, 4
API = "https://gmail.googleapis.com"
CONNECT_TIMEOUT, ANSWER_TIMEOUT, READ_TIMEOUT, PROOF_WAIT = 10, 25, 10, 30  # seconds. Token 10, account 20, send 35, proof
# 30 and its last read 20 stay below the outbox's 120. A server that drips can take longer: then the kit ends it as unclear.
MOST_ADDRESSES, MOST_SUBJECT, MOST_ANSWER = 50, 250, 1 << 20

REASONS = {
    "not-approved": "this isn't an approved send that is running",
    "draft": "the approved account, addresses, subject, text or thread can't be sent as one plain email",
    "config": "the email settings in outbox.json can't be used",
    "off": "email sending was turned off after the card was shown",
    "changed": "outbox.json names another account or address than the card",
    "no-token": "the Gmail token reference in outbox.json (email.auth.token) didn't resolve; AUTH was asked",
    "http-401": "Gmail didn't accept the token; AUTH was asked",
    "wrong-account": "the token belongs to another account than the one on the card",
    "no-account": "Gmail didn't say which account the token belongs to",
    "no-answer": "Gmail couldn't be reached",
    "http-400": "Gmail refused the email as malformed (HTTP 400)",
    "http-403": "Gmail refused the email (HTTP 403): the token may not send, or a limit was reached",
    "http-404": "Gmail doesn't know the thread this email replies in (HTTP 404)",
    "http-429": "Gmail refused the email because a sending limit was reached (HTTP 429)",
    "failed": "the email sender failed before it asked Gmail to send",
}
AUTH_ASK = {"no-token": "outbox email send: the Gmail token reference in outbox.json (email.auth.token) did not resolve",
            "http-401": "outbox email send: Gmail refused the token of email.auth.token in outbox.json (HTTP 401)"}

ADDRESS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
                     r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z][A-Za-z0-9-]{0,61}[A-Za-z0-9]")
THREAD = re.compile(r"[0-9a-f]{10,20}")  # a Gmail API thread id
MESSAGE = re.compile(r"<[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,200}@[A-Za-z0-9.\[\]:_-]{1,200}>")
FIELDS = {"account", "to", "cc", "replyThread", "replyMessage"}
BIDI = frozenset(map(chr, [0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]))


# ---- what a draft may hold -----------------------------------------------------------------------------------

def address(value):
    return isinstance(value, str) and len(value) <= 254 and len(value.split("@")[0]) <= 64 and bool(ADDRESS.fullmatch(value))


def problem(mail):
    """Why this can't be a draft's email object, or None. The text never quotes a value."""
    if not isinstance(mail, dict) or set(mail) != FIELDS or not all(isinstance(mail[k], list) for k in ("to", "cc")):
        return "an email needs an account, a To and a Cc list, and a reply thread or none"
    if not mail["to"]:
        return "an email needs at least one --to address"
    if not address(mail["account"]) or not all(address(x) for x in mail["to"] + mail["cc"]):
        return ("--account, --to and --cc each take one plain email address, like pat@example.com: no name, no brackets, no "
                "list, no other letters than a-z")
    if len({x.casefold() for x in mail["to"] + mail["cc"]}) != len(mail["to"] + mail["cc"]):
        return "an address is there twice in --to and --cc"
    if len(mail["to"] + mail["cc"]) > MOST_ADDRESSES:
        return "an email goes to at most %d addresses" % MOST_ADDRESSES
    if (mail["replyThread"] is None) != (mail["replyMessage"] is None):
        return "a reply needs both --reply-thread and --reply-message"
    if mail["replyThread"] is not None:
        if not (isinstance(mail["replyThread"], str) and THREAD.fullmatch(mail["replyThread"])):
            return "--reply-thread takes the thread id of the Gmail API (10 to 20 of 0-9 and a-f)"
        if not (isinstance(mail["replyMessage"], str) and MESSAGE.fullmatch(mail["replyMessage"])):
            return "--reply-message takes the Message-ID of the email this answers, with its < and >"
    return None


def subject_problem(subject):
    if not isinstance(subject, str) or not subject.strip():
        return "an email needs a subject (--topic)"
    if (any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") and c != "\u200d" for c in subject)
            or subject != " ".join(subject.split())):
        return "the subject must be one line with no hidden characters and no extra spaces"
    if len(subject) > MOST_SUBJECT:
        return "the subject is longer than %d characters" % MOST_SUBJECT
    return None


def text_problem(text):
    if not text.strip() or any(c in BIDI or (unicodedata.category(c) == "Cc" and c not in "\n\r\t") for c in text):
        return "the text has control characters or marks that change its reading order; an email can't have them"
    return None


def key(mail):
    """The draft's place as one string, its threadId: the account, the recipients in order and the thread."""
    return "email:" + json.dumps([mail["account"], mail["to"], mail["cc"], mail["replyThread"], mail["replyMessage"]],
                                 separators=(",", ":"))


def label(mail):
    return ", ".join(mail["to"])


def reply_line(mail):
    return "yes, in Gmail thread %s to message %s" % (mail["replyThread"], mail["replyMessage"]) \
        if mail["replyThread"] else "no, a new email"


def place(thread):
    """What key() put in a threadId, with the order and case of its addresses taken out, or None."""
    try:
        account, to, cc, *reply = json.loads(thread[len("email:"):]) if thread.startswith("email:") else ()
        return account.casefold(), sorted(x.casefold() for x in to), sorted(x.casefold() for x in cc), reply
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None


def share_somebody(a, b):
    """Two threadIds of emails with a recipient in common: the same text to both would reach that person twice. True too when
    only one names its addresses, None when neither does: those are drafts to copy, compared as they always were."""
    a, b = place(a), place(b)
    if not a and not b:
        return None
    return not (a and b) or bool({*a[1], *a[2]} & {*b[1], *b[2]})


def row_ok(m):
    """A ledger row's email object is whole, and the row's other fields say the same place."""
    mail = m.get("email")
    return mail is None or (problem(mail) is None and m.get("app") == "email" and m.get("threadId") == key(mail)
                            and m.get("chat") == label(mail) and not m.get("members") and not m.get("channelTarget"))


def from_add(a):
    """(the email object the options of `add` name or None, why they can't be used or None)."""
    given = [a.account, a.to, a.cc, a.reply_thread, a.reply_message]
    if a.bcc:
        return None, "--bcc isn't possible: everybody an email goes to has to be on its card"
    if all(x is None for x in given):
        return None, None
    if a.account is None or not a.to:
        return None, "an email needs --account and --to; they replace the whole address part, so give --cc and the reply again too"
    mail = {"account": a.account, "to": list(a.to), "cc": list(a.cc or []), "replyThread": a.reply_thread,
            "replyMessage": a.reply_message}
    return mail, problem(mail)


def add_problem(cur, metadata, a, text, joined=None):
    """Why this `add` can't be saved, or None, when it is about an email with an account. metadata has its new fields."""
    cur = cur or {}
    mail = metadata.get("email") or cur.get("email")
    if (joined or {}).get("email") or (mail and a.join):
        return "an email is never joined with another draft: each has its own subject and recipients"
    if not mail:
        return None
    if metadata.get("app", cur.get("app")) != "email":
        return "--account, --to and --cc are only for --app email, and such a draft stays an email; use a new id"
    if a.thread is not None or a.member is not None or metadata.get("channelTarget") or cur.get("channelTarget") or cur.get("members"):
        return "an email goes to its --to and --cc addresses, never to a --thread, --member or channel"
    if metadata.get("attachments", cur.get("attachments")):
        return "an email can't have an attachment yet; leave --attachment out"
    if metadata.get("mentions", cur.get("mentions")):
        return "an email has no @mention; leave --mention out"
    if a.chat != label(mail):
        return "--chat must be the --to addresses, joined with \", \""
    return subject_problem(a.topic or cur.get("topic")) or (text_problem(text) if text is not None else None)


# ---- the settings --------------------------------------------------------------------------------------------

def api_of(value):
    """Gmail's own address, or http://127.0.0.1:PORT for tests. None for anything else: the token goes nowhere else."""
    if value is None or value == API:
        return API
    return value if isinstance(value, str) and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", value) else None


def settings_error(block):
    """Why outbox.json's email block can't be used, or None. The text names keys only, never a value."""
    if not isinstance(block, dict) or set(block) - {"account", "auth", "api"}:
        return "email must be an object with account and auth"
    if not address(block.get("account")):
        return "email.account must be the address of the Gmail account"
    if not api_of(block.get("api")):
        return "email.api can only be left out"
    auth = block.get("auth")
    if not jira.auth_ok(auth) or auth.get("type", "bearer") != "bearer":
        return "email.auth.token must be a cmd: or keychain: reference"
    return None


def chat_id(block, mail):
    """What the approval binds besides the draft: Gmail's address and the account the settings name."""
    if settings_error(block) or not isinstance(mail, dict):
        return None
    return "gmail:%s:%s" % (api_of(block.get("api")), block["account"])


def refusal(block, m=None):
    """Why the sender can't send this draft (or at all, with no draft), or None. Asks nobody and resolves nothing."""
    why = settings_error(block)
    if why or m is None:
        return why
    mail = m.get("email")
    if mail is None:
        return "this draft has no account and addresses; add it with --account and --to"
    if not row_ok(m) or subject_problem(m.get("topic")):
        return REASONS["draft"]
    if m.get("attachments") or m.get("mentions"):
        return "an email can't have an attachment or a mention"
    if mail["account"].casefold() != block["account"].casefold():
        return "the draft is from another account than email.account"
    return None


def reason_of(out):
    """The fixed sentence for the code in the sender's last line. No other text of it is ever shown."""
    return REASONS.get(code_of(out))


def may_go_again(out):
    """The one retry an approval has after `not sent` is only for a run that never asked Gmail to send."""
    try:
        return json.loads(out.splitlines()[-1])["asked"] is False
    except (ValueError, IndexError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def code_of(out):
    try:
        code = json.loads(out.splitlines()[-1]).get("reason")
        return code if code in REASONS else None
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


# ---- the approved snapshot ------------------------------------------------------------------------------------

BOUND = ("id", "app", "threadId", "chatId", "bodyHash", "email", "subject", "destination", "attachments", "mentions", "members")


def load(path):
    """(snapshot folder, text, email object, subject, chatId), only while the outbox holds the snapshot for a spent
    approval whose row in approvals.jsonl says the same in every field that is sent."""
    folder = os.path.dirname(os.path.abspath(path))
    try:
        with open(path, encoding="utf-8") as f:
            ap = json.load(f)
        with open(os.path.join(folder, ".lease"), "rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise NotSent("not-approved")  # nobody holds it
            except BlockingIOError:
                jira.inherited(lease)
        last = None
        with open(os.path.join(os.path.dirname(folder), "approvals.jsonl"), "rb") as f:
            for line in f:
                with contextlib.suppress(ValueError, RecursionError):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("approval") == ap["approval"]:
                        last = row
        with open(os.path.join(folder, "body"), "rb") as f:
            body = f.read()
        if not (last and last.get("used") is True and not last.get("outcome") and last["fingerprint"] == ap["fingerprint"]
                and ap["app"] == "email" and all(last.get(k) == ap.get(k) for k in BOUND)
                and hashlib.sha256(body).hexdigest() == ap["bodyHash"]):
            raise NotSent("not-approved")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise NotSent("not-approved")
    mail, subject = ap.get("email"), ap.get("subject")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NotSent("draft")
    if (problem(mail) or subject_problem(subject) or text_problem(text) or ap["threadId"] != key(mail)
            or ap.get("destination") != label(mail) or ap.get("attachments") or ap.get("mentions") or ap.get("members")):
        raise NotSent("draft")
    return folder, text, mail, subject, ap.get("chatId")


def settings(mail, chat):
    """The email block, read again now: still on, and still the account and address the card was shown for."""
    try:
        with open(jira.config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
        block, send = cfg.get("email"), cfg.get("send") or {}
        on = (cfg.get("switches") or {}).get("email") is True and send.get("enabled") is True and "email" in send.get("builtin", [])
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        raise NotSent("config")
    if not on:
        raise NotSent("off")
    if settings_error(block):
        raise NotSent("config")
    if chat_id(block, mail) != chat or block["account"].casefold() != mail["account"].casefold():
        raise NotSent("changed")
    return block


# ---- the message ---------------------------------------------------------------------------------------------

def encoded_subject(subject):
    """Plain ASCII as it is; anything else, and anything a mail app would decode into other words, as RFC 2047 words."""
    if subject.isascii() and "=?" not in subject and len(subject) <= 70:
        return subject
    words, part = [], b""
    for char in subject:
        if len(part) + len(char.encode("utf-8")) > 42:
            words.append(part)
            part = b""
        part += char.encode("utf-8")
    return "\r\n ".join("=?utf-8?b?%s?=" % base64.b64encode(x).decode("ascii") for x in words + [part])


def message(mail, subject, text, message_id):
    """The whole email. Every value in a header was checked by problem() and subject_problem(), so none holds a line end."""
    lines = ["From: " + mail["account"], "To: " + ",\r\n ".join(mail["to"])]
    if mail["cc"]:
        lines.append("Cc: " + ",\r\n ".join(mail["cc"]))
    lines += ["Subject: " + encoded_subject(subject), "Date: " + email.utils.formatdate(localtime=True),
              "Message-ID: " + message_id]
    if mail["replyMessage"]:
        lines += ["In-Reply-To: " + mail["replyMessage"], "References: " + mail["replyMessage"]]
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "Content-Transfer-Encoding: base64", ""]
    body = re.sub(r"\r\n?|\n", "\r\n", text.rstrip("\r\n")) + "\r\n"  # only these end a line; the card shows any other mark
    coded = base64.b64encode(body.encode("utf-8")).decode("ascii")
    lines += [coded[i:i + 76] for i in range(0, len(coded), 76)]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


# ---- Gmail ---------------------------------------------------------------------------------------------------

def limit(name, most):
    """A wait in seconds. The tests shorten it (FLEET_GMAIL_...); nothing makes it longer."""
    with contextlib.suppress(ValueError):
        return min(most, max(0.1, float(os.environ.get(name, ""))))
    return most


def connected(api, wait):
    """An open connection to Gmail only: http.client follows no redirect and takes no proxy from the environment."""
    u = urllib.parse.urlsplit(api)
    conn = (http.client.HTTPSConnection(u.hostname, u.port, timeout=CONNECT_TIMEOUT, context=ssl.create_default_context())
            if u.scheme == "https" else http.client.HTTPConnection(u.hostname, u.port, timeout=CONNECT_TIMEOUT))
    try:
        conn.connect()
        conn.sock.settimeout(limit("FLEET_GMAIL_SEND_TIMEOUT", wait))
    except BaseException:
        conn.close()
        raise
    return conn


def answered(conn):
    """(status, JSON object) of a complete answer. Raises for a cut-off one and for anything that isn't one object."""
    r = conn.getresponse()
    raw = r.read(MOST_ANSWER)
    if r.length or not r.isclosed():
        raise ValueError("incomplete")
    got = json.loads(raw.decode("utf-8"))
    if not isinstance(got, dict):
        raise ValueError("not an object")
    return r.status, got


def get(api, path, authorization):
    conn = connected(api, READ_TIMEOUT)
    try:
        conn.request("GET", "/gmail/v1/users/me/" + path, headers={
            "Authorization": authorization, "Accept": "application/json", "User-Agent": jira.USER_AGENT})
        return answered(conn)
    finally:
        conn.close()


def check_account(api, authorization, account):
    """The token's own mailbox is the account on the card. Nothing has been sent when this raises."""
    try:
        status, got = get(api, "profile", authorization)
    except Exception:
        raise NotSent("no-answer")
    if status == 401:
        raise NotSent("http-401")
    if status != 200 or not isinstance(got.get("emailAddress"), str):
        raise NotSent("no-account")
    if got["emailAddress"].casefold() != account.casefold():
        raise NotSent("wrong-account")


def post(api, authorization, payload):
    """One POST, never repeated. The id Gmail gave the email, or None when the answer doesn't prove anything. Raises NotSent
    while no byte of the request has left, or when Gmail's own complete error object says it refused."""
    try:
        conn = connected(api, ANSWER_TIMEOUT)
    except Exception:
        raise NotSent("no-answer")
    try:
        conn.request("POST", "/gmail/v1/users/me/messages/send", body=payload, headers={
            "Authorization": authorization, "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": jira.USER_AGENT})
        status, got = answered(conn)
    except Exception:  # anything from the first byte on
        return None
    finally:
        conn.close()
    code = "http-%d" % status
    error = got.get("error")
    if status in (400, 401, 403, 404, 429) and isinstance(error, dict) and error.get("code") == status:
        raise NotSent(code)
    return got["id"] if status == 200 and gmail_id(got.get("id")) else None


def gmail_id(value):
    return isinstance(value, str) and bool(THREAD.fullmatch(value))


def decoded(value):
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except (ValueError, LookupError, email.errors.MessageError):
        return None


def is_the_email(got, mail, subject):
    """The message Gmail shows is in Sent and is the approved one: account, To, Cc, no Bcc, subject and thread."""
    try:
        if "SENT" not in got["labelIds"] or "DRAFT" in got["labelIds"]:
            return False
        if mail["replyThread"] and got["threadId"] != mail["replyThread"]:
            return False
        seen = {}
        for h in got["payload"]["headers"]:
            seen.setdefault(h["name"].casefold(), []).append(h["value"])

        def addresses(name):
            values = seen.get(name, [])
            return None if len(values) > 1 else [x.casefold() for _, x in email.utils.getaddresses(values)]
        return (addresses("from") == [mail["account"].casefold()] and addresses("to") == [x.casefold() for x in mail["to"]]
                and addresses("cc") == [x.casefold() for x in mail["cc"]] and "bcc" not in seen
                and len(seen.get("subject", [])) == 1 and subject in (seen["subject"][0], decoded(seen["subject"][0])))
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def proven(api, authorization, mail, subject, message_id, gid):
    """The Gmail id of the email once it is found in Sent, else None. It asks for this one message only: by its id, or, when
    the answer was lost, by the Message-ID it was sent with. Gmail refuses that search to a token with gmail.metadata, and
    then the send stays unclear. It never guesses by subject or time."""
    end = time.monotonic() + limit("FLEET_GMAIL_PROOF_WAIT", PROOF_WAIT)
    pause = 0.2
    while True:
        with contextlib.suppress(Exception):  # a read that failed says nothing; the next one may
            if gid is None:
                status, got = get(api, "messages?" + urllib.parse.urlencode(
                    {"q": "rfc822msgid:" + message_id.strip("<>"), "maxResults": 2}), authorization)
                if status in (400, 401, 403):
                    return None
                found = got.get("messages") or []
                if status == 200 and len(found) == 1 and gmail_id(found[0]["id"]):
                    gid = found[0]["id"]
            if gid is not None and time.monotonic() < end:  # a late search leaves no time for this read
                status, got = get(api, "messages/%s?%s" % (gid, urllib.parse.urlencode([("format", "metadata")] + [
                    ("metadataHeaders", x) for x in ("From", "To", "Cc", "Bcc", "Subject")])), authorization)
                if status in (400, 401, 403):
                    return None
                if status == 200 and got.get("id") == gid and is_the_email(got, mail, subject):
                    return gid
        if time.monotonic() + pause >= end:
            return None
        time.sleep(pause)
        pause = min(pause * 1.6, 4)


def main(argv):
    asked = False
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, text, mail, subject, chat = load(argv[0])
        block = settings(mail, chat)
        api = api_of(block.get("api"))
        authorization = "Bearer " + jira.token_of(block["auth"])["token"]
        if not authorization.isascii() or not authorization.isprintable():
            raise NotSent("no-token")
        check_account(api, authorization, mail["account"])
        message_id = "<%s@%s>" % (uuid.uuid4(), mail["account"].split("@")[1])
        payload = {"raw": base64.urlsafe_b64encode(message(mail, subject, text, message_id)).decode("ascii")}
        if mail["replyThread"]:
            payload["threadId"] = mail["replyThread"]
        payload = json.dumps(payload).encode("ascii")
        settings(mail, chat)  # the token and the account took a moment: a switch turned off since then still counts
        try:
            jira.write(folder, "started", "")
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have sent it; only the human can say
        asked = True
        gid = post(api, authorization, payload)
    except NotSent as e:
        print(json.dumps({"ok": False, "sent": False, "reason": str(e), "asked": asked and str(e) != "no-answer"}))
        return NOT_SENT
    except Exception:
        if asked:  # post() lets out nothing but NotSent; should it ever, nobody knows what was sent
            return UNCLEAR
        print(json.dumps({"ok": False, "sent": False, "reason": "failed", "asked": False}))
        return NOT_SENT
    try:
        gid = proven(api, authorization, mail, subject, message_id, gid)
    except Exception:
        gid = None
    if gid is None:
        return UNCLEAR
    print(json.dumps({"ok": True, "messageId": "gmail:" + gid}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
