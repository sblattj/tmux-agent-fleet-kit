"""The reply check (#890): what was in the chat when the human saw the card, and whether anything changed since.

A card records the newest messages of its chat (the baseline), `approve` copies that into the approval, and the send
reads the chat again right before it spends the approval. Anything new, edited or removed stops the send, and so does a
chat that can't be read. The human's own messages typed elsewhere count too: they can change what a draft should say.

Where a chat can be read:
  teams     replies.teams in outbox.json names a command; with none, a Teams send is refused
  messages  the same, or with the kit's own sender the Mac's Messages database (chat.db)
  jira      the same, or with jira.sender rest the issue's comments; mcp and a box command have no read of their own,
            so the card says that nothing checked

What such a command prints ({thread} and {since} are filled in): one JSON object
  {"chat": "<the thread id>", "as_of": "<UTC time up to which it is complete>", "messages": [{"id", "at", "own", ...}]}
with the chat's newest messages since {since}, at least the newest 50 when there are more. A read goes back 30 days; a
card that finds nothing there with "format": "whosaid" looks once without that limit and reads from just before the
newest message it holds. A message may name its
"author" (a display name, as whosaid's "author" does): the card's chat line names the newest message's author (#949),
and the name is never kept. For a Jira issue a message may also name its "text", whole (a string, or the comment's ADF
doc): `sent N` (#979) and the read-back of a comment the desk posted through the MCP (#980) compare it with the draft.
Every other field of a message counts as its content: when one changes, the message was edited. "format": "whosaid"
reads `whosaid teams live --json` and takes as_of from `status`, `whosaid teams cache-status --json` (its written_at;
whosaid has no `teams status`, #904).
`fleet doctor` runs each configured status command once (probe) and names one that fails. Off macOS whosaid's default
cache (the Teams desktop app's) isn't there, so the suggested line starts both argv lists with
`env WHOSAID_TEAMS_CACHE=<Chrome profile>/Default/IndexedDB`, the profile whose IndexedDB holds Teams web's store (#905).

A new chat (#948): a Teams draft with --member and no thread has no chat to read yet. replies.teams.find names a command
({members_file} is filled in with a JSON list of the members) that prints {"as_of": "<UTC time>", "chats": [{"thread":
"<id>", "members": [...]}]}: chats the members are in, with every member but the human. The kit keeps the ones whose
members are exactly the draft's (case aside): none gives a "new chat" baseline the send looks for again, one is bound to
the draft and read like any chat, two or more, a failed lookup or no find command leave the card unapprovable. whosaid 1.77.0's `teams find --members-file
{members_file} --json` prints that shape.

Times carry their zone (Z or an offset); one without is refused. Only ids, times and hashes are kept. No text reaches the ledger, the approvals, a log or a message to DECIDE."""
import calendar
import hashlib
import json
import os
import re
import sys
import tempfile
import time

import fleet_jira_send as jira
import fleet_messages_send as messages
import fleet_outbox_living as living

ob = None  # the outbox core, set by bind()
APPS = ("teams", "messages", "jira")
KEEP = 50                  # the newest messages a baseline holds
SPAN = 30 * 24 * 3600      # how far back a read goes
MAX_AGE = {"fleet": 120, "whosaid": 600}  # seconds as_of may be old; a Teams cache isn't rewritten every minute
READ_TIMEOUT = 30
STALE_CHECK = 10           # seconds between the end of the check and the spend
STOPPED = "new-reply"      # outcomeBy of an approval this check used up
WHEN = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|([+-])(\d\d):?(\d\d))")


class Unread(Exception):
    """The chat can't be read, or what came back doesn't prove that it was. auth: the Jira code AUTH has to hear about."""
    auth = None


def bind(names):
    global ob
    ob = living.Core(names)


