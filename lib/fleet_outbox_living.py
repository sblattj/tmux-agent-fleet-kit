"""fleet outbox, the part that keeps unsent drafts current (issue #492). lib/fleet_outbox.py owns the ledger, the
approvals and the send; it calls in here for five things:

  merging     two unsent drafts with the same --app and the same exact --thread become one. The waiting draft keeps its
              id, every text stays in parts/<sha256>.md, and the draft can't be verified, approved or sent until
              somebody wrote the combined text (fleet outbox merge).
  reminders   one line to DECIDE when a draft has waited FIRST_REMINDER, then every REPEAT_REMINDER.
  unclear     a delivery nobody could confirm is checked once, read-only, then asked about once. It is never retried.
  switches    Teams, Messages, Jira and Outlook each have a switch in outbox.json, off by default. Without one the way out is a
              copy.
  damage      a ledger row that can't be read is set aside, ROUTE hears it once, and the other drafts go on.

`fleet tick` triggers the checks (fleet outbox tick). With no tick nothing is reminded or asked; after a day without one
the next tick sends what is due as one line, with no catch-up.

State beside the ledger: living.json (reminder times, asked questions, the line being delivered), parts/, .tick.lock.
"""
from contextlib import contextmanager
import fcntl
import html
import json
import hashlib
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from pathlib import Path

import fleet_gmail_send as gmail
import fleet_jira_command as jira_command
import fleet_jira_mcp as jira_mcp
import fleet_jira_send as jira
import fleet_messages_send as messages
import fleet_outbox_channel as channel
import fleet_outlook_web as outlook

# The waiting times, all in seconds. Change them here only.
FIRST_REMINDER = 4 * 3600     # a draft has waited this long: the first line to DECIDE
REPEAT_REMINDER = 24 * 3600   # then one line this often until it is sent or dropped
OWNER_GRACE = 15 * 60         # the owner is asked to refresh the draft this long before a line
CHECK_GRACE = 30 * 60         # an unclear delivery whose chat can't be checked is asked about after this
TICK_ADAPTER_TIMEOUT = (float(os.environ["FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT"])
                        if os.environ.get("FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT") else 15)  # one adapter command inside a tick; tests shorten it: FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT (issue #611)
TICK_LOCK_WAIT = (float(os.environ["FLEET_OUTBOX_TICK_LOCK_WAIT"])
                  if os.environ.get("FLEET_OUTBOX_TICK_LOCK_WAIT") else 5)  # a tick waits this long for the ledger, then leaves it to the next one; tests shorten it: FLEET_OUTBOX_TICK_LOCK_WAIT (issue #611)

SWITCHED_APPS = ("teams", "messages", "jira", "outlook")
OWN_APPS = SWITCHED_APPS + ("email",)  # email (#1003) counts only when send.builtin lists it: alone, its switch never did anything
BUILTINS = {"messages": messages, "jira": jira, "outlook": outlook, "email": gmail}  # the kit's own senders, by app (send.builtin)
JIRA_SENDERS = {"rest": jira, "mcp": jira_mcp, "command": jira_command}  # by jira.sender (issue #724)
OWN = (messages, jira, jira_mcp, jira_command, outlook, gmail)  # every module a send.builtin command can stand for
SENDER = "OUTBOX"
NOT_SENT = "not-sent"
EARLIER_TEXT = "earlier-text-sent"


class Core:
    """fleet_outbox's globals as attributes. It runs as __main__, so importing it here would make a second copy."""

    def __init__(self, names):
        self.__dict__["names"] = names

    def __getattr__(self, name):
        try:
            return self.names[name]
        except KeyError:
            raise AttributeError(name)


ob = None


def bind(names):
    global ob
    ob = Core(names)


def now():
    """FLEET_NOW moves the reminders only. Previews and approvals always expire on the system clock."""
    try:
        return float(os.environ["FLEET_NOW"])
    except (KeyError, ValueError):
        return time.time()


def write_private(path, data):
    """Replace a file so that a crash leaves the old or the new bytes, never a torn mix."""
    folder, tmp = os.path.dirname(path), None
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as e:
        raise ob.Fail("cannot write %s: %s" % (path, e.strerror))
    finally:
        if tmp:
            os.unlink(tmp)


# ---- damaged rows -------------------------------------------------------------------------------------------

class Ledger(dict):
    """The readable rows. `damaged` keeps the raw value of the others, which save_ledger writes back unchanged."""

    def __init__(self, rows=(), damaged=None):
        super().__init__(rows)
        self.damaged = damaged or {}


def row_ok(mid, m):
    def optional(value, kind):
        return value is None or (isinstance(value, kind) and not isinstance(value, bool))

    def parts_ok(parts):
        return isinstance(parts, list) and all(
            isinstance(p, dict) and isinstance(p.get("id"), str) and optional(p.get("from"), str)
            and isinstance(p.get("sha"), str) and re.fullmatch(r"[0-9a-f]{64}", p["sha"])
            and optional(p.get("chat"), str) and strings(p.get("attachments")) for p in parts)

    def strings(value):
        return value is None or (isinstance(value, list) and all(isinstance(x, str) for x in value))

    if not isinstance(m, dict) or m.get("id") != mid or m.get("state") not in ob.STATES + (ob.UNCLEAR,):
        return False
    if not all(optional(m.get(k), str) for k in ("chat", "app", "threadId", "sha", "from", "createdAt", "updatedAt",
                                                 "waitingSince", "mergedInto", "approval", "sendSnapshot", "stagedTab", "stagedBy")):
        return False
    if not channel.row_ok(m) or not gmail.row_ok(m):
        return False
    shown, merge = m.get("sendPreview"), m.get("merge")
    if not optional(m.get("sendNumber"), int) or not optional(shown, dict) or not strings(m.get("attachments")):
        return False
    if shown and not optional(shown.get("number"), int):
        return False
    if merge is not None and not (isinstance(merge, dict) and isinstance(merge.get("token"), str)
                                  and parts_ok(merge.get("parts")) and merge["parts"]):
        return False
    return (parts_ok(m.get("mergedFrom", [])) and isinstance(m.get("notSent", []), list)
            and all(isinstance(x, dict) for x in m.get("notSent", []))
            and isinstance(m.get("rechecks", {}), dict) and isinstance(m.get("sentOutside", {}), dict)
            and all(isinstance(x, str) for x in m.get("sentOutside", {}).values()))


def plain(value):
    """A text or a number as text that can be written as UTF-8 (half an emoji can't). None for anything else."""
    if type(value) in (int, float):
        return str(value)
    return value.encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else None


# They can show the rest of a line in another order. Not the whole category Cf: the joiners inside an emoji are in it too.
DIRECTION = frozenset(map(chr, [0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]))


def cell(value, width=None):
    """One value on one line of a list."""
    text = "".join(ascii(c)[1:-1] if c in DIRECTION or unicodedata.category(c) in ("Cc", "Cs") else c
                   for c in " ".join((plain(value) or "").split()))
    return text[:width]


def odd(r):
    """The adapter's row says something about this delivery that can't be read, so the chat wasn't checked for it."""
    return any(r.get(k) is not None and type(r[k]) not in (str, int, float)
               for k in ("state", "messageId", "sha", "threadId"))


def clean_row(r):
    """Give every field an adapter filled its type, so that it can't damage a ledger row or stop the others."""
    for k in r:
        if k in ("state", "odd"):
            continue
        if k == "replied":
            r[k] = None if r[k] is None else bool(r[k])
        elif k == "messageId":
            r[k] = r[k] if ob.receipt_message_id(r[k]) is not None else None
        else:
            text = plain(r[k])
            if (k == "id" and text and not (re.fullmatch(r"\S{1,128}", text) and text.isprintable())
                    or k in ("sha", "stagedSha") and not is_hash(text)
                    or k in ("id", "threadId") and isinstance(r[k], str) and text != r[k]
                    or k == "updatedAt" and ob.parse_iso(text) is None):
                text = None
            r[k] = text
    return r


def adapter_label(m):
    return m.get("source") in ("adapter", "compose") or m.get("chatFrom") == "adapter"


def is_hash(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9._:+/=-]{1,128}", value))


def log_names(m):
    """(id, chat, sha) for the log. A label the adapter gave could be message text, so it stays out, and so does the id of
    compose-box text, which is made of that label. A row from an older kit can hold a hash that isn't one."""
    mid = m.get("id")
    if m.get("orphan"):
        mid = "compose:" + hashlib.sha256(mid.encode("utf-8", "replace")).hexdigest()[:12]
    # issue #1003: an email's chat is its To addresses
    return mid, None if adapter_label(m) or m.get("email") else m.get("chat"), m["sha"] if is_hash(m.get("sha")) else None


def listed(m, d):
    """What `ll` adds to a row. A row that can't be described is still listed, and so are the others."""
    try:
        return {"flags": ob.flags(m, d), "line": ob.first_line(m["id"], m), "age": ob.age(m.get("createdAt") or m.get("updatedAt"))}
    except Exception:
        return {"flags": ["unreadable"], "line": "", "age": "?"}


def check_words(a):
    """Bytes in an argument that aren't UTF-8 would be saved and then break every place that shows them. File names may
    have them."""
    for k, value in vars(a).items():
        if isinstance(value, str) and k not in ("text_file", "attachment") and plain(value) != value:
            raise ob.Fail("%s isn't UTF-8; nothing was written" % ("the id" if k == "id" else "--" + k.strip("_")))


def split_damaged(rows):
    bad = {mid: m for mid, m in rows.items() if not row_ok(mid, m)}
    return Ledger({mid: m for mid, m in rows.items() if mid not in bad}, bad)


def refuse_damaged(d, mid):
    if mid in getattr(d, "damaged", {}):
        raise ob.Fail("the ledger row of %s is damaged, so it is set aside and can't be used; its raw value is still in %s"
                      % (mid, ob.LEDGER))


# ---- merging ------------------------------------------------------------------------------------------------

def part_path(sha):
    return os.path.join(ob.ODIR, "parts", sha + ".md")


def save_part(data):
    sha = hashlib.sha256(data).hexdigest()
    write_private(part_path(sha), data)
    return sha


def read_part(part):
    try:
        with open(part_path(part["sha"]), "rb") as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != part["sha"]:
            raise ValueError("it changed on disk")
        return data.decode("utf-8")
    except (OSError, ValueError) as e:
        raise ob.Fail("cannot read the text of %s in %s: %s" % (part["id"], part_path(part["sha"]), e))


def local(m):
    """This box owns the text: not a row the adapter listed, not compose-box text, not an id both sides use."""
    return not (m.get("orphan") or m.get("whosaidCollision") or m.get("source") in ("adapter", "compose"))


def thread_of(m):
    """The exact place a draft goes to. Issue #978: a Jira draft with no thread goes to the issue its To names. Issue
    #1047: a channel's new post and each of its threads are places of their own."""
    if m.get("channelTarget"):
        return channel.key(m["channelTarget"])
    return jira.issue_of(m) if m.get("app") == "jira" else m.get("threadId")


def merge_key(m):
    """What two drafts must share to become one: the app and the exact thread, never a name. None never merges."""
    if (m.get("state") in ob.OPEN and local(m) and m.get("app") and thread_of(m)
            and os.path.isfile(ob.body_path(m["id"]))):
        return m["app"], thread_of(m)
    return None


def twins(d, mid, app, thread):
    return [x for x in d.values() if x["id"] != mid and app and thread and merge_key(x) == (app, thread)]


def app_of(m):
    """whosaid rows carry no app; only they have a thread from an adapter, and whosaid only knows Teams."""
    return m.get("app") or ("teams" if m.get("source") == "adapter" and m.get("threadId") else None)


def same_chat(o, app, thread, chat):
    """Two drafts go to one chat: the same app and exact thread id, whatever the label. The label decides only when a
    thread id is missing. An app nobody named rules nothing out."""
    if app and app_of(o) and app_of(o) != app:
        return False
    if thread and thread_of(o):
        return thread_of(o) == thread
    return o.get("chat") == chat


def check_body_name(d, mid):
    """Two ids can share one body file (a:b and a_b, or A and a on a Mac). The second would overwrite the first."""
    path = ob.body_path(mid).casefold()
    for o in d.values():
        if o["id"] != mid and local(o) and o["state"] in ob.OPEN + (ob.UNCLEAR,) \
                and ob.body_path(o["id"]).casefold() == path:
            raise ob.Fail("%s and the open draft %s would share one text file; use another id" % (mid, o["id"]))


def new_revision(m):
    m["sendRevision"] = uuid.uuid4().hex


def facts(m):
    """What the human approves about a draft, in the fingerprint's own fields, with attachment paths instead of their
    bytes: the same path with new bytes is caught by the fingerprint itself, which reads the files again."""
    return ob.content(m.get("app"), m.get("chat"), m.get("threadId"), m.get("sha"),
                      [(path, None) for path in m.get("attachments") or []], m.get("mentions"), m.get("members"),
                      subject=m.get("topic"), target=m.get("channelTarget"), mail=m.get("email"))


def new_bytes(m, files):
    """Issue #1104: keep the hash of each attachment on the row (or part), and say whether a file it had has new bytes now."""
    now, old = {}, m.pop("fileShas", None)
    for path in files or []:
        try:
            now[path] = hashlib.sha256(ob.read_attachment(path)).hexdigest()
        except (OSError, ob.Fail):
            now[path] = None
    if now:
        m["fileShas"] = now
    return isinstance(old, dict) and any(path in now and now[path] != sha for path, sha in old.items())


def void(m):
    """An earlier preview and approval don't count anymore, and the text must be verified again."""
    new_revision(m)
    ob.set_state(m, "stale" if m["state"] in ob.READY else "drafted")


def part_of(m):
    try:
        with open(ob.body_path(m["id"]), "rb") as f:
            sha = save_part(f.read())
    except OSError:
        raise ob.Fail("cannot read the text of %s, so nothing was merged" % m["id"])
    part = {"id": m["id"], "from": m.get("from"), "at": m.get("updatedAt"), "sha": sha, "topic": m.get("topic"),
            "chat": m.get("chat"), "attachments": list(m.get("attachments") or [])}
    if m.get("fileShas"):
        part["fileShas"] = m["fileShas"]
    if m.get("mergedFrom"):
        part.update(combined=True, attachments=[])  # its files belong to the ids in mergedFrom
    return part


def own_parts(host):
    """{id: its newest part}. An id owns its latest text, chat label and attachments; a combined text is nobody's own."""
    return {p["id"]: p for p in host.get("mergedFrom", []) + (host.get("merge") or {}).get("parts", [])
            if not p.get("combined")}


def all_attachments(host):
    return list(dict.fromkeys(path for p in own_parts(host).values() for path in p.get("attachments") or []))


def wait_for_text(host, parts):
    """Put parts on a draft. From here until the combined text is written it can't be verified, approved or sent."""
    if not host.get("merge"):
        host["merge"] = {"at": ob.iso(), "parts": [part_of(host)]}
    host["merge"]["parts"].extend(parts)
    host["merge"]["token"] = uuid.uuid4().hex[:12]
    new_revision(host)
    ob.set_state(host, "drafted")


def fold(d, m, other, new=False):
    """Merge m and the open draft other (the --join one), which share m's app and thread, into the one that waited
    longest. Returns it, or None. Drafts for the thread that nobody named stay apart (#628). m's chat label, the newest,
    counts for all of it."""
    key = merge_key(m)
    group = sorted((x for x in d.values() if key and merge_key(x) == key and (x is m or x["id"] == other)),
                   key=lambda x: (new and x is m, x.get("createdAt") or "", x["id"]))
    if len(group) < 2:
        return None
    host = group[0]
    newest = m
    if newest is not host:
        host["merge"] = host.get("merge") or {"at": ob.iso(), "parts": [part_of(host)]}  # with the label it had
        host["chat"] = newest.get("chat")
        host["chatFrom"] = "adapter" if adapter_label(newest) else None
    for o in group[1:]:
        wait_for_text(host, o["merge"]["parts"] if o.get("merge") else [part_of(o)])
        if o.get("mergedFrom"):
            host["mergedFrom"] = host.get("mergedFrom", []) + o.pop("mergedFrom")
        if o.get("sentOutside"):
            host.setdefault("sentOutside", {}).update(o.pop("sentOutside"))
        if o.get("mentions"):  # the joined text's mentions go with it (#740)
            host["mentions"] = list(dict.fromkeys(list(host.get("mentions") or []) + o["mentions"]))
        o.pop("merge", None)
        new_revision(o)
        ob.set_state(o, "dropped")
        o.update(mergedInto=host["id"], droppedReason="merged into %s" % host["id"])
        ob.log("merge", o, into=host["id"])
    return host


