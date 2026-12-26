"""The outbox's own sender for Jira: one approved draft becomes one comment on its issue (issue #709).

The outbox's send verb starts it with the private snapshot of an approval that is already spent, the same way it starts the
Messages sender. It posts the approved text once and follows nothing: no redirect, no proxy from the environment, no
other origin. On Jira Cloud (jira.deployment cloud, or an *.atlassian.net api) it posts an ADF doc to
`<api>/rest/api/3/issue/<KEY>/comment` (#945); on Server/Data Center (jira.deployment server, or any other host) Jira
wiki markup to `<api>/rest/api/2/issue/<KEY>/comment`.

Mentions (#945): a Jira draft names each person as `--mention "Full Name=accountid:ID"`, bound by send N like every
mention (#731), and writes @First outside code. On Cloud each becomes an ADF mention node with that accountId. Nothing
is posted (exit 3) when an @Name has no mention (mention-loose), a mention is never used (mention-unused) or malformed
(mentions), or the Jira isn't Cloud (mentions-server: Server has no accountIds). Never a plain-text @Name.

Read-back (#945): after a 2xx that names the comment, one GET of `.../comment/<id>` on the same origin, compared with
the approved text (compared, a mention by its accountId) and written next to the snapshot as VERDICT (match, or a code
of READBACK), so the send verb records a difference or a failed read as sent with `sent-unverified`. A read-back never makes
a posted comment exit 3 or 4, and nothing is posted twice.

Gateway (#1046): jira.gateway, when set, is the base every request with the token goes through instead of jira.api. It is
https://api.atlassian.com/ex/jira/<cloud id>, the only address a scoped Cloud API token answers on, and nothing else (that
path on this machine, for tests). jira.api stays the site the card names. Before the token is resolved, that site is asked
for its own cloud id, with no token (site_cloud_id); a gateway for another id, or an id that can't be read, sends nothing
and the draft goes by copy. The gateway is part of what a card binds, so another one needs a new card. `fleet outbox
jira-check ID [--probe]` is the dry run: what this sender would do with a draft, posting nothing.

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
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

BUILTIN = "builtin:jira"  # stands for this file in the settings an approval is bound to, so a moved kit changes nothing
NOT_SENT, UNCLEAR = 3, 4
CONNECT_TIMEOUT, ANSWER_TIMEOUT = 15, 45  # seconds; together below the outbox's 120
READBACK_CONNECT, READBACK_ANSWER = 5, 10  # the read-back after a post (#945): all four stay below the outbox's 120
VERDICT = "readback"  # match or a READBACK code, in the snapshot folder while the send verb runs (#724, #945)
MAX_BODY = 32000  # Jira refuses a comment above 32767 characters; the converted text has to fit with room to spare
USER_AGENT = "fleet-outbox"
KEY = re.compile(r"[A-Z][A-Z0-9_]{0,49}-[1-9][0-9]{0,9}")
TO_ISSUE = re.compile(r"jira:(%s)" % KEY.pattern)  # issue #978: a To that is an issue's address, and nothing else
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
    "gateway-changed": "jira.gateway in outbox.json changed since the card was shown",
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
    "no-gateway": "the gateway address can't be used (only https://api.atlassian.com/ex/jira/<cloud id>), so nothing was sent",
    "site-unread": "the cloud id of jira.api can't be read, so nothing was sent",
    "wrong-site": "the gateway address names another site than jira.api, so nothing was sent",
    # issue #945: an @mention is a real one by Jira accountId, or the draft isn't sent; never a plain-text @Name
    "mentions": "a --mention of this Jira draft isn't \"Full Name=accountid:ID\", or two of them share a first name",
    "mention-loose": "the text has an @Name that no --mention covers, so it would post as plain text and ping nobody",
    "mention-unused": "a --mention names someone the text never @mentions by first name",
    "mentions-server": "this Jira isn't Cloud (jira.deployment server, or not an atlassian.net host), and only Cloud "
                       "takes an @mention by accountId",
    "mentions-mcp": "the Atlassian MCP path can't be proven to make a real @mention, so a Jira draft with mentions "
                    "goes by another sender",
    "mentions-command": "the jira.sender command doesn't take {mentions_file}, so it can't make the @mentions",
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


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
GATEWAY_HOST = "api.atlassian.com"  # where a scoped Cloud API token answers


def gateway_of(value):
    """(origin, path prefix, cloud id) of https://api.atlassian.com/ex/jira/<cloud id>, or of that path on this machine
    (tests), else None. No other host is a gateway."""
    if not isinstance(value, str):
        return None
    try:
        u = urllib.parse.urlsplit(value.strip())
        u.port
    except ValueError:
        return None
    path = u.path[:-1] if u.path.endswith("/") else u.path
    got = re.fullmatch(r"/ex/jira/([^/]+)", path)
    if not got or not UUID.fullmatch(got[1]) or u.query or u.fragment:
        return None
    if u.netloc.lower() == GATEWAY_HOST and u.scheme == "https":
        return "https://" + GATEWAY_HOST, path, got[1].lower()
    origin = api_of("%s://%s" % (u.scheme, u.netloc))
    return (origin, path, got[1].lower()) if origin and loopback(u.hostname) else None


def site_cloud_id(api):
    """The cloud id the configured site says it has, or None: one GET with no token, no redirect and no proxy."""
    conn = connection(api, 4)
    try:
        conn.connect()
        conn.sock.settimeout(min(4, answer_timeout()))
        conn.request("GET", "/_edge/tenant_info", headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        r = conn.getresponse()
        raw = r.read((64 << 10) + 1)
        got = json.loads(raw.decode("utf-8")) if r.status == 200 and len(raw) <= 64 << 10 else None
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None
    finally:
        conn.close()
    cid = got.get("cloudId") if isinstance(got, dict) else None
    return cid.lower() if isinstance(cid, str) and UUID.fullmatch(cid) else None


def own_gateway(block):
    """jira.gateway of the block, for site_problem and authorize: None when it isn't set. A null is a gateway that can't
    be used, not a missing one."""
    return (block["gateway"] or "") if isinstance(block, dict) and "gateway" in block else None


def via(block):
    """What a card binds of jira.gateway, or None when requests go to jira.api."""
    got = gateway_of(own_gateway(block))
    return got[0] + got[1] if got else None


def site_problem(block, gateway=None):
    """The REASONS code that keeps the token from the configured Jira, through `gateway` when given, or None. It never
    resolves the token, and without a gateway it makes no request."""
    api = api_of(block.get("api")) if isinstance(block, dict) else None
    if not api:
        return "no-host"
    if gateway is None:
        return None
    got = gateway_of(gateway)
    if not got:
        return "no-gateway"
    site = site_cloud_id(api)
    if site is None:
        return "site-unread"
    return None if site == got[2] else "wrong-site"


def authorize(block, gateway=None):
    """(origin, path prefix, Authorization value) for the configured Jira, through `gateway` when given. The token is
    resolved only once the address is known to be the configured site's. NotSent with a REASONS code."""
    block = block if isinstance(block, dict) else {}
    if api_of(block.get("api")) and not auth_ok(block.get("auth")):
        raise NotSent("no-auth")
    code = site_problem(block, gateway)
    if code:
        raise NotSent(code)
    api, prefix = gateway_of(gateway)[:2] if gateway is not None else (api_of(block["api"]), "")
    return api, prefix, header(block["auth"], token_of(block["auth"]))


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
COMMAND_FIELDS = {"command": ("{approval_file}", "{issue}", "{mentions_file}"),  # {mentions_file}: optional (#945)
                  "readback": ("{issue}", "{comment_id}")}
