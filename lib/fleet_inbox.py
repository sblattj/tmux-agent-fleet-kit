#!/usr/bin/env python3
"""Read-only INBOX intake for live calls, mail, chat and calendars.

  fleet inbox poll [--source NAME|all] [--json] [--no-mark]
      Read enabled, accepted sources. Print new questions, tasks and deadlines; save routine updates privately.
  fleet inbox what-changed [--source NAME|all] [--json] [--no-mark] [--include-suppressed]
      Print saved updates and suppression counts for enabled, accepted sources. No exporters run.
  fleet inbox source-enabled live|mail|chat|calendar
      Exit 0 if enabled, 1 if paused, 2 on usage or config error. Live adapters can check before consuming.
  fleet inbox calendar whosaid|busy|now
      The calendar kind (#596): the whosaid cache adapter, the busy.json writer `fleet schedule` runs, and its reader.
  fleet inbox attachments SOURCE ID [--json]
      One texts item's checked attachments, by id (#864; [attachments] open = true; lib/fleet_inbox_attachments.py).
  fleet inbox sources suggested|accepted|accept|drop|ask
      Inspect or manage source and conversation approval.
  fleet inbox routing status [--json] | keep-here FLEET
      Account routing: accounts with no settled owner, what waits for another fleet, and giving that to this INBOX.
  fleet inbox wait --from A,B (--until ISO | --for SECS) [--lane NAME] [--since ISO] [--json] [--every SECS]
      Block until each named peer has a new line in the lane's mesh inbox, or the deadline passes. Read-only:
      the read cursor never moves. Exit 0 all replied, 1 deadline with some missing (lib/fleet_inbox_wait.py, #771).
  fleet inbox path
      Print the config path. See docs/inbox.example.toml for the config and JSONL source contract.

--no-mark previews without consuming items or opening a source approval call.
A failing exporter produces INBOX-ERR (a JSON error object with --json). Other sources still run.
poll --source all also runs the calendar forward's step on the primary fleet (lib/fleet_calendar_trigger.py, #651):
it ingests each cal-events.jsonl transfer a peer dropped on INBOX, then prints the conflict check's CAL-CONFLICT lines.
Off (the default) it prints nothing.
Config errors return 2. An unreadable backlog reports a source error; other sources still run.
"""
import datetime
import email.utils
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from contextlib import suppress

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402  (config_dir: the box's own config dir)
from fleet_watch_active import _write_private  # noqa: E402


def _calendar():
    import fleet_calendar
    return fleet_calendar


def _routing():
    import fleet_account_routing  # here, not at the top: it loads the relay, which most verbs don't need
    return fleet_account_routing


KNOWN = ("mail", "chat")
KINDS = ("live", "mail", "chat", "calendar")
TEXT_NAMES = {"text", "texts", "sms", "imessage"}
CHAT_NAMES = {"chat", "chats", "slack", "teams"}
KIND_NAMES = {
    "live": {"live"},
    "mail": {"mail", "email", "gmail", "imap", "outlook"},
    "chat": CHAT_NAMES | TEXT_NAMES,
    "calendar": {"calendar", "calendars"},
}
# Calendar items never leave the fleet that reads them, like texts (#596); see is_local().
# Wider than TEXT_NAMES, which also decides the kind: a near miss must not send texts to another fleet.
_TEXTS = re.compile(r"(my)?(texts?|sms|imessages?|rcs)[0-9]*")
_MESSAGES = re.compile(r"(my)?messages?[0-9]*")
LABEL = {"mail": "subject", "chat": "chat"}
WATCH_MODES = ("accepted", "all")  # issue #670: "all" reads every conversation of a list_cmd source; unset: #1070
CALENDAR_KEYS = ("kind", "start", "end", "allDay", "status", "showAs")
DEFAULT_TIMEOUT = 60
BODY_CUT = 200
SHORT_CUT = 80
SEEN_MAX = 40000
SEEN_KEEP = 20000
BACKLOG_MAX = 1000
BACKLOG_SECONDS = 30 * 86400
EXPIRY_CONFIRM_SECONDS = 86400
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ConfigError(Exception):
    pass


def state_dir():
    st = os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
    return os.path.join(st, "inbox-poll")  # never inbox/: that is the mesh mailboxes (inbox/<lane>.jsonl)


def config_path():
    return os.environ.get("FLEET_INBOX_CONFIG") or os.path.join(fleet_roles.config_dir(), "inbox.toml")


def parse_subset(text):
    """Parse [switches], [calendar_forward] and [sources.NAME] on Python versions without tomllib."""
    doc, cur = {}, None
    for n, raw in enumerate(text.splitlines(), 1):
        s = fleet_roles._strip_comment(raw)
        if not s:
            continue
        m = re.match(r"^\[\s*sources\.([A-Za-z0-9_-]+)\s*\]$", s)
        if m:
            sources = doc.setdefault("sources", {})
            if m.group(1) in sources:
                raise ValueError("line %d: duplicate source table" % n)
            cur = sources[m.group(1)] = {}
            continue
        m = re.fullmatch(r"\[\s*(switches|calendar_forward)\s*\]", s)
        if m:
            if m.group(1) in doc:
                raise ValueError("line %d: duplicate %s table" % (n, m.group(1)))
            cur = doc[m.group(1)] = {}
            continue
        if s.startswith("["):
            raise ValueError("line %d: only [switches], [calendar_forward] and [sources.NAME] tables are known here" % n)
        if "=" not in s or cur is None:
            raise ValueError("line %d: expected key = value under [switches], [calendar_forward] or [sources.NAME]" % n)
        k, v = (x.strip() for x in s.split("=", 1))
        if k in cur:
            raise ValueError("line %d: duplicate config key" % n)
        try:
            if v.startswith("["):
                if not v.endswith("]"):
                    raise ValueError("line %d: a list must open and close on one line" % n)
                cur[k] = fleet_roles._split_list(v[1:-1], n, k)
            else:
                cur[k] = fleet_roles._scalar(v, n, k)
        except fleet_roles.RolesError as e:
            raise ValueError(str(e))
    return doc


def read_doc(path):
    """The parsed inbox.toml, {} when there is none. ConfigError when it can't be read or has an unknown table."""
    tomllib = None
    if os.environ.get("FLEET_INBOX_TOML_SUBSET") != "1":  # tests force the 3.8-3.10 path with this
        try:
            import tomllib
        except ImportError:
            pass
    try:
        if tomllib:
            with open(path, "rb") as f:
                doc = tomllib.load(f)
        else:
            with open(path, encoding="utf-8") as f:
                doc = parse_subset(f.read())
    except FileNotFoundError as e:
        if os.path.lexists(path):
            raise ConfigError("%s: %s" % (path, e)) from e
        return {}
    except (OSError, ValueError) as e:
        raise ConfigError("%s: %s" % (path, e)) from e
    # [calendar_forward]: the fleet calendar forward's one opt-in table; forward_config() checks every key
    unknown = sorted(set(doc) - {"switches", "sources", "calendar_forward", "attachments"})
    if unknown:
        raise ConfigError("%s: unknown top-level config key(s): %s" % (path, ", ".join(unknown)))
    if not isinstance(doc.get("calendar_forward", {}), dict):
        raise ConfigError("%s: calendar_forward must be a table ([calendar_forward])" % path)
    return doc


def load_config(path):
    """Return configured sources and switches, with existing sources enabled by default."""
    switches = {"live": False, "mail": True, "chat": True, "calendar": True}
    doc = read_doc(path)
    attachments_config(doc, path)  # a bad [attachments] key stops every read, like any other config error
    overrides = doc.get("switches", {})
    if not isinstance(overrides, dict) or any(k not in KINDS or not isinstance(v, bool)
                                             for k, v in overrides.items()):
        raise ConfigError("%s: [switches] accepts boolean live, mail, chat and calendar values" % path)
    switches.update(overrides)
    srcs = doc.get("sources", {})
    if not isinstance(srcs, dict):
        raise ConfigError("%s: sources must be a table ([sources.mail], [sources.chat])" % path)
    out = {}
    for name, t in srcs.items():
        if not _NAME.match(name):
            raise ConfigError("%s: [sources.%s]: a source name is lowercase letters, digits, _ or -" % (path, name))
        if not isinstance(t, dict):
            raise ConfigError("%s: [sources.%s] must be a table" % (path, name))
        cmd = t.get("cmd")
        if not (isinstance(cmd, list) and cmd and all(isinstance(a, str) and a for a in cmd)):
            raise ConfigError("%s: [sources.%s] cmd must be a non-empty list of strings (argv, no shell)" % (path, name))
        lc = t.get("list_cmd")
        if "list_cmd" in t and not (isinstance(lc, list) and lc and all(isinstance(a, str) and a for a in lc)):
            raise ConfigError("%s: [sources.%s] list_cmd must be a non-empty list of strings (argv, no shell)" % (path, name))
        to = t.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(to, bool) or not isinstance(to, (int, float)) or not 0 < to <= sys.float_info.max:
            raise ConfigError("%s: [sources.%s] timeout must be a positive number of seconds" % (path, name))
        kind = t.get("kind")
        possible = ("mail", "chat")
        if "kind" in t:
            if kind not in KINDS:
                raise ConfigError("%s: [sources.%s] kind must be live, mail, chat or calendar" % (path, name))
        else:
            parts = set(re.split(r"[-_]", name))
            matches = [k for k, labels in KIND_NAMES.items() if labels & parts]
            if "calendar" in matches:  # teams-calendar is a calendar: the kind that never leaves the fleet wins
                kind = "calendar"
            elif len(matches) == 1:
                kind = matches[0]
            elif "live" in matches:
                possible = ("live", "mail", "chat")  # a calendar is never unclear: its name always says so
        extra = sorted(set(t) - {"cmd", "list_cmd", "timeout", "kind", "watch"})
        if extra:
            raise ConfigError("%s: [sources.%s]: unknown key(s) %s (known: cmd, list_cmd, timeout, kind, watch)"
                              % (path, name, ", ".join(extra)))
        watch = t.get("watch")  # None: the setup decides (fleet_inbox_sources.watches_all)
        if "watch" in t and watch not in WATCH_MODES:
            raise ConfigError('%s: [sources.%s] watch must be "accepted" or "all"' % (path, name))
        if watch == "all" and not lc:
            raise ConfigError('%s: [sources.%s] watch = "all" needs a list_cmd (a source without one is read whole)'
                              % (path, name))
        out[name] = {"cmd": [os.path.expanduser(cmd[0])] + list(cmd[1:]), "timeout": float(to), "kind": kind,
                     "possible_kinds": possible, "list_cmd": [os.path.expanduser(lc[0])] + list(lc[1:]) if lc else None,
                     "watch": watch}
    return out, switches


# [calendar_forward] (issue #651): one shared opt-in table, off by default. The sender owns enabled, primary, attendees
# (#868), blocklist, days and full_every_hours; ingest reads primary, ingest_fleets (the fleets it takes records from),
# ingest_token (a credential reference, never the credential) and attendees; the conflict check reads conflicts,
# conflict_free and conflict_tentative.
FORWARD_DEFAULTS = {"enabled": False, "primary": None, "attendees": "initials", "blocklist": [], "days": 14,
                    "full_every_hours": 24,
                    "ingest_fleets": [], "ingest_token": None,
                    "conflicts": False, "conflict_free": False, "conflict_tentative": True}
_FLEET = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}(:[a-z0-9][a-z0-9-]{0,31})?$")  # FLEET:RELAY: on a further relay (#888)