def host_of(d, m):
    """The draft that holds m's text now: m itself, or the end of its mergedInto chain."""
    seen = set()
    while m and m.get("mergedInto") and m["id"] not in seen:
        seen.add(m["id"])
        m = d.get(m["mergedInto"])
    return None if not m or m["id"] in seen else m


def in_merge(cur):
    """An add for this row goes through add_part: its text lives in, or beside, the text of another draft."""
    if not cur:
        return False
    if cur.get("mergedInto") and cur["state"] == "dropped":
        return True
    return cur["state"] in ob.OPEN and bool(cur.get("merge") or cur.get("mergedFrom"))


def add_part(d, a, cur, text, sha, metadata):
    host = host_of(d, cur)
    if not host or not ob.allowed(host, "add"):
        raise ob.Fail("%s was merged into %s, which is %s; use a new id"
                      % (a.id, cur.get("mergedInto"), host["state"] if host else "gone"))
    if a.separate or (a.join and a.join != host["id"]):
        raise ob.Fail("%s is already part of %s; it can't be joined or kept separate" % (a.id, host["id"]))
    if text is None and sha:
        raise ob.Fail("%s is part of %s; a new text needs --text-file, not only --sha" % (a.id, host["id"]))
    app, thread = (metadata.get(k, cur.get(k)) for k in ("app", "threadId"))
    target = metadata.get("channelTarget", None if {"threadId", "members"} & set(metadata) else cur.get("channelTarget"))
    place = [app, thread_of({"app": app, "threadId": thread, "chat": a.chat or cur.get("chat"), "channelTarget": target})]
    if target and a.chat != channel.destination(target):
        place = None  # issue #1047: the label of a channel is its team and channel, never another place's
    if place != [host.get("app"), thread_of(host)]:
        # The owner says the destination is wrong. A merged draft can't move, but what was approved must not go out.
        void(host)
        ob.save_ledger(d)
        ob.log("void", host, reason="%s names another app or thread" % a.id)
        raise ob.Fail("%s is part of %s, which goes to another app or thread and can't move; use a new id there. An "
                      "approval of %s is void now" % (a.id, host["id"], host["id"]))
    owner = a.from_ or cur.get("from")
    touch(host, a.from_ or ob.who())
    ob.dispatch.rechecked(host, a.from_ or ob.who(), "updated")
    mine = own_parts(host).get(a.id) or {}
    before, label = facts(host), mine.get("chat", cur.get("chat"))
    files = metadata.get("attachments", list(mine.get("attachments") or []))
    # A clear through the merged id clears the whole draft: the files of every text joined to it too (#740). A clear
    # through a joined id clears only that id's own files, and --attachment stays per text either way.
    cleared = [p for p in host.get("mergedFrom", []) + (host.get("merge") or {}).get("parts", [])
               if a.clear_attachments and cur is host and p["id"] != a.id and p.get("attachments")]
    for p in cleared:
        p["attachments"] = []
    # Mentions belong to the whole draft, whichever of its ids names them (#740: they were dropped here).
    mentioned = "mentions" in metadata and metadata["mentions"] != list(host.get("mentions") or [])
    if "mentions" in metadata:
        host["mentions"] = metadata["mentions"]
    if a.topic and cur is host:
        host["topic"] = a.topic  # a label, not something the human approves, so it voids nothing (#740)
    if a.chat != label:
        host["chat"] = a.chat  # the newest change of the label counts for the whole draft
        host.pop("chatFrom", None)
    whole = text is not None and cur is host and not host.get("merge") and sha == host.get("sha")  # the combined text
    lost = text is not None and not os.path.isfile(ob.body_path(host["id"]) if whole else part_path(sha))
    if whole and lost:
        write_private(ob.body_path(host["id"]), text.encode())
    if text is not None:
        save_part(text.encode())  # also when it is unchanged: that repairs a lost file
    if mine and (text is None or sha == mine["sha"] or whole):
        changed = a.chat != label or files != list(mine.get("attachments") or []) or bool(cleared) or mentioned
        mine.update(chat=a.chat, attachments=files)
        again = new_bytes(mine, files) or lost
        if host.get("merge"):
            if changed:
                host["merge"]["token"] = uuid.uuid4().hex[:12]
                new_revision(host)
        else:
            host["attachments"] = all_attachments(host)
            if facts(host) != before:
                void(host)
        changed = changed or again or facts(host) != before  # a mail's subject too
        mark = ob.owed(d, a.id, changed)
        ob.save_ledger(d)
        a.saved = mark
        if changed:
            ob.log("update", dict(cur, chat=a.chat, chatFrom=None), into=host["id"])
        print("OK %s is %s part of %s (%s)" % (a.id, "changed as" if changed else "unchanged and already", host["id"],
                                             host["state"]))
        return 0
    part = {"id": a.id, "from": owner, "at": ob.iso(), "sha": sha, "topic": a.topic or cur.get("topic"), "chat": a.chat,
            "attachments": files}
    new_bytes(part, files)
    wait_for_text(host, [part])
    mark = ob.owed(d, a.id, True)
    ob.save_ledger(d)
    a.saved = mark
    ob.log("merge", dict(cur, sha=sha), into=host["id"])
    say_merged(a.id, host)
    return 0


def say_merged(mid, host):
    print("MERGE %s into %s: %d texts wait for OUTBOX to combine them (fleet outbox merge %s); nothing can be approved "
          "or sent until then" % (mid, host["id"], len(host["merge"]["parts"]), host["id"]))
    if ob.snooze.until(host):  # issue #1054
        print("NOTE %s is %s" % (host["id"], ob.snooze.told(host)))


def kept_apart(d, m):
    """Say which other unsent drafts for the same thread stay separate, and why."""
    for o in d.values():
        if (o["id"] == m["id"] or o["state"] not in ob.OPEN + (ob.UNCLEAR,) or not thread_of(m)
                or (thread_of(o), o.get("app") or "teams") != (thread_of(m), m.get("app"))):
            continue
        why = ("its delivery is unclear" if o["state"] == ob.UNCLEAR else
               "the chat app owns it" if not local(o) else
               "drafts merge only when asked; add with --join %s to merge them" % o["id"]
               if merge_key(o) and merge_key(o) == merge_key(m) else "one of them has no text here")
        print("NOTE %s stays apart from %s for the same thread: %s" % (m["id"], o["id"], why))


def visible(text):
    """Draft text for a terminal: control characters escaped."""
    if not sys.stdout.isatty():
        return text
    return "".join(ascii(c)[1:-1] if c != "\n" and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c
                   for c in text)


def cmd_merge(a):
    if not a.text_file:
        if a.token:
            raise ob.Fail("merge --token goes with --text-file")
        with ob.Locked():
            m = ob.get(ob.load_ledger(), a.id)
            if not m.get("merge"):
                raise ob.Fail("%s has no texts to combine" % a.id)
            ob.own_text_only("merge", a.id, *(p.get("from") for p in m["merge"]["parts"]))
            parts = [dict(p, text=read_part(p)) for p in m["merge"]["parts"]]
        out = {"id": a.id, "app": m.get("app"), "chat": m.get("chat"),
               "threadId": None if m.get("channelTarget") else thread_of(m),
               **({"channelTarget": m["channelTarget"]} if m.get("channelTarget") else {}),
               "token": m["merge"]["token"], "parts": parts, "attachments": all_attachments(m), "sentOutside": m.get("sentOutside") or {}}
        if a.json:
            print(json.dumps(out, indent=1))
            return 0
        print("%s (%s, %s): %d texts to combine" % (a.id, out["app"], out["chat"], len(parts)))
        for n, p in enumerate(parts, 1):
            print("---- %d of %d: %s from %s, %s%s" % (n, len(parts), p["id"], p.get("from") or "?", p.get("at") or "?",
                                                      ", attachments: " + ", ".join(p["attachments"])
                                                      if p["attachments"] else ""))
            print(visible(p["text"]))
        if out["attachments"]:
            print("---- attachments of the combined draft: %s" % ", ".join(out["attachments"]))
        for mid in out["sentOutside"]:
            print("NOTE an earlier text of %s already went out in the chat app; don't repeat it" % mid)
        print("---- write the combined text: fleet outbox merge %s --token %s --text-file -" % (a.id, out["token"]))
        return 0
    if not a.token:
        raise ob.Fail("merge --text-file needs the --token that fleet outbox merge %s shows" % a.id)
    text = ob.message_text(ob.read_text(a.text_file))  # no trailing blank line (#870)
    if not text.strip():
        raise ob.Fail("the combined text is empty")
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, a.id)
        merge = m.get("merge")
        if not merge:
            raise ob.Fail("%s is %s and has no texts to combine" % (a.id, m["state"]))
        ob.check(m, "merge")
        if merge["token"] != a.token:
            raise ob.Fail("another text arrived for %s since that token; read them all again (fleet outbox merge %s)"
                          % (a.id, a.id))
        for p in merge["parts"]:
            read_part(p)  # every text must still be readable when its draft stops naming it
        # The parts keep every text, so a crash after the body write leaves the merge open and nothing lost.
        write_private(ob.body_path(a.id), text.encode())
        files = all_attachments(m)
        m["mergedFrom"] = m.get("mergedFrom", []) + [
            {k: p[k] for k in ("id", "from", "sha", "chat", "attachments", "fileShas", "combined", "posted")
             if k in p} for p in merge["parts"]]
        m.update(sha=hashlib.sha256(text.encode()).hexdigest(), attachments=files)
        del m["merge"]
        new_revision(m)
        ob.set_state(m, "drafted")
        ob.save_ledger(d)
        ob.log("merged", m, parts=[p["sha"] for p in merge["parts"]])
    print("OK %s %s: one text from %d (sha %s)" % (a.id, m["state"], len(merge["parts"]), m["sha"][:12]))
    return 0


def late_ids(m, noted, mid=None):
    """The message ids that were noted on a draft since `noted`, other than the id of this very message."""
    return [x for k, x in (m.get("sentOutside") or {}).items() if noted.get(k) != x and x != mid]


def sent_outside(d, m, r, changes):
    """The chat app says a text went out, but the draft holds more or other text now: a merge, or an edit after a
    delivery the human called not sent. Closing it would lose the rest, so note it, void any approval and leave it
    open. On a draft that is being sent, unclear or closed only the note is made: its state and its own message id stay.
    Returns True when the adapter row is dealt with."""
    host = host_of(d, m)
    if r["state"] != "sent" or not host:
        return bool(m.get("mergedInto") and m["state"] == "dropped")
    tried = [x.get("sha") for x in m.get("notSent", [])]
    edited = bool(tried) and m.get("sha") not in tried
    message = ob.receipt_message_id(r.get("messageId")) or "unknown"
    notes = host.get("sentOutside") or {}
    if m is host and not m.get("merge"):
        same = r.get("sha") == m.get("sha") if r.get("sha") else None
        if m["state"] == "sent":
            if message == "unknown" or ob.receipt_message_id(m.get("messageId")) in (None, message):
                return False
            if not tried and (same or not m.get("mergedFrom")):
                return False
        elif m["state"] == "dropped":
            return False
        elif same or not (m.get("mergedFrom") or edited):
            return False  # this text itself went out
        elif same is None and not edited and m["state"] == ob.UNCLEAR:
            return False
        elif same is None and not tried and m["state"] == "staged" and notes.get(m["id"]) != message:
            return False
    if notes.get(m["id"]) == message:
        return True
    host.setdefault("sentOutside", {})[m["id"]] = message
    if host.get("merge"):
        host["merge"]["token"] = uuid.uuid4().hex[:12]
    if host["state"] in ob.OPEN:
        new_revision(host)
        ob.set_state(host, "drafted" if host.get("merge") else "stale")
    ob.log("sent-earlier-text", m, into=host["id"], messageId=message)
    changes.append(("WARN", m["id"], "an earlier text went out as message %s; %s is %s; tell DECIDE"
                    % (message, host["id"], host["state"])))
    return True


def sync_skips(d, m, r, changes):
    return sent_outside(d, m, r, changes) or bool(m.get("merge"))


# ---- changed facts ------------------------------------------------------------------------------------------

def touch(m, by):
    m.setdefault("rechecks", {})[by] = ob.iso(now())


def cmd_recheck(a):
    with ob.Locked():
        d = ob.load_ledger()
        m = host_of(d, ob.get(d, a.id))
        if not m:
            raise ob.Fail("the draft that %s was merged into is gone" % a.id)
        ob.check(m, "recheck")
        touch(m, a.by or ob.who())
        ob.dispatch.rechecked(m, a.by or ob.who(), "unchanged")
        ob.save_ledger(d)
        ob.log("recheck", m)
    print("OK %s rechecked, nothing changed" % m["id"])
    return 0


def flags(m):
    out = []
    if m.get("merge"):
        out.append("merge-pending")
    if m.get("sentOutside") and m.get("state") in ob.OPEN:
        out.append("earlier-text-sent")
    if m.get("copiedAt") and m.get("state") in ob.OPEN:
        out.append("copied")
    return out


# ---- app switches and the copy ------------------------------------------------------------------------------

def read_config(cfg, path):
    """The keys of outbox.json this module uses. They stay out of cfg["send"], which every approval is bound to."""
    def argv(value):
        return isinstance(value, list) and value and all(isinstance(x, str) for x in value)

    switches, copy, send = cfg.get("switches") or {}, cfg.get("copy") or {}, cfg.get("send") or {}
    if not isinstance(switches, dict) or not isinstance(copy, dict):
        raise ob.Fail("outbox config %s: switches and copy must be objects" % path)
    if copy.get("command") is not None and not (argv(copy["command"])
                                                and any("{body_file}" in x for x in copy["command"])):
        raise ob.Fail("outbox config %s: copy.command must be an argv list with {body_file}" % path)
    apps = send.get("apps", ["teams"])
    if not (isinstance(apps, list) and all(isinstance(x, str) for x in apps)):
        raise ob.Fail("outbox config %s: send.apps must be a list of app names" % path)
    builtin = send.get("builtin") or []
    if not (isinstance(builtin, list) and all(x in BUILTINS for x in builtin)):
        raise ob.Fail("outbox config %s: send.builtin can only list %s" % (path, " and ".join(BUILTINS)))
    if set(builtin) & set(apps):
        raise ob.Fail("outbox config %s: %s can't be in both send.apps and send.builtin"
                      % (path, " and ".join(sorted(set(builtin) & set(apps)))))
    codes = send.get("not_delivered_exit") or []
    if not (isinstance(codes, list) and all(type(x) is int and x > 0 for x in codes)):
        raise ob.Fail("outbox config %s: send.not_delivered_exit must be a list of exit codes > 0" % path)
    if set(codes) & set(send.get("unconfirmed_exit") or []):
        raise ob.Fail("outbox config %s: an exit code can't be both unconfirmed and not delivered" % path)
    # on only for a literal true, like send.enabled
    return {"switches": {app: switches.get(app) is True for app in (OWN_APPS if "email" in builtin else SWITCHED_APPS)}, "sendApps": apps,
            "sendBuiltin": builtin, "jira": cfg.get("jira"), "outlook": cfg.get("outlook"), "email": cfg.get("email"),
            "notDeliveredExit": codes, "copy": {"command": copy.get("command")}}


def for_app(cfg, app):
    """The config a draft for this app is approved and sent with. Only an app in send.builtin has other settings."""
    if app not in cfg["sendBuiltin"]:
        return cfg
    own = BUILTINS[app]
    if app == "jira":  # issue #724: the sender is part of the settings a card binds, so another one needs a new card
        own = JIRA_SENDERS.get(jira.sender_of(cfg["jira"]), jira)
    return {**cfg, "notDeliveredExit": [own.NOT_SENT], "send": {
        **cfg["send"], "snapshot": True, "command": [own.BUILTIN, "{approval_file}"],
        "unconfirmed_exit": [own.UNCLEAR]}}