DEPLOYMENTS = ("cloud", "server")  # issue #945: Cloud posts ADF through REST v3; Server/Data Center keeps v2 wiki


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
    """rest, mcp or command for a usable jira block (issue #724); rest when the block says nothing. A value that
    is no string or object ([] say) is "unknown": callers look the answer up in a dict, and settings_error says what's wrong."""
    sender = block.get("sender", "rest") if isinstance(block, dict) else "rest"
    if isinstance(sender, dict):
        return "command"
    return sender if isinstance(sender, str) else "unknown"


def settings_error(block):
    """Why outbox.json's jira block can't be used, or None. The text names keys only, never a value."""
    if not isinstance(block, dict):
        return "jira must be an object with api and auth"
    if set(block) - {"api", "auth", "sender", "deployment", "gateway"}:
        return "jira takes only api, auth, sender, deployment and gateway"
    if not api_of(block.get("api")):
        return REASONS["no-host"]
    if "gateway" in block and not gateway_of(block["gateway"]):
        return REASONS["no-gateway"]
    if "deployment" in block and block["deployment"] not in DEPLOYMENTS:
        return "jira.deployment must be cloud or server"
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


def settings_code(why):
    """The REASONS code of a settings_error text."""
    return next((c for c in ("no-host", "no-gateway") if why == REASONS[c]), "no-auth")


def cloud(block):
    """True when the configured Jira is Cloud (#945): jira.deployment says so, or the api host is *.atlassian.net."""
    if block.get("deployment") in DEPLOYMENTS:
        return block["deployment"] == "cloud"
    host = urllib.parse.urlsplit(api_of(block.get("api")) or "").hostname or ""
    return host.endswith(".atlassian.net")


def mentions_refusal(block, mentions):
    """The REASONS code that stops a Jira draft with these mentions on this sender, or None (#945). Needs no text."""
    if not mentions:
        return None
    try:
        jira_mentions(mentions)
    except ValueError:
        return "mentions"
    sender = sender_of(block)
    if sender == "mcp":
        return "mentions-mcp"
    if sender == "command":
        return None if any("{mentions_file}" in x for x in block["sender"]["command"]) else "mentions-command"
    return None if cloud(block) else "mentions-server"


