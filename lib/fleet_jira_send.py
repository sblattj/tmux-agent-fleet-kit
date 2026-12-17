"""The outbox's own sender for Jira: one approved draft becomes one comment on its issue (issue #709).

The outbox's send verb starts it with the private snapshot of an approval that is already spent, the same way it starts the
Messages sender. It posts the approved text once, as Jira wiki markup, to `<api>/rest/api/2/issue/<KEY>/comment` and
follows nothing: no redirect, no proxy from the environment, no other origin.

The token is a credential reference in outbox.json (jira.auth.token: `keychain:NAME` or `cmd:ARGV`, never `env:` and never
a value). It is resolved here, in this process only, from the reference's stdout, and goes in the Authorization header
and nowhere else: not in argv, the environment, a log, a file or what this prints. What the server answers is never
passed on either; only fixed reason codes are.

  exit 0  sent, proven: {"ok": true, "messageId": "jira-comment:<id>"}
  exit 3  nothing was sent, proven: it stopped before a byte of the request was written, or the server gave a complete
          4xx answer. {"ok": false, "sent": false, "reason": CODE}
  exit 4  unclear: the request was written and nothing proves what came of it (a timeout, a reset, a 3xx or 5xx, a 2xx
          that names no comment). Never retried.

usage: fleet_jira_send.py APPROVAL_FILE
"""
import base64
import contextlib
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import unicodedata
import urllib.parse

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

BUILTIN = "builtin:jira"  # stands for this file in the settings an approval is bound to, so a moved kit changes nothing
NOT_SENT, UNCLEAR = 3, 4
CONNECT_TIMEOUT, ANSWER_TIMEOUT = 15, 45  # seconds; together below the outbox's 120
MAX_BODY = 32000  # Jira refuses a comment above 32767 characters; the converted text has to fit with room to spare
USER_AGENT = "fleet-outbox"
KEY = re.compile(r"[A-Z][A-Z0-9_]{0,49}-[1-9][0-9]{0,9}")
AUTH_TYPES = ("basic", "bearer")
TOKEN_SCHEMES = ("keychain", "cmd")

REASONS = {
    "not-approved": "this isn't an approved send that is running",
    "text": "the text is empty, isn't UTF-8 or has control characters",
    "too-long": "the text is longer than a Jira comment can be",
    "target": "the thread id isn't a Jira issue key (like ABC-12)",
    "attachments": "the Jira sender can't send attachments",
    "no-host": "outbox.json has no usable jira.api (an https:// address; plain http only to this machine)",
    "host-changed": "jira.api in outbox.json changed since the card was shown",
    "no-auth": "outbox.json has no usable jira.auth (type basic or bearer, token keychain: or cmd:)",
    "no-token": "the Jira token didn't resolve; AUTH was asked for it",
    "no-answer": "the Jira server couldn't be reached, so nothing was sent",
    "read-failed": "the Jira server answered the read with an error, so nothing was sent",
    "http-400": "Jira refused the comment as malformed (400)",
    "http-401": "Jira refused the token (401); AUTH was asked for it",
    "http-403": "Jira says this account may not comment on that issue (403)",
    "http-404": "Jira has no issue with that key, or this account can't see it (404)",
    "http-413": "Jira refused the comment as too large (413)",
    "http-429": "Jira is rate limiting this account (429); nothing was posted",
    "http-4xx": "Jira refused the comment with a 4xx answer",
    "failed": "the Jira sender failed before it posted",
    "sender-changed": "jira.sender in outbox.json changed since the card was shown",
    "command-refused": "the jira.sender command says it posted nothing",
}
AUTH_ASK = {"no-token": "outbox jira send: the Jira token reference in outbox.json (jira.auth.token) did not resolve",
            "http-401": "outbox jira send: the Jira server refused the token from outbox.json (jira.auth.token)"}


class NotSent(Exception):
    pass


# ---- settings ---------------------------------------------------------------------------------------------------------

def loopback(host):
    if host == "localhost":
        return True
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(host).is_loopback
    return False