def bound_chat(cfg, app, m):
    """The exact chat the kit's own sender would use now. It is part of the approval, so another chat needs a new card.
    Empty for every other sender and while the app is off."""
    if app not in cfg["sendBuiltin"] or not cfg["switches"][app] or not cfg["send"]["enabled"]:
        return {}
    if app == "email":  # issue #1003: where the kit asks Gmail, and the account outbox.json names
        return {"chatId": gmail.chat_id(cfg["email"], m.get("email"))}
    if app == "outlook":  # issue #944: the host and the exact recipients, and the agent tab it was staged in
        return {"chatId": outlook.chat_id(cfg["outlook"], m.get("threadId")),
                "tab": m.get("stagedTab") if m.get("stagedSurface") == "tab" else None}
    if app == "jira":  # the issue on the configured host: another host needs a new card (issue #709)
        out = {"chatId": jira.target((cfg["jira"] or {}).get("api") if isinstance(cfg["jira"], dict) else None,
                                     thread_of(m))}
        if jira.via(cfg["jira"]):  # requests through jira.gateway: another gateway needs a new card too
            out["via"] = jira.via(cfg["jira"])
        return out
    if sys.platform != "darwin":
        return {}
    return {"chatId": messages.chat_of(m.get("threadId"))}


def chat_kind(chat):
    """"one person" or "a group" for a chat id of the kit's own sender. Another sender's ids say nothing about that."""
    if isinstance(chat, str) and chat.startswith("gmail:"):  # issue #1003: To and Cc are on the card
        return None
    if messages.first_number(chat):  # issue #1228
        return "one person, as the first message to %s, by iMessage only" % messages.first_number(chat)
    where = messages.target(chat)
    return (where and {"person": "one person", "group": "a group"}[where[0]]) or outlook.kind(chat) or jira.kind(chat)


def own_sender(command):
    return next((x for x in OWN if command and command[0] == x.BUILTIN), None)


def sender_argv(command):
    own = own_sender(command)
    return [sys.executable, own.__file__] + command[1:] if own else command


NOT_SENT_WHY = "the adapter proved that nothing went out"
# Issue #766: whosaid's compose-box checks that refuse the same staged text every time, so a retry of the same approved
# text only spends the approval. Anything else (the page hidden, the box changed by a person) keeps the one retry.
SAME_EVERY_TIME = ("contains unexpected elements or formatting", "formatting differs from the staged draft",
                   "text colors differ")


def why_not_sent(command, out, text="", err=""):
    """The kit's own sender's fixed sentence, else the "error" of the adapter's receipt (whosaid names why it refused,
    issue #766) on one line, the message text masked and cut like a stderr tail (#600), else that stderr tail, else the
    generic sentence."""
    own = own_sender(command)
    if own:
        return own.reason_of(out) or NOT_SENT_WHY
    lines = [x for x in (out or "").splitlines() if x.strip()]
    try:
        error = json.loads(lines[-1]).get("error") if lines else None
    except (ValueError, AttributeError, RecursionError):
        error = None
    if not isinstance(error, str) or not ob.flat(error):
        error = err if isinstance(err, str) else ""
    return ob.stderr_tail(error, text) or NOT_SENT_WHY


def why_unclear(command, out):
    """What the kit's own Messages sender saw behind an unclear send, or None (issue #1228)."""
    return messages.unclear_of(out) if own_sender(command) is messages else None


def refused_every_time(why):
    return any(x in why for x in SAME_EVERY_TIME)


def may_go_again(command, out):
    """Issue #1003: an approval of an email asks Gmail once. After any answer, a refusal too, it takes a new card."""
    return own_sender(command) is not gmail or gmail.may_go_again(out)


def ask_auth(command, out):
    """Issue #709: the Jira sender proved nothing went out because its token didn't resolve or was refused. AUTH owns
    tokens, so it gets one ask per such attempt (an attempt is the human's own send N, at most two per approval). The ask
    names the setting, never the host or a value. A failure to ask is printed and changes nothing else."""
    own = {jira.BUILTIN: jira, gmail.BUILTIN: gmail}.get(command[0])
    what = own and own.AUTH_ASK.get(own.code_of(out))
    if not what:
        return
    fleet = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "fleet")
    try:
        p = subprocess.run([fleet, "auth", "ask", "--what", what], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=60, env=dict(os.environ, FLEET_AUTH_AUTO="1"))
        if p.returncode:
            raise OSError("exit %d" % p.returncode)
    except (OSError, subprocess.SubprocessError) as e:
        print("WARN AUTH could not be asked for the %s (%s): hand it over with fleet auth ask --what \"%s\""
              % ("Gmail token" if own is gmail else "Jira token", e, what))


def takes_snapshot(send):
    return bool(send["snapshot"] and any("{approval_file}" in arg for arg in send["command"] or []))


WHOSAID_SHOW = ["whosaid", "drafts", "show", "{id}", "--json"]


def show_argv(adapter):
    """adapter.show, else for the whosaid format `whosaid drafts show ID --json` (issue #593: a config without it left
    every whosaid draft on copy, with no card to approve). The fleet format never reads it."""
    if adapter.get("show") is not None:
        return adapter["show"]
    return list(WHOSAID_SHOW) if adapter.get("format", "fleet") == "whosaid" else None


def close_argv(adapter):
    """How a draft whose text lives in whosaid is closed there once this ledger records it sent (issue #608):
    adapter.close, else the program adapter.show runs with `drafts mark-sent {id}` when that is whosaid's
    `drafts show`; false turns it off. None for the fleet format, whose drafts aren't in whosaid's store."""
    if adapter.get("format", "fleet") != "whosaid" or adapter.get("close") is False:
        return None
    if adapter.get("close") is not None:
        return adapter["close"]
    show = show_argv(adapter)
    return [show[0], "drafts", "mark-sent", "{id}"] if show and list(show[1:3]) == ["drafts", "show"] else None


def close_in_whosaid(mid, message=None):
    """Close a draft whose text lives in whosaid in whosaid's own store, after this ledger recorded it sent, so whosaid
    never keeps it open and folds the next draft for the chat into it (issue #608). Runs outside the lock. It only
    records: nothing is sent, a failure is logged and printed, and nothing tries it again. With a message id whosaid
    refuses, it closes once without one."""
    try:
        argv = close_argv(ob.load_config()["adapter"])
    except ob.Fail:
        return
    if not argv:
        return
    with ob.Locked():
        m = ob.load_ledger().get(mid)
    if not m or m["state"] != "sent" or m.get("source") != "adapter":
        return
    message = message or ob.receipt_message_id(m.get("messageId"))
    tries = [argv + ["--message", message], argv] if isinstance(message, str) and message.strip() else [argv]
    for each in tries:
        try:
            ob.run_adapter("close", each, mid=mid)
            ob.log("whosaid-closed", m, messageId=message if each is not argv else None)
            return
        except ob.Fail as e:
            said = " ".join(str(getattr(e, "detail", "") or "").split())[:200]
            if re.search(r"\bis already sent\b", said):
                ob.log("whosaid-closed", m, reason="already sent in whosaid")
                return
            failed = str(e)
    # The log keeps the command and its exit only: what whosaid printed can name a person.
    ob.log("whosaid-close-failed", m, reason=failed)
    print("WARN %s is sent here but still open in whosaid (%s: %s); it is not sent again. Close it there: whosaid "
          "drafts mark-sent %s%s" % (mid, failed, said or "no output", mid,
                                     " --message %s" % message if len(tries) > 1 else ""))


def stage_file_argv(adapter):
    """`whosaid drafts stage-file {stage_file}` for the whosaid format, from the program adapter.show runs when that is
    whosaid's `drafts show` (issue #629). It stages a draft kept outside whosaid's store and never sends. None: no way
    to derive it."""
    show = show_argv(adapter)
    if adapter.get("format", "fleet") != "whosaid" or not show or list(show[1:3]) != ["drafts", "show"]:
        return None
    return [show[0], "drafts", "stage-file", "{stage_file}"]


def snapshot_command(command):
    """The send command for a draft whosaid staged from a stage file: whosaid's `drafts send` with --snapshot, which
    sends the approved receipt and never reads whosaid's store. Unchanged when it already has it."""
    return command if "--snapshot" in command else command + ["--snapshot"]


def stages_on_send(cfg, m):
    """Issue #629: under the whosaid format a Teams draft that lives only in this ledger has no whosaid draft to send,
    so on send N OUTBOX stages that exact text with `drafts stage-file`, then sends it with `drafts send --snapshot`
    through whosaid's compose-box checks. Only for whosaid's own `drafts send` and a draft with a thread, or (#948,
    whosaid 1.77.0) one for a chat that doesn't exist yet, named by its members: whosaid stages it into New message to
    exactly them and the send makes the chat. Or (#1047) one for a Teams channel, when whosaid says it can post there."""
    command = cfg["send"]["command"] or []
    thread = m.get("threadId") if m is not None else None
    return bool(m is not None and cfg["adapter"]["format"] == "whosaid" and local(m) and m.get("app") == "teams"
                and m.get("app") not in cfg["sendBuiltin"]
                and (isinstance(thread, str) and thread.strip()
                     or thread is None and bool(m.get("members") or m.get("channelTarget")))
                and stage_file_argv(cfg["adapter"])
                and any(command[i:i + 2] == ["drafts", "send"] for i in range(len(command))))


def missing_settings(cfg):
    """What outbox.json still needs before its own send command can send. A 0.74 config has none of it."""
    out = []
    if not cfg["send"]["snapshot"]:
        out.append("set send.snapshot to true")
    if not takes_snapshot({**cfg["send"], "snapshot": True}):
        out.append("pass {approval_file} in send.command")
    if cfg["adapter"]["format"] == "whosaid" and not cfg["adapter"]["show"]:
        out.append("set adapter.show")
    return out


#: The Teams ids whosaid's sender takes, and any id Teams itself writes (a number, a colon). #1047
TEAMS_CHAT = re.compile(r"(?:19:[^\s@]+@(?:thread\.(?:v2|skype|tacv2)|unq\.gbl\.spaces)|48:notes)")
TEAMS_ID = re.compile(r"[0-9]+:")


def is_channel(app, thread):
    """Whether this is a Teams channel, by its id: only a channel's says @thread.tacv2, also with the ;messageid= of a
    link to one post. An old @thread.skype id can be a chat or a channel, and the id alone can't tell, so it is not
    called a channel here."""
    return app == "teams" and isinstance(thread, str) and "@thread.tacv2" in thread.casefold()


def no_sender(cfg, app, m):
    """Issue #1047: why no send can go to this draft's place, whatever the switches say, or None."""
    thread = m.get("threadId")
    if is_channel(app, thread):
        return channel.BARE
    if app == "teams" and isinstance(thread, str) and TEAMS_ID.match(thread) and not TEAMS_CHAT.fullmatch(thread):
        return "its thread isn't a Teams chat the fleet can send to"
    return channel.refusal(cfg, m) if app == "teams" else None


def way(cfg, app, m=None):
    """("send" | "copy", why). A send needs the app's switch, send.enabled and an adapter that is ready."""
    path = cfg["path"]
    if app not in SWITCHED_APPS and not (app == "email" and app in cfg["sendBuiltin"]):
        return "copy", "the fleet doesn't send %s" % (app or "a draft with no --app")
    why = no_sender(cfg, app, m) if m is not None else None
    if why:  # before the switches: turning one on would not help
        return "copy", why
    own = app in cfg["sendBuiltin"]
    if not own and app not in cfg["sendApps"]:
        return "copy", "no send adapter for %s (send.apps in %s)" % (app, path)
    if not cfg["switches"][app]:
        return "copy", "the %s switch is off: set switches.%s to true in %s" % (app, app, path)
    if not cfg["send"]["enabled"]:
        return "copy", "sending is off: set send.enabled to true in %s" % path
    if own and app == "jira":
        why = jira.refusal(cfg["jira"], m)
        if why:
            return "copy", "%s (jira in %s)" % (why, path) if m is None or why == jira.settings_error(cfg["jira"]) else why
        if cfg.get("jiraGateway"):  # what checked_gateway found
            return "copy", jira.REASONS[cfg["jiraGateway"]]
        by = {"rest": "the kit posts it", "mcp": "OUTBOX posts it through the Atlassian MCP, add only, and reads it back,",
              "command": "the jira.sender command posts it, and the kit reads it back,"}[jira.sender_of(cfg["jira"])]
        return "send", "the switch is on and %s as one Jira comment%s" % (
            by, " on issue " + thread_of(m) if m is not None else "")
    if own and app == "outlook":  # issue #944
        why = outlook.refusal(cfg["outlook"], m)
        if why:
            return "copy", "%s (outlook in %s)" % (why, path) if m is None or why == outlook.settings_error(cfg["outlook"]) else why
        if m is not None and (m.get("state") != "staged" or m.get("stagedSha") != m.get("sha") or not m.get("stagedTab")):
            return "send", "the switch is on: stage it first (fleet outbox stage %s) and the kit sends it from its own Outlook tab" % m["id"]
        return "send", "the switch is on and the kit sends it from its own Outlook tab%s" % (
            ", " + outlook.kind(outlook.chat_id(cfg["outlook"], m.get("threadId"))) if m is not None else "")
    if own and app == "email":  # issue #1003
        why = gmail.refusal(cfg["email"], m)
        if why:
            return "copy", "%s (email in %s)" % (why, path) if why == gmail.settings_error(cfg["email"]) else why
        return "send", "the switch is on and the kit sends it once through Gmail, then looks for it in Sent"
    if own:
        why = messages.refusal(m)
        if why:
            return "copy", why
        return "send", "the switch is on and the kit sends it through Messages%s" % (
            ", to " + chat_kind(messages.chat_of(m["threadId"]) or m["threadId"]) if m is not None else "")
    missing = missing_settings(cfg)
    if missing:
        return "copy", "the send adapter isn't ready for approved snapshots: %s in %s" % (", ".join(missing), path)
    if m is not None and cfg["adapter"]["format"] == "whosaid" and m.get("source") != "adapter":
        if stages_on_send(cfg, m):
            return "send", "the switch is on: on send N OUTBOX stages this exact text in whosaid and sends it there"
        return "copy", "this draft isn't in whosaid, so its adapter can't send it"
    if m is not None and cfg["adapter"]["format"] == "whosaid" and m.get("unsent") and m.get("whosaidClosed"):
        # #619: whosaid closed it when it was recorded sent, and nothing reopens it there, so whosaid can't send it.
        return "copy", "whosaid closed this draft when it was recorded sent, and nothing reopens it there"
    return "send", "the switch is on and the adapter is set"


def checked_gateway(cfg, *ids):
    """cfg, with what is wrong with jira.gateway for way() to say, when one of these drafts would go out through it
    (#1046). It asks the site for its cloud id, so call it outside the ledger lock. The sender checks again itself."""
    if "jira" not in cfg["sendBuiltin"] or jira.sender_of(cfg["jira"]) != "rest":
        return cfg
    with ob.Locked():
        d = ob.load_ledger()
    if not any(mid in d and app_of(d[mid]) == "jira" and way(cfg, "jira", d[mid])[0] == "send" for mid in ids):
        return cfg
    code = jira.site_problem(cfg["jira"], jira.own_gateway(cfg["jira"]))
    return {**cfg, "jiraGateway": code} if code else cfg


def cmd_switches(a):
    cfg = ob.load_config()
    out = []
    for app in SWITCHED_APPS + ("email", "slack"):
        how, why = way(cfg, app)
        ready = app in cfg["sendBuiltin"] or app in cfg["sendApps"] and not missing_settings(cfg)
        out.append({"app": app, "switch": cfg["switches"].get(app),
                    "adapter": (app in SWITCHED_APPS or app in cfg["sendBuiltin"]) and ready and cfg["send"]["enabled"],
                    "way": how, "reason": why})
    # issue #599: whosaid --version once, against what the raw outbox.json needs. A note, never a change of way: the
    # kit still tries the send, and a whosaid without the feature refuses it.
    import fleet_whosaid_version as wv
    ver = wv.check()
    if ver["status"] != "none":
        for x in out:
            if x["app"] == "teams":
                x["whosaid"] = {k: ver[k] for k in ("status", "have", "need", "by", "path", "reason")}
    import fleet_outbox_surface as surface
    for x in out:
        if x["app"] == "teams":  # issue #843: where the next Teams stage goes, and why
            x["stage"] = surface.next_stage(cfg)
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    for x in out:
        print("%-9s switch %-4s way %-5s %s" % (x["app"], {True: "on", False: "off", None: "none"}[x["switch"]],
                                               x["way"], x["reason"]))
    for x in out:
        if x.get("stage"):
            print("stage     %s next in %s: %s" % (x["app"], x["stage"]["surface"], x["stage"]["why"]))
    if ver["status"] == "old":
        print("whosaid   not ready: %s: %s" % (ver["reason"], wv.fix(ver)))
    elif ver["status"] in ("unknown", "absent"):
        print("whosaid   version not checked: %s" % ver["reason"])
    return 0