def target(api, key):
    """What a card binds: the issue's own address on the configured host. None when either is unusable."""
    api = api_of(api)
    return "%s/browse/%s" % (api, key) if api and isinstance(key, str) and KEY.fullmatch(key) else None


def kind(chat):
    """The "Goes to" line of a card for a bound Jira target, or None for anything else."""
    m = re.fullmatch(r"(https?://[^/\s]+)/browse/(%s)" % KEY.pattern, chat or "")
    return m and "Jira issue %s on %s" % (m[2], urllib.parse.urlsplit(m[1]).hostname)


def issue_of(m):
    """The thread of a Jira draft (issue #978): its own, else the key when its To is exactly jira:KEY. A label that only
    mentions a key names no issue. Worked out at each read, so a draft saved before the fix has it too."""
    to = TO_ISSUE.fullmatch(m["chat"]) if isinstance(m.get("chat"), str) else None
    return m.get("threadId") or (to[1] if to else m.get("threadId"))


def two_issues(m):
    """Why a Jira draft whose To is jira:KEY and whose thread is another issue goes nowhere, or None."""
    to = TO_ISSUE.fullmatch(m["chat"]) if isinstance(m.get("chat"), str) else None
    if not to or not m.get("threadId") or m["threadId"] == to[1]:
        return None
    return "the To names Jira issue %s and the thread names %s; give both the same issue, or leave one out" % (
        to[1], m["threadId"])


def refusal(block, m=None):
    """Why this fleet or this draft can't use the sender, or None. Starts no process and resolves no token."""
    why = settings_error(block)
    if why or m is None:
        return why
    if m.get("source") == "adapter":
        return "this draft lives in the chat adapter, and the Jira sender can't send it"
    if m.get("attachments"):
        return REASONS["attachments"]
    if two_issues(m):
        return two_issues(m)
    key = issue_of(m)
    if not (isinstance(key, str) and KEY.fullmatch(key)):
        return "%s; add the draft with --thread set to the issue key, or --chat jira:KEY" % REASONS["target"]
    code = mentions_refusal(block, m.get("mentions"))
    return REASONS[code] if code else None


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


# ---- @mentions by accountId, and Markdown to ADF for Jira Cloud (issue #945) ------------------------------------

# A Jira draft names whom it @mentions as `--mention "Full Name=accountid:ID"`; the text's @First (outside code) is that
# person. The strings ride metadata["mentions"], so the card shows the ids and send N approves them (#731).
MENTION = re.compile(r"(\S(?:.*\S)?)=accountid:([A-Za-z0-9:_-]{1,128})")
AT_NAME = re.compile(r"(?<![\w@./:+-])@([A-Za-z][\w'-]*)")  # the same @Name as the Teams check in fleet_outbox
WIKI_MENTION = re.compile(r"\[~accountid:([A-Za-z0-9:_-]{1,128})\]")


def parse_mention(value):
    """(full name, accountId) for one `Full Name=accountid:ID`, or None."""
    m = MENTION.fullmatch(value) if isinstance(value, str) else None
    if not m or m[1].startswith("@") or not m[1].isprintable() or "=accountid:" in m[1]:
        return None
    return m[1], m[2]


def jira_mentions(raw):
    """[(full name, accountId)] in order. ValueError when one doesn't parse or two share a first name."""
    out, firsts = [], set()
    for value in raw or []:
        got = parse_mention(value)
        if not got:
            raise ValueError("not Full Name=accountid:ID")
        first = got[0].split()[0].lower()
        if first in firsts:
            raise ValueError("two mentions share a first name")
        firsts.add(first)
        out.append(got)
    return out


class Seen:
    """What a conversion did with the @Names: the accountIds it made mentions of, and the @Names it left as text."""

    def __init__(self):
        self.used, self.loose = [], []


def at_names(segment, people, seen):
    """[(plain text) | (name, accountId)] for one piece of plain text: each @First of a mention, and the rest of the
    full name right after it if the text spells it out, becomes that person; every other @Name stays text."""
    out, at = [], 0
    for hit in AT_NAME.finditer(segment):
        person = people.get(hit[1].lower())
        if not person:
            seen.loose.append("@" + hit[1])
            continue
        out.append(segment[at:hit.start()])
        end = hit.end()
        rest = person[0].split(None, 1)[1:]
        if rest and segment[end:end + 1 + len(rest[0])].lower() == " " + rest[0].lower():
            end += 1 + len(rest[0])
        out.append(person)
        seen.used.append(person[1])
        at = end
    return out + [segment[at:]]


def people_of(mentions):
    return {name.split()[0].lower(): (name, acct) for name, acct in mentions}