def api_of(value):
    """The configured API origin as https://host[:port] (http only to this machine), or None."""
    if not isinstance(value, str):
        return None
    try:
        u = urllib.parse.urlsplit(value.strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("https", "http") or not u.hostname or u.username or u.password or u.query or u.fragment:
        return None
    if u.path.strip("/") or (u.scheme == "http" and not loopback(u.hostname)):
        return None
    host = "[%s]" % u.hostname if ":" in u.hostname else u.hostname
    return "%s://%s%s" % (u.scheme, host, ":%d" % port if port else "")


def auth_ok(auth):
    """True for {"type": basic|bearer, "token": keychain:/cmd: reference[, "user": ...]}. Never resolves anything."""
    if not isinstance(auth, dict) or set(auth) - {"type", "user", "token"} or auth.get("type", "bearer") not in AUTH_TYPES:
        return False
    token = auth.get("token")
    if not (isinstance(token, str) and token.split(":", 1)[0] in TOKEN_SCHEMES and token.split(":", 1)[-1].strip()
            and ":" in token):
        return False
    if auth.get("type", "bearer") == "basic":
        user = auth.get("user")
        return isinstance(user, str) and bool(user.strip()) and not user.startswith("env:")
    return "user" not in auth


SENDERS = ("rest", "mcp", "command")  # issue #724: how an approved draft goes out; rest is this file
PLACEHOLDER = re.compile(r"\{[^{}]*\}")
COMMAND_FIELDS = {"command": ("{approval_file}", "{issue}"), "readback": ("{issue}", "{comment_id}")}


def template_error(name, argv):
    """Why jira.sender.command or .readback can't be run, or None. Only the named placeholders are filled, so nothing
    else (a token above all) can reach its argv from here."""
    allowed = COMMAND_FIELDS[name]
    if not (isinstance(argv, list) and argv and all(isinstance(x, str) and x for x in argv)):
        return "jira.sender.%s must be an argv list" % name
    found = {m for x in argv for m in PLACEHOLDER.findall(x)}
    if found - set(allowed):
        return "jira.sender.%s takes only %s" % (name, " and ".join(allowed))
    if name == "readback" and found != set(allowed):
        return "jira.sender.readback must pass {issue} and {comment_id}"
    if name == "command" and "{approval_file}" not in found:
        return "jira.sender.command must pass {approval_file}"
    return None


def sender_of(block):
    """rest, mcp or command for a usable jira block (issue #724); rest when the block says nothing."""
    sender = block.get("sender", "rest") if isinstance(block, dict) else "rest"
    return "command" if isinstance(sender, dict) else sender


def settings_error(block):
    """Why outbox.json's jira block can't be used, or None. The text names keys only, never a value."""
    if not isinstance(block, dict):
        return "jira must be an object with api and auth"
    if set(block) - {"api", "auth", "sender"}:
        return "jira takes only api, auth and sender"
    if not api_of(block.get("api")):
        return REASONS["no-host"]
    sender = block.get("sender", "rest")
    if isinstance(sender, dict):
        if set(sender) != {"command", "readback"}:
            return "jira.sender must be rest, mcp or {\"command\": [...], \"readback\": [...]}"
        return template_error("command", sender["command"]) or template_error("readback", sender["readback"])
    if sender not in ("rest", "mcp"):
        return "jira.sender must be rest, mcp or {\"command\": [...], \"readback\": [...]}"
    if sender == "rest" and not auth_ok(block.get("auth")):
        return REASONS["no-auth"]
    return None


def target(api, key):
    """What a card binds: the issue's own address on the configured host. None when either is unusable."""
    api = api_of(api)
    return "%s/browse/%s" % (api, key) if api and isinstance(key, str) and KEY.fullmatch(key) else None


def kind(chat):
    """The "Goes to" line of a card for a bound Jira target, or None for anything else."""
    m = re.fullmatch(r"(https?://[^/\s]+)/browse/(%s)" % KEY.pattern, chat or "")
    return m and "Jira issue %s on %s" % (m[2], urllib.parse.urlsplit(m[1]).hostname)


def refusal(block, m=None):
    """Why this fleet or this draft can't use the sender, or None. Starts no process and resolves no token."""
    why = settings_error(block)
    if why or m is None:
        return why
    if m.get("source") == "adapter":
        return "this draft lives in the chat adapter, and the Jira sender can't send it"
    if m.get("attachments"):
        return REASONS["attachments"]
    if not (isinstance(m.get("threadId"), str) and KEY.fullmatch(m["threadId"])):
        return "%s; add the draft with --thread set to the issue key" % REASONS["target"]
    return None


def reason_of(out):
    """The fixed sentence for the code in the sender's last line. No other text of it is ever shown."""
    try:
        return REASONS.get(json.loads(out.splitlines()[-1]).get("reason"))
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


def code_of(out):
    try:
        code = json.loads(out.splitlines()[-1]).get("reason")
        return code if code in REASONS else None
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


def config_path():
    import fleet_whosaid_version  # one rule for where outbox.json lives
    return fleet_whosaid_version.config_path()


def read_block():
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError, RecursionError):
        raise NotSent("no-host")
    return cfg.get("jira") if isinstance(cfg, dict) else None