def rich(text):
    """The Markdown people use in a chat message as HTML: links, bold, code, bullets, paragraphs."""
    def inline(line):
        out = []
        for n, piece in enumerate(re.split(r"`([^`\n]+)`", line)):
            piece = html.escape(piece)
            if n % 2:
                out.append("<code>%s</code>" % piece)
                continue
            piece = re.sub(r"\[([^\]\n]+)\]\((https?://[^\s)]+|mailto:[^\s)]+)\)", r'<a href="\2">\1</a>', piece)
            out.append(re.sub(r"\*\*(\S(?:[^\n]*?\S)?)\*\*", r"<b>\1</b>", piece))
        return "".join(out)

    blocks = []
    for n, chunk in enumerate(re.split(r"^```[^\n]*\n(.*?)^```[ \t]*$", text, flags=re.M | re.S)):
        if n % 2:
            blocks.append("<pre>%s</pre>" % html.escape(chunk))
            continue
        for para in re.split(r"\n[ \t]*\n", chunk):
            run, bullets = [], []
            for line in [x for x in para.split("\n") if x.strip()] + [None]:
                item = re.match(r"\s*[-*] +(.*)", line) if line is not None else None
                if run and (item or line is None):
                    blocks.append("<p>%s</p>" % "<br>".join(run))
                    run = []
                if bullets and not item:
                    blocks.append("<ul>%s</ul>" % "".join("<li>%s</li>" % x for x in bullets))
                    bullets = []
                if item:
                    bullets.append(inline(item.group(1)))
                elif line is not None:
                    run.append(inline(line))
    return '<meta charset="utf-8">' + "".join(blocks)


# argv: the HTML file, the plain text file. JavaScript, because AppleScript can't put two types on the clipboard.
COPY_SCRIPT = """
ObjC.import('AppKit');
function run(argv) {
  const read = p => $.NSString.stringWithContentsOfFileEncodingError(p, $.NSUTF8StringEncoding, null);
  const board = argv[2] ? $.NSPasteboard.pasteboardWithName(argv[2]) : $.NSPasteboard.generalPasteboard;
  board.clearContents;
  if (!board.setStringForType(read(argv[0]), 'public.html') ||
      !board.setStringForType(read(argv[1]), 'public.utf8-plain-text')) throw new Error('the clipboard refused it');
}
"""


def copy_text(text, command):
    with tempfile.TemporaryDirectory(prefix="fleet-copy-") as folder:
        body, page = os.path.join(folder, "draft.md"), os.path.join(folder, "draft.html")
        write_private(body, text.encode("utf-8"))
        write_private(page, rich(text).encode("utf-8"))
        if command:
            argv, script = [x.replace("{body_file}", body) for x in command], None
        elif sys.platform == "darwin":
            argv, script = ["osascript", "-l", "JavaScript", "-", page, body], COPY_SCRIPT
        else:
            raise ob.Fail("no copy command for this system; set copy.command in %s" % ob.config_path())
        try:
            # Files, not pipes: a clipboard tool that stays alive to serve the text would hold a pipe open.
            with open(os.path.join(folder, "err"), "w+b") as err:
                p = ob.run_group(argv, 30, input=script, keep=True, stdout=subprocess.DEVNULL, stderr=err)
                err.seek(0)
                why = err.read(300).decode("utf-8", "replace").strip()
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise ob.Fail("the copy failed, nothing to paste: %s" % e)
        if p.returncode:
            raise ob.Fail("the copy failed, nothing to paste: %s exited %d: %s" % (argv[0], p.returncode, why))


def cmd_copy(a):
    end_on_signal()  # the draft's text is in a temp folder while the copy runs
    cfg = ob.load_config()
    with ob.Locked():
        owner = ob.get(ob.load_ledger(), a.id).get("from")  # set once, when the draft is added
    ob.own_text_only("copy", a.id, owner)  # a lane can read the clipboard
    with ob.checked_payload(a.id, cfg, "copy") as (d, m, (binding, text, files, _)):
        # Once it is on the clipboard the human may send it by hand, so an approval that wasn't used is void first.
        ob.hand.refuse(d, m, binding, "copy")
        new_revision(m)
        m.update(copiedAt=ob.iso(), copiedWhat=ob.desk.what(m))
        ob.hand.put(d, m, "copied", binding, binding["bodyHash"], since=m["copiedAt"])
        ob.save_ledger(d)
        ob.log("copy", m)
    copy_text(text, cfg["copy"]["command"])
    shown = m.get("sendPreview") or {}
    print("OK %s is on the clipboard for %s %s. Paste it, send it, then type %s"
          % (a.id, binding["app"] or "the chat app", binding["destination"],
             "sent %s in DECIDE" % ob.desk.label(shown)
             if shown.get("card") and shown.get("what") == ob.desk.what(m) and type(shown.get("number")) is int
             else "sent NUMBER in DECIDE, with the number of the card it shows for this draft"))
    for name, _ in files:
        print("attach by hand: %s" % name)
    return 0


# ---- unclear deliveries -------------------------------------------------------------------------------------

def unsettled(rows, mid=None):
    """The spent approvals whose delivery nobody has settled while the draft goes on. One of these blocks every further send."""
    settled = {r["approval"] for r in rows if r.get("outcome") in (NOT_SENT, EARLIER_TEXT)}
    return [r for r in rows if r.get("used") is True and r.get("version") and r["approval"] not in settled
            and (mid is None or r.get("id") == mid)]


def attempt(m, rows):
    """Names one delivery attempt, so an answer about an older one can't touch a newer one."""
    spent = unsettled(rows, m["id"])
    return m.get("approval") or (spent[-1]["approval"] if spent else "repair-%s-%s" % (
        re.sub(r"\D", "", m.get("updatedAt") or ""), hashlib.sha256(m["id"].encode()).hexdigest()[:8]))


def reopen(m, this, by, at, revision, kept=None):
    """Back to a draft that can go on. With kept (the successor approval of a proven non-delivery) the card and its
    revision stay, so that approval still matches; without it they go, and the next send needs a new card."""
    m.setdefault("notSent", []).append({"attempt": this, "sha": m.get("sha"), "at": at, "by": by,
                                        **({"nothingTyped": True} if by == "adapter" else {}),
                                        **({"kept": kept} if kept else {})})
    for key in ("approval", "sendSnapshot") if kept else ("sendPreview", "approval", "sendSnapshot"):
        m.pop(key, None)
    if not kept:
        m["sendRevision"] = revision
    checked = not m.get("merge") and (not local(m) or (m.get("sha") and m.get("verifiedSha") == m["sha"]))
    m.update(state="verified" if checked else "drafted", updatedAt=at)


def retry_id(old):
    """The approval that carries on after attempt old proved it sent nothing. Derived, so a crash and every later load
    come to the same one."""
    return "ap-" + hashlib.sha256(("retry " + old).encode()).hexdigest()[:32]


def successors(rows):
    """attempt -> the approval row that carries it on."""
    return {r["retryOf"]: r for r in rows if isinstance(r.get("retryOf"), str) and r["approval"] == retry_id(r["retryOf"])}


def finish_not_sent(d, rows):
    """Two crashes, at the spend and at the answer, both before the ledger write: the journal says `not sent`, and the
    ledger has never heard of the attempt. Give the draft what the answer would have. Every load before the next write
    must come to the same row, so nothing in here is random or the current time.

    The same for a crash after a proven non-delivery wrote its journal and its successor approval (not_sent's keep):
    the ledger still says unclear on that very attempt, and the adapter's own row is the proof, so nobody is asked.
    Not for a row that came back from a copy: it may have been sent, or dropped, after that."""
    handed = successors(rows)
    for row in rows:
        m = d.get(row.get("id"))
        kept = handed.get(row["approval"])
        proven = (kept and row.get("outcomeBy") == "adapter" and m and m["state"] == ob.UNCLEAR
                  and m.get("approval") == row["approval"] and not m.get("merge") and m.get("restoredTry") != row["approval"])
        if (row.get("outcome") == NOT_SENT and m and (m["state"] in ob.OPEN or proven)
                and row["approval"] not in [x.get("attempt") for x in m.get("notSent", [])]):
            at = row["outcomeAt"] if isinstance(row.get("outcomeAt"), str) else m.get("updatedAt")
            reopen(m, row["approval"], row.get("outcomeBy"), at,
                   hashlib.sha256(("not-sent " + row["approval"]).encode()).hexdigest()[:32],
                   kept=kept and kept["approval"])


def stop_for_reply(d, m, ap, stop):
    """Issue #890: the chat changed after the card, so this approval is used up and nothing went out. Its one journal
    row says both, before the ledger: a crash in between is finished by finish_not_sent, the same way on every load."""
    at = ob.iso()
    ob.record_approval({**ap, "used": True, "outcome": NOT_SENT, "outcomeBy": ob.replies.STOPPED, "outcomeAt": at,
                        "stop": stop})
    reopen(m, ap["approval"], ob.replies.STOPPED, at,
           hashlib.sha256(("not-sent " + ap["approval"]).encode()).hexdigest()[:32])
    ob.save_ledger(d)
    ob.log("not-sent", m, attempt=ap["approval"], settledBy=ob.replies.STOPPED, **{
        k: v for k, v in stop.items() if k in ("new", "edited", "gone", "older", "newest", "seen", "unread")})


def stop_line(stop):
    return ("%s. That approval is used up: read the chat, then show a new card and take a new send%s" % (
        ob.replies.told(stop),
        ". Its text may still be in the chat's compose box" if isinstance(stop, dict) and stop.get("staged") else ""))


def stop_notices():
    """Issue #890: a run that died between its stop and its line to DECIDE. The same line, once: its inbox id is the
    attempt's, so one that arrived is not written again."""
    if ob.replies.STOPPED.encode() not in (Path(ob.APPROVALS).read_bytes() if os.path.exists(ob.APPROVALS) else b""):
        return
    rows, _damaged = ob.approval_history()
    for row in rows:
        at = ob.parse_iso(row.get("outcomeAt")) if row.get("outcomeBy") == ob.replies.STOPPED else None
        if at is not None and 0 <= time.time() - at <= ob.AUTHORITY_TTL:
            ob.desk.tell_decide(row, "not sent", stop_line(row.get("stop")), again=False)


def stopped(m, rows):
    """The journal row of the stop this draft still waits behind: no card was shown since. None otherwise."""
    last = (m.get("notSent") or [{}])[-1]
    if m.get("sendPreview") or last.get("by") != ob.replies.STOPPED:
        return None
    return next((r for r in reversed(rows) if r["approval"] == last.get("attempt") and r.get("outcome")), None)


OTHER_TRY = "another try of it is still unclear, so it stays held and DECIDE asks about that"


def other_tries(m, this):
    """The tries of m besides this one that nobody has settled. An answer, and the kit's own proof, names one try."""
    return [r for r in unsettled(ob.read_send_approvals(m["id"]), m["id"]) if r["approval"] != this]


def wait_for(m, left, named=None):
    """m stays unclear until the last of its open tries is settled. named: the one it named, which it keeps while that is
    open, so its question still counts."""
    if left:
        ids = [r["approval"] for r in left]
        m.update(state=ob.UNCLEAR, approval=named if named in ids else ids[-1])


def not_sent(d, m, by, keep=None, reason=None, this=None):
    """Nothing went out. The approval stays spent; the draft needs a new preview and a new send. The journal is written
    first: a crash before the ledger leaves the draft unclear, and the same answer finishes it.

    keep is the approval row of an attempt the adapter proved sent nothing (never a person's answer, never an unclear
    end). Its card still counts: a successor row with a new id (retry_id) and the same binding, words, decision and
    time carries it on, so the retry needs no new approval but is its own attempt, and still expires when the first
    approval would have. Other drafts for the same thread stay apart (#628), so what was approved is what would go
    out. this: the try it is about, by default the one the draft names; any other open try keeps the draft unclear.
    Returns (host, kept approval id or None); host is None now that nothing folds in here."""
    rows = ob.read_send_approvals(m["id"])
    this = this or attempt(m, rows)
    left, named = other_tries(m, this), m.get("approval")
    for row in unsettled(rows, m["id"]):
        if row["approval"] == this:
            ob.record_approval({**row, "outcome": NOT_SENT, "outcomeBy": by, "outcomeAt": ob.iso()})
    # one retry (issue #630): the retry's own refusal spends the approval
    # issue #895: an approval from before the DECIDE desk was taken over ends with its own attempt
    void_now = any(r.get("takenOver") for r in rows if r.get("approval") == this)
    kept = (retry_id(this) if keep and keep.get("approval") == this and not keep.get("retryOf") and not m.get("merge")
            and not void_now and not left else None)
    revision = uuid.uuid4().hex
    reopen(m, this, by, ob.iso(), revision, kept=kept)
    m["waitingSince"] = ob.iso(now())
    host = None  # other drafts for the same thread stay apart; only an add with --join merges (#628)
    if kept and (host is not None or m.get("merge") or m["state"] not in ob.OPEN):
        m.pop("sendPreview", None)
        m["sendRevision"] = revision
        m["notSent"][-1].pop("kept", None)
        kept = None
    if kept:  # before the caller writes the ledger: a crash here is finished by finish_not_sent the same way
        successor = {k: v for k, v in keep.items() if k not in ("outcome", "outcomeBy", "outcomeAt")}
        successor.update(approval=kept, used=False, retryOf=this)
        ob.record_approval(successor)
    ob.log("not-sent", m, attempt=this, settledBy=by, **({"nothingTyped": True} if by == "adapter" else {}),
           **({"kept": kept} if kept else {}), **({"reason": reason} if reason else {}))
    wait_for(m, left, named)
    return host, kept


def settle(mid, this, answer, by, wait=None):
    with ob.Locked(wait):
        d = ob.load_ledger()
        m = ob.get(d, mid)
        rows = ob.read_send_approvals(mid)
        if not ob.allowed(m, "answer") or this not in [attempt(m, rows), *(r["approval"] for r in unsettled(rows, mid))]:
            raise ob.Fail("that answer is about an older attempt (%s); %s is %s and nothing changed"
                          % (this, mid, m["state"]))
        if ob.snapshot_active(m):
            raise ob.Fail("%s is being sent right now; nothing changed" % mid)
        host = None
        more = answer == "sent" and m.get("merge")
        if more:
            # repair-approvals made a draft unclear that holds other texts too: they stay, the old text is noted.
            for row in unsettled(rows, mid):
                if row["approval"] == this:
                    ob.record_approval({**row, "outcome": EARLIER_TEXT, "outcomeBy": by, "outcomeAt": ob.iso()})
            m.setdefault("sentOutside", {}).setdefault(mid, "unknown")
            m["merge"]["token"] = uuid.uuid4().hex[:12]
            named = m.get("approval")
            for key in ("sendPreview", "approval", "sendSnapshot"):
                m.pop(key, None)
            new_revision(m)
            ob.set_state(m, "drafted")
            wait_for(m, other_tries(m, this), named)
            ob.log("sent-earlier-text", m, attempt=this, settledBy=by)
        elif answer == "sent":
            row = next((r for r in rows if r["approval"] == this), None)
            if row:
                m["approval"] = this  # the try he answered about, which mark-unsent takes back
                if other_tries(m, this) and row.get("version") not in (None, (m.get("sendPreview") or {}).get("version")):
                    # its card too: the number of another open try answers that try's hold
                    m["sendPreview"] = {"number": row["number"], "letter": ob.desk.tag(row)[len(str(row["number"])):],
                                        "version": row["version"], "at": row.get("at"), "what": ob.desk.what(m)}
            ob.set_state(m, "sent")
            m.update(sentAt=ob.iso(), sentBy=by, sentProof="confirmed")
            ob.log("sent", m, attempt=this, settledBy=by)
        else:
            ob.hand.answer_check(d, m)
            ob.hand.answered(d, m, by, this=this)
            host, _ = not_sent(d, m, by, this=this)
        ob.save_ledger(d)
        held = "; " + OTHER_TRY if m["state"] == ob.UNCLEAR else ""
    if more:
        return "the earlier text of %s is sent; the texts that wait in it stay (fleet outbox merge %s)%s" % (mid, mid, held)
    if answer == "sent":
        return "%s is sent" % mid
    if held:
        return "%s wasn't sent by that try%s" % (mid, held)
    return "%s wasn't sent and nothing goes out by itself; %s" % (
        mid, "another draft waits for the same thread, so both are %s now (fleet outbox merge %s)"
        % (host["id"], host["id"]) if host else
        "it needs a new preview and a new send")