def _text(text, marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = [dict(x) for x in marks]
    return node


def _plain(segment, marks, people, seen):
    out = []
    for part in at_names(segment, people, seen):
        if isinstance(part, tuple):
            out.append({"type": "mention", "attrs": {"id": part[1], "text": "@" + part[0]}})
        elif part:
            out.append(_text(part, marks))
    return out


def _mark(marks, kind):
    return marks if any(x["type"] == kind for x in marks) else marks + [{"type": kind}]


def _linked(marks, href):
    return [x for x in marks if x["type"] != "link"] + [{"type": "link", "attrs": {"href": href}}]


def adf_inline(line, people, seen, marks=()):
    marks, out, at = list(marks), [], 0
    for m in INLINE.finditer(line):
        out += _plain(line[at:m.start()], marks, people, seen)
        code, label, url, bold, em1, em2, bare = m.groups()
        link = [x for x in marks if x["type"] == "link"]
        if code is not None:
            out.append(_text(code, [{"type": "code"}] + link))  # a code mark goes with a link mark only
        elif label is not None:
            seen.loose += ["@" + x for x in AT_NAME.findall(label)]  # a link's words can't hold a mention
            out.append(_text(label, _linked(marks, url)))
        elif bold is not None:
            out += adf_inline(bold, people, seen, _mark(marks, "strong"))
        elif em1 is not None or em2 is not None:
            out += adf_inline(em1 if em1 is not None else em2, people, seen, _mark(marks, "em"))
        else:
            out.append(_text(bare, _linked(marks, bare)))
        at = m.end()
    return out + _plain(line[at:], marks, people, seen)


def _para(content):
    return {"type": "paragraph", "content": content} if content else {"type": "paragraph"}


def to_adf(text, mentions=(), seen=None):
    """The Markdown of a chat message as an Atlassian Document Format doc for Jira Cloud (#945): paragraphs, links as
    link marks, bold, italic and code marks, fences as code blocks, bullets, numbered lists, headings and quotes, and
    each @First of a mention as a mention node with its accountId. Text needs no escaping in ADF."""
    seen = seen if seen is not None else Seen()
    people = people_of(mentions)
    blocks, para, lists, quote, fence, code = [], None, [], None, None, []
    for line in text.replace("\r\n", "\n").split("\n"):
        opener = re.match(r"\s*(```|~~~)", line)
        if fence is not None:
            if opener and line.strip() == fence:
                body = "\n".join(code)
                blocks.append({"type": "codeBlock", "content": [_text(body, ())]} if body else {"type": "codeBlock"})
                fence, code = None, []
            else:
                code.append(line)
            continue
        listed = re.match(r"([ \t]*)(?:([-*+])|[0-9]{1,9}[.)])[ \t]+(.*)", line)
        quoted = re.match(r">[ \t]?(.*)", line)
        if not listed:
            lists = []
        if not quoted:
            quote = None
        if opener or not line.strip() or listed or quoted or re.match(r"#{1,6}[ \t]+", line):
            para = None
        if opener:
            fence = opener[1]
            continue
        if not line.strip():
            continue
        m = re.match(r"(#{1,6})[ \t]+(.*)", line)
        if m:
            content = adf_inline(m[2].rstrip().rstrip("#").rstrip(), people, seen)
            node = {"type": "heading", "attrs": {"level": len(m[1])}}
            if content:
                node["content"] = content
            blocks.append(node)
            continue
        if listed:
            kind = "bulletList" if listed[2] else "orderedList"
            depth = len(listed[1].expandtabs(2)) // 2
            while lists and (lists[-1][1] > depth or (lists[-1][1] == depth and lists[-1][0] != kind)):
                lists.pop()
            item = {"type": "listItem", "content": [_para(adf_inline(listed[3], people, seen))]}
            if lists and lists[-1][1] == depth:
                lists[-1][2]["content"].append(item)
                continue
            node = {"type": kind, "content": [item]}
            if lists:
                lists[-1][2]["content"][-1]["content"].append(node)  # nested in the item above it
            else:
                blocks.append(node)
            lists.append((kind, depth, node))
            continue
        if quoted:
            content = adf_inline(quoted[1], people, seen)
            if quote is None:
                quote = {"type": "blockquote", "content": []}
                blocks.append(quote)
            quote["content"].append(_para(content))
            continue
        content = adf_inline(line, people, seen)
        if para is None:
            para = _para(content)
            blocks.append(para)
        elif content:
            para.setdefault("content", []).extend([{"type": "hardBreak"}] + content)
    if fence is not None:
        body = "\n".join(code)
        blocks.append({"type": "codeBlock", "content": [_text(body, ())]} if body else {"type": "codeBlock"})
    return {"type": "doc", "version": 1, "content": blocks}


def mention_problem(text, mentions):
    """The REASONS code when the text and its mentions don't make real @mentions (#945), else None: a bad mention, an
    @Name no mention covers (outside code), or a mention the text never uses."""
    try:
        people = jira_mentions(mentions)
    except ValueError:
        return "mentions"
    seen = Seen()
    to_adf(text, people, seen)
    if seen.loose:
        return "mention-loose"
    if set(acct for _, acct in people) - set(seen.used):
        return "mention-unused"
    return None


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


ADF_CARDS = ("inlineCard", "blockCard", "embedCard")  # how Cloud's editor may store a bare link
ADF_KNOWN = {"doc", "paragraph", "heading", "bulletList", "orderedList", "listItem", "blockquote", "codeBlock",  # to_adf's
             "rule", "emoji"}  # these two say no word


def adf_tokens(doc):
    """What an ADF doc says (#945): its words (see words), each link by its href where it starts, each mention by its
    accountId only (Jira may show another display name). Marks and block kinds don't count, as in words. Issue #980: a
    link Jira shows as a card says its address, and a node that to_adf never makes (an image, a status, a table) says
    something no approved text has."""
    out, buf, href = [], [], [None]

    def flush():
        out.extend(("word", w) for w in words("".join(buf)))
        buf.clear()

    def walk(node, depth=0):
        if not isinstance(node, dict) or depth > 64:
            out.append(("other", None))
            return
        kind = node.get("type")
        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        if kind == "text":
            marks = node.get("marks") if isinstance(node.get("marks"), list) else []
            link = next((m["attrs"].get("href") for m in marks if isinstance(m, dict)
                         and m.get("type") == "link" and isinstance(m.get("attrs"), dict)), None)
            if link and link != href[0]:
                flush()
                out.append(("link", link))
            href[0] = link
            buf.append(node.get("text") if isinstance(node.get("text"), str) else "")
            return
        href[0] = None
        if kind == "mention":
            flush()
            out.append(("mention", attrs.get("id")))
            return
        if kind == "hardBreak":
            buf.append("\n")
            return
        if kind in ADF_CARDS and isinstance(attrs.get("url"), str):
            flush()
            out.append(("link", attrs["url"]))
            buf.append(attrs["url"])
            flush()
            return
        if kind not in ADF_KNOWN:
            flush()
            out.append(("other", kind))
        for child in node.get("content") if isinstance(node.get("content"), list) else []:
            walk(child, depth + 1)
        buf.append("\n")

    walk(doc)
    flush()
    return out


def wiki_tokens(text):
    """words, with each Jira wiki mention [~accountid:ID] as that one accountId (#945)."""
    out, at = [], 0
    for m in WIKI_MENTION.finditer(text or ""):
        out += [("word", w) for w in words(text[at:m.start()])]
        out.append(("mention", m[1]))
        at = m.end()
    return out + [("word", w) for w in words((text or "")[at:])]


def mark_mentions(text, mentions):
    """The approved Markdown with each @First of a mention (outside code) as [~accountid:ID], for a read-back that comes
    as wiki markup or text."""
    people, seen, out, fence = people_of(mentions), Seen(), [], None
    for line in text.replace("\r\n", "\n").split("\n"):
        opener = re.match(r"\s*(```|~~~)", line)
        if fence is not None:
            fence = None if opener and line.strip() == fence else fence
            out.append(line)
            continue
        if opener:
            fence = opener[1]
            out.append(line)
            continue
        parts = re.split(r"(`[^`\n]+`)", line)
        out.append("".join(p if i % 2 else "".join(
            "[~accountid:%s]" % x[1] if isinstance(x, tuple) else x for x in at_names(p, people, seen))
            for i, p in enumerate(parts)))
    return "\n".join(out)


# Issue #980: what a read-back is compared as, and the only changes of markup a Jira round trip makes to it. Each has a
# case in test/test_outbox_jira_issue_and_proof.py (test_each_markup_change_jira_makes).
#   text   a bare link comes back as [url|url], [url](url) or [url|url|smart-link]: both sides are read as the bare link
#          a numbered list comes back without its numbers (wiki "# one"), a fence without its language ({code}): the
#          approved text is compared with them and without them, all of them or none
#   ADF    a bare link comes back as a card; a REST comment wraps the doc as its "body"
#   HTML   tags, entities, <a href>; an issue key in the text becomes an issue-link to itself
# Everything else that differs is a difference.

READBACK = {  # why a comment that was read back isn't proven to say the approved text, by what compared() says
    "differs": "the comment read back differs from the approved text",
    "links": "the comment was read back as text that leaves out a link's address, so that link can't be checked",
    "format-json": "the comment was read back as JSON that isn't a whole Jira comment, so nothing could be compared",
    "format-html": "the comment was read back as HTML that is cut off or broken, so nothing could be compared",
    "format-text": "the comment was read back as something that isn't UTF-8 text, so nothing could be compared",
    "failed": "the comment could not be read back"}
_URL = URL.pattern
TWICE = re.compile(r"\[(%s)(?:\|\1(?:\|smart-(?:link|card|embed))?\]|\]\(\1\))" % _URL)
SMART = re.compile(r"\|smart-(?:link|card|embed)\]")
LABELLED = re.compile(r"\[([^\]\n]+)\]\((%s)\)" % _URL)
ABSENT = "\ue000"  # marks the address of a labelled link inside the approved text, for left_out
HTML_VOID = {"br", "hr", "img", "wbr", "input", "col"}
HTML_BLOCKS = {"p", "div", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "table", "thead",
               "tbody", "tr", "td", "th", "br", "hr"}
HTML_TAG = re.compile(r"<(/?(?:%s|a|b|strong|i|em|u|s|del|ins|sub|sup|tt|code|span|font|img|cite))(?=[\s/>]|$)"
                      % "|".join(sorted(HTML_BLOCKS)), re.I)
JSON_START = re.compile(r"\s*(?:\{\s*[\"}]|\[\s*\{)")


def html_tokens(text, issue_links=True):
    """What rendered HTML says, as adf_tokens gives it, or None when a tag is cut off, unclosed or closed twice.
    issue_links=False: a key Jira made a link to its own issue is only that word."""
    from html.parser import HTMLParser
    out, buf, stack, links, broken = [], [], [], [], []

    def flush():
        out.extend(("word", w) for w in words("".join(buf)))
        buf.clear()

    class Reader(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = {k: v or "" for k, v in attrs}
            if tag in HTML_BLOCKS:
                self.handle_data("\n")
            if tag == "img" or not HTML_TAG.match("<%s>" % tag):  # a picture, a frame, a script: no approved text has it
                flush()
                out.append(("other", tag))
            if tag == "a":
                links.append((attrs, []))
            if tag not in HTML_VOID:
                stack.append(tag)

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)
            if tag not in HTML_VOID:
                self.handle_endtag(tag)

        def handle_endtag(self, tag):
            if tag in HTML_VOID:
                return
            if not stack or stack.pop() != tag:
                broken.append(tag)
                return
            if tag == "a":
                attrs, said = links.pop()
                said, href = "".join(said), attrs.get("href")
                key = attrs.get("data-issue-key")
                account = attrs.get("data-account-id") or attrs.get("accountid")
                if account:
                    flush()
                    out.append(("mention", account))
                    return
                own = (key and "issue-link" in attrs.get("class", "").split() and said.strip() == key
                       and (href or "").endswith("/browse/" + key))
                if href and not (own and not issue_links):
                    flush()
                    out.append(("link", href))
                self.handle_data(said)
            if tag in HTML_BLOCKS:
                self.handle_data("\n")

        def handle_data(self, data):
            (links[-1][1] if links else buf).append(data)

    reader = Reader(convert_charrefs=True)
    reader.feed(text)
    if re.search(r"<[A-Za-z/!][^>]*\Z", text):
        return None
    reader.close()
    if stack or broken:
        return None
    flush()
    return out


def told_again(approved):
    """The approved text as Jira may give it back: as written, its lists without their numbers, its fences without their
    language, or both."""
    out = []
    for numbers in (True, False):
        for language in (True, False):
            lines, fence = [], None
            for line in approved.replace("\r\n", "\n").split("\n"):
                opener = re.match(r"\s*(```|~~~)", line)
                if fence is not None:
                    fence = None if opener and line.strip() == fence else fence
                elif opener:
                    fence = opener[1]
                    line = line if language else fence
                elif not numbers:
                    line = re.sub(r"^([ \t]*)[0-9]{1,9}[.)][ \t]+", r"\1", line)
                lines.append(line)
            text = "\n".join(lines)
            if text not in out:
                out.append(text)
    return out


def text_tokens(text):
    return wiki_tokens(SMART.sub("]", TWICE.sub(r" \1 ", text)))


def left_out(approved, said):
    """True when the read-back says the approved words in order and only addresses of labelled links are missing."""
    tokens, at = text_tokens(LABELLED.sub(lambda m: "[%s](%s%s)" % (m[1], m[2].rstrip(".,;:!?'"), ABSENT),
                                          TWICE.sub(r" \1 ", approved))), 0
    for kind_, value in tokens:
        bare = value.replace(ABSENT, "")
        if at < len(said) and said[at] == (kind_, bare):
            at += 1
        elif bare == value:
            return False
    return at == len(said)


def compared(approved, readback, mentions=None):
    """"match" when the comment read back says what the approved Markdown says, else the READBACK code that says why it
    isn't proven (#980).

    The read-back is text (Markdown, Jira wiki markup, plain), HTML, an ADF doc or a REST comment around one of these.
    In each, the words and the links have to be the same, in order. Issue #945: a mention is its accountId: a plain-text
    @Name, or a mention of another account, is a difference."""
    try:
        people = jira_mentions(mentions)
    except ValueError:
        return "differs"
    if isinstance(readback, str):
        if not readback.strip():
            return "failed"
        marked = [mark_mentions(x, people) if people else x for x in told_again(approved)]
        said = text_tokens(readback)
        if any(text_tokens(x) == said for x in marked):
            # a text with no word in it (an emoji, a sign) is compared as it is
            return "match" if said or approved.strip() == readback.strip() else "differs"
        if JSON_START.match(readback):
            try:
                readback = json.loads(readback)
            except (ValueError, RecursionError):
                return "format-json"
        else:
            if set(HTML_TAG.findall(readback.lower())) - set(HTML_TAG.findall(approved.lower())):
                mine = adf_tokens(to_adf(approved, people))
                for issue_links in (True, False):
                    said = html_tokens(readback, issue_links)
                    if said is None:
                        return "format-html"
                    if mine and said == mine:
                        return "match"
                return "differs"
            return "links" if any(left_out(x, said) for x in marked) else "differs"
    if readback is None:
        return "failed"
    if isinstance(readback, dict) and readback.get("type") != "doc" and isinstance(readback.get("body"), (str, dict)):
        readback = readback["body"]
        if isinstance(readback, str):
            return "format-json" if JSON_START.match(readback) and not JSON_START.match(approved) \
                else compared(approved, readback, mentions)
    if not (isinstance(readback, dict) and readback.get("type") == "doc" and isinstance(readback.get("content"), list)):
        return "format-json"
    mine = adf_tokens(to_adf(approved, people))
    return "match" if mine and mine == adf_tokens(readback) else "differs"


def same_text(approved, readback, mentions=None):
    """True when the comment read back says what the approved Markdown says (see compared)."""
    return compared(approved, readback, mentions) == "match"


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


def load(path, with_mentions=False):
    """The approved text and issue, only while the outbox holds the snapshot for a spent approval. with_mentions: the
    approved mentions too, as a fifth item (#945); they must be what the approval row binds."""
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
                and last.get("bodyHash") == ap["bodyHash"] and last.get("mentions") == ap.get("mentions")
                and last.get("via") == ap.get("via")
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
    if not with_mentions:
        return folder, text, ap["threadId"], ap["chatId"]
    mentions = ap.get("mentions") or []
    if not (isinstance(mentions, list) and all(isinstance(x, str) for x in mentions)):
        raise NotSent("mentions")
    return folder, text, ap["threadId"], ap["chatId"], mentions


def bound_via(path):
    """The gateway the approval receipt binds (what via() gave when the card was shown), or None."""
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f).get("via")
    except (OSError, ValueError, AttributeError, RecursionError):
        raise NotSent("not-approved")
    return got if isinstance(got, str) else None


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