def forward_config(path, require_primary=True):
    """The [calendar_forward] table with defaults filled in: the one check of every key, for all three parts (the
    sender, ingest and the conflict check). ConfigError for an unknown key or a bad value; no file or no table is the
    defaults (off). require_primary=False leaves out the one cross-key rule (enabled = true needs primary), for ingest
    and the conflict check, which fail closed on their own without a primary."""
    out = dict(FORWARD_DEFAULTS, blocklist=[], ingest_fleets=[])
    t = read_doc(path).get("calendar_forward", {})
    extra = sorted(set(t) - set(FORWARD_DEFAULTS))
    if extra:
        raise ConfigError("%s: [calendar_forward]: unknown key(s) %s (known: %s)"
                          % (path, ", ".join(extra), ", ".join(FORWARD_DEFAULTS)))
    for k in ("enabled", "conflicts", "conflict_free", "conflict_tentative"):
        if k in t and not isinstance(t[k], bool):
            raise ConfigError("%s: [calendar_forward] %s must be true or false" % (path, k))
    if "primary" in t and not (isinstance(t["primary"], str) and _FLEET.match(t["primary"])):
        raise ConfigError("%s: [calendar_forward] primary must be a fleet name (lowercase letters, digits, -), "
                          "or FLEET:RELAY for a peer on a further relay" % path)
    if "attendees" in t and t["attendees"] not in ("initials", "none"):
        # no value sends names (#868): only initials (J.D.) or nothing ever leaves a fleet
        raise ConfigError("%s: [calendar_forward] attendees must be \"initials\" or \"none\" (names never leave)"
                          % path)
    bl = t.get("blocklist", [])
    if not (isinstance(bl, list) and all(isinstance(w, str) and w.strip() for w in bl)):
        raise ConfigError("%s: [calendar_forward] blocklist must be a list of non-empty strings" % path)
    fl = t.get("ingest_fleets", [])
    if not (isinstance(fl, list) and all(isinstance(f, str) and _FLEET.match(f) for f in fl)):
        raise ConfigError("%s: [calendar_forward] ingest_fleets must be a list of fleet names "
                          "(FLEET, or FLEET:RELAY)" % path)
    if "ingest_token" in t:
        import fleet_watch_contract  # here, not at the top: only a table with a token needs it
        if not fleet_watch_contract.is_credential_ref(t["ingest_token"]):
            # never echo the value: it may be the token itself
            raise ConfigError("%s: [calendar_forward] ingest_token must be a credential reference (env:, keychain: "
                              "or cmd:), not a literal" % path)
    for k, lo, hi in (("days", 1, 120), ("full_every_hours", 1, 720)):
        if k in t and (isinstance(t[k], bool) or not isinstance(t[k], int) or not lo <= t[k] <= hi):
            raise ConfigError("%s: [calendar_forward] %s must be a whole number from %d to %d" % (path, k, lo, hi))
    out.update(t)
    if t.get("primary") or fl:
        import fleet_relay  # here, not at the top: only a table that names a fleet needs it
        for k, names in (("primary", [t["primary"]] if t.get("primary") else []), ("ingest_fleets", fl)):
            try:
                refs = [fleet_relay.config_ref(f) for f in names]
            except ValueError as e:  # one name on two relays is two fleets (#888)
                if not t.get("enabled"):
                    continue  # off is silent
                raise ConfigError("%s: [calendar_forward] %s: %s" % (path, k, e)) from e
            if refs:
                out[k] = refs[0] if k == "primary" else refs
    out["blocklist"] = [w.strip() for w in bl]
    if require_primary and out["enabled"] and not out["primary"]:
        raise ConfigError("%s: [calendar_forward] enabled = true needs primary = \"<primary fleet>\"" % path)
    return out