def read_config(cfg, path):
    """replies: {app: {"command": [argv], "format", "status", "max_age"}}. Kept out of cfg["send"], which every
    approval is bound to."""
    def argv(value):
        return isinstance(value, list) and value and all(isinstance(x, str) and x for x in value)

    block, out = cfg.get("replies", {}), {}
    if not isinstance(block, dict) or set(block) - set(APPS):
        raise ob.Fail("outbox config %s: replies must be an object with only %s" % (path, ", ".join(APPS)))
    for app, spec in block.items():
        where = "outbox config %s: replies.%s" % (path, app)
        if not isinstance(spec, dict) or set(spec) - {"command", "format", "status", "max_age", "find"}:
            raise ob.Fail("%s must be an object with command, and format, status, max_age or find" % where)
        form = spec.get("format", "fleet")
        if form not in MAX_AGE:
            raise ob.Fail("%s.format must be fleet or whosaid" % where)
        if not argv(spec.get("command")) or not any("{thread}" in x for x in spec["command"]):
            raise ob.Fail("%s.command must be an argv list with {thread}" % where)
        if (form == "whosaid") != bool(argv(spec.get("status"))):
            raise ob.Fail("%s.status must be an argv list with format whosaid, and is only for that format" % where)
        age = spec.get("max_age", MAX_AGE[form])
        if type(age) is not int or not 0 < age <= 3600:
            raise ob.Fail("%s.max_age must be 1 to 3600 seconds" % where)
        if "find" in spec and (not argv(spec["find"]) or not any("{members_file}" in x for x in spec["find"])):
            raise ob.Fail("%s.find must be an argv list with {members_file}" % where)
        out[app] = {"command": spec["command"], "format": form, "status": spec.get("status"), "max_age": age,
                    "find": spec.get("find")}
    return {"replies": out}


PLATFORM = sys.platform  # a module name so a test can ask for another box's line
# Off a Mac, Teams web keeps the store whosaid reads in a Chrome profile's IndexedDB; the first profile holding it wins.
WEB_PROFILES = ("~/.config/google-chrome/Default/IndexedDB", "~/.config/chromium/Default/IndexedDB")
TEAMS_STORES = ("https_teams.cloud.microsoft_0.indexeddb.leveldb", "https_teams.microsoft.com_0.indexeddb.leveldb")


def teams_cache():
    """The WHOSAID_TEAMS_CACHE a suggested line pins: the one set here, else none on macOS (whosaid's default, the
    desktop app's cache, is right there), else the Chrome profile holding a Teams store, else stock Chrome's to correct."""
    if os.environ.get("WHOSAID_TEAMS_CACHE"):
        return os.environ["WHOSAID_TEAMS_CACHE"]
    if PLATFORM == "darwin":
        return None
    found = [os.path.expanduser(d) for d in WEB_PROFILES]
    return next((d for d in found for s in TEAMS_STORES if os.path.isdir(os.path.join(d, s))), found[0])


def suggested(cfg):
    """The replies.teams block for a box whose outbox.json runs whosaid, with the same whosaid; None for another sender.
    The outbox runs an argv with no shell, so a cache off whosaid's default goes in front through `env`."""
    argv = [x for key in ("send", "adapter") for x in _words(cfg.get(key))]
    prog = next((x for x in argv if x.rsplit("/", 1)[-1] == "whosaid"), None)
    if not prog:
        return None
    cache = teams_cache()
    pre = ["env", "WHOSAID_TEAMS_CACHE=" + cache] if cache else []
    return {"command": pre + [prog, "teams", "live", "--chat", "{thread}", "--since", "{since}", "--limit", "200", "--json"],
            "format": "whosaid", "status": whosaid_status(pre + [prog])}


def whosaid_status(argv):
    """How fresh whosaid's copy of Teams is: `teams cache-status` (v1.0.33 suggested `teams status`, no whosaid command).
    `argv` runs whosaid, with anything in front of it (`env WHOSAID_TEAMS_CACHE=...`) kept."""
    at = 0
    if argv and argv[0] == "env":  # env, then its NAME=value words, then the program
        at = next((i for i, x in enumerate(argv[1:], 1) if "=" not in x), len(argv) - 1)
    return list(argv[:at + 1]) + ["teams", "cache-status", "--json"]


def _words(value):
    if isinstance(value, str):
        return [value]
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [x for part in inner for x in _words(part)]


def fix(cfg, app):
    """What to add to outbox.json so that this app's chats can be read, on one line."""
    block = suggested(cfg) if app == "teams" else JIRA_READER if app == "jira" else None
    if block:
        return 'add this line at the top level of %s: "replies": %s' % (cfg["path"], json.dumps({app: block}))
    return ("add replies.%s to %s: a command that prints the chat as JSON (docs/design/outbox-desk.md, "
            "\"The reply check\")" % (app, cfg["path"]))