def connection(api, connect_timeout):
    """A connection to the configured origin only: http.client follows no redirect and takes no proxy from the
    environment."""
    u = urllib.parse.urlsplit(api)
    kind_ = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return kind_(u.hostname, u.port, timeout=connect_timeout)


def read_back(api, version, key, cid, authorization, prefix=""):
    """The comment's body as Jira stored it (#945): one GET of .../comment/<id> on the same origin, the token in the
    Authorization header only. None for anything but a 200 that names this very comment; it never raises."""
    conn = None
    try:
        conn = connection(api, READBACK_CONNECT)
        conn.connect()
        conn.sock.settimeout(min(READBACK_ANSWER, answer_timeout()))
        conn.request("GET", prefix + "/rest/api/%d/issue/%s/comment/%s" % (version, key, cid), headers={
            "Authorization": authorization, "Accept": "application/json", "User-Agent": USER_AGENT})
        r = conn.getresponse()
        raw = r.read((1 << 20) + 1)
        if r.status != 200 or len(raw) > 1 << 20:
            return None
        got = json.loads(raw.decode("utf-8"))
        if isinstance(got, dict) and str(got.get("id")) == str(cid):
            return got.get("body")
    except Exception:  # the comment is posted: a read-back that breaks only leaves it unverified
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
    return None