# ---- markdown to Jira wiki markup ----------------------------------------------------------------------------------

# Characters Jira's wiki renderer reads as markup. Each is escaped with a backslash; a backslash itself becomes an entity,
# because two backslashes are a line break in Jira.
SPECIAL = set("{}[]|*_+^~?-#!")


def escape(text):
    out = []
    for c in text:
        if c == "\\":
            out.append("&#92;")
        elif c in SPECIAL:
            out.append("\\" + c)
        else:
            out.append(c)
    return "".join(out)


def link_target(url):
    """A link target as Jira reads it: | and ] would end it, a space would split it."""
    return url.replace("|", "%7C").replace("]", "%5D").replace("[", "%5B").replace(" ", "%20")


INLINE = re.compile(r"`([^`\n]+)`|\[([^\]\n]+)\]\(((?:https?://|mailto:)[^\s)]+)\)|\*\*(\S(?:[^\n]*?\S)?)\*\*"
                    r"|(?<![\w*])\*(\S(?:[^*\n]*?\S)?)\*(?![\w*])|(?<![\w_])_(\S(?:[^_\n]*?\S)?)_(?![\w_])"
                    r"|<?((?:https?://)[^\s<>()]+[^\s<>().,;:!?'\"])>?")


def inline(line):
    out, at = [], 0
    for m in INLINE.finditer(line):
        out.append(escape(line[at:m.start()]))
        code, label, url, bold, em1, em2, bare = m.groups()
        if code is not None:
            out.append("{{%s}}" % escape(code))
        elif label is not None:
            out.append("[%s|%s]" % (escape(label), link_target(url)))
        elif bold is not None:
            out.append("*%s*" % inline(bold))
        elif em1 is not None or em2 is not None:
            out.append("_%s_" % inline(em1 if em1 is not None else em2))
        else:
            out.append("[%s]" % link_target(bare))
        at = m.end()
    out.append(escape(line[at:]))
    return "".join(out)