# the kit's own reader (lib/fleet_jira_replies.py); it needs jira.auth whatever jira.sender says
JIRA_READER = {"command": ["fleet", "outbox", "jira-replies", "{thread}", "{since}"]}


def unset(cfg):
    """[(app, "send" or "copy", fix)] for every app of this box that has a sender and no way to read its chats."""
    out = []
    for app in APPS:
        if source(cfg, app)[0] == "missing" and (app in cfg["sendApps"] or app in cfg["sendBuiltin"]):
            out.append((app, ob.desk.way(cfg, app, None)[0], fix(cfg, app)))
    return out


def source(cfg, app):
    """(how this app's chat is read, why not): command, messages or jira; None when the kit has no way to read it at all
    and says so on the card; "missing" when it could and isn't set up, which stops the send."""
    if app in cfg["replies"]:
        return "command", ""
    if app in cfg["sendBuiltin"]:
        if app == "messages":
            return "messages", ""
        if app == "outlook":  # issue #944: the kit never reads the mailbox
            return None, "the kit doesn't read the mailbox, so a reply since the card can't be seen"
        if app == "email":  # issue #1003: the kit only ever looks up the email it sent itself
            return None, "the kit doesn't read the mailbox, so a reply since the card can't be seen"
        if app == "jira":
            sender = jira.sender_of(cfg["jira"])
            return ("jira", "") if sender == "rest" else (
                None, "jira.sender %s gives the kit no way to read the issue's comments" % sender)
    return "missing", "outbox.json has no replies.%s command that reads the chat; %s" % (app, fix(cfg, app))


def probe(cfg):
    """[(app, what went wrong)] for every replies.APP status command that fails when run once: an exit, no JSON, or no
    written_at that names its zone. Only the status command runs, so no chat is read (#904)."""
    out = []
    for app, spec in sorted(cfg["replies"].items()):
        if not spec.get("status"):
            continue
        try:
            got = run(spec["status"], None)
        except Unread as e:
            out.append((app, str(e).replace("the read ", "it ", 1)))
            continue
        if not (isinstance(got, dict) and when(got.get("written_at"))):
            out.append((app, "it printed no written_at time with its zone"))
    return out


# ---- one read ------------------------------------------------------------------------------------------------

def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def run(argv, mid, fields=None):
    try:
        out = ob.run_adapter("read", argv, mid=mid, timeout=min(READ_TIMEOUT, ob.adapter_timeout()), fields=fields)
        return json.loads(out, object_pairs_hook=ob.unique_receipt)
    except ob.Fail as e:
        raise Unread("the read failed%s" % (" with exit %d" % e.rc if getattr(e, "rc", None) else ""))
    except (ValueError, RecursionError):
        raise Unread("the read printed no single JSON object")


def when(at):
    """Epoch seconds of an ISO time that names its zone, else None: a local time would be hours off without a word."""
    got = WHEN.fullmatch(at) if isinstance(at, str) else None
    if not got:
        return None
    off = (int(got[3]) * 60 + int(got[4])) * 60 if got[2] else 0
    return calendar.timegm(time.strptime(got[1], "%Y-%m-%dT%H:%M:%S")) - (-off if got[2] == "-" else off)


class Empty(Unread):
    """A read in whosaid's format that found nothing: a quiet chat, or one whosaid doesn't hold."""