def confirmed_not_delivered(rc, out, cfg):
    """All three facts: the exit code is configured as "not delivered", the process ended by itself (run_adapter raises
    on a timeout, and a signal is never a code above 0), and its last line says ok false and sent false."""
    listed = rc in cfg["notDeliveredExit"]
    # Issue #630: with no list at all, the receipt has to say it by itself: result not_sent and its own exit code.
    alone = (not cfg["notDeliveredExit"] and type(rc) is int and rc > 0
             and rc not in (cfg["send"].get("unconfirmed_exit") or []))
    if not (listed or alone):
        return False
    lines = [x for x in (out or "").splitlines() if x.strip()]
    try:
        last = json.loads(lines[-1], object_pairs_hook=ob.unique_receipt) if lines else None
    except (ValueError, RecursionError):
        return False
    return (isinstance(last, dict) and last.get("ok") is False and last.get("sent") is False
            and all(last.get(key) is None for key in ob.RECEIPT_IDS)
            and (listed or (last.get("result") == "not_sent" and type(last.get("exit")) is int and last["exit"] == rc)))


def record_not_delivered(mid, approval, noted=None, reason=None, retry=True):
    """The adapter proved it, so no question is needed, and the approval carries on (not_sent's keep). A row that
    something else settled meanwhile stays as it is. Returns (retry, hold notice). Retry is None then, else the approval the retry can use, or ""
    when the draft lost it: it folded with another one, or the chat app said meanwhile that an earlier text of it went
    out (a sentOutside note since `noted`, the notes at the spend), which sent_outside left to this answer to void."""
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, mid)
        if ob.allowed(m, "answer") and m.get("approval") == approval:
            notice = ob.hand.concurrent_notice(d, m)
            if notice:
                # The adapter speaks only for itself. Leave the attempt unclear for the card's answer.
                return None, notice
            rows = [r for r in ob.read_send_approvals(mid)
                    if r.get("id") == mid and r["approval"] == approval and r["used"] is False and "outcome" not in r and not r.get("voided")]
            if noted is None or late_ids(m, noted) or not retry:
                rows = []
            _, kept = not_sent(d, m, "adapter", keep=rows[0] if rows else None, reason=reason, this=approval)
            ob.save_ledger(d)
            return kept or "", ""
    return None, ""


def mesh():
    import fleet_mesh  # lazy: only the tick and an answer talk to lanes
    return fleet_mesh


def marker(mid, this):
    return plain("[outbox %s %s]" % (mid, this))


def find_question(mid, this, undone=None):
    """The question is opened once: its marker finds it again after a crash between opening and remembering it. undone is
    when the human took back the answer (cmd_mark_unsent): only a question asked readably later counts then, so an old
    answer is never applied again. One whose answer was changed is passed over, so it is asked again."""
    hits = [row for row in mesh().decisions() if isinstance(row, dict) and row.get("from") == SENDER
            and str(row.get("question") or "").startswith(marker(mid, this)) and not mesh().answer_changed(row)]
    if undone is not None:
        since = ob.parse_iso(undone)
        hits = [r for r in hits if r.get("status") in ("open", "tabled") or since is not None
                and (ob.parse_iso(r.get("at")) or 0) > since]
    return next((r for r in hits if r.get("status") in ("open", "tabled")), hits[-1] if undone is not None and hits
                else hits[0] if hits else None)


def undone_at(m):
    """When the human took back the answer about the attempt this draft is still unclear on, or None."""
    got, before = (m or {}).get("answerUndone"), (m or {}).get("unsent")
    if isinstance(got, dict) and got.get("attempt") == m.get("approval"):
        return got.get("at") or ""
    # v1.0.48 and older left the draft unclear with only this list; a question asked after it still counts
    last = before[-1] if isinstance(before, list) and before else None
    return (last.get("at") or "") if isinstance(last, dict) and m.get("state") == ob.UNCLEAR else None


def cmd_answer(a):
    ob.require_sender("answer")
    words = "sent" if a.answer == "sent" else "not sent"
    print("OK " + settle(a.id, a.attempt, a.answer, "human"))
    if a.answer == "sent":
        close_in_whosaid(a.id)
    try:
        row = find_question(a.id, a.attempt)
        if row and row.get("status") == "open":
            print(mesh().t_decision_answer({"id": row["id"], "answer": words}))
    except Exception as e:  # the draft is settled; the open question is only bookkeeping
        print("WARN the question for %s is still open in DECIDE: %s" % (a.id, e), file=sys.stderr)
    return 0


def plain_answer(row):
    words = re.sub(r"^[a-z]: ", "", str(row.get("answer") or "").strip().lower())
    return {"sent": "sent", "not sent": NOT_SENT, "not-sent": NOT_SENT}.get(words)


# ---- the tick -----------------------------------------------------------------------------------------------

def state_path():
    return os.path.join(ob.ODIR, "living.json")


EMPTY = {"drafts": {}, "questions": {}, "told": {}, "out": {}}


def number(x):
    return type(x) in (int, float) and math.isfinite(x)


def table(x, ok):
    return isinstance(x, dict) and all(ok(v) for v in x.values())


def state_ok(st):
    """Every value the tick reads, the lines still being delivered included."""
    def text(x):
        return isinstance(x, str)

    def times(x):
        return table(x, number)

    def draft(x):
        return isinstance(x, dict) and times(x.get("asked")) and all(number(x.get(k)) for k in ("since", "next", "count"))

    def question(x):
        return (isinstance(x, dict) and text(x.get("id")) and number(x.get("first"))
                and all(type(x.get(k, False)) is bool for k in ("asked", "done")))

    def apply(x):
        return (isinstance(x, dict) and set(x) <= {"remind", "asked", "told", "done"} and table(x.get("remind", {}), draft)
                and table(x.get("asked", {}), times) and table(x.get("told", {}), text)
                and isinstance(x.get("done", []), list) and all(text(y) for y in x.get("done", [])))

    def line(x):
        # `to` becomes a file name in the inbox folder
        return (isinstance(x, dict) and text(x.get("to")) and re.fullmatch(r"[^\W_][\w.@:-]*", x["to"])
                and apply(x.get("apply")))

    return (isinstance(st, dict) and table(st.get("drafts"), draft) and table(st.get("questions"), question)
            and table(st.get("told"), text) and table(st.get("out"), line) and table(st.get("looked", {}), number)
            and table(st.get("lookedAs", {}), text))


def load_state():
    try:
        with open(state_path()) as f:
            st = json.load(f)
        if not state_ok(st):
            raise ValueError("unexpected shape")
        return st
    except FileNotFoundError:
        pass
    except (ValueError, OverflowError, RecursionError, IsADirectoryError, PermissionError):
        bad = state_path() + ".bad"
        if os.path.isdir(state_path()) or os.path.isdir(bad):
            bad += "-" + uuid.uuid4().hex[:8]  # a folder can't replace a file, nor a file a folder
        os.replace(state_path(), bad)
        print("WARN the reminder state was damaged; kept as living.json.bad and rebuilt from the outbox log")
    # Lost or damaged: the log says when each draft's next line is due, so nothing is said twice.
    st = {k: {} for k in EMPTY}
    for row in ob.read_jsonl(ob.LOG):
        if not isinstance(row, dict):
            continue
        if row.get("event") == "remind" and isinstance(row.get("id"), str) and number(row.get("next")) \
                and number(row.get("since")):
            st["drafts"][row["id"]] = {"since": row["since"], "next": row["next"], "count": 1, "asked": {}}
        elif row.get("event") == "told-damage" and isinstance(row.get("what"), str) and isinstance(row.get("seen"), str):
            st["told"][row["what"]] = row["seen"]
    return st


def save_state(st):
    write_private(state_path(), (json.dumps(st, indent=1, sort_keys=True) + "\n").encode())


def finish_line(st, key):
    """A line is in its inbox: only now does it count as said."""
    change = st["out"].pop(key)["apply"]
    for mid, rec in change.get("remind", {}).items():
        st["drafts"][mid] = rec
        ob.append(ob.LOG, {"at": ob.iso(), "event": "remind", "id": mid, "by": SENDER, "next": rec["next"],
                           "since": rec["since"]})
    for mid, asked in change.get("asked", {}).items():
        if mid in st["drafts"]:
            st["drafts"][mid]["asked"].update(asked)
    for what, seen in change.get("told", {}).items():
        st["told"][what] = seen
        ob.append(ob.LOG, {"at": ob.iso(), "event": "told-damage", "what": what, "seen": seen, "by": SENDER})
    for this in change.get("done", []):
        if this in st["questions"]:
            st["questions"][this]["done"] = True
    save_state(st)


def say(st, to, kind, text, **apply):
    """One line to one lane, exactly once: saved as outgoing, delivered, then marked said. A tick that died in between
    looks the key up in the lane's inbox (settle_outgoing)."""
    if any(x["to"] == to for x in st["out"].values()):
        raise ob.Fail("nobody knows yet whether the last line to %s arrived, so the next one waits" % to)
    key = uuid.uuid4().hex[:10]
    st["out"][key] = {"to": to, "apply": apply}
    save_state(st)
    mesh().deliver(SENDER, to, plain("[outbox %s %s] %s" % (kind, key, text)))
    finish_line(st, key)


def settle_outgoing(st):
    """A line stays outgoing while its inbox can't be read: it could come twice otherwise. Only that lane's lines wait."""
    for key, out in list(st["out"].items()):
        try:
            with open(mesh()._inbox_path(mesh().live_name(out["to"])), encoding="utf-8", errors="replace") as f:
                arrived = any(key in line for line in f)
        except FileNotFoundError:
            arrived = False
        except Exception as e:
            if set(out["apply"]) != {"asked"}:
                print("WARN the inbox of %s can't be read, so lines to it wait: %s" % (out["to"], reason(e)))
                continue
            arrived = True  # an owner whose inbox can't be read doesn't hold the reminders back
        if arrived:
            finish_line(st, key)
        else:
            del st["out"][key]


def tell_damage(st, found, all_of_it=True):
    """found: {what: (raw, text)}. ROUTE hears each damage once, and again only when it is another one. What isn't in a
    full list (all_of_it) anymore was repaired."""
    new, texts = {}, []
    for what, (raw, text) in found.items():
        seen = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:16]
        if st["told"].get(what) != seen:
            new[what] = seen
            texts.append(text)
    for what in [w for w in st["told"] if all_of_it and w not in found]:
        del st["told"][what]
    if new:
        say(st, mesh().orch_name(), "damage", "; ".join(texts), told=new)


def damage(st, d):
    found = {mid: (raw, "the ledger row of draft %s can't be read. It is set aside: it can't be changed or sent, and the "
                        "other drafts go on. Its raw value is still in %s" % (mid, ob.LEDGER))
             for mid, raw in d.damaged.items()}
    try:
        _, bad = ob.approval_history()
    except ob.Fail as e:
        bad, found["approvals"] = None, ("unreadable", str(e))
    if bad:
        found["approvals"] = ([list(x) for x in bad], "%s has %d damaged line(s); run fleet outbox repair-approvals"
                              % (ob.APPROVALS, len(bad)))
    tell_damage(st, found)


def unclear_rows(d):
    """{attempt: row} for unclear deliveries whose send isn't running anymore, and the ids nobody can say that about now."""
    rows, _ = ob.approval_history()
    out, unknown = {}, set()
    for m in d.values():
        if m["state"] == ob.UNCLEAR and not mcp_pending(m):
            try:
                if not ob.snapshot_active(m):
                    out[attempt(m, rows)] = m
            except Exception as e:
                unknown.add(m["id"])
                print("WARN %s: %s" % (m["id"], reason(e)))
    return out, unknown


def read_ledger():
    with ob.Locked(TICK_LOCK_WAIT):
        return ob.load_ledger()


def apply_answers(st, waiting, unknown):
    for this, m in waiting.items():  # an answer he took back is no answer: ask once more
        undone, q = undone_at(m), st["questions"].get(this)
        if undone is not None and q and q.get("undone") != undone:
            q.update(asked=False, done=False, undone=undone)
    for this, q in list(st["questions"].items()):
        if q.get("done") or not q.get("asked") or q["id"] in unknown:
            continue
        try:
            apply_answer(st, waiting, this, q)
        except Exception as e:
            print("WARN the question about %s is looked at again at a later tick: %s" % (q["id"], reason(e)))
    save_state(st)


def apply_answer(st, waiting, this, q):
    row = find_question(q["id"], this, undone_at(waiting.get(this)))
    status = (row or {}).get("status")
    if this not in waiting:
        if status == "open":  # sync, a drop or mark-sent settled it while the question was open
            say(st, mesh().desk_name(), "settled", "%s is settled: draft %s isn't unclear anymore. Close that call as "
                "overtaken; an answer to it changes nothing" % (row["id"], q["id"]), done=[this])
        q["done"] = True
    elif row is None:
        q["asked"] = False  # the call is gone from the decisions file, or its answer was changed: ask it again
    elif status == "answered":
        check = mesh().check_answer(row)
        if not check.ok:
            if not check.wait:
                print("WARN %s: its answer doesn't count, %s; %s stays unclear" % (row["id"], check.why, q["id"]))
                q["done"] = True
            return
        row = mesh().effective_answer_row(row)
        answer = None if row.get("answerAmendment") else plain_answer(row)
        if answer:
            try:
                print("outbox: " + settle(q["id"], this, answer, "human", TICK_LOCK_WAIT))
                del waiting[this]
            except ob.Fail as e:
                if not getattr(e, "final", False):
                    raise
                print("WARN " + str(e))
        else:
            print("WARN %s was answered with something else than sent or not sent; %s stays unclear"
                  % (row["id"], q["id"]))
        q["done"] = True
    elif status not in ("open", "tabled"):
        q["done"] = True


# ---- was it sent? (read-only) -----------------------------------------------------------------------------------

POSTED_TIMEOUT = 60  # one adapter.posted run
RELOOK = (2, 3, 5)  # sent N: seconds before each further look while nothing is found (FLEET_OUTBOX_RELOOK overrides)
RELOOK_BOUND = 20  # sent N: every further look ends within this many seconds of the start (the info pane waits 30)


def relook():
    """The pauses before sent N looks again. The Teams cache shows a post a moment after it is sent, and the human may
    type sent N right away: a single look missed it."""
    raw = os.environ.get("FLEET_OUTBOX_RELOOK")
    if raw is None:
        return RELOOK
    try:
        return tuple(min(float(x), 30.0) for x in raw.split(",") if x.strip() and float(x) >= 0)[:5]
    except ValueError:
        return RELOOK


def live_approval(m, rows):
    """The approval of the card m shows that nobody has used or voided yet, or None (issue #607)."""
    shown = m.get("sendPreview") or {}
    live = [r for r in rows if r.get("id") == m["id"] and r.get("version") and r["version"] == shown.get("version")
            and not r.get("used") and not r.get("voided") and r.get("revision") == m.get("sendRevision")
            and shown.get("way") == "send"]
    return live[-1] if live else None