def to_jira(text):
    """The Markdown people write in a chat message as Jira wiki markup: links kept, bold, italic, code, fences, bullets,
    numbered lists and headings. Every other markup character is escaped, so the comment says what was approved."""
    lines, out, fence = text.replace("\r\n", "\n").split("\n"), [], None
    for line in lines:
        opener = re.match(r"\s*(```|~~~)", line)
        if fence is not None:
            if opener and line.strip() == fence:
                out.append("{noformat}")
                fence = None
            else:
                out.append(line.replace("{noformat}", "{noformat\u200b}"))  # the one thing that would end the block
            continue
        if opener:
            fence = opener[1]
            out.append("{noformat}")
            continue
        m = re.match(r"(#{1,6})[ \t]+(.*)", line)
        if m:
            out.append("h%d. %s" % (len(m[1]), inline(m[2].rstrip().rstrip("#").rstrip())))
            continue
        m = re.match(r"([ \t]*)[-*+][ \t]+(.*)", line)
        if m:
            out.append("%s %s" % ("*" * (1 + len(m[1].expandtabs(2)) // 2), inline(m[2])))
            continue
        m = re.match(r"([ \t]*)[0-9]{1,9}[.)][ \t]+(.*)", line)
        if m:
            out.append("%s %s" % ("#" * (1 + len(m[1].expandtabs(2)) // 2), inline(m[2])))
            continue
        m = re.match(r">[ \t]?(.*)", line)
        if m:
            out.append("bq. %s" % inline(m[1]))
            continue
        out.append(inline(line))
    if fence is not None:
        out.append("{noformat}")
    return "\n".join(out).strip("\n")


# ---- reading the comment back (issue #724) -------------------------------------------------------------------

WIKI_MARKERS = re.compile(r"(?m)^[ \t]*(?:h[1-6]\.|bq\.)[ \t]+|\{(?:noformat|code)(?::[^}]*)?\}")
URL = re.compile(r"(?:https?://|mailto:)[^\s|\]\[)(<>\"]+")
WORD = re.compile(r"[^\W_]+")  # an underscore is markup in both, so it splits words


def words(text):
    """What a comment says, whatever markup it came back in: its links and its words, in order. Markdown, Jira wiki
    markup and plain text of one message give the same list; a changed, dropped or added word or link does not."""
    import html
    text = unicodedata.normalize("NFKC", html.unescape(text or "")).replace("\u200b", "")
    text = WIKI_MARKERS.sub(" ", text)
    out, at = [], 0
    for m in URL.finditer(text):
        out += WORD.findall(text[at:m.start()])
        out.append(m[0].rstrip(".,;:!?'"))
        at = m.end()
    return out + WORD.findall(text[at:])


def same_text(approved, readback):
    """True when the comment read back says what the approved Markdown says (see words)."""
    return isinstance(readback, str) and bool(readback.strip()) and words(approved) == words(readback)


COMMENT_ID = re.compile(r"[0-9]{1,20}")


# ---- the approved snapshot ----------------------------------------------------------------------------------------

def inherited(lease):
    """The outbox's own open lease, passed on to this process: while this runs, the attempt counts as running."""
    want = os.fstat(lease.fileno())
    for name in os.listdir("/dev/fd"):
        with contextlib.suppress(OSError, ValueError):
            fd = int(name)
            if fd != lease.fileno() and os.path.samestat(os.fstat(fd), want):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # works only on the open file that holds the lock
                return fd
    raise NotSent("not-approved")


def load(path):
    """The approved text and issue, only while the outbox holds the snapshot for a spent approval."""
    folder = os.path.dirname(os.path.abspath(path))
    try:
        with open(path, encoding="utf-8") as f:
            ap = json.load(f)
        with open(os.path.join(folder, ".lease"), "rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise NotSent("not-approved")  # nobody holds it
            except BlockingIOError:
                inherited(lease)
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
                and last.get("fingerprint") == ap["fingerprint"] and ap["app"] == "jira"
                and last.get("threadId") == ap["threadId"] and last.get("chatId") == ap["chatId"]
                and last.get("bodyHash") == ap["bodyHash"]
                and hashlib.sha256(body).hexdigest() == ap["bodyHash"]):
            raise NotSent("not-approved")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise NotSent("not-approved")
    if ap.get("attachments"):
        raise NotSent("attachments")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NotSent("text")
    if not text.strip() or any(unicodedata.category(c) == "Cc" and c not in "\n\r\t" for c in text):
        raise NotSent("text")
    if not (isinstance(ap["threadId"], str) and KEY.fullmatch(ap["threadId"])):
        raise NotSent("target")
    return folder, text, ap["threadId"], ap["chatId"]


def token_of(auth):
    """The token, from the reference's stdout. Raises NotSent("no-token"); nothing about the value is ever shown."""
    import fleet_watch_creds as creds
    try:
        got = creds.resolve_auth(dict(auth, type=auth.get("type", "bearer")), env={})
    except (creds.Refused, OSError, ValueError):
        raise NotSent("no-token")
    if not got.get("token") or any(c in got["token"] for c in "\r\n"):
        raise NotSent("no-token")
    return got


def header(auth, got):
    if auth.get("type", "bearer") == "basic":
        raw = ("%s:%s" % (got.get("user") or "", got["token"])).encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")
    return "Bearer " + got["token"]


def answer_timeout():
    try:
        return min(ANSWER_TIMEOUT, max(.1, float(os.environ["FLEET_JIRA_SEND_TIMEOUT"])))  # shorter only, for tests
    except (KeyError, ValueError):
        return ANSWER_TIMEOUT


def write(folder, name, text):
    path = os.path.join(folder, name)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(text.encode("utf-8"))
    return path


def post(api, key, body, authorization):
    """One POST. Everything up to the connect is proven not sent; from the first byte written, only the answer counts."""
    u = urllib.parse.urlsplit(api)
    kind_ = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = kind_(u.hostname, u.port, timeout=CONNECT_TIMEOUT)
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            raise NotSent("no-answer")
        conn.sock.settimeout(answer_timeout())
        payload = json.dumps({"body": body}).encode("utf-8")
        try:
            conn.request("POST", "/rest/api/2/issue/%s/comment" % key, body=payload, headers={
                "Authorization": authorization, "Content-Type": "application/json", "Accept": "application/json",
                "User-Agent": USER_AGENT})
            r = conn.getresponse()
            raw = r.read(1 << 20)
            status = r.status
            if 400 <= status < 500:
                code = "http-%d" % status if "http-%d" % status in REASONS else "http-4xx"
            elif 200 <= status < 300:
                got = json.loads(raw.decode("utf-8"))
                cid = got.get("id") if isinstance(got, dict) else None
                if not (isinstance(cid, (str, int)) and not isinstance(cid, bool)
                        and re.fullmatch(r"[0-9]{1,20}", str(cid))):
                    return UNCLEAR
                print(json.dumps({"ok": True, "messageId": "jira-comment:%s" % cid}))
                return 0
            else:
                return UNCLEAR  # a 3xx or 5xx: it may have been posted before the server answered
        except Exception:  # anything after the first byte: only the human can say what came of it
            return UNCLEAR
        raise NotSent(code)  # a complete 4xx answer: Jira refused it, nothing was posted
    finally:
        conn.close()


def comments(api, key, authorization, most):
    """The issue's newest comments and how many it has (#890, the reply check). One GET; NotSent when it can't be read."""
    u = urllib.parse.urlsplit(api)
    kind_ = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = kind_(u.hostname, u.port, timeout=CONNECT_TIMEOUT)
    try:
        try:
            conn.connect()
            conn.sock.settimeout(answer_timeout())
            conn.request("GET", "/rest/api/2/issue/%s/comment?orderBy=-created&maxResults=%d" % (key, most), headers={
                "Authorization": authorization, "Accept": "application/json", "User-Agent": USER_AGENT})
            r = conn.getresponse()
            raw = r.read((8 << 20) + 1)
        except (OSError, http.client.HTTPException):
            raise NotSent("no-answer")
        if r.status != 200:
            code = "http-%d" % r.status
            raise NotSent(code if code in REASONS else "http-4xx" if 400 <= r.status < 500 else "read-failed")
        try:
            got = json.loads(raw.decode("utf-8"))
            rows, total = got["comments"], got["total"]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise NotSent("no-answer")
        if len(raw) > 8 << 20 or type(total) is not int or not (
                isinstance(rows, list) and all(isinstance(x, dict) for x in rows)):
            raise NotSent("no-answer")
        return rows, total
    finally:
        conn.close()


def main(argv):
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, text, key, chat = load(argv[0])
        block = read_block()
        why = settings_error(block)
        if why or sender_of(block) != "rest":  # issue #724: another sender was set after the card; nothing goes out
            raise NotSent("no-host" if why == REASONS["no-host"] else "no-auth" if why else "sender-changed")
        if target(block["api"], key) != chat:
            raise NotSent("host-changed")  # the card named another host; the outbox checks this too
        body = to_jira(text)
        if len(body) > MAX_BODY:
            raise NotSent("too-long")
        authorization = header(block["auth"], token_of(block["auth"]))
        try:
            write(folder, "started", "")
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have posted; only the human can say what came of it
        return post(api_of(block["api"]), key, body, authorization)
    except NotSent as e:
        code = str(e)
    except Exception:  # post() lets nothing out once the request may have been written
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