def from_command(spec, thread, since, mid):
    """(complete up to, messages, how many there are)"""
    fields = {"thread": thread, "since": ob.iso(since)}
    # before the messages: a cache rewritten between the two reads must not vouch for the older list
    status = run(spec["status"], mid) if spec["format"] == "whosaid" else None
    got = run(spec["command"], mid, fields)
    rows = got.get("messages") if isinstance(got, dict) else None
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise Unread("the read named no list of messages")
    if spec["format"] == "fleet":
        if got.get("chat") != thread:
            raise Unread("the read was of another chat")
        return got.get("as_of"), [
            (x.get("id"), x.get("at"), x.get("own"), digest(x.get("id"), x), name_of(x.get("author"))) for x in rows], \
            len(rows)
    # whosaid teams live exits 0 with nothing to show for a chat it doesn't hold, so an empty list proves nothing
    if not rows:
        raise (Empty if got.get("total") == 0 else Unread)("the read found no message of this chat")
    if any(x.get("chat_id") != thread for x in rows):
        raise Unread("the read was of another chat")
    total = got.get("total")
    if type(total) is not int or len(rows) < min(total, KEEP):
        raise Unread("the read was cut short: its --limit must be at least %d" % KEEP)
    try:
        parsed = [(x.get("message_id"), ob.iso(x["epoch_ms"] / 1000), x.get("self"),
                   digest(x.get("message_id"), x.get("author_mri") or x.get("author"), x.get("text"), x.get("edited"),
                          x.get("edited_ms"), len(x.get("attachments") or [])), name_of(x.get("author")))
                  for x in rows]
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise Unread("the read named a message without a time")
    return status.get("written_at") if isinstance(status, dict) else None, parsed, total


def from_newest_held(spec, thread, mid):
    """(since, complete up to, messages, how many) of a chat with nothing in SPAN: from just before the newest message
    whosaid holds, which proves that it holds the chat. Empty again when it holds none. Older history that Teams loads
    later is before that start, so it doesn't look like a change. The start is never later than SPAN ago: replies that
    arrived between the two reads must not narrow what the send reads."""
    as_of, rows, _total = from_command(spec, thread, 0, mid)
    since = min(int(max(when(x[1]) for x in rows)) - 1, int(ob.now() - SPAN))
    rows = [x for x in rows if when(x[1]) >= since]
    return since, as_of, rows, len(rows)


def from_messages(chat, since):
    """The Mac's own Messages database. Tapbacks, edits and unsends are rows or columns there, so they count. One address
    has a chat per service (iMessage, SMS, RCS), and an answer can come in on any of them."""
    have = {r[1] for r in messages.query("PRAGMA table_info(message)") or []}
    extra = [c for c in ("date_edited", "date_retracted", "is_empty") if c in have]
    if not messages.query("SELECT 1 FROM chat WHERE guid = ?", (chat,)):
        raise Unread("the Messages database can't be read or doesn't hold this chat")
    as_of = ob.iso()
    rows = messages.query(
        "SELECT DISTINCT m.guid, m.date, m.is_from_me%s FROM message m JOIN chat_message_join j ON j.message_id = m.ROWID "
        "JOIN chat c ON c.ROWID = j.chat_id WHERE (c.guid = ? OR (c.chat_identifier != '' AND c.chat_identifier = "
        "(SELECT chat_identifier FROM chat WHERE guid = ?))) AND m.date >= ?"
        % "".join(", m." + c for c in extra), (chat, chat, int((since - messages.EPOCH_2001) * 10 ** 9)))
    if rows is None:
        raise Unread("the Messages database can't be read")
    return as_of, [(r[0], ob.iso(r[1] / 10 ** 9 + messages.EPOCH_2001), bool(r[2]), digest(r[0], *r[2:]))
                      for r in rows], len(rows)


def from_nobody(chat, mid):
    """Issue #1228: a first message. There is no chat to read, so all that counts is that there still is none. A first
    message to the number that is unclear may have made the chat and may show up late, so it comes first."""
    try:
        messages.look_first(messages.first_number(chat))
    except messages.NotSent as e:
        raise Unread(messages.REASONS[str(e)])
    with ob.Locked():
        first_alone(ob.load_ledger(), chat, mid)
    return ob.iso(), [], 0


def first_alone(d, chat, mid):
    """Raises Unread while another draft to the number of this first message is being sent or is unclear."""
    for o in d.values() if messages.first_number(chat) else ():
        if o["id"] != mid and o["state"] == ob.UNCLEAR and living.app_of(o) == "messages" \
                and messages.first_id(o.get("threadId")) == chat:
            raise Unread("the send of %s to this number is running or delivery-unclear, so it may make the chat; settle it "
                         "first" % o["id"])