def posted_candidates(d, cfg):
    """Drafts a look at the chat can settle, issue #595: unclear after a spent send, or copied by hand while the copied
    text is still the current text; and, issue #607, approved but not sent yet, which the human may have sent by hand
    before OUTBOX did. Only Teams drafts with a thread whose text this box can read: its own file, or for an approved
    whosaid draft whosaid's text (adapter.show). Each comes with the time its post can count from: when the spent or
    live approval was given, or when it was copied. For a spent send the chat, the mentions and the sha256 of the text
    are the ones its approval row recorded, which the draft may not have anymore. textSha is what posted_body wants the
    text to be: "" when nothing is on record, so there is no look; None for whosaid's own text, checked as it is read."""
    out = []
    whosaid = cfg["adapter"].get("format") == "whosaid"
    for m in d.values():
        thread, tried = m.get("threadId"), {}
        if (m.get("orphan") or m.get("merge") or m.get("source") == "compose" or app_of(m) != "teams"
                or "teams" in cfg["sendBuiltin"]):
            continue
        if m["state"] == ob.UNCLEAR:
            rows = ob.read_send_approvals(m["id"])
            this = attempt(m, rows)
            tried = next((r for r in rows if r.get("approval") == this), {})
            thread = tried.get("threadId") or thread
        if not (isinstance(thread, str) and thread.strip()):
            continue
        mine = os.path.isfile(ob.body_path(m["id"])) and m.get("source") != "adapter"
        theirs = whosaid and m.get("source") == "adapter" and not m.get("whosaidCollision")
        if not (mine or theirs):
            continue
        approval, mentions = None, list(m.get("mentions") or []) if mine else None
        text_sha = m.get("sha") or "" if mine else None
        if m["state"] == ob.UNCLEAR:  # any send attempt, also of a draft whose text lives in whosaid (#634)
            since, text_sha = tried.get("at"), tried.get("bodyHash") or ""
            mentions = list(tried.get("mentions") or [])  # an approval leaves them out when there are none
        elif m["state"] in ob.READY and m.get("copiedAt") and m.get("copiedWhat") == ob.desk.what(m):
            # copied by hand: the kit's own file, or whosaid's text of it (the copy reads the same text)
            this, since = None, m["copiedAt"]
        elif m["state"] in ob.READY and not ob.snapshot_active(m):
            live = live_approval(m, ob.read_send_approvals(m["id"]))
            if not live:
                continue
            this, since, approval = None, live.get("at"), live["approval"]
        else:
            continue
        if isinstance(since, str) and ob.parse_iso(since) is not None:
            out.append({"id": m["id"], "state": m["state"], "attempt": this, "thread": thread, "since": since,
                        "sha": m.get("sha"), "copiedAt": m.get("copiedAt"), "approval": approval,
                        "whosaid": not mine, "mentions": mentions, "textSha": text_sha,
                        # the draft's own thread can show the post, but its absence there says nothing about the try
                        "triedThread": m["state"] != ob.UNCLEAR or bool(tried.get("threadId"))})
    held = ob.hand.candidates(d, cfg)
    known = {c["id"] for c in held}
    return [c for c in out if c["id"] not in known] + held


@contextmanager
def posted_body(c, cfg):
    """The body file the check compares posts with: the draft's own text, or whosaid's current text of it, in a
    private file that exists only while the check runs. The text has to be the one the look is about (textSha), and is
    refused before the chat is read when it isn't."""
    if not c["whosaid"]:
        try:
            body = Path(ob.body_path(c["id"])).read_bytes()
        except OSError:
            raise ob.Fail("the text of the draft can't be read")
    else:
        with ob.Locked():
            m = dict(ob.get(ob.load_ledger(), c["id"]))
        # after an unconfirmed send whosaid holds the draft as sent, which only the show verb reads (#634)
        verb = "show" if m["state"] == ob.UNCLEAR else "preview"
        payload = ob.whosaid_payload(m, {**cfg["adapter"], "show": show_argv(cfg["adapter"])}, verb)
        body = payload[3].encode("utf-8")
        if c["mentions"] is None:
            c["mentions"] = payload[5].get("mentions") or []
    if c["textSha"] is not None and hashlib.sha256(body).hexdigest() != c["textSha"]:
        raise ob.Fail("the text of the draft isn't the text on record")
    with tempfile.TemporaryDirectory(prefix="outbox-posted-") as folder:
        path = os.path.join(folder, "body.md")
        with open(path, "wb") as f:
            f.write(body)
        yield path


def posted_match(out, since):
    """The one post of the human's that whosaid found equal to the body, or None. Anything else settles nothing."""
    try:
        data = json.loads(out, object_pairs_hook=ob.unique_receipt)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("match"), dict) or not isinstance(data.get("posts"), list):
        return None
    match = data["match"]
    matched = match.get("matched")
    if not (type(match.get("count")) is int and match["count"] == 1 and isinstance(matched, list) and len(matched) == 1):
        return None
    posts = [p for p in data["posts"] if isinstance(p, dict) and p.get("mid") == matched[0]]
    if len(posts) != 1:
        return None
    post = posts[0]
    mid = ob.receipt_message_id(post.get("mid"))
    at = ob.parse_iso(post.get("at"))
    if (mid is None or post.get("mine") is not True or post.get("matches") is not True or at is None
            or at < ob.parse_iso(since)):
        return None
    return mid


_READ_DROP = dict.fromkeys(map(ord, "\u2060\u200b\u200c\u200d\ufeff"))
_URL_AFTER = re.compile(r" \(<?(?:https?|mailto):[^\s)]*>?\)")
_TEAMS_MID = re.compile(r"[0-9]{1,16}")


def post_key(text):
    """A post's text as read back: invisible joiners dropped, no-break spaces as spaces, every whitespace run one space,
    and without the " (url)" the Teams cache shows after a link's label. Case, punctuation, _ and * are kept."""
    s = (text or "").translate(_READ_DROP).replace("\u00a0", " ")
    return _URL_AFTER.sub("", re.sub(r"\s+", " ", s).strip())


def body_forms(text):
    """The forms a faithful paste of the draft takes in the chat: the rich text the copy put on the clipboard as the
    chat renders it (a link shows its label, code and bold lose their marks, paragraphs and bullets run on), and the
    draft as written (a plain-text paste). Nothing else is dropped, so fleet_outbox is never fleetoutbox."""
    page = re.sub(r"<(?:/?p|br|/?li|/?ul|/?pre)\b[^>]*>", " ", rich(text))
    return {k for k in (post_key(html.unescape(re.sub(r"<[^>]+>", "", page))), post_key(text)) if k}


def rendered_match(out, since, forms):
    """The one post of the human's own since `since` whose text is a faithful paste of the draft (body_forms), when the
    adapter's own match found none: whosaid drops every _ and * from the body before it compares, so a draft with
    fleet_outbox.py or ls *.py in it never matches there. A Teams message id is needed, and anything but exactly one
    such post settles nothing."""
    if not forms:
        return None
    try:
        data = json.loads(out, object_pairs_hook=ob.unique_receipt)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list) or not isinstance(data.get("match"), dict):
        return None
    match = data["match"]
    floor = ob.parse_iso(since)
    if type(match.get("count")) is not int or match["count"] != 0 or match.get("matched") or match.get("unidentified") \
            or floor is None:
        return None
    hits = []
    for post in data["posts"]:
        if not (isinstance(post, dict) and post.get("mine") is True and isinstance(post.get("text"), str)
                and post_key(post["text"]) in forms):
            continue
        at = ob.parse_iso(post.get("at"))
        if at is None or at < floor:
            continue
        mid = post.get("mid")
        hits.append(mid if isinstance(mid, str) and _TEAMS_MID.fullmatch(mid) else None)
    return hits[0] if len(hits) == 1 else None


def arrived_absent(out, c):
    """whosaid drafts arrived's exit 1 proves the text isn't in the chat only with no near miss, no message without an
    id, and no mention: the argv passes a ledger draft's mentions (#731), but a miss on a mention post isn't trusted to
    prove it absent."""
    try:
        data = json.loads(out, object_pairs_hook=ob.unique_receipt)
    except (ValueError, RecursionError):
        return False
    if not isinstance(data, dict) or data.get("result") != "not_found" or data.get("exit") != 1:
        return False
    match = data.get("match")
    return (isinstance(match, dict) and type(match.get("count")) is int and match["count"] == 0
            and match.get("near") == [] and not match.get("unidentified") and not c.get("mentions"))


POSTED_MENTION = (1, 70, 0)  # whosaid `drafts posted --mention NAME` (#736)
_whosaid_versions = {}


def posted_takes_mentions(argv):
    """True when argv is whosaid's `drafts posted` and that whosaid reports 1.70.0 or later (#736). `whosaid --version`
    runs once per program in a process, with fleet_whosaid_version's timeout. A version that can't be read counts as
    older, so posted keeps its argv and never fails on a flag it doesn't know."""
    if not ob.tabs.whosaid_drafts(argv, ("posted",)):
        return False
    import fleet_whosaid_version as wv
    prog, _ = wv.program(argv)
    if prog not in _whosaid_versions:
        _whosaid_versions[prog] = wv.installed(prog)[1]
    have = _whosaid_versions[prog]
    return have is not None and have >= POSTED_MENTION


def with_mentions(argv, c):
    """argv plus --mention NAME per mention of draft c, in order (#731, #736)."""
    return list(argv) + [w for name in c.get("mentions") or [] for w in ("--mention", name)]


def read_chat(c, cfg, body, timeout, kit_match=False):
    """One look at the chat for draft c (#634): adapter.posted (whosaid's Teams cache) first, then adapter.arrived (the
    chat open on the Teams page, whosaid 1.68.0) when posted is missing, failed or found nothing. Both get the draft's
    mentions: arrived always (#731), posted from whosaid 1.70.0 (#736). ("sent", message id),
    ("absent", None) only from arrived, ("unsure", None) for two copies or a near miss: a person checks the chat,
    ("unknown", why) when it couldn't be read, or None: nothing learned."""
    fields = {"thread": c["thread"], "since": c["since"], "body_file": body}
    posted, arrived = cfg["adapter"].get("posted"), cfg["adapter"].get("arrived")
    try:  # a draft with mentions is left to whosaid, which knows how the stager types them
        forms = body_forms(Path(body).read_text(encoding="utf-8")) if kit_match and not c.get("mentions") else set()
    except (OSError, ValueError):
        forms = set()
    verdict = None
    if posted and c.get("mentions") and posted_takes_mentions(posted):
        # #736: whosaid 1.70.0 matches the typed form of a mention post in its cache once it knows the names
        posted = with_mentions(posted, c)
    if posted:
        try:
            rc, out, _ = ob.run_adapter("posted", posted, mid=c["id"], ok=(0, 1, 3), with_rc=True, timeout=timeout,
                                        fields=fields)
            mid = posted_match(out, c["since"]) if rc == 0 else None
            mid = mid or (rendered_match(out, c["since"], forms) if rc in (0, 1) else None)
            if mid:
                return "sent", mid
            if rc == 3:
                return "unsure", None
        except ob.Fail as e:
            verdict = ("unknown", "%s" % e)
    if not arrived:
        return verdict
    if c.get("mentions") and ob.tabs.whosaid_drafts(arrived, ("arrived",)):
        # #731: the stager types the mentions first and drops their @Name from the text; whosaid matches that form
        # only when it knows the names
        arrived = with_mentions(arrived, c)
    try:
        rc, out, _ = ob.run_adapter("arrived", arrived, mid=c["id"], ok=(0, 1, 3, 4), with_rc=True, timeout=timeout,
                                    fields=fields)
    except ob.Fail as e:
        return "unknown", "%s" % e
    if rc == 4:
        return "unknown", "whosaid can't tell from the open chat"
    mid = posted_match(out, c["since"]) if rc == 0 else None
    mid = mid or (rendered_match(out, c["since"], forms) if rc in (0, 1) else None)
    if mid:
        return "sent", mid
    if rc == 1 and arrived_absent(out, c):
        return "absent", None
    return "unsure", None


def posted_once(cfg, timeout=POSTED_TIMEOUT, wait=None, only=None, version=None, pick=None, looks=None, deadline=None,
                before=None, reopened=None, settle_absent=True, relook=()):
    """Settle a draft as sent when exactly one post of the human's in its thread is its text (adapter.posted, then
    adapter.arrived, #634), and an unclear send as not sent when the open chat reaches back to the send without it
    (arrived only). It only reads: nothing is sent, staged or typed, and the post's text is never logged. The adapter
    runs outside the lock; the draft is checked again under it. only: just that draft, for DECIDE's `sent N` (#619),
    recorded as DECIDE's with the post as its proof, and only while the card shown as version is still the draft's; it
    never records not sent. For the tick: pick says which candidates to look at, no look starts after deadline
    (time.monotonic), before(c) runs before each look, looks gets {id: verdict}, reopened the drafts recorded not sent.
    settle_absent=False: never record not sent (hand-sent's look right after the press, #731). relook: pauses before
    each further look at a draft while a look learned nothing or found it absent; each further look ends by deadline.
    With only (sent N), the kit's own match of the posts counts too when the adapter matched none (#753), and a Jira
    draft's issue is read instead (#979)."""
    if only is not None:
        on_issue = comment_once(cfg, only, version, wait)
        if on_issue is not None:
            return on_issue
    if not (cfg["adapter"].get("posted") or cfg["adapter"].get("arrived")):
        return []
    with ob.Locked(wait):
        todo = [c for c in posted_candidates(ob.load_ledger(), cfg)
                if (only is None or c["id"] == only) and (pick is None or pick(c))]
    changes, found, absent = [], {}, []
    for c in todo:
        if deadline is not None and time.monotonic() >= deadline:
            break  # the rest wait for a later tick
        if before:
            before(c)
        for n, pause in enumerate((0,) + tuple(relook)):
            look_timeout = timeout
            if n:  # a further look waits, then gets only the time left, so sent N stays bounded
                left = (deadline - time.monotonic() - pause) if deadline is not None else timeout
                if left < 1:
                    break
                time.sleep(pause)
                look_timeout = min(timeout, left)
            try:
                with posted_body(c, cfg) as body:
                    verdict = read_chat(c, cfg, body, look_timeout, kit_match=only is not None)
            except ob.Fail as e:
                verdict = ("unknown", "%s" % e)
            if verdict is not None and verdict[0] == "absent" and not c.get("triedThread", True):
                verdict = ("unknown", "the chat it was sent to isn't on record")
            if verdict is not None and verdict[0] != "absent":
                break
        if verdict is None:
            continue
        if looks is not None:
            looks[c["id"]] = verdict[0]
        if verdict[0] == "unknown" and (pick is None or c["state"] == ob.UNCLEAR):  # a copied draft just waits
            changes.append(("WARN", c["id"], "the chat couldn't be checked: %s" % verdict[1]))
        elif verdict[0] == "sent":
            found.setdefault(verdict[1], []).append(c)
        elif verdict[0] == "absent" and c["state"] == ob.UNCLEAR and only is None and settle_absent:
            absent.append(c)
    if not (found or absent):
        return changes
    closing = []
    with ob.Locked(wait):
        d = ob.load_ledger()
        for c in absent:
            m = d.get(c["id"])
            if (not m or m["state"] != ob.UNCLEAR or m.get("sha") != c["sha"] or m.get("merge")
                    or attempt(m, ob.read_send_approvals(m["id"])) != c["attempt"] or ob.snapshot_active(m)):
                continue
            if ob.hand.concurrent_notice(d, m):
                continue  # a chat lookup cannot settle two separate presses
            if ob.hand.open_row(d, m["id"]):
                continue  # a hand press is open: hand-sent or hand-cancel says how it went
            tries = unsettled(ob.read_send_approvals(m["id"]), m["id"])
            if len({r["approval"] for r in tries}) > 1:  # a hand press writes two rows for one try
                continue  # the look was about one of them
            if any(r.get("readback") == "differs" for r in tries):
                continue  # OUTBOX read its hand press back with other words: the human answers this one
            not_sent(d, m, "chat")
            if reopened is not None:
                reopened.append(m)
            changes.append(("state", m["id"], "%s -> %s (the open chat reaches back to the send and the text isn't "
                                              "there; it needs a new card and a new send)" % (ob.UNCLEAR, m["state"])))
        claimed = ob.hand.claimed(d)
        for mid, cs in found.items():
            if len(cs) > 1 or mid in claimed:
                for c in cs:
                    changes.append(("WARN", c["id"], "message %s in the chat can't be told apart; nothing changed" % mid))
                continue
            c = cs[0]
            m = d.get(c["id"])
            if not m or m["state"] != c["state"] or m.get("sha") != c["sha"] or m.get("merge"):
                continue
            if c["state"] == ob.UNCLEAR:
                if (attempt(m, ob.read_send_approvals(m["id"])) != c["attempt"] or ob.snapshot_active(m)
                        or ob.hand.concurrent_notice(d, m)):
                    continue
            elif c.get("held"):
                kept = ob.hand.found(d, c, mid)
                if kept:
                    changes.append(("state", m["id"], "stays dropped; its text was posted (message %s is in the chat), so "
                                                      "the hold on it is over" % mid))
                if kept is not False:
                    continue
            elif c["approval"]:
                live = live_approval(m, ob.read_send_approvals(m["id"]))
                if not live or live["approval"] != c["approval"] or ob.snapshot_active(m):
                    continue  # spent, voided or replaced while the chat was read: the send path settles it
            elif m.get("copiedAt") != c["copiedAt"] or m.get("copiedWhat") != ob.desk.what(m):
                continue
            if only is not None and (m.get("sendPreview") or {}).get("version") != version:
                continue
            prior = m["state"]
            ob.set_state(m, "sent")
            m.update(sentAt=ob.iso(), sentBy="sync", messageId=mid)
            if only is not None:
                m.update(sentBy="decide", sentProof="chat", sentPrior=prior)
                m.pop("sentAsk", None)
            ob.log("sent", m, settledBy="sync", messageId=mid, **({"attempt": c["attempt"]} if c["attempt"] else {}),
                   **({"approval": c["approval"], "sentByHand": True} if c["approval"] else {}))
            changes.append(("state", m["id"], "%s -> sent (message %s is in the chat)" % (c["state"], mid)))
            closing.append((m["id"], mid))
        ob.save_ledger(d)
    for mid, message in closing:
        close_in_whosaid(mid, message)
    return changes