def verdict(folder, approved, readback, mentions, body):
    """What compared() says of the read-back, written next to the snapshot as VERDICT. Never raises."""
    try:
        if isinstance(body, dict):
            got = compared(approved, readback, mentions)
        else:  # v2: Jira keeps the wiki markup that was posted, so that is what it is compared with
            got = compared(body, readback)
    except Exception:
        got = "failed"
    with contextlib.suppress(Exception):
        write(folder, VERDICT, got)
    return got


def verdict_of(receipt):
    """match or a READBACK code for the snapshot this receipt belongs to; failed when nothing was written."""
    try:
        with open(os.path.join(os.path.dirname(str(receipt)), VERDICT), encoding="utf-8") as f:
            got = f.read().strip()
    except OSError:
        return "failed"
    return got if got == "match" or got in READBACK else "failed"


def post(api, key, body, authorization, after=None, prefix=""):
    """One POST. Everything up to the connect is proven not sent; from the first byte written, only the answer counts.
    body is wiki markup (REST v2) or an ADF doc (REST v3, #945). after(cid) runs once the comment is proven posted
    (the read-back); whatever it does, the send is exit 0."""
    conn = connection(api, CONNECT_TIMEOUT)
    version = 3 if isinstance(body, dict) else 2
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            raise NotSent("no-answer")
        conn.sock.settimeout(answer_timeout())
        payload = json.dumps({"body": body}).encode("utf-8")
        try:
            conn.request("POST", prefix + "/rest/api/%d/issue/%s/comment" % (version, key), body=payload, headers={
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
                cid = str(cid)
            else:
                return UNCLEAR  # a 3xx or 5xx: it may have been posted before the server answered
        except Exception:  # anything after the first byte: only the human can say what came of it
            return UNCLEAR
        if 200 <= status < 300:
            conn.close()
            if after is not None:
                with contextlib.suppress(Exception):  # the comment is posted; nothing here makes it unsent or unclear
                    after(cid)
            print(json.dumps({"ok": True, "messageId": "jira-comment:%s" % cid}))
            return 0
        raise NotSent(code)  # a complete 4xx answer: Jira refused it, nothing was posted
    finally:
        conn.close()


def get_json(api, path, authorization, connect=CONNECT_TIMEOUT, answer=ANSWER_TIMEOUT, prefix=""):
    """The JSON of one GET on the configured origin. NotSent with a REASONS code when it can't be read."""
    conn = connection(api, connect)
    try:
        try:
            conn.connect()
            conn.sock.settimeout(min(answer, answer_timeout()))
            conn.request("GET", prefix + path, headers={
                "Authorization": authorization, "Accept": "application/json", "User-Agent": USER_AGENT})
            r = conn.getresponse()
            raw = r.read((8 << 20) + 1)
        except (OSError, http.client.HTTPException):
            raise NotSent("no-answer")
        if r.status != 200:
            code = "http-%d" % r.status
            raise NotSent(code if code in REASONS else "http-4xx" if 400 <= r.status < 500 else "read-failed")
        if len(raw) > 8 << 20:
            raise NotSent("no-answer")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise NotSent("no-answer")
    finally:
        conn.close()


def comments(api, key, authorization, most, version=2, prefix="", **timeouts):
    """The issue's newest comments and how many it has (#890, the reply check). One GET; NotSent when it can't be read.
    The check stays on REST v2 for Cloud too (#945): Cloud serves it, and the check compares only what this same read
    gave. sent N (#979) asks Cloud for v3, whose bodies are ADF."""
    got = get_json(api, "/rest/api/%d/issue/%s/comment?orderBy=-created&maxResults=%d" % (version, key, most),
                   authorization, prefix=prefix, **timeouts)
    rows, total = (got.get("comments"), got.get("total")) if isinstance(got, dict) else (None, None)
    if type(total) is not int or not (isinstance(rows, list) and all(isinstance(x, dict) for x in rows)):
        raise NotSent("no-answer")
    return rows, total


def whoami(api, authorization, prefix="", **timeouts):
    """(field, value) that names the token's own account in a comment's author (#979): the accountId on Cloud, the key or
    the name on Server. One GET; NotSent when the answer names nobody."""
    got = get_json(api, "/rest/api/2/myself", authorization, prefix=prefix, **timeouts)
    for field in ("accountId", "key", "name"):
        if isinstance(got, dict) and isinstance(got.get(field), str) and got[field].strip():
            return field, got[field]
    raise NotSent("read-failed")


def main(argv):
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, text, key, chat, mentions = load(argv[0], with_mentions=True)
        block = read_block()
        why = settings_error(block)
        if why or sender_of(block) != "rest":  # issue #724: another sender was set after the card; nothing goes out
            raise NotSent(settings_code(why) if why else "sender-changed")
        if target(block["api"], key) != chat:
            raise NotSent("host-changed")  # the card named another host; the outbox checks this too
        if bound_via(argv[0]) != via(block):
            raise NotSent("gateway-changed")  # the card was shown for requests through another base
        code = mentions_refusal(block, mentions) or mention_problem(text, mentions)
        if code:
            raise NotSent(code)  # issue #945: a real @mention by accountId, or nothing goes out
        if cloud(block):
            body = to_adf(text, jira_mentions(mentions))
            if len(text) > MAX_BODY:
                raise NotSent("too-long")
        else:
            body = to_jira(text)
            if len(body) > MAX_BODY:
                raise NotSent("too-long")
        api, prefix, authorization = authorize(block, own_gateway(block))

        def check(cid):  # one read-back by the comment's id; its verdict is what the send verb records (#945)
            verdict(folder, text, read_back(api, 3 if isinstance(body, dict) else 2, key, cid, authorization, prefix),
                    mentions, body)
        try:
            write(folder, "started", "")
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have posted; only the human can say what came of it
        return post(api, key, body, authorization, after=check, prefix=prefix)
    except NotSent as e:
        code = str(e)
    except Exception:  # post() lets nothing out once the request may have been written
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