def issue_rows(cfg, key, since, mid):
    """The issue's comments through the box's replies.jira command, as it printed them (#979, #980)."""
    spec = cfg["replies"].get("jira")
    if not spec:
        raise Unread("outbox.json has no replies.jira command, and jira.sender %s gives the kit no way to read an issue"
                     % jira.sender_of(cfg["jira"]))
    if spec["format"] != "fleet":
        raise Unread("replies.jira prints another format than fleet, which names no comment text")
    got = run(spec["command"], mid, {"thread": key, "since": ob.iso(since)})
    rows = got.get("messages") if isinstance(got, dict) else None
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise Unread("the read named no list of messages")
    if got.get("chat") != key:
        raise Unread("the read was of another chat")
    seen = when(got.get("as_of"))
    if seen is None or not -60 <= ob.now() - seen <= spec["max_age"]:
        raise Unread("the read doesn't say that it is complete up to now")
    return rows


def own_comments(cfg, key, since, mid):
    """[(id, text or ADF doc)] of the human's own comments on the issue since then, for sent N (#979): from the
    replies.jira command, else with jira.sender rest from Jira itself (two GETs). Unread when not all of them can be
    known, so one match is the only one."""
    since, out = int(since), []
    if "jira" in cfg["replies"] or jira.sender_of(cfg["jira"]) != "rest":
        for x in issue_rows(cfg, key, since, mid):
            at = when(x.get("at"))
            if not isinstance(x.get("id"), str) or at is None or type(x.get("own")) is not bool:
                raise Unread("the read named a message without an id, a time with its zone, or an owner")
            if x["own"] and at >= since:
                if not isinstance(x.get("text"), (str, dict)):
                    raise Unread("the replies.jira command names no text of a comment")
                out.append((x["id"], x["text"]))
        return out
    block = cfg["jira"]
    if jira.settings_error(block):
        raise Unread("the jira block of outbox.json can't be used: %s" % jira.settings_error(block))
    limits = {"connect": 4, "answer": 6}  # sent N answers while the human waits
    try:
        api, prefix, authorization = jira.authorize(block, jira.own_gateway(block))
        field, me = jira.whoami(api, authorization, prefix=prefix, **limits)
        rows, total = jira.comments(api, key, authorization, KEEP, 3 if jira.cloud(block) else 2, prefix=prefix,
                                    **limits)
    except jira.NotSent as e:
        raise Unread(jira.REASONS[e.args[0]].split(";")[0].split(", so ")[0])
    times = [when(x.get("created")) for x in rows]
    if None in times:
        raise Unread("Jira named a comment without its time")
    if len(rows) < total and (times != sorted(times, reverse=True) or not times or times[-1] >= since):
        raise Unread("Jira named only some of the issue's comments")
    for x, at in zip(rows, times):
        author = x.get("author") if isinstance(x.get("author"), dict) else {}
        if at >= since and author.get(field) == me and jira.COMMENT_ID.fullmatch(str(x.get("id"))):
            out.append((str(x["id"]), x.get("body")))
    return out


def comment_text(cfg, key, cid, mid):
    """The text of one comment as the box's replies.jira command gives it, for the read-back of an MCP post (#980)."""
    said = [x.get("text") for x in issue_rows(cfg, key, int(ob.now() - SPAN), mid) if str(x.get("id")) == cid]
    if len(said) != 1 or not isinstance(said[0], (str, dict)):
        raise Unread("the read names no such comment with its text")
    return said[0]


def from_jira(cfg, key):
    block = cfg["jira"]
    as_of = ob.iso()
    try:
        api, prefix, authorization = jira.authorize(block, jira.own_gateway(block))
        rows, total = jira.comments(api, key, authorization, KEEP, prefix=prefix)
    except jira.NotSent as e:
        code = e.args[0]
        fail = Unread("the issue's comments can't be read: %s" % jira.REASONS[code].split(";")[0].split(", so ")[0])
        fail.auth = code if code in jira.AUTH_ASK else None
        raise fail
    newest = [x.get("created") for x in rows if isinstance(x.get("created"), str)]
    if len(rows) < total and (len(rows) < KEEP or newest != sorted(newest, reverse=True)):
        raise Unread("Jira named only some of the issue's comments")
    out = []
    for x in rows:
        author = x.get("author") if isinstance(x.get("author"), dict) else {}
        out.append((x.get("id"), x.get("created"), False, digest(
            x.get("id"), author.get("accountId") or author.get("name"), x.get("updated"), x.get("body")),
            name_of(author.get("displayName"))))
    return as_of, out, total