def comment_once(cfg, mid, version, wait=None):
    """`sent N` on a Jira draft (issue #979): record it sent when exactly one comment on its issue is by the human's own
    account, isn't older than the draft and says the draft's text. It only reads, outside the lock, and the draft is
    checked again under it. None for another app's draft; else what to print: a WARN says why nothing was settled, and
    then sent N asks as before."""
    def seen(d):
        m = d.get(mid)
        if not m or m.get("app") != "jira" or not local(m):
            return None
        shown = m.get("sendPreview") or {}
        ok = (ob.allowed(m, "mark-sent") and not m.get("merge") and shown.get("version") == version
              and shown.get("what") == ob.desk.what(m) and not jira.two_issues(m) and not ob.snapshot_active(m))
        return {"ok": ok, "draft": [m.get(k) for k in ("state", "sha", "createdAt", "approval", "mentions")],
                "issue": thread_of(m)}

    with ob.Locked(wait):
        was = seen(ob.load_ledger())
    if was is None:
        return None
    state, sha, created, _, mentions = was["draft"]
    since = ob.parse_iso(created) if isinstance(created, str) else None
    if not was["ok"] or since is None or not was["issue"]:
        return []

    def warn(why):
        return [("WARN", mid, why)]
    try:
        with open(ob.body_path(mid), "rb") as f:
            body = f.read()
        if hashlib.sha256(body).hexdigest() != sha:
            return []
        text = body.decode("utf-8")
        rows = ob.replies.own_comments(cfg, was["issue"], since, mid)
    except (OSError, UnicodeError):
        return warn("its text can't be read here, so the issue wasn't checked")
    except ob.replies.Unread as e:
        return warn("the issue's comments weren't checked: %s" % e)
    said = [(cid, jira.compared(text, x, mentions)) for cid, x in rows]
    found = [cid for cid, got in said if got == "match"]
    if not found:
        unsure = [(cid, got) for cid, got in said if got not in ("match", "differs")]
        if unsure:
            return warn("comment %s on %s can't be compared with the draft: %s" % (
                unsure[0][0], was["issue"], jira.READBACK[unsure[0][1]]))
        return warn("no comment of yours on %s since the draft says this text" % was["issue"])
    message = "jira-comment:%s" % found[0]
    with ob.Locked(wait):
        d = ob.load_ledger()
        if len(found) > 1 or found[0] in {ob.receipt_message_id(x.get("messageId")) for x in d.values()} \
                or message in {x.get("messageId") for x in d.values()}:
            return warn("comment %s on %s can't be told apart from another draft or comment; nothing changed"
                        % (", ".join(found), was["issue"]))
        if seen(d) != was:
            return []
        m = d[mid]
        approvals = ob.read_send_approvals(mid)
        live = live_approval(m, approvals) if state in ob.READY else None
        tried = attempt(m, approvals) if state == ob.UNCLEAR else None
        ob.set_state(m, "sent")
        m.update(sentAt=ob.iso(), sentBy="decide", sentProof="chat", sentPrior=state, messageId=message)
        for k in ("sentAsk", "mcpPost"):
            m.pop(k, None)
        ob.log("sent", m, settledBy="sync", messageId=message, **({"attempt": tried} if tried else {}),
               **({"approval": live["approval"], "sentByHand": True} if live else {}))
        ob.save_ledger(d)
    close_in_whosaid(mid, message)
    return [("state", mid, "%s -> sent (comment %s is on %s)" % (state, found[0], was["issue"]))]


LOOK_EVERY = 5 * 60    # a tick reads one draft's chat again after this
LOOK_BUDGET = (float(os.environ["FLEET_OUTBOX_LOOK_BUDGET"])
                if os.environ.get("FLEET_OUTBOX_LOOK_BUDGET") else 10)  # a tick starts no new look at a chat after this many seconds (one look: two adapter runs); tests shorten it: FLEET_OUTBOX_LOOK_BUDGET


def look_at_chats(st, t):
    """Issue #634: the tick reads the chat itself for an unclear send and for a copied draft the human may have pasted
    and sent by hand (posted_once), each draft at most every LOOK_EVERY. {id: verdict} of the drafts it looked at."""
    cfg = ob.load_config()
    if not (cfg["adapter"].get("posted") or cfg["adapter"].get("arrived")):
        return {}
    seen, last, looks, reopened = st.setdefault("looked", {}), st.setdefault("lookedAs", {}), {}, []

    def pick(c):
        return ((c["state"] == ob.UNCLEAR or c.get("held") or (c["copiedAt"] and not c["approval"]))
                and not 0 <= t - seen.get(c["id"], t - LOOK_EVERY) < LOOK_EVERY)

    def before(c):  # saved first: a tick killed during the look doesn't look at the same chat again at once
        seen[c["id"]] = t
        save_state(st)

    for kind, mid, what in posted_once(cfg, TICK_ADAPTER_TIMEOUT, TICK_LOCK_WAIT, pick=pick, looks=looks,
                                       deadline=time.monotonic() + LOOK_BUDGET, before=before, reopened=reopened):
        print("%s %s: %s" % ("WARN" if kind == "WARN" else "outbox", mid, what))
    for m in reopened:  # the human typed send N: say which way it went
        try:
            say(st, mesh().desk_name(), "not sent", "draft %s for %s wasn't sent: the open chat reaches back to the "
                "send and the text isn't there. Nothing is sent again by itself; it needs a new card and a new send"
                % (m["id"], cell(m.get("chat"), 80) or "?"))
        except Exception as e:
            print("WARN DECIDE wasn't told that %s wasn't sent: %s" % (m["id"], reason(e)))
    last.update(looks)
    for mid in [x for x in seen if t - seen[x] >= LOOK_EVERY * 12]:
        del seen[mid]
    for mid in [x for x in last if x not in seen]:
        del last[mid]
    save_state(st)
    return dict(last)  # a tick between looks goes by the last one: "can't tell" still waits out the grace


def ask_unclear(st, waiting, t, looks=None):
    looks = looks or {}
    todo = [this for this in waiting if not st["questions"].get(this, {}).get("asked")]
    if not todo:
        return
    for this in todo:
        st["questions"].setdefault(this, {"id": waiting[this]["id"], "first": t, "asked": False})
        st["questions"][this]["first"] = min(st["questions"][this]["first"], t)
    save_state(st)
    checked, seen, odd_rows, unknown, own = "no adapter can check the chat", True, set(), set(), []
    listed = None
    try:
        cfg = ob.load_config()
        own = cfg["sendBuiltin"]
        if cfg["adapter"]["list"]:
            changes, msgs = ob.sync_once(cfg, TICK_ADAPTER_TIMEOUT, TICK_LOCK_WAIT)
            for kind, mid, what in changes:
                if kind == "WARN":
                    print("WARN %s: %s" % (mid, what))
            checked = "the chat was checked and doesn't confirm it"
            odd_rows = {r["id"] for r in msgs if r["odd"]}
            listed = {r["id"] for r in msgs}
            waiting, unknown = unclear_rows(read_ledger())
    except Exception as e:  # whatever the adapter answered, it only means that this check didn't work
        seen = False
        print("WARN outbox check: %s" % reason(e))
    for this in todo:
        q = st["questions"][this]
        m = waiting.get(this)
        if q["id"] in unknown:
            continue
        if not m:
            q["done"] = True  # the check found the message
            continue
        press = ob.hand.asked_about(q["id"])
        if press == "open":
            continue  # OUTBOX says first how its hand press went (hand.nudge)
        # The adapter doesn't look at these chats, so there is nothing to wait for. send.builtin may have changed since the
        # send, so a Messages draft the adapter didn't list wasn't checked either.
        unchecked = m.get("app") in own or (listed is not None and m.get("app") == "messages" and m["id"] not in listed)
        # #634: whosaid couldn't read the chat (exit 4): asked after the grace, as when the list fails
        known = unchecked or (seen and m["id"] not in odd_rows and looks.get(m["id"]) != "unknown")
        if not known and t - q["first"] < CHECK_GRACE:
            continue  # it may work at the next tick
        try:
            if not find_question(m["id"], this, undone_at(m)):
                about = ("This is about one try of it, and DECIDE asks about each other open one on its own"
                         if other_tries(m, this) else
                         "This is about its earlier text only; the texts that wait in it stay" if m.get("merge") else
                         "The answer is for the whole draft")
                # An ordinary question: a send call would refuse both answers.
                mesh().t_decision_open({
                    "from": SENDER, "sendApproval": False, "options": ["sent"] if press == "differs" else ["sent", "not sent"],
                    "question": plain(
                    "%s OUTBOX pressed Send by hand for draft %s to %s and read the post back with other words, so "
                    "something was posted. Type `sent` once you see it in the chat. Its text stays held until then. %s."
                    % (marker(m["id"], this), m["id"], cell(m.get("chat"), 80) or "?", about) if press == "differs" else
                    "%s Did this message arrive? Draft %s for %s in %s was being sent and nothing confirms it; %s. It is "
                    "never sent again by itself. `not sent` sends nothing: the draft then needs a new preview and a new "
                    "send. %s." % (marker(m["id"], this), m["id"], cell(m.get("chat"), 80) or "?", m.get("app") or "the chat app",
                               "the fleet can't check this chat" if unchecked else
                               "the chat was checked and doesn't confirm it" if looks.get(m["id"]) == "unsure" else
                               checked if known else "the chat couldn't be checked", about))})
            q["asked"] = True
        except Exception as e:
            print("WARN the question about %s is asked at a later tick: %s" % (m["id"], reason(e)))
    save_state(st)


def owners(m):
    rows = [m] + m.get("mergedFrom", []) + (m.get("merge") or {}).get("parts", [])
    return list(dict.fromkeys(x["from"] for x in rows if x.get("from")))


def reachable(name, roster):
    """A live lane. A parked one isn't asked: the message would reopen it."""
    entry = roster.get(name)
    try:
        return (isinstance(entry, dict) and entry.get("status") in (None, "", "live")
                and not mesh().stopped(entry, name) and not mesh().hold_reason(name, entry))
    except Exception:
        return False  # an odd roster row: the reminder says the draft wasn't rechecked