def attachments_config(doc, path):
    """The [attachments] table (#864), defaults filled in; off unless open = true."""
    import fleet_inbox_attachments as A  # here, not at the top: only a poll with texts needs it
    try:
        return A.config(doc, path)
    except A.ConfigError as e:
        raise ConfigError(str(e)) from e


def is_texts(name, src):
    """A source of text messages, by its name. They always stay on the fleet that reads them.
    "messages" beside a chat name (teams-messages) is that chat."""
    parts = set(re.split(r"[-_]", name))
    return src["kind"] in (None, "chat") and (
        any(map(_TEXTS.fullmatch, parts)) or not CHAT_NAMES & parts and any(map(_MESSAGES.fullmatch, parts)))


def is_local(name, src):
    """Items that never go to another fleet by account routing: live calls, texts and calendars."""
    return src["kind"] in ("live", "calendar") or is_texts(name, src)


def switch_status(src, switches):
    """Return (enabled, reason) for a configured source."""
    kind = src["kind"]
    if kind is not None:
        return switches[kind], None
    paused = [name for name in src["possible_kinds"] if not switches[name]]
    if paused:
        return False, "source kind is unclear while %s is paused; set kind to live, mail or chat" % ", ".join(paused)
    return True, None


def run_source(cmd, timeout, env=None):
    """(stdout text, error or None). The command runs in its own process group so a timeout kills its children too."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True, env=env)
    except OSError as e:
        return "", "cannot run %s: %s" % (cmd[0], e.strerror or e)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return "", "timed out after %gs" % timeout
    if p.returncode != 0:
        last = [l for l in err.decode("utf-8", "replace").splitlines() if l.strip()]
        why = (": " + one_line(last[-1], 160)) if last else ""
        return "", "exit %d%s" % (p.returncode, why)
    return out.decode("utf-8", "replace"), None


def one_line(v, cut=None):
    s = re.sub(r"\s+", " ", "" if v is None else str(v)).strip()
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", s)
    s = re.sub(r"[\ud800-\udfff]", "\ufffd", s)
    if cut and len(s) > cut:
        s = s[:cut]
    return s


def token(v, cut=SHORT_CUT):
    """A field value for the text line: one line, quoted when it holds a space so the line still splits on fields."""
    s = one_line(v, cut)
    if not s:
        return "-"
    if " " in s or '"' in s:
        return json.dumps(s, ensure_ascii=False)
    return s


def parse_items(text):
    """(items, bad count). An item is a JSON object with a non-empty id; ids are kept as strings."""
    items, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(o, dict) or o.get("id") in (None, "") or isinstance(o.get("id"), (dict, list, bool)):
            bad += 1
            continue
        o["id"] = str(o["id"])
        items.append(o)
    return items, bad


def seen_path(source):
    return os.path.join(state_dir(), "seen-%s.jsonl" % source)


def load_seen(source, warn=None):
    ids, bad = set(), 0
    path = seen_path(source)
    try:
        with open(path, "rb") as f:
            for line in f:
                try:
                    item_id = json.loads(line.decode("utf-8"))["id"]
                    if not isinstance(item_id, str) or not item_id:
                        raise ValueError("missing item ID")
                    ids.add(item_id)
                except (ValueError, KeyError, TypeError, RecursionError):
                    bad += 1
    except FileNotFoundError:
        pass
    except OSError as e:
        raise ValueError("%s: %s" % (path, e)) from e
    if bad and warn is not None:
        print("INBOX-WARN %s skipped %d invalid seen record(s) in %s" % (source, bad, path), file=warn)
    return ids


def mark_seen(source, ids):
    if not ids:
        return
    p = seen_path(source)
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a+b") as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        for i in ids:
            f.write((json.dumps({"id": i, "at": at}) + "\n").encode("ascii"))
        f.seek(0)
        lines = f.readlines()
    if len(lines) > SEEN_MAX:
        tmp = p + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.writelines(lines[-SEEN_KEEP:])
        os.replace(tmp, p)


def text_line(source, o):
    label = "subject" if "subject" in o else "chat" if "chat" in o else LABEL.get(source, "subject")
    return "INBOX %s %s %s from=%s %s=%s :: %s" % (
        source, token(o["id"], 200), token(o.get("time")), token(o.get("from")), label, token(o.get(label)),
        one_line(o.get("body"), BODY_CUT))


def owner_mark(o):
    """The fleet that may already have an item given back with keep-here, else None."""
    return one_line(o.get("ownerMayHave"), SHORT_CUT) or None


def item_record(source, o):
    d = {"source": source, "id": o["id"], "time": o.get("time"), "from": o.get("from")}
    if "subject" in o or ("chat" not in o and LABEL.get(source) == "subject"):
        d["subject"] = o.get("subject")
    if "chat" in o or ("subject" not in o and LABEL.get(source) == "chat"):
        d["chat"] = o.get("chat")
    d.update({"body": o.get("body"), "thread": o.get("thread"), "link": o.get("link")})
    if o.get("kind") == "calendar":  # an item fleet_calendar.clean() made: times only
        d.update({k: o.get(k) for k in CALENDAR_KEYS})
    if owner_mark(o):
        d["ownerMayHave"] = owner_mark(o)
    return d


def emit(source, item, category, as_json, out, preview=False, attachments=None, attachments_reason=None, mute=None):
    """attachments: the checked list (#864), only for a texts source with [attachments] open = true; never stored.
    attachments_reason: why there is no list on an item that should have one (#884).
    mute: the command that mutes this item's chat (#1070)."""
    cut = preview and item.get("truncated") is True
    if as_json:
        record = dict(item_record(source, item), category=category)
        if cut:
            record["truncated"] = True
        if mute:
            record["mute"] = mute
        if attachments:
            record["attachments"] = attachments
        elif attachments_reason:
            record["attachmentsReason"] = attachments_reason
        line = json.dumps(record)
    else:
        line = text_line(source, item)
        if attachments:
            import fleet_inbox_attachments as A
            line += A.text_suffix(attachments, lambda v: token(v, 4096))
        elif attachments_reason:
            import fleet_inbox_attachments as A
            line += A.reason_suffix(attachments_reason, token)
        if category in _SUPPRESSED:
            line += " [%s]" % category
        if cut:
            line += " [excerpt] %s" % token(item.get("link") or item["id"], 1024)
        if owner_mark(item):
            line += " [fleet %s may already have this]" % owner_mark(item)
        if mute:
            line += " [mute: %s]" % mute
    print(line, file=out)


_ACTIONABLE = ("question", "task", "deadline", "attention")
_SUPPRESSED = ("recruiter", "newsletter", "automated")
_AUTO_SENDER = re.compile(r"(?:^|[\s<])(?:no[._-]?reply|do[._-]?not[._-]?reply|mailer-daemon)(?:[+@]|$)", re.I)
_DUE_DATE = (r"(?:eod|cob|noon|midnight|end of (?:day|week)|today|tomorrow|monday|tuesday|"
             r"wednesday|thursday|friday|saturday|sunday|"
             r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
             r"aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.? \d{1,2}|"
             r"\d{1,2}(?:/\d{1,2}|(?::\d{2})?\s*(?:am|pm)))")
_DEADLINE = re.compile(r"\b(?:deadline|(?:due|expires?) (?:by|on|before|this|next)|"
                       r"(?:due|expires?|by|before) " + _DUE_DATE + r")\b", re.I)
_TASK = re.compile(r"\b(?:(?:can|could|would|will) you|please (?:\w+)|action (?:required|needed|item)|"
                   r"(?:need|want) you to|your task|assigned to you|as soon as possible|"
                   r"(?:remember|make sure) to|let me know)\b", re.I)


def without_accents(text):
    letters = "".join(ch for ch in unicodedata.normalize("NFD", text) if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", letters)


def personal_list_sender(item):
    """Recognize a person in a list's From field using more than the display name."""
    name, address = email.utils.parseaddr(one_line(item.get("from")))
    local, sep, host = address.lower().partition("@")
    mailbox = local.split("+", 1)[0]
    person, via, _ = name.casefold().partition(" via ")
    person = without_accents(person)
    words = re.findall(r"[^\W\d_]+", person)
    if not (sep and mailbox and host and len(words) >= 2) or words[0] == "the":
        return False
    if via:
        return True
    list_id = item["list_id"].lower().rsplit("<", 1)[-1].strip(" >")
    list_name = re.split(r"[.@]", list_id, maxsplit=1)[0]
    if mailbox == list_name:
        return False
    mailbox = without_accents(mailbox.casefold())
    given = words[-1] if "," in person else words[0]
    compact = re.sub(r"[._-]", "", mailbox)
    return mailbox == given or compact in ("".join(words), "".join(reversed(words)))


def category_of(kind, item):
    """Use exporter labels first. Unlabelled sender evidence defers items with their previews visible."""
    explicit = item.get("category")
    if explicit in _ACTIONABLE:
        return explicit, 0
    if explicit in (*_SUPPRESSED, "update"):
        category = explicit
    elif item.get("for_operator") is False:
        return "update", 0
    else:
        header = item.get("auto_submitted")
        auto = (item.get("automated") is True or header is True
                or isinstance(header, str) and header.partition(";")[0].strip().lower()
                in {"auto-generated", "auto-replied", "auto-notified"}
                or item.get("precedence") == "auto_reply"
                or kind in ("mail", None) and _AUTO_SENDER.search(one_line(item.get("from"))))
        if auto:
            category = "automated"
        elif kind in ("mail", None) and all(isinstance(item.get(k), str) and item[k].strip()
                                           for k in ("list_id", "list_unsubscribe")):
            if item.get("for_operator") is True or personal_list_sender(item):
                return "attention", 0
            category = "newsletter"
        else:
            return "attention", 0
    text = one_line("%s %s" % (item.get("subject") or "", item.get("body") or ""))
    text = re.sub(r"https?://\S+", "", text)
    if _DEADLINE.search(text):
        return category, 2
    return category, int(bool(_TASK.search(text)) or "?" in text)


def backlog_path(source):
    return os.path.join(state_dir(), "deferred-%s.json" % source)


def valid_preview(i, o):
    return (isinstance(o, dict) and o.get("id") == i and type(o.get("queued")) is int
            and o.get("category") in ("update", *_SUPPRESSED)
            and type(o.get("priority")) in (bool, int) and o["priority"] in (0, 1, 2))


def load_backlog(source, recover=False):
    path = backlog_path(source)
    try:
        with open(path, encoding="utf-8", errors="replace" if recover else "strict") as f:
            text = f.read()
        try:
            saved = json.loads(text)
        except (ValueError, RecursionError):
            if not recover:
                raise
            # Atomic writes indent item keys by two spaces. Recover complete records from a torn write.
            decoder = json.JSONDecoder()
            items = {}
            for key in re.finditer(r'^  ("(?:[^"\\]|\\.)*"): ', text, re.M):
                try:
                    item, _ = decoder.raw_decode(text, key.end())
                    items[json.loads(key[1])] = item
                except (ValueError, RecursionError):
                    continue
            saved = {"items": items, "expired": 0}
        items = saved.get("items") if isinstance(saved, dict) else None
        expired = saved.get("expired") if isinstance(saved, dict) else None
        valid = {i: o for i, o in items.items() if valid_preview(i, o)} if isinstance(items, dict) else {}
        if recover:
            return valid, expired if type(expired) is int and expired >= 0 else 0
        if not isinstance(items, dict) or len(valid) != len(items) or type(expired) is not int or expired < 0:
            raise ValueError("invalid deferred items")
        return items, expired
    except FileNotFoundError:
        return {}, 0
    except (OSError, ValueError, RecursionError) as e:
        raise ValueError("%s: %s" % (path, e)) from e


def save_backlog(source, items, expired):
    _write_private(backlog_path(source), {"items": items, "expired": expired})


def clear_queue_outage(source):
    marker = backlog_path(source) + ".outage"
    try:
        os.unlink(marker)
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    try:
        os.close(os.open(marker, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW))
    except OSError:
        # The owner can still invalidate the receipt by timestamp on a read-only marker.
        with suppress(OSError):
            os.utime(marker, ns=(0, 0), follow_symlinks=False)


def counted_preview(item):
    return item.get("suppressed", item["category"] == "recruiter") is True


def prune_backlog(items):
    def eviction_order(i):
        item = items[i]
        if counted_preview(item):
            return 0, item["priority"], item["queued"]
        return 1, 0, item["queued"]

    keep = sorted(items, key=eviction_order)
    remaining = {i: items[i] for i in keep[-BACKLOG_MAX:]}
    return remaining, set(items) - set(remaining)


def expiry_tick():
    # These clocks include time asleep, so a sleeping Mac can still confirm an expiry.
    clock = time.CLOCK_MONOTONIC if sys.platform == "darwin" else getattr(time, "CLOCK_BOOTTIME", None)
    return int(time.clock_gettime(clock) if clock is not None else time.monotonic())


def expiry_boot():
    """Identify a boot session independently of the adjustable wall clock."""
    try:
        if sys.platform == "darwin":
            return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                                           text=True, timeout=1, stderr=subprocess.DEVNULL).strip()
        if sys.platform.startswith("linux"):
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
                return f.read().strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def confirm_expiry(item, now, tick, boot):
    """Confirm wall-clock age with a later observation. Compare uptime within the same boot."""
    previous = item.get("expiryObserved")
    if now - item["queued"] < BACKLOG_SECONDS:
        item.pop("expiryObserved", None)
        return False
    if (isinstance(previous, list) and len(previous) == 3
            and type(previous[0]) is int and type(previous[1]) is int):
        wall_delta = now - previous[0]
        tick_delta = tick - previous[1]
        same_boot = boot == previous[2] and tick_delta >= 0
        if same_boot:
            consistent = abs(wall_delta - tick_delta) <= 300
        else:
            # No uptime comparison across reboot. Require a bounded wall interval, so a large jump
            # at boot starts a new observation even if there was a pending expiry.
            consistent = wall_delta <= 2 * EXPIRY_CONFIRM_SECONDS + 300
        if wall_delta >= 0 and consistent:
            return wall_delta >= EXPIRY_CONFIRM_SECONDS
    item["expiryObserved"] = [now, tick, boot]
    return False


def backlog_item(source, item, category, priority, queued):
    record = item_record(source, item)
    record["truncated"] = False
    for k in ("from", "subject", "chat", "time", "body"):
        if k in record:
            value = one_line(record[k])
            cut = BODY_CUT if k == "body" else SHORT_CUT
            record[k] = value[:cut]
            if k in ("body", "subject") and len(value) > cut:
                record["truncated"] = True
    record.pop("source")
    link = record.pop("link")
    if record["truncated"] and isinstance(link, str) and len(link) <= 1024 and re.fullmatch(r"https?://[^\s\x00-\x1f]+", link):
        record["link"] = link
    thread = item.get("thread")
    record["thread"] = str(thread) if isinstance(thread, (str, int, float)) and not isinstance(thread, bool) else None
    return dict(record, category=category, priority=priority, queued=queued,
                suppressed=item.get("category") in _SUPPRESSED, via="new-senders" if item.get("via") == "new-senders" else None)


def backlog_temp_source(filename):
    match = re.fullmatch(r"deferred-([a-z0-9][a-z0-9_-]*)\.json\.tmp\.[0-9]+", filename)
    return match[1] if match else None


def purge_backlog(cfg, doc, name, lets_through, is_read):
    """Purge denied previews while holding the shared inbox lock."""
    for filename in os.listdir(state_dir()):
        if backlog_temp_source(filename) == name:
            os.unlink(os.path.join(state_dir(), filename))
    if name in cfg and is_read(doc, name, cfg[name]):
        damaged = False
        try:
            items, expired = load_backlog(name)
        except ValueError as e:
            if isinstance(e.__cause__, OSError):
                raise
            print("INBOX-WARN %s %s; salvaging readable previews during approval drop" % (name, e), file=sys.stderr)
            items, expired = load_backlog(name, recover=True)
            damaged = True
        kept = {i: o for i, o in items.items() if lets_through(doc, name, cfg[name], o)}
        if kept or not damaged:
            if damaged or len(kept) != len(items):
                save_backlog(name, kept, expired)
            return
    else:
        # Keep approval dropped and retry cleanup if the queue cannot be read.
        load_backlog(name, recover=True)
    try:
        os.unlink(backlog_path(name))
    except FileNotFoundError:
        pass


def expire_backlogs(now):
    """Clean interrupted writes and age previews even for exporters that no longer run."""
    tick, boot = expiry_tick(), expiry_boot()
    for filename in os.listdir(state_dir()):
        temporary = backlog_temp_source(filename)
        if temporary:
            try:
                os.unlink(os.path.join(state_dir(), filename))
            except OSError as e:
                yield temporary, str(e)
            continue
        match = re.fullmatch(r"deferred-([a-z0-9][a-z0-9_-]*)\.json", filename)
        if not match:
            continue
        source = match[1]
        try:
            saved, expired = load_backlog(source)
        except ValueError:
            continue  # active sources report the named file; a damaged file remains available for repair
        pending = {i: dict(o) for i, o in saved.items()}
        evicted = {i for i, o in pending.items() if confirm_expiry(o, now, tick, boot)}
        for i in evicted:
            del pending[i]
        if evicted:
            try:
                seen = load_seen(source)
                mark_seen(source, sorted(evicted - seen))
            except (OSError, ValueError):
                pass  # retention still applies to a damaged source
        if pending != saved:
            try:
                save_backlog(source, pending, expired + len(evicted))
            except OSError as e:
                yield source, str(e)


def report_error(source, message, as_json, out):
    if as_json:
        print(json.dumps({"source": source, "error": message}), file=out)
    else:
        print("INBOX-ERR %s %s" % (source, message), file=out)


def last_errors_path():
    return os.path.join(state_dir(), "last-errors.json")


def last_errors():
    """{source: {"error", "at"}}: each source's last failed run (#1039); {} when there is none or it is unreadable."""
    try:
        with open(last_errors_path(), encoding="utf-8") as f:
            return _calendar().kept_errors(json.load(f))
    except (OSError, ValueError, RecursionError):
        return {}


def keep_failure(source, error):
    """Under the inbox lock. Only the kind of fault is stored: an exporter's stderr may hold anything. It is history
    only, so a write that fails is dropped and never fails the poll."""
    C = _calendar()
    path = last_errors_path()
    try:
        _write_private(path, {"lastErrors": dict(last_errors(), **{source: C.kept_error(error, C.now())})})
    except OSError:
        with suppress(OSError):
            os.unlink("%s.tmp.%d" % (path, os.getpid()))


def report_queue_outage(source, error, as_json, out):
    """Report before saving the receipt. The shared inbox lock is already held."""
    marker = backlog_path(source) + ".outage"
    try:
        with open(marker, "r+", encoding="utf-8") as f:
            if os.fstat(f.fileno()).st_mtime_ns and json.load(f) == error:
                return
    except (OSError, ValueError, RecursionError):
        pass
    report_error(source, error, as_json, out)
    out.flush()
    try:
        _write_private(marker, error)
    except OSError:
        with suppress(OSError):
            os.unlink("%s.tmp.%d" % (marker, os.getpid()))


def what_changed(names, as_json, mark, include_suppressed, out, err):
    import fleet_inbox_sources as S
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    with open(os.path.join(d, ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        cfg, switches = load_config(config_path())
        try:
            doc, _ = S.load(cfg)
        except S.ListError as e:
            print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
            return 2
        now = int(time.time())
        if mark:
            for n, e in S.finish_preview_drops(cfg, doc).items():
                report_error(n, e, as_json, out)
            for n, e in expire_backlogs(now):
                report_error(n, e, as_json, out)
        cfg = {**cfg, **_routing().sources(cfg)}
        shown, updates = [], {}
        for n in names:
            if n not in cfg or n in doc.get("previewDrops", []) or not S.is_read(doc, n, cfg[n]):
                continue
            enabled, why = switch_status(cfg[n], switches)
            if why:
                report_error(n, why, as_json, out)
            if not enabled:
                continue
            try:
                seen = load_seen(n, err)
                saved, expired = load_backlog(n)
                pending, evicted = prune_backlog(saved)
                expired += len(evicted)
            except ValueError as e:
                report_error(n, str(e), as_json, out)
                continue
            held = 0
            remaining, ids = {}, evicted
            for i, o in pending.items():
                allowed = S.lets_through(doc, n, cfg[n], o)
                suppressed = counted_preview(o)
                if allowed and (include_suppressed or not suppressed):
                    shown.append((n, o))
                    ids.add(i)
                else:
                    remaining[i] = o
                    held += allowed and suppressed
            updates[n] = remaining, ids - seen, held, expired, bool(ids)
        for n, o in sorted(shown, key=lambda pair: -pair[1]["priority"]):
            emit(n, o, o["category"], as_json, out, preview=True, mute=S.mute_command(n, cfg[n], o))
        for n, (_, _, held, expired, _) in updates.items():
            summary = {k: v for k, v in (("suppressed", held), ("expired", expired)) if v}
            if summary:
                print(json.dumps({"source": n, "summary": summary}) if as_json else
                      "INBOX-SUMMARY %s %s" % (n, " ".join("%s=%d" % pair for pair in summary.items())), file=out)
        out.flush()
        if mark:
            for n, (items, unseen, _, expired, consumed) in updates.items():
                try:
                    # Recover if poll saved the preview but stopped before recording its seen ID.
                    mark_seen(n, sorted(unseen))
                    if consumed or expired:
                        save_backlog(n, items, 0)
                except OSError as e:
                    report_error(n, str(e), as_json, out)
    return 0


def poll(cfg, names, switches, as_json, mark, out=sys.stdout, err=sys.stderr):
    import fleet_inbox_sources as S  # here, not at the top: it imports this module
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    said = S.settle(cfg) if mark and names else None  # the human's answer counts from this poll on
    if said:
        print("INBOX-NOTE sources %s" % said, file=err)
    try:
        if mark:
            with S.locked():
                doc = S._ensure(cfg)
        else:
            doc, _ = S.load(cfg)
    except S.ListError as e:
        print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
        return 2
    routing = _routing()
    cfg = {**cfg, **routing.sources(cfg)}
    todo, failed = [], set()
    for n in names:
        if n not in cfg:
            print("INBOX-SKIP %s no source configured (%s [sources.%s] cmd)" % (n, config_path(), n), file=err)
            continue
        enabled, why = switch_status(cfg[n], switches)
        if why:
            report_error(n, why, as_json, out)
        elif not enabled:
            print("INBOX-SKIP %s paused by [switches] %s" % (n, cfg[n]["kind"]), file=err)
        elif not S.is_read(doc, n, cfg[n]):
            print("INBOX-SKIP %s nothing accepted, not run (fleet inbox sources suggested)" % n, file=err)
        else:
            try:
                load_seen(n)
            except ValueError as e:
                report_error(n, str(e), as_json, out)
                failed.add(n)
                continue
            todo.append(n)

    # every source at once, so a hung one costs its own timeout and never delays the others' output
    results = {}

    def work(n):
        if cfg[n].get("relay"):
            return  # read below, under the lock
        try:
            with S.handed(doc, n, cfg[n]) as env:
                results[n] = run_source(cfg[n]["cmd"], cfg[n]["timeout"], env)
        except OSError as e:
            results[n] = "", "cannot hand over the accepted list: %s" % (e.strerror or e)

    started = S._now()  # before any cmd runs: what a source printed is everything up to here
    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in todo]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with open(os.path.join(d, ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # two polls at once never both print the same message
        own, switches = load_config(config_path())
        attach = attachments_config(read_doc(config_path()), config_path())
        current = {**own, **routing.sources(own)}
        active = [n for n in names if n in current and current[n] == cfg.get(n)
                  and switch_status(current[n], switches)[0]]
        try:
            doc, _ = S.load(own)  # a drop made while the commands ran counts
        except S.ListError as e:
            print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
            return 2
        now = int(time.time())
        if mark:
            for n, error in S.finish_preview_drops(own, doc).items():
                report_queue_outage(n, "source on hold until preview cleanup finishes: %s" % error, as_json, out)
                failed.add(n)
            for n, e in expire_backlogs(now):
                report_error(n, e, as_json, out)
        # One invite, two copies: a calendar item names the mail it came from, and that mail is not shown (#596)
        invite_mail = _calendar().invite_mail_refs(
            [results[n][0] for n in todo if n in active and current[n]["kind"] == "calendar"
             and n in results and not results[n][1]], now, mark)
        for n in todo:
            if n not in active:
                if n in current:
                    _, why = switch_status(current[n], switches)
                    if why:
                        report_error(n, why, as_json, out)
                continue
            if n in doc.get("previewDrops", []) or not S.is_read(doc, n, current[n]):
                continue
            received = reader = None
            try:
                if current[n].get("relay"):
                    received = routing.Received(current[n]["kind"], mark)
                    results[n] = "\n".join(map(json.dumps, received.items)), None
                elif not is_local(n, current[n]) and routing.active():
                    reader = routing.Reader(sys.modules[__name__], n, current[n]["kind"], mark)
            except (OSError, ValueError) as e:
                report_error(n, "account routing: %s; tried again at the next poll" % type(e).__name__, as_json, out)
                continue
            text, e = results[n]
            if e:
                if current[n]["kind"] == "calendar":
                    e = _calendar().short_error(e)  # a calendar exporter's stderr may hold a meeting title (#596)
                report_error(n, e, as_json, out)
                if mark:
                    out.flush()
                    keep_failure(n, results[n][1])
                continue
            items, bad = parse_items(text)
            if bad:
                print("INBOX-WARN %s skipped %d bad line(s)" % (n, bad), file=err)
            calendar = current[n]["kind"] == "calendar"
            if calendar:
                items = [o for o in items if not _calendar().is_coverage(o)]
            kept = [o for o in items if S.lets_through(doc, n, cfg[n], o)]
            floor = S.turned_on(n)
            old = {id(o) for o in kept if S.too_old(doc, n, cfg[n], o, floor)}
            if old:
                print("INBOX-WARN %s left out %d item(s) older than %s, when every chat started being read" % (
                    n, len(old), floor), file=err)
                items = [o for o in items if id(o) not in old]
                kept = [o for o in kept if id(o) not in old]
            if current[n]["kind"] == "mail" and invite_mail:
                kept = [o for o in kept if _calendar().mail_ref(o.get("id")) not in invite_mail]
            if calendar:  # the kit's own cut: no title, attendee, body or link gets past this line
                kept = [_calendar().clean(o) for o in kept]
            if len(kept) < len(items):
                print("INBOX-WARN %s left out %d item(s) of conversations %s" % (
                    n, len(items) - len(kept), "muted" if S.watches_all(doc, cfg[n]) else "not accepted"), file=err)
            if mark and S.watches_all(doc, current[n]):
                S.prove(doc, n, kept)
            try:
                seen = load_seen(n, err)
            except ValueError as e:
                report_error(n, str(e), as_json, out)
                failed.add(n)
                continue
            repaired = False
            queue_available = True
            try:
                try:
                    pending, expired = load_backlog(n)
                except ValueError as e:
                    if isinstance(e.__cause__, OSError):
                        raise
                    pending, expired = load_backlog(n, recover=True)
                    report_error(n, "%s; recovered readable previews" % e, as_json, out)
                    repaired = True
            except ValueError as e:
                if mark:
                    report_queue_outage(n, str(e), as_json, out)
                else:
                    report_error(n, str(e), as_json, out)
                pending, expired = {}, 0
                queue_available = False
            else:
                if mark:
                    clear_queue_outage(n)
            new, added, held = [], {}, None
            for o in kept:
                if o["id"] in seen:
                    if reader:
                        reader.note(o)
                    continue
                if reader and o["id"] not in pending:
                    try:
                        where = reader.route(o)
                    except Exception as e:  # only this item waits for the next poll
                        held = held or type(e).__name__
                        continue
                    if where:
                        if where == "done":
                            seen.add(o["id"])
                            new.append(o["id"])
                        continue
                seen.add(o["id"])
                if o["id"] not in pending:
                    category, priority = (_calendar().category(o) if calendar
                                          else category_of(cfg[n]["kind"], o))
                    if category in _ACTIONABLE:
                        checked = why = None
                        if attach["open"] and is_texts(n, current[n]) and not current[n].get("relay"):
                            import fleet_inbox_attachments as A
                            checked = A.check(o.get("attachments"), attach, d)
                            why = A.missing_reason(o)
                        emit(n, o, category, as_json, out, attachments=checked, attachments_reason=why,
                             mute=S.mute_command(n, current[n], o))
                    elif mark and queue_available:
                        added[o["id"]] = backlog_item(n, o, category, priority, now)
                    else:
                        continue  # leave a preview eligible for retry until it can be saved
                new.append(o["id"])
                if reader:
                    reader.note(o)
            if held:
                report_error(n, "account routing: %s; tried again at the next poll" % held, as_json, out)
            out.flush()
            if mark:
                try:
                    remaining, evicted = prune_backlog({**pending, **added})
                    if repaired or added or evicted:
                        save_backlog(n, remaining, expired + len(evicted))
                    mark_seen(n, new + sorted(evicted - seen))
                    if reader:
                        reader.save()
                    if received:
                        received.finish(sys.modules[__name__], n)
                    if current[n].get("list_cmd") and queue_available and not held:  # all of it is kept
                        S.note_read(n, started)
                except (OSError, ValueError) as e:
                    report_error(n, str(e), as_json, out)
    if mark:
        routing.tick()
    active = [n for n in active if n not in failed]
    if mark and active:
        said, errs = S.scheduled(own, [n for n in active if n in own])
        for n, e in errs:
            report_error(n, e, as_json, out)
        if said:
            print("INBOX-NOTE sources %s" % said, file=err)
    return 0


def usage(rc=2):
    print(__doc__.strip(), file=sys.stderr if rc else sys.stdout)
    return rc


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        return usage(0 if argv else 2)
    verb, rest = argv[0], argv[1:]
    if verb == "path":
        print(config_path())
        return 0
    if verb == "sources":
        import fleet_inbox_sources
        return fleet_inbox_sources.main(rest)
    if verb == "routing":
        return _routing().main(rest)
    if verb == "calendar":
        return _calendar().main(rest)
    if verb == "wait":  # issue #771: the mesh inbox, not an INBOX source
        import fleet_inbox_wait
        return fleet_inbox_wait.main(rest)
    if verb == "attachments":  # issue #864: one texts item's checked attachments, by id
        import fleet_inbox_attachments
        return fleet_inbox_attachments.lookup(rest, sys.modules[__name__])
    if verb == "source-enabled":
        if len(rest) != 1 or rest[0] not in KINDS:
            return usage()
        _, switches = load_config(config_path())
        return 0 if switches[rest[0]] else 1
    if verb not in ("poll", "what-changed"):
        print("fleet inbox: unknown verb %s (poll|what-changed|attachments|source-enabled|sources|routing|calendar|wait|path)" % verb,
              file=sys.stderr)
        return 2
    which, as_json, mark, include_suppressed = "all", False, True, False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--json":
            as_json = True
        elif a == "--no-mark":
            mark = False
        elif a == "--include-suppressed" and verb == "what-changed":
            include_suppressed = True
        elif a == "--source" and i + 1 < len(rest):
            which = rest[i + 1]
            i += 1
        elif a.startswith("--source="):
            which = a.split("=", 1)[1]
        else:
            print("fleet inbox %s: unknown argument %s" % (verb, a), file=sys.stderr)
            return 2
        i += 1
    if which != "all" and not _NAME.match(which):
        print("fleet inbox poll: --source is mail, chat, all or a configured source name", file=sys.stderr)
        return 2
    cfg, switches = load_config(config_path())
    names = [which]
    if which == "all":
        names = list(KNOWN) + sorted(n for n in cfg if n not in KNOWN) + sorted(_routing().sources(cfg))
    if verb == "what-changed":
        return what_changed(names, as_json, mark, include_suppressed, sys.stdout, sys.stderr)
    rc = poll(cfg, names, switches, as_json, mark)
    if which == "all":  # the calendar forward on the primary fleet: ingest what peers dropped, then conflicts (#651)
        import fleet_calendar_trigger
        fleet_calendar_trigger.run(as_json, mark)
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ConfigError, OSError, ValueError) as e:
        print("INBOX-ERR %s" % e, file=sys.stderr)
        sys.exit(2)