def read(cfg, app, binding, mid, since=None, allow_old=False):
    """The chat as it is now: {"source", "chat", "since", "asOf", "at", "ids": [[id, hash, time, own]], "all"}, newest
    first. "all" is how many messages there are and one hash over every one that was read, for those past KEEP."""
    try:
        return _read(cfg, app, binding, mid, since, allow_old)
    except (ArithmeticError, AttributeError, LookupError, OSError, RecursionError, TypeError, ValueError):
        raise Unread("the read gave something that isn't a list of messages")


def _read(cfg, app, binding, mid, since, allow_old=False):
    how, why = source(cfg, app)
    first = since is None  # a card's read; the send names the time its card read from
    since = int(ob.now() - SPAN) if first else since
    if how in (None, "missing"):
        raise Unread(why)
    target = binding.get("channelTarget")
    thread = binding.get("threadId") if target is None else ob.channel.key(target)
    chat = binding.get("chatId") if how == "messages" else thread
    if not chat:
        raise Unread("the draft names no thread id")
    if how == "command":
        spec = cfg["replies"][app]
        if target is not None:
            as_of, rows, total = ob.channel.rows(spec, target, mid, ob.channel.ANY_AGE if allow_old else spec["max_age"])
        else:
            try:
                as_of, rows, total = from_command(spec, thread, since, mid)
            except Empty:
                if not first:
                    raise
                since, as_of, rows, total = from_newest_held(spec, thread, mid)
        age = spec["max_age"]
    else:
        as_of, rows, total = (from_nobody(chat, mid) if messages.first_number(chat) else from_messages(chat, since)) \
            if how == "messages" else from_jira(cfg, thread)
        age = MAX_AGE["fleet"]
    seen = when(as_of)
    if seen is None or seen > ob.now() + 60:
        raise Unread("the read doesn't say up to when it is complete")
    late = ob.now() - seen > age
    if late and not allow_old:
        raise Unread("what was read is %d minutes old" % max(1, (ob.now() - seen) // 60))
    ids, names, unsure = [], {}, set()
    for key, at, own, mark, *name in rows:
        t = when(at)
        if target is not None and own is None:  # issue #1047: nobody can tell whose it is, so it isn't the human's own
            own = False
            unsure.add(key)
        if not (isinstance(key, str) and 0 < len(key) <= 200) or t is None or type(own) is not bool:
            raise Unread("the read named a message without an id, a time with its zone, or an owner")
        ids.append([key, mark, t, own])
        names[key] = name[0] if name else None
    if len({x[0] for x in ids}) != len(ids):
        raise Unread("the read named one message twice")
    ids.sort(key=lambda x: (-x[2], x[0]))
    # #949: who wrote the newest message, for the read line only; read_chat takes it off before the read is kept
    by = {"id": ids[0][0], "own": None if how == "jira" or ids[0][0] in unsure else ids[0][3],
          "name": names.get(ids[0][0])} if ids else None
    out = {"source": how, "chat": chat, "since": since, "asOf": ob.iso(seen), "at": ob.iso(), "ids": ids[:KEEP],
           "all": [total, digest(sorted(x[:2] for x in ids))], "newestBy": by}
    if late:  # issue #950: only a card's read may be old; the send's read never is
        out["old"] = max(1, int(ob.now() - seen) // 60)
    return out


def name_of(value):
    """An author's display name as a read gives it, on one line, else None."""
    name = " ".join(value.split()) if isinstance(value, str) else ""
    return name[:120] if name and name.isprintable() and name != "Unknown" else None  # whosaid's no-name fallback


def author(by, named=True):
    """#949: who wrote the newest message, for a read line. named=False never prints a name (read-check)."""
    if not isinstance(by, dict):
        return ""
    if by.get("own"):
        return "by the human (their own message, not the other person's)"
    if by.get("own") is None:
        return "by %s (this read can't tell whether it is the human's)" % by["name"] if named and by.get("name") \
            else "author unknown (this read can't tell whether it is the human's)"
    if named and by.get("name"):
        return "by %s" % by["name"]
    return "by someone else" if not named else "by someone else (no name in the read)"


# ---- a new chat (#948) ---------------------------------------------------------------------------------------

NEW_CHAT = "new-chat"  # the source of a baseline for a chat that doesn't exist yet


def member_set(members):
    return frozenset(x.casefold() for x in members)


def names(members):
    """A and B, or A, B and C."""
    members = list(members)
    return members[0] if len(members) == 1 else "%s and %s" % (", ".join(members[:-1]), members[-1])


def find_chat(cfg, app, members, mid):
    """The thread of the one chat whose members are exactly these, else None. Unread when that can't be told."""
    spec = cfg["replies"].get(app) or {}
    if not spec.get("find"):
        raise Unread("outbox.json has no replies.%s.find command that looks for a chat with exactly these members" % app)
    fd, path = tempfile.mkstemp(prefix="members-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(list(members), f)
        try:
            got = run(spec["find"], mid, {"members_file": path})
        except Unread as e:
            raise Unread("the kit looked for a chat with exactly these members and %s" % str(e).replace("the read ", "the lookup ", 1))
    finally:
        os.unlink(path)
    seen = when(got.get("as_of")) if isinstance(got, dict) else None
    if seen is None or seen > ob.now() + 60 or ob.now() - seen > spec.get("max_age", MAX_AGE["fleet"]):
        raise Unread("the kit looked for a chat with exactly these members, but the lookup doesn't say up to when it is "
                     "complete, or is too old")
    rows = got.get("chats")
    if not isinstance(rows, list) or not all(
            isinstance(x, dict) and isinstance(x.get("thread"), str) and x["thread"].strip()
            and isinstance(x.get("members"), list) and all(isinstance(y, str) for y in x["members"]) for x in rows):
        raise Unread("the kit looked for a chat with exactly these members, but the lookup named no list of chats")
    want = member_set(members)
    exact = sorted({x["thread"] for x in rows if member_set(x["members"]) == want})
    if len(exact) > 1:
        raise Unread("%d chats have exactly these members, so it isn't certain which one is meant; give the draft "
                     "--thread" % len(exact))
    return exact[0] if exact else None


def new_chat_base(members):
    """The baseline of a chat that isn't there yet: no messages, and the members it is looked for by again."""
    return {"source": NEW_CHAT, "chat": None, "since": int(ob.now()), "asOf": ob.iso(), "at": ob.iso(), "ids": [],
            "all": [0, digest([])], "members": list(members)}


# ---- two reads -----------------------------------------------------------------------------------------------

def usable(base):
    return (isinstance(base, dict) and type(base.get("since")) is int and isinstance(base.get("ids"), list)
            and when(base.get("asOf")) is not None
            and isinstance(base.get("all"), list) and len(base["all"]) == 2 and type(base["all"][0]) is int
            and all(isinstance(x, list) and len(x) == 4 and type(x[2]) is int for x in base["ids"]))


def changes(base, now_):
    """None when nothing changed, else the counts and the time of the newest change. Never an id or a text."""
    if base.get("chat") != now_["chat"] or base.get("source") != now_["source"]:
        return {"new": 0, "own": 0, "edited": 0, "gone": 0, "newest": None, "moved": True}
    old, cur = {x[0]: x for x in base["ids"]}, {x[0]: x for x in now_["ids"]}
    oldest = min((x[2] for x in base["ids"]), default=0) if len(old) >= KEEP else 0
    floor = min((x[2] for x in now_["ids"]), default=0) if len(cur) >= KEEP else 0
    new = [x for k, x in cur.items() if k not in old and x[2] >= oldest]
    edited = [x for k, x in cur.items() if k in old and old[k][1:] != x[1:]]
    # one that newer messages pushed out of a full read isn't gone; those newer ones count already
    gone = [x for k, x in old.items() if k not in cur and (x[2] > floor or not new)]
    if not (new or edited or gone):
        if base["all"] == now_["all"]:
            return None
        # past the newest KEEP: one that came in late with an old date, or an old one edited or removed
        return {"new": 0, "own": 0, "edited": 0, "gone": 0, "newest": None, "seen": now_["at"],
                "older": max(0, now_["all"][0] - base["all"][0])}
    times = [x[2] for x in new]
    return {"new": len(new), "own": sum(x[3] for x in new), "edited": len(edited), "gone": len(gone),
            "newest": ob.iso(max(times)) if times else None, "seen": now_["at"]}


def went_back(base, now_):
    """The read before the send is of an earlier moment than the card's own: it proves nothing about the time since."""
    return when(now_["asOf"]) < when(base["asOf"])


def clock(at):
    t = ob.parse_iso(at)
    return time.strftime("%H:%M", time.localtime(t)) if t is not None else "?"


def some(n, what):
    return "%d %s%s" % (n, what, "" if n == 1 else "s")


def told(stop):
    """What DECIDE, the sender and status say about one stop."""
    if not isinstance(stop, dict):
        return "the chat changed since the card"
    if stop.get("in") in ("channel", "thread"):  # issue #1047
        said = told({k: v for k, v in stop.items() if k != "in"})
        return re.sub(r"\b(the|a) chat\b", lambda x: "%s %s" % (x[1], stop["in"]), said)
    if stop.get("exists"):
        return "a chat with exactly these members turned up since the card, so its messages were never read"
    if stop.get("unread"):
        return "the chat couldn't be read again (%s), so a reply can't be ruled out" % stop["unread"]
    if stop.get("moved"):
        return "the chat is read in another way than when the card was shown"
    parts = []
    if stop.get("new"):
        parts.append("%s in the chat since the card%s, the newest at %s" % (
            some(stop["new"], "new message"), " (%d by the human)" % stop["own"] if stop.get("own") else "",
            clock(stop.get("newest"))))
    if stop.get("edited"):
        parts.append("%s edited since the card" % some(stop["edited"], "message"))
    if stop.get("gone"):
        parts.append("%s removed since the card" % some(stop["gone"], "message"))
    if "older" in stop:
        parts.append("%s with an old date turned up since the card" % some(stop["older"], "message") if stop["older"]
                     else "an older message changed since the card")
    if parts and not stop.get("new") and stop.get("seen"):
        parts.append("seen at %s" % clock(stop["seen"]))
    return ", ".join(parts) or "the chat changed since the card"


def card_line(result):
    """The card's line about the chat, for a draft that would be sent from here."""
    if result.get("base") and result["base"].get("source") == NEW_CHAT:
        return ("New chat with %s; nothing to read yet. The send makes it; a chat with exactly these members found "
                "first stops the send." % names(result["base"].get("members") or []))
    if result.get("base") and messages.first_number(result["base"].get("chat")) and not result.get("why"):
        return ("New chat: Messages on this Mac has no chat with this number, so there is nothing to read yet. A number without "
                "iMessage won't get it: the kit never sends it as SMS. A chat with the number before the send stops it.")
    if result.get("base"):
        base = result["base"]
        newest = base["ids"][0] if base["ids"] else None
        by = result.get("newestBy")
        same = newest and isinstance(by, dict) and by.get("id") == newest[0]
        if result.get("in") and newest:  # issue #1047: only what Teams has loaded is known, so say up to when
            seen = ob.parse_iso(base["asOf"])
            return "%s read: nothing newer in Teams' cache as of %s than the message of %s%s. A new message before the " \
                "send stops it.%s" % (result["in"].capitalize(), time.strftime("%Y-%m-%d %H:%M", time.localtime(seen)),
                                      time.strftime("%Y-%m-%d %H:%M", time.localtime(newest[2])),
                                      ", " + author(by) if same else "",
                                      " The send reads it again first." if type(base.get("old")) is int else "")
        return "Chat read at %s%s: %s. A new message before the send stops it.%s" % (
            clock(base["at"]), ", from a copy %d minutes old (the send reads it again first)" % base["old"]
            if type(base.get("old")) is int else "", "newest message %s%s" % (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(newest[2])),
                ", " + author(by) if same else " (the human's own)" if newest[3] else "") if newest else "no messages",
            " It can't be read right now: %s." % result["why"] if result.get("why") else "")
    if result.get("unchecked"):
        return "Chat not read: %s. Nothing checks for a new reply before this goes out." % result["why"]
    return "Chat NOT READ: %s. It can't be approved until the chat can be read." % result["why"]