def waited(seconds):
    hours = max(0, int(seconds)) // 3600
    return "%dd" % (hours // 24) if hours >= 48 else "%dh" % hours


def describe(m, t):
    return "%s (%s, %s, waiting %s, %s)" % (cell(m["id"]), cell(m.get("app")) or "no app", cell(m.get("chat"), 80) or "?",
                                             waited(t - waiting_since(m, t)),
                                             "texts not combined yet" if m.get("merge") else m["state"])


def waiting_since(m, default):
    return ob.parse_iso(m.get("waitingSince") or m.get("createdAt")) or default


def check_draft(st, m, t, roster, ask, due):
    """Put one draft on the list of its owners (ask) or on the line to DECIDE (due) when its time has come."""
    mid = m["id"]
    rec = st["drafts"].get(mid)
    since = waiting_since(m, rec["since"] if rec else t)
    if not rec or rec["since"] != since:
        rec = st["drafts"][mid] = {"since": since, "next": since + FIRST_REMINDER, "count": 0, "asked": {}}
    # A clock that moved back must not push a line out of reach, and never causes one.
    rec["next"] = min(rec["next"], t + (REPEAT_REMINDER if rec["count"] else FIRST_REMINDER))
    rec["asked"] = {who: min(at, t) for who, at in rec["asked"].items()}
    if t < rec["next"] - OWNER_GRACE:
        return
    names, text = owners(m), describe(m, t)
    live = [x for x in names if reachable(x, roster)]
    unasked = [x for x in live if x not in rec["asked"]]
    if unasked:
        for who in unasked:
            ask.setdefault(who, []).append((mid, text))
        return
    missing = [x for x in names if x not in rec["asked"]
               or (ob.parse_iso(m.get("rechecks", {}).get(x)) or 0) < int(rec["asked"][x])]
    if t < rec["next"] or any(x in live and t - rec["asked"][x] < OWNER_GRACE for x in missing):
        return
    due.append((mid, "%s, %s" % (text, "not rechecked by %s" % cell(", ".join(missing)) if missing else
                                 "rechecked" if names else "not rechecked, no owner")))


def remind(st, d, t):
    drafts = {m["id"]: m for m in d.values() if m["state"] in ob.OPEN and not m.get("orphan")
              and not ob.snooze.pending(m)}  # issue #1054: a snoozed one comes back with its own line
    for mid in [x for x in st["drafts"] if x not in drafts]:
        del st["drafts"][mid]
    roster = mesh().load_roster()
    ask, due = {}, []
    for mid, m in drafts.items():
        try:
            check_draft(st, m, t, roster, ask, due)
        except Exception as e:
            print("WARN no reminder for %s, tried again next time: %s" % (cell(mid), reason(e)))
    save_state(st)
    for who, rows in ask.items():
        try:
            say(st, who, "refresh", "still unsent: %s. Check the facts in each: fleet outbox add ID with the new text, or "
                "fleet outbox recheck ID when nothing changed" % "; ".join(text for _, text in rows),
                asked={mid: {who: t} for mid, _ in rows})
        except Exception as e:
            # An owner nobody can reach doesn't hold the line back: it says the draft wasn't rechecked.
            print("WARN %s couldn't be asked: %s" % (who, reason(e)))
            for mid, _ in rows:
                st["drafts"][mid]["asked"][who] = t
            save_state(st)
    if due:
        say(st, mesh().desk_name(), "reminder", "%d unsent: %s" % (len(due), "; ".join(text for _, text in due)),
            remind={mid: dict(st["drafts"][mid], next=t + REPEAT_REMINDER, asked={},
                              count=st["drafts"][mid]["count"] + 1) for mid, _ in due})


def reason(e):
    """Why a job failed, for a tick's output: our own words or the system's, never text an unexpected error carries."""
    if isinstance(e, ob.Fail):
        return str(e)
    return (e.strerror if isinstance(e, OSError) else None) or type(e).__name__


def end_on_signal():
    """End through every `finally` instead of on the spot, so that run_group ends what it started and temp folders go.
    SIGTERM always ends it, also when the caller ignored it: fleet tick stops a slow tick that way."""
    signals = [signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # nohup stays nohup
        signals.append(signal.SIGHUP)

    def stop(number, _):
        for x in signals:
            signal.signal(x, signal.SIG_IGN)  # a closing terminal can send both: the second must not cut the cleanup short
        raise SystemExit(128 + number)  # not an Exception: no job swallows it

    for x in signals:
        signal.signal(x, stop)


def ledger_seen():
    try:
        with open(ob.LEDGER, "rb") as raw:
            return hashlib.sha256(raw.read()).hexdigest()
    except OSError:
        st = os.stat(ob.LEDGER)
        return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode]


def cmd_tick(a):
    """Safe to run at any time and by anybody: two at once do the work once, and a tick that dies is finished by the next."""
    if not os.path.exists(ob.LEDGER):
        return 0
    end_on_signal()
    ob._mkdirs()
    with open(os.path.join(ob.ODIR, ".tick.lock"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            st, t = load_state(), now()
            settle_outgoing(st)
            try:
                d = read_ledger()
            except ob.Unreadable as e:
                tell_damage(st, {"ledger": (ledger_seen(), "%s; no draft can be changed or sent until it is restored" % e)},
                            all_of_it=False)
                return 0
        except ob.Fail:
            raise
        except Exception as e:
            print("WARN outbox tick, tried again next time: %s" % reason(e))
            return 0
        # Each job on its own: a fault in one is tried again at the next tick and doesn't stop the others.
        for job in (lambda: damage(st, d),
                    lambda: ob.snooze.tick_job(d),
                    lambda: unclear_jobs(st, d, t),
                    lambda: remind(st, read_ledger(), t),
                    lambda: refresh_job(),
                    lambda: stop_notices(),
                    lambda: delivered_job()):
            try:
                job()
            except Exception as e:
                print("WARN outbox tick, tried again next time: %s" % reason(e))
    return 0


def delivered_job():
    """Ask whether an unverified send landed, and apply the human's answer (issue #778, lib/fleet_outbox_delivered.py)."""
    ob.delivered.tick_job()


def refresh_job():
    """The cheap ref check of drafts that have claims (issue #557, lib/fleet_outbox_refresh.py)."""
    import fleet_outbox_refresh
    fleet_outbox_refresh.tick_job()


def unclear_jobs(st, d, t):
    waiting, unknown = unclear_rows(d)
    apply_answers(st, waiting, unknown)  # a person's answer first: a look at the chat never throws one away
    try:
        looks = look_at_chats(st, t)
    except Exception as e:  # the look failing never stops the questions
        looks = {}
        print("WARN outbox chat look, tried again next time: %s" % reason(e))
    if looks:
        waiting, unknown = unclear_rows(read_ledger())
    ask_unclear(st, waiting, t, looks)
    ob.hand.nudge(read_ledger())
    for this in [x for x, q in st["questions"].items() if q.get("done") and x not in waiting]:
        del st["questions"][this]


def add_parsers(sp):
    x = sp.add_parser("merge")
    x.add_argument("id")
    x.add_argument("--token")
    x.add_argument("--text-file")
    x.add_argument("--json", action="store_true")
    x = sp.add_parser("recheck")
    x.add_argument("id")
    x.add_argument("--by")
    sp.add_parser("copy").add_argument("id")
    x = sp.add_parser("answer")
    x.add_argument("id")
    x.add_argument("answer", choices=("sent", NOT_SENT))
    x.add_argument("--attempt", required=True)
    sp.add_parser("switches").add_argument("--json", action="store_true")
    sp.add_parser("tick")
    x = sp.add_parser("jira-body")
    x.add_argument("id")
    x.add_argument("--attempt", required=True)
    x = sp.add_parser("jira-posted")
    x.add_argument("id")
    x.add_argument("--attempt", required=True)
    x.add_argument("--comment-id")
    x.add_argument("--readback-file")
    x.add_argument("--no-comment", action="store_true")
    x = sp.add_parser("jira-check", help="the Jira sender's dry run for one draft: what it would post, posting nothing")
    x.add_argument("id")
    x.add_argument("--probe", action="store_true", help="also one read-only GET of /rest/api/2/myself with the token")
    x.add_argument("--json", action="store_true")
    return {"merge": cmd_merge, "recheck": cmd_recheck, "copy": cmd_copy, "answer": cmd_answer,
            "switches": cmd_switches, "tick": cmd_tick, "jira-body": cmd_jira_body, "jira-posted": cmd_jira_posted,
            "jira-check": cmd_jira_check}


def cmd_jira_check(a):
    """The dry run of the kit's Jira REST sender for one draft: the same settings, refusal and mention checks the send
    runs, the endpoint and the mention nodes of the body it would post. It posts nothing and prints no draft text; the
    token is resolved only with --probe, for one GET of /rest/api/2/myself, and is never shown. Exit 0 would post, 3
    would refuse (or the probe failed). A lane checks its own draft only, and only OUTBOX probes."""
    if a.probe:
        ob.require_sender("jira-check")
    with ob.Locked():
        m = ob.get(ob.load_ledger(), a.id)
    ob.own_text_only("jira-check", a.id, m.get("from"))
    cfg = ob.load_config()
    block = cfg.get("jira")
    if m.get("app") != "jira":
        raise ob.Fail("jira-check: %s is not a Jira draft" % a.id)
    try:
        with open(ob.body_path(a.id), encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeError):
        raise ob.Fail("jira-check: cannot read the draft body of %s" % a.id)
    out = {"id": a.id, "state": m.get("state"), "sender": jira.sender_of(block), "way": way(cfg, "jira", m)[0]}
    why = jira.refusal(block, m)
    if not why and jira.sender_of(block) != "rest":
        why = "jira.sender is %s, not rest: the kit's REST sender would not run" % jira.sender_of(block)
    mentions = m.get("mentions") or []
    if not why:
        code = jira.mention_problem(text, mentions)
        why = jira.REASONS[code] if code else None
    if not why:
        key = jira.issue_of(m)
        base = jira.via(block) or jira.api_of(block["api"])
        version = 3 if jira.cloud(block) else 2
        out.update(issue=key, card=jira.target(block["api"], key), via=jira.via(block),
                   endpoint="%s/rest/api/%d/issue/%s/comment" % (base, version, key))
        if version == 3:
            body = jira.to_adf(text, jira.jira_mentions(mentions))
            out["mentionNodes"] = [n.get("attrs") for n in walk_nodes(body) if n.get("type") == "mention"]
            size = len(text)
        else:
            size = len(jira.to_jira(text))
        out["chars"] = size
        if size > jira.MAX_BODY:
            why = jira.REASONS["too-long"]
    if not why:
        code = jira.site_problem(block, jira.own_gateway(block))
        if code:
            why = jira.REASONS[code]
            out["way"] = way({**cfg, "jiraGateway": code}, "jira", m)[0]
    out["verdict"] = "would-refuse" if why else "would-post"
    if why:
        out["reason"] = why
    if a.probe:
        out["probe"] = probe_myself(block)
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        for k, v in out.items():
            print("%-12s %s" % (k, json.dumps(v) if isinstance(v, (list, dict)) else v))
        print("nothing was posted")
    return 3 if why or (a.probe and out["probe"] != "ok") else 0


def walk_nodes(doc):
    if isinstance(doc, dict):
        yield doc
        for v in doc.values():
            yield from walk_nodes(v)
    elif isinstance(doc, list):
        for v in doc:
            yield from walk_nodes(v)


def probe_myself(block):
    """ok, or the sender's reason code, for one read-only GET of /rest/api/2/myself through the sender's base."""
    why = jira.settings_error(block)
    if why or not jira.auth_ok(block.get("auth")):
        return jira.settings_code(why)
    try:
        api, prefix, authorization = jira.authorize(block, jira.own_gateway(block))
        jira.whoami(api, authorization, prefix=prefix)
    except jira.NotSent as e:
        return e.args[0]
    return "ok"


# ---- Jira through the Atlassian MCP, and a Jira command of the box's own (issue #724) -------------------------------
#
# lib/fleet_jira_mcp.py has the three steps. The send verb calls handoff() after its sender ran; the desk then runs
# jira-body and jira-posted. A command sender and the REST sender (#945) read the comment back themselves, and
# unverified() says what they found.

def mcp_pending(m):
    """True while an MCP post ticket waits for the desk, inside its grace: the tick asks nobody about it yet."""
    post = m.get("mcpPost")
    if not isinstance(post, dict) or post.get("failed") or m.get("approval") != post.get("attempt"):
        return False
    at = ob.parse_iso(post.get("at"))
    return at is not None and ob.now() - at < jira_mcp.MCP_GRACE


def handoff_exit(command):
    """The exit code that means "handed to the desk": only the MCP sender has one."""
    return (jira_mcp.HANDOFF,) if own_sender(command) is jira_mcp else ()


def handoff(command, rc, out, mid, ap):
    """True when the MCP sender handed this attempt to the desk: the draft stays unclear with an mcpPost mark, and the
    desk is told the next step. False for every other sender and outcome."""
    if own_sender(command) is not jira_mcp or rc != jira_mcp.HANDOFF:
        return False
    try:
        issue = json.loads(out.splitlines()[-1])["issue"]
    except (ValueError, IndexError, KeyError, TypeError, RecursionError):
        issue = None
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, mid)
        if m["state"] != ob.UNCLEAR or m.get("approval") != ap["approval"] or not issue:
            return False  # settled meanwhile, or a ticket that names nothing: an ordinary unclear delivery
        ob.hand.refuse(d, m, ap, "Jira handoff", continuing=ap["approval"])
        m["mcpPost"] = {"attempt": ap["approval"], "issue": issue, "at": ob.iso()}
        ob.save_ledger(d)
        ob.log("send-handed-off", m, approval=ap["approval"])
    print("POST-MCP %s issue=%s attempt=%s" % (mid, issue, ap["approval"]))
    print("Next, once: fleet outbox jira-body %s --attempt %s prints the approved text. Post exactly that text with the "
          "Atlassian MCP add-comment tool on issue %s, with no comment id, then run fleet outbox jira-posted %s --attempt "
          "%s --comment-id CID%s, or --no-comment when the MCP call failed. Never post it twice, never edit or delete a "
          "comment." % (mid, ap["approval"], issue, mid, ap["approval"],
                        ": the kit reads the comment back itself; if it says it can't, read it back and add "
                        "--readback-file - (the read-back on stdin)" if "jira" in ob.load_config()["replies"] else
                        " --readback-file - (the comment as you read it back, as ADF, HTML or text, on stdin)"))
    return True


def unverified(command, receipt):
    """Why a comment the command sender or the REST sender (#945) posted isn't proven to say the approved text, or
    None. Other senders: None."""
    if own_sender(command) is outlook:  # issue #944: a closed compose box is all the kit sees; it never reads the mailbox
        return "Outlook closed the compose box; the kit doesn't read the Sent folder, so it can't prove the email arrived"
    if own_sender(command) not in (jira_command, jira):
        return None
    return jira.READBACK.get(jira.verdict_of(receipt))


def read_back_proven(command, receipt):
    """Issue #945: True when the command sender or the REST sender read the posted comment back by its id and it said
    the approved text, so the ledger can record sentProof readback as the MCP path does. Other senders: False."""
    if own_sender(command) is gmail:  # issue #1003: it exits 0 only after it found the email in Sent
        return True
    return own_sender(command) in (jira_command, jira) and jira.verdict_of(receipt) == "match"


def ticket_of(m, attempt):
    """(folder, ticket, approval row, approved body) for this attempt, after every hash agrees. Fail otherwise."""
    post = m.get("mcpPost")
    if m["state"] != ob.UNCLEAR or not isinstance(post, dict) or post.get("attempt") != attempt \
            or m.get("approval") != attempt:
        raise ob.Fail("%s has no Jira MCP post waiting for attempt %s" % (m["id"], attempt))
    try:
        folder = jira_mcp.ticket_dir(ob.ODIR, attempt)
        with open(os.path.join(folder, "ticket.json"), encoding="utf-8") as f:
            ticket = json.load(f)
        with open(os.path.join(folder, "body"), "rb") as f:
            body = f.read()
    except (OSError, ValueError, RecursionError):
        raise ob.Fail("%s: the Jira MCP post ticket for attempt %s can't be read" % (m["id"], attempt))
    rows = [r for r in ob.read_send_approvals(m["id"]) if r.get("approval") == attempt and r.get("used")]
    digest = hashlib.sha256(body).hexdigest()
    if not (rows and isinstance(ticket, dict) and ticket.get("id") == m["id"] and ticket.get("approval") == attempt
            and ticket.get("issue") == post.get("issue") and digest == ticket.get("bodyHash") == rows[-1].get("bodyHash")):
        raise ob.Fail("%s: the Jira MCP post ticket doesn't match the approved text (hash mismatch); post nothing"
                      % m["id"])
    return folder, ticket, rows[-1], body


def cmd_jira_body(a):
    """Step 2 of an MCP post: the approved text, once, while the ticket is in its grace and every hash agrees."""
    ob.require_sender(a.verb)
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, a.id)
        folder, ticket, approval, body = ticket_of(m, a.attempt)
        ob.hand.remember(approval, body.decode("utf-8"))
        ob.hand.refuse(d, m, approval, "jira-body", continuing=a.attempt)
        if approval.get("takenOver"):  # #895: an approval from before a takeover posts nothing after it
            raise ob.Fail("%s: the DECIDE desk was taken over after attempt %s was approved; post nothing, DECIDE asks "
                          "whether it arrived" % (a.id, a.attempt))
        if not mcp_pending(m):
            raise ob.Fail("%s: the Jira MCP post for attempt %s waited too long and is an unclear delivery now; post "
                          "nothing, DECIDE asks whether it arrived" % (a.id, a.attempt))
        try:
            jira_mcp.write_new(os.path.join(folder, "claimed"), ob.iso().encode())
        except FileExistsError:
            raise ob.Fail("%s: the approved text for attempt %s was handed out already; never post it again"
                          % (a.id, a.attempt))
        ob.log("jira-body", m, approval=a.attempt)
    sys.stdout.write(body.decode("utf-8"))
    sys.stdout.flush()
    return 0


def cmd_jira_posted(a):
    """Step 3 of an MCP post: record what the desk saw. Once per attempt; a difference is flagged, never retried.
    Issue #980: with no --readback-file the kit reads the comment itself through the box's replies.jira command; when that
    can't be done nothing is recorded, so the desk can still pass the file."""
    ob.require_sender(a.verb)
    if a.no_comment == bool(a.comment_id):
        raise ob.Fail("jira-posted: give --comment-id CID, or --no-comment")
    if a.comment_id and not jira.COMMENT_ID.fullmatch(a.comment_id):
        raise ob.Fail("jira-posted: --comment-id is the comment's number")
    said = code = None
    if a.comment_id and a.readback_file:
        try:
            said = (sys.stdin.buffer.read() if a.readback_file == "-" else Path(a.readback_file).read_bytes()).decode("utf-8")
        except OSError:
            code = "failed"
        except UnicodeError:
            code = "format-text"
    elif a.comment_id:
        with ob.Locked():
            issue = ticket_of(ob.get(ob.load_ledger(), a.id), a.attempt)[1]["issue"]
        try:
            said = ob.replies.comment_text(ob.load_config(), issue, a.comment_id, a.id)
        except ob.replies.Unread as e:
            raise ob.Fail("jira-posted: the kit can't read comment %s back (%s). Nothing was recorded: read it back "
                          "yourself and run this again with --readback-file F (- for stdin)" % (a.comment_id, e))
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, a.id)
        folder, ticket, row, body = ticket_of(m, a.attempt)
        if not os.path.exists(os.path.join(folder, "claimed")):
            raise ob.Fail("%s: the approved text for attempt %s was never handed out (fleet outbox jira-body), so "
                          "there is nothing to record" % (a.id, a.attempt))
        try:
            jira_mcp.write_new(os.path.join(folder, "recorded"), ob.iso().encode())
        except FileExistsError:
            raise ob.Fail("%s: attempt %s is recorded already" % (a.id, a.attempt))
        if a.no_comment:
            m["mcpPost"]["failed"] = ob.iso()
            ob.save_ledger(d)
            ob.log("send-unconfirmed", m, approval=a.attempt, reason="the Jira MCP call failed")
            why = None
        else:
            why = jira.READBACK.get(code or jira.compared(body.decode("utf-8"), said))
            ob.set_state(m, "sent")
            m.update(messageId="jira-comment:%s" % a.comment_id, sentAt=ob.iso(), sentBy="outbox")
            m.pop("mcpPost", None)
            m.pop("flag", None)
            m.pop("droppedReason", None)
            if why:
                m["flag"] = "sent-unverified: " + why
            else:
                m["sentProof"] = "readback"
            ob.save_ledger(d)
            ob.log("sent", m, approval=a.attempt, words=row.get("words"), messageId=m["messageId"],
                   **({"reason": "sent-unverified"} if why else {}))
    if a.no_comment:
        ob.desk.tell_decide(row, "unclear", "The Jira MCP call failed; it is never tried again by itself")
        print("WARN %s delivery unclear: the Jira MCP call failed. Nothing is posted again; DECIDE asks whether it "
              "arrived" % a.id)
        return 0
    close_in_whosaid(a.id, "jira-comment:%s" % a.comment_id)  # as the send verb does after a sent record
    ob.desk.tell_decide(row, "sent", ("Sent unverified: %s; check the comment on the issue, it is never posted again"
                                      % why) if why else "")
    print(("WARN sent %s (message jira-comment:%s), unverified: %s. It is never posted again" % (a.id, a.comment_id, why))
          if why else "OK sent %s (message jira-comment:%s), read back and matched" % (a.id, a.comment_id))
    return 0
